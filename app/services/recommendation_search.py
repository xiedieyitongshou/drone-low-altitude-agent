"""Durable, bounded recommendation workflow. Empty business results are observations.

Claims are committed before external calls. A failed/interrupted alternative stage
never refunds its single attempt. Task writes retain the version read before I/O.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import OperationRequest, SessionRecord
from app.schemas.recommendation import (RecommendationRequest, RecommendationResponse,
    RecommendationResult, RecommendationStrategy, RecommendationSearchRequest, RecommendationSearchContinue)
from app.services.execution_budget import check_execution_budget, current_budget
from app.services.idempotency import claim_operation
from app.services.mission_task_versioning import check_task_version, task_write_transaction
from app.services.recommendation_executor import build_recommendation_response, DuplicateRecommendationLocation
from app.services.session_execution import operation_execution_guard


class RecommendationSearchError(ValueError):
    def __init__(self, message: str, code: str = "RECOMMENDATION_SEARCH_CONFLICT", status: int = 409):
        super().__init__(message)
        self.error_code, self.status_code = code, status


def _now():
    return datetime.now(timezone.utc)


def _trace(state, phase):
    from app.services.run_observability import current_observation
    observation = current_observation()
    if observation:
        observation.emit("state_update", metadata={"source": "recommendation_search", "phase": phase,
            **{key: state.get(key) for key in ("search_id", "flow_status", "outcome", "alternative_search_count", "task_id")}})


class SearchStore:
    def __init__(self, db: Session, user_id: str, task_id: str | None = None, expected_version: int | None = None):
        self.db, self.user_id, self.task_id, self.version = db, user_id, task_id, expected_version

    def task(self):
        from app.services.mission_task_management import _get_owned_task, _ensure_not_terminal
        from app.db.models import User
        task = _get_owned_task(db=self.db, current_user=self.db.get(User, self.user_id), task_id=self.task_id)
        self.db.refresh(task)
        _ensure_not_terminal(task)
        check_task_version(task, self.version)
        return task

    def get(self, search_id):
        if self.task_id:
            task = self.task()
            state = (task.metadata_json or {}).get("recommendation_search")
            if not state:
                binding = self.db.get(OperationRequest, search_id)
                if binding and binding.user_id == self.user_id and binding.operation == "recommendation.start":
                    initial = (binding.response_json or {}).get("initial_state")
                    if initial and initial.get("task_id") == self.task_id and initial.get("input_task_version") == task.version:
                        state = initial
        else:
            row = self.db.scalar(select(SessionRecord).where(SessionRecord.user_id == self.user_id,
                SessionRecord.session_id == f"recommendation_search:{search_id}").execution_options(populate_existing=True))
            state = row.last_context if row else None
            if not state:
                binding = self.db.get(OperationRequest, search_id)
                if binding and binding.user_id == self.user_id and binding.operation == "recommendation.start":
                    initial = (binding.response_json or {}).get("initial_state")
                    if initial and initial.get("task_id") is None:
                        state = initial
        if not state or state.get("search_id") != search_id:
            raise RecommendationSearchError("推荐链路不存在或已失效，请重新推荐。", "RECOMMENDATION_SEARCH_NOT_FOUND", 404)
        return deepcopy(state)

    def save(self, state):
        check_execution_budget()
        state["search_revision"] += 1
        with task_write_transaction(self.db):
            if self.task_id:
                task = self.task()
                metadata = dict(task.metadata_json or {})
                metadata["recommendation_search"] = deepcopy(state)
                if state.get("result"):
                    metadata["latest_recommendation"] = response_for(state).model_dump(mode="json")
                task.metadata_json = metadata
                task.updated_at = datetime.utcnow()
                self.db.flush()
                self.version = task.version
            else:
                key = f"recommendation_search:{state['search_id']}"
                row = self.db.scalar(select(SessionRecord).where(SessionRecord.user_id == self.user_id, SessionRecord.session_id == key))
                if row is None:
                    row = SessionRecord(user_id=self.user_id, session_id=key, title="执行窗口推荐")
                    self.db.add(row)
                row.last_context = deepcopy(state)
                row.updated_at = datetime.utcnow()
                row.expires_at = datetime.fromisoformat(state["expires_at"]).replace(tzinfo=None)
        _trace(state, "saved")


def response_for(state, version=None):
    result = RecommendationResponse.model_validate(state["result"]) if state.get("result") else RecommendationResponse(
        request=state["request"], recommendation=RecommendationResult(
            strategy=RecommendationStrategy(min_window_hours=state["request"]["min_window_hours"])))
    result.search = {key: deepcopy(state.get(key)) for key in ("schema_version", "search_id", "search_revision",
        "original_location", "allow_location_change", "candidate_locations", "flow_status", "outcome",
        "alternative_search_count", "expires_at", "constraints_fingerprint", "task_id", "range_start", "range_end")}
    if state.get("primary_locations"):
        result.search.update(search_kind="comparison", primary_locations=deepcopy(state["primary_locations"]))
    result.primary_result = deepcopy(state.get("primary_result"))
    result.location_results = deepcopy(state.get("location_results", []))
    result.message = state.get("message", "")
    result.requires_clarification = state["flow_status"].startswith("awaiting_")
    if state.get("task_id"):
        result.request.update(task_id=state["task_id"], task_version=version)
    return result


def _decide(state):
    comparison = bool(state.get("primary_locations"))
    if state["allow_location_change"] is False:
        state.update(flow_status="finished", outcome="no_feasible_window", message="原地点在本次评估范围内没有满足条件的窗口；按你的要求不更换地点。")
    elif state["allow_location_change"] is None:
        state.update(flow_status="awaiting_permission", outcome="needs_clarification", message="原地点没有满足条件的窗口。是否允许换地点？如允许，请提供最多 3 个候选地点。")
    elif not state["candidate_locations"]:
        state.update(flow_status="awaiting_candidates", outcome="needs_clarification", message="原地点没有满足条件的窗口。请提供最多 3 个不同的候选地点，时间和其他要求保持不变。")
    else:
        state.update(flow_status="alternative_ready", outcome=None, message="原地点无可行窗口，准备在相同条件下搜索一次备选地点。")
    reason = (state.get("primary_result") or {}).get("empty_reason")
    if comparison:
        state["message"] = state["message"].replace("原地点", "本轮比选的地点").replace("候选地点", "尚未检查的备选地点")
    if reason:
        state["message"] = f"{reason} {state['message']}"


def _candidates(values, original, excluded=()):
    seen = {str(value).strip().casefold() for value in (original, *excluded)}
    result = []
    for value in values:
        value = value.strip()
        if value and value.casefold() not in seen:
            result.append(value)
            seen.add(value.casefold())
    if len(result) > 3:
        raise RecommendationSearchError("请明确选择最多 3 个候选地点。", status=422)
    return result


def _identify(result, location, stage):
    batch = uuid4().hex
    location_id = result.weather.location.location_id if result.weather else None
    for window in result.recommendation.recommended_windows:
        window.window_id, window.recommendation_id = uuid4().hex, batch
        window.location = window.location or location
        window.location_id = window.location_id or location_id
        window.source_stage = stage
    result.request["recommendation_id"] = batch


def start_search(*, db, user_id, payload: RecommendationSearchRequest, operation_key: str,
                 task_id=None, expected_version=None, auto_continue=True, primary_recommender=None, primary_locations=None):
    operation = "recommendation.start"
    with operation_execution_guard(user_id=user_id, operation=operation, key=operation_key, db=db) as admitted:
        if not admitted:
            raise RecommendationSearchError("本次推荐正在执行，请稍后刷新。")
        receipt = claim_operation(db=db, user_id=user_id, operation=operation, key=operation_key,
            payload={"request": payload.model_dump(mode="json"), "task_id": task_id, "expected_version": expected_version,
                **({"primary_locations": primary_locations} if primary_locations else {})})
        binding = receipt.response_json
        if binding:
            search_id = binding["search_id"]
            db.commit()
            response = get_search(db=db, user_id=user_id, search_id=search_id, task_id=task_id)
            if auto_continue and response.search["flow_status"] == "alternative_ready":
                return continue_search(db=db, user_id=user_id, search_id=search_id, task_id=task_id,
                    payload=RecommendationSearchContinue(search_revision=response.search["search_revision"], expected_version=response.request.get("task_version")),
                    operation_key=f"alt.{search_id}")
            return response
        search_id = receipt.id
        receipt.response_json = {"search_id": search_id}
        db.commit()  # Durable identity exists even if the process dies during primary I/O.
        store = SearchStore(db, user_id, task_id, expected_version)
        request = RecommendationRequest.model_validate(payload.model_dump()).model_dump(mode="json")
        state = dict(schema_version=1, search_id=search_id, search_revision=0, task_id=task_id,
            input_task_version=expected_version,
            request=request, original_location=payload.location, allow_location_change=payload.allow_location_change,
            candidate_locations=_candidates(payload.candidate_locations, payload.location), alternative_search_count=0,
            flow_status="primary_running", outcome=None, created_at=_now().isoformat(),
            expires_at=(_now() + timedelta(minutes=15)).isoformat(), location_results=[], result=None,
            constraints_fingerprint=sha256(json.dumps(request, sort_keys=True).encode()).hexdigest())
        if primary_locations:
            state["primary_locations"] = list(primary_locations)
            state["candidate_locations"] = _candidates(payload.candidate_locations, payload.location, primary_locations)
            state["constraints_fingerprint"] = sha256(json.dumps({"request": request, "primary_locations": primary_locations}, sort_keys=True).encode()).hexdigest()
        _deadline(state)
        receipt = db.get(OperationRequest, search_id)
        receipt.response_json = {"search_id": search_id, "initial_state": deepcopy(state)}
        db.commit()
        if task_id:
            store.task()  # Validate the caller's version before any external work.
        else:
            store.save(state)
        db.rollback()
        try:
            result = (primary_recommender or build_recommendation_response)(RecommendationRequest.model_validate(request))
            check_execution_budget()
            _identify(result, payload.location, "comparison" if primary_locations else "primary")
            state["primary_result"] = result.model_dump(mode="json")
            state["result"] = result.model_dump(mode="json")
            state["range_start"], state["range_end"] = result.request.get("range_start"), result.request.get("range_end")
            if result.request.get("comparison_incomplete"):
                state.update(flow_status="finished", outcome="data_unavailable" if result.request.get("comparison_all_unavailable") else "partial_result",
                    message="比选地点存在数据不足，不能认定全部无可行方案。请查看已完成结果或主动重新比选。")
            elif result.recommendation.recommended_windows:
                state.update(flow_status="finished", outcome="found_primary", message="已找到原地点满足条件的窗口。")
                if primary_locations:
                    state["message"] = "已找到满足任务要求的比选方案，请确认执行地点和窗口。"
            else:
                _decide(state)
        except Exception as exc:
            state.update(flow_status="finished", outcome="data_unavailable", message=f"原地点本次无法完成判断：{exc}")
        store.save(state)
        response = response_for(state, store.version)
    if auto_continue and state["flow_status"] == "alternative_ready":
        return continue_search(db=db, user_id=user_id, search_id=search_id, task_id=task_id,
            payload=RecommendationSearchContinue(search_revision=state["search_revision"], expected_version=store.version),
            operation_key=f"alt.{search_id}")
    return response


def _deadline(state):
    budget = current_budget()
    seconds = min(budget.remaining_seconds(), 45) if budget else 45
    state["stage_deadline"] = (_now() + timedelta(seconds=seconds)).isoformat()


def _validate_live(state):
    if _now() >= datetime.fromisoformat(state["expires_at"]):
        raise RecommendationSearchError("推荐链路已过期，请重新推荐。", "RECOMMENDATION_SEARCH_EXPIRED", 410)


def get_search(*, db, user_id, search_id, task_id=None, expected_version=None):
    store = SearchStore(db, user_id, task_id, expected_version)
    state = store.get(search_id)
    _validate_live(state)
    # Never redispatch an interrupted stage. Read-only recovery reports it.
    if state["flow_status"].endswith("_running") and _now() > datetime.fromisoformat(state["stage_deadline"]):
        state.update(flow_status="finished", outcome="data_unavailable", message="本次搜索执行中断，未完成判断；请主动重新推荐。")
    return response_for(state, store.task().version if task_id else None)


def continue_search(*, db, user_id, search_id, payload: RecommendationSearchContinue, operation_key: str,
                    task_id=None, auto_continue=True):
    with operation_execution_guard(user_id=user_id, operation="recommendation.search", key=search_id, db=db) as admitted:
        if not admitted:
            raise RecommendationSearchError("本次备选搜索正在执行，请稍后刷新。")
        # Validate operation content before replay, including already completed stages.
        receipt = claim_operation(db=db, user_id=user_id, operation=f"recommendation.continue.{search_id}",
            key=operation_key, payload={"task_id": task_id, **payload.model_dump(mode="json")})
        if receipt.response_json:
            saved = receipt.response_json
            db.commit()
            return RecommendationResponse.model_validate(saved)
        store = SearchStore(db, user_id, task_id, payload.expected_version)
        state = store.get(search_id)
        _validate_live(state)
        if state["alternative_search_count"] or state["flow_status"] in {"finished", "primary_running"}:
            db.rollback()
            return get_search(db=db, user_id=user_id, search_id=search_id, task_id=task_id, expected_version=payload.expected_version)
        if payload.search_revision != state["search_revision"]:
            db.rollback()
            raise RecommendationSearchError("推荐状态已更新，请刷新后继续。")
        db.commit()
        if "allow_location_change" in payload.model_fields_set:
            state["allow_location_change"] = payload.allow_location_change
        if payload.candidate_locations is not None:
            state["candidate_locations"] = _candidates(payload.candidate_locations, state["original_location"], state.get("primary_locations", []))
        _decide(state)
        if state["flow_status"] == "alternative_ready" and auto_continue:
            state.update(alternative_search_count=1, flow_status="alternative_running")
            _deadline(state)
            store.save(state)  # Claim cannot be refunded by a network failure or crash.
            db.rollback()
            _search_alternatives(state)
        store.save(state)
        response = response_for(state, store.version)
        receipt = claim_operation(db=db, user_id=user_id, operation=f"recommendation.continue.{search_id}",
            key=operation_key, payload={"task_id": task_id, **payload.model_dump(mode="json")})
        receipt.response_json = response.model_dump(mode="json")
        db.commit()
        return response


def _search_alternatives(state):
    windows, details = [], []
    primary = RecommendationResponse.model_validate(state["primary_result"])
    seen = set(primary.request.get("checked_location_ids", []))
    if primary.weather:
        seen.add(primary.weather.location.location_id)
    fixed_range = (state["range_start"], state["range_end"]) if state.get("range_start") and state.get("range_end") else None
    for location in state["candidate_locations"]:
        try:
            check_execution_budget()
            request = RecommendationRequest.model_validate({**state["request"], "location": location})
            result = build_recommendation_response(request, fixed_range=fixed_range, excluded_location_ids=seen, strict_location=True)
            check_execution_budget()
            if result.weather:
                seen.add(result.weather.location.location_id)
            _identify(result, location, "alternative")
            details.append({"location": location, "status": "feasible" if result.recommendation.recommended_windows else "no_window",
                "result": result.model_dump(mode="json")})
            windows.extend(result.recommendation.recommended_windows)
        except DuplicateRecommendationLocation as exc:
            details.append({"location": location, "status": "skipped_duplicate", "message": str(exc)})
        except Exception as exc:
            details.append({"location": location, "status": "unavailable", "message": str(exc)})
    windows.sort(key=lambda w: (w.overall_decision.value != "适飞", w.risk_score, -w.duration_hours, w.start_time, w.location or ""))
    batch = uuid4().hex
    for rank, window in enumerate(windows[:5], 1):
        window.rank, window.recommendation_id = rank, batch
    result = RecommendationResponse.model_validate(state["primary_result"])
    result.weather, result.warnings = None, None  # Weather facts remain attached to their own location result.
    result.empty_reason = None  # The primary location's empty reason is not the aggregate result's reason.
    result.recommendation.recommended_windows = windows[:5]
    result.recommendation.total_candidates = len(windows)
    result.request["recommendation_id"] = batch
    incomplete = any(d["status"] == "unavailable" for d in details)
    completed = any(d["status"] in {"feasible", "no_window"} for d in details)
    outcome = ("partial_result" if completed else "data_unavailable") if incomplete else "found_alternative" if windows else "no_feasible_window"
    message = ("已找到备选地点满足条件的窗口。" if windows else "本次已检查的候选地点内未找到满足条件的窗口。")
    if incomplete:
        message += "部分地点未完成判断，本次比较不完整。"
    if not completed and incomplete:
        message = "候选地点本次未能完成判断，请主动重新推荐。"
    state.update(flow_status="finished", outcome=outcome, message=message, location_results=details, result=result.model_dump(mode="json"))
