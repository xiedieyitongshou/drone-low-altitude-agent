from app.services import semantic_task_parser as semantic_parser
import logging
import os
from contextlib import contextmanager
from typing import Any

from sqlalchemy.orm import Session

from app.services.execution_budget import (
    ExecutionBudget, ExecutionCapacityError, ExecutionTimeout, check_execution_budget,
    current_budget, execution_pool, worker_database, worker_database_bind,
)

from app.schemas import (
    CruiseEvaluateRequest,
    MultiLocationComparisonRequest,
    OrchestratorResponse,
    RecommendationRequest,
    CruiseAssessmentResponse,
)
from app.schemas.composed_response import UnifiedBusinessResponse
from app.agent import (
    AgentLoop,
    AgentRouteKind,
    ToolExecutionContext,
    build_route_tool_input,
    default_tool_registry,
    get_business_route,
    initialize_state,
    mark_parsed,
)
from app.agent.context_manager import (
    build_agent_parser_context,
    build_pending_task_context,
    merge_agent_context,
)
from app.services.comparison import compare_locations
from app.services.conversation_history import persist_conversation_record
from app.services.cruise_evaluator import evaluate_cruise_request_with_artifacts
from app.services.history_persistence import persist_cruise_evaluation
from app.services.llm_task_parser import parse_natural_language_request_with_llm
from app.services.nl_parser import KNOWLEDGE_HINTS, NaturalLanguageParseError, ParsedTaskRequest, parse_natural_language_request
from app.services.semantic_validation import SemanticConflictError, validate_model_candidate
from app.utils.timezone import now_in_app_timezone
from app.services.profile_memory import (
    get_or_create_user_profile,
    merge_profile_context,
    normalize_user_id,
    update_profile_from_parsed,
)
from app.services.recommendation_executor import build_recommendation_response
from app.services.response_composer import (
    compose_comparison_response,
    compose_evaluation_response,
    compose_recommendation_response,
)
from app.services.session_memory import build_session_context, session_memory_store
from app.services.run_observability import current_observation, measure_stage, observe_run, timed_stage
from app.services.session_execution import operation_execution_guard, session_execution_guard
from app.services.idempotency import (
    AGENT_QUERY, OperationInProgressError, agent_operation, claim_operation,
    current_agent_operation_id, find_agent_creation,
)
from app.services.weather.exceptions import (
    WEATHER_FAILURE_CODES, WeatherAuthenticationError, WeatherRequestError, WeatherResponseError,
)


logger = logging.getLogger(__name__)
SUPPORTED_PARSER_MODES = {"rule", "llm", "hybrid"}
SUPPORTED_AGENT_RUNTIME_MODES = {"legacy", "loop"}


def orchestrate_task_query(
    query: str,
    *,
    session_id: str | None = None,
    user_id: str | None = None,
    db: Session | None = None,
    idempotency_key: str | None = None,
) -> OrchestratorResponse:
    if current_budget() is not None:
        return _orchestrate_task_query(query, session_id=session_id, user_id=user_id,
                                       db=db, idempotency_key=idempotency_key)
    # Authentication may have opened a read transaction. The worker owns its own
    # Session; the request dependency can be closed even when a worker is late.
    database_bind = worker_database_bind(db)
    timeout_ms = max(int(os.getenv("AGENT_REQUEST_TIMEOUT_MS", "45000")), 1)
    total_budget = ExecutionBudget.start(timeout_ms)
    work_budget = ExecutionBudget.start(timeout_ms - min(250, timeout_ms * 0.1), parent=total_budget)

    def invoke():
        with worker_database(database_bind) as owned_db:
            return _orchestrate_task_query(query, session_id=session_id, user_id=user_id,
                                           db=owned_db, idempotency_key=idempotency_key)

    with observe_run(user_id=normalize_user_id(user_id), session_id=session_id) as observation:
        observation.trace_id, observation.run_id = total_budget.trace_id, total_budget.run_id
        observation.start(input_payload={"query": query})
        try:
            return execution_pool("request").run(invoke, work_budget)
        except (ExecutionTimeout, ExecutionCapacityError) as exc:
            response = OrchestratorResponse(
                success=False, session_id=session_id, user_id=normalize_user_id(user_id),
                intent="unknown", target_endpoint="/agent/query", parsed={}, message=str(exc),
                trace_id=total_budget.trace_id,
                fallback={"error_code": exc.error_code, "retryable": True,
                          "retry_with_same_operation_id": True, "operation_may_have_committed": True},
                agent_runtime={"mode": os.getenv("AGENT_RUNTIME_MODE", "legacy"), "status": "failed",
                               "trace_id": total_budget.trace_id, "run_id": total_budget.run_id,
                               "fallback_used": False},
            )
            observation.finish(outcome="failed", error_code=exc.error_code,
                               output_payload={"success": False, "message": str(exc)},
                               metadata={"source": "request_budget", "timeout_ms": timeout_ms},
                               replace_unpersisted=True)

            # Use only the reserved tail; the cancelled worker cannot append or commit.
            try:
                _save_request_trace(observation, database_bind, total_budget, timeout_ms)
            except Exception:
                response.warnings.append("本次超时的执行记录未能完整保存。")
            response.agent_runtime["trace_persistence_status"] = observation.persistence_status
            return response
        except Exception as exc:
            # Envelope rejection (e.g. an idempotency conflict) can precede
            # _run_task_query; it still needs a terminal, discoverable record.
            observation.finish(outcome="failed", error_code=getattr(exc, "error_code", type(exc).__name__),
                               metadata={"source": "request_entry"})
            try:
                _save_request_trace(observation, database_bind, total_budget, timeout_ms)
            except Exception:
                logger.exception("Could not save rejected request Trace")
            _attach_trace_headers(exc, observation)
            raise


def _save_request_trace(observation, database_bind, total_budget, timeout_ms):
    def save():
        with worker_database(database_bind) as trace_db:
            observation.flush(db=trace_db)

    cleanup_budget = ExecutionBudget.start(min(250, timeout_ms * 0.1), parent=total_budget)
    execution_pool("cleanup").run(save, cleanup_budget)


def _attach_trace_headers(exc, observation):
    exc.trace_headers = {"X-Trace-Id": observation.trace_id,
                         "X-Trace-Persistence": observation.persistence_status}
    if hasattr(exc, "headers"):
        exc.headers = {**(exc.headers or {}), **exc.trace_headers}


def _orchestrate_task_query(
    query: str, *, session_id: str | None = None, user_id: str | None = None,
    db: Session | None = None, idempotency_key: str | None = None,
) -> OrchestratorResponse:
    check_execution_budget()
    if idempotency_key is None:
        return _run_task_query(query, session_id=session_id, user_id=user_id, db=db)
    if db is None:
        from app.db.session import SessionLocal

        with SessionLocal() as owned_db:
            return orchestrate_task_query(
                query, session_id=session_id, user_id=user_id, db=owned_db, idempotency_key=idempotency_key,
            )
    normalized_user_id = normalize_user_id(user_id)
    with operation_execution_guard(user_id=normalized_user_id, operation=AGENT_QUERY, key=idempotency_key, db=db) as admitted:
        if not admitted:
            raise OperationInProgressError("这次提交仍在处理中，请保留原操作 ID 稍后重试。")
        try:
            receipt = claim_operation(
                db=db, user_id=normalized_user_id, operation=AGENT_QUERY, key=idempotency_key,
                payload={"query": query, "session_id": session_id},
            )
            if receipt.response_json is not None:
                response = OrchestratorResponse.model_validate(receipt.response_json)
                db.commit()
                return response
            operation_id = receipt.id
            # The envelope survives intermediate business commits. The creation
            # tool commits its own receipt atomically with the new task.
            db.commit()
            with agent_operation(operation_id):
                response = _run_task_query(query, session_id=session_id, user_id=normalized_user_id, db=db)
            if (response.success or (response.agent_runtime or {}).get("status") == "needs_clarification"
                    or (response.fallback or {}).get("error_code") in {"TASK_VERSION_CONFLICT", "TASK_VERSION_REQUIRED"}):
                receipt.response_json = response.model_dump(mode="json")
                db.commit()
            return response
        except Exception:
            db.rollback()
            raise


def _run_task_query(
    query: str, *, session_id: str | None, user_id: str | None, db: Session | None,
) -> OrchestratorResponse:
    with observe_run(user_id=normalize_user_id(user_id), session_id=session_id, reuse_existing=True) as observation, \
            _trace_completion_guard(observation, db=db):
        observation.start(input_payload={"query": query})
        try:
            with session_execution_guard(user_id=observation.user_id, session_id=session_id, db=db) as admitted:
                if admitted:
                    response = _recover_committed_creation(user_id=observation.user_id, session_id=session_id, db=db)
                    if response is None:
                        response = _execute_task_query(query, session_id=session_id, user_id=user_id, db=db)
                    if (response.fallback or {}).get("error_code") in {"TASK_VERSION_CONFLICT", "TASK_VERSION_REQUIRED"}:
                        _clear_stale_task_context(response)
                else:
                    response = OrchestratorResponse(
                        success=False, user_id=observation.user_id, session_id=session_id,
                        intent="unknown", target_endpoint="/agent/query", parsed={},
                        message="同一会话的上一条请求仍在处理中，请稍后重试。",
                        fallback={"error_code": "SESSION_BUSY", "retryable": True},
                        agent_runtime={"mode": os.getenv("AGENT_RUNTIME_MODE", "legacy"), "status": "failed", "fallback_used": False},
                    )
        except Exception as exc:
            observation.finish(outcome="failed", error_code="ORCHESTRATION_FAILED",
                               metadata={"error_type": type(exc).__name__})
            if db is not None:
                db.rollback()
            _flush_observation(observation, db=db)
            raise
        response.trace_id = observation.trace_id
        response.agent_runtime = {
            **(response.agent_runtime or {"mode": "legacy"}),
            "trace_id": observation.trace_id, "run_id": observation.run_id,
        }
        _attach_evaluation_result(response)
        _attach_pg_planning_result(response)
        from app.services.knowledge_runtime_control import finalize_orchestrator_knowledge

        finalize_orchestrator_knowledge(response)
        if not response.success and db is not None:
            db.rollback()
        timings = observation.timing_summary()
        response.agent_runtime["timings"] = timings
        response = _with_conversation_record(query=query, user_id=observation.user_id, response=response, final=True, db=db)
        runtime = response.agent_runtime or {}
        outcome = "clarification" if runtime.get("status") == "needs_clarification" else "success" if response.success else "failed"
        if response.warnings and outcome == "success":
            outcome = "degraded"
        if outcome == "success" and runtime.get("fallback_used"):
            outcome = "degraded"
        if outcome == "success" and any(not sample["ok"] and sample["stage"] in {"llm", "knowledge", "composition"}
                                        for sample in observation.samples):
            outcome = "degraded"
        if outcome == "failed" and not any(event.event_type == "error" for event in observation.events):
            observation.emit("error", error_code=str((response.fallback or {}).get("error_code") or "AGENT_REQUEST_FAILED"))
        observation.finish(
            outcome=outcome,
            output_payload={"success": response.success, "message": response.message},
            metadata={"outcome": outcome, "request_id": response.request_id,
                      "conversation_id": response.conversation_id, "timings": timings,
                      "fallback_used": bool(runtime.get("fallback_used")), "warnings": response.warnings},
        )
        if not _flush_observation(observation, db=db):
            response.warnings.append("执行记录保存失败，本次业务结果仍可使用。")
        response.agent_runtime["trace_persistence_status"] = observation.persistence_status
        return response


@contextmanager
def _trace_completion_guard(observation, *, db):
    try:
        yield
    except Exception as exc:
        if not observation.closed:
            observation.finish(outcome="failed", error_code=getattr(exc, "error_code", "ORCHESTRATION_FAILED"),
                               metadata={"error_type": type(exc).__name__})
            if db is not None:
                db.rollback()
            _flush_observation(observation, db=db)
        _attach_trace_headers(exc, observation)
        raise


def _trusted_task_version(context: dict | None, parsed: dict) -> int | None:
    if not context or parsed.get("task_id") != context.get("current_task_id"):
        return None
    version = context.get("current_task_version")
    return version if isinstance(version, int) and not isinstance(version, bool) and version > 0 else None


def _trusted_task_windows(context: dict | None, parsed: dict) -> bool:
    return (_trusted_task_version(context, parsed) is not None
            and context.get("last_recommendation_task_id") == parsed.get("task_id")
            and isinstance(context.get("last_recommended_windows"), list)
            and bool(context["last_recommended_windows"]))


def _clear_stale_task_context(response: OrchestratorResponse) -> None:
    if not response.session_id:
        return
    try:
        context = dict(session_memory_store.get(response.session_id, user_id=response.user_id) or {})
        task_id = response.parsed.get("task_id") or response.parsed.get("current_task_id")
        if context.get("current_task_id") != task_id:
            return
        context = semantic_parser.invalidate_task_references(context)
        for key in ("current_task_version", "last_recommended_windows", "last_recommendation_task_id", "selected_window_rank", "pending_task"):
            context.pop(key, None)
        session_memory_store.set(response.session_id, context, user_id=response.user_id)
    except Exception:
        logger.exception("Could not clear stale task context")
        response.warnings.append("旧任务上下文清理失败，请新建会话后重试。")


def _recover_committed_creation(*, user_id: str, session_id: str | None, db: Session | None) -> OrchestratorResponse | None:
    operation_id = current_agent_operation_id()
    if operation_id is None or db is None:
        return None
    creation = find_agent_creation(db=db, user_id=user_id, operation_id=operation_id)
    if creation is None or creation.response_json is None:
        return None
    task = creation.response_json
    from app.db.models import MissionTask
    from app.services.run_observability import bind_owned_task

    owned_task = db.get(MissionTask, task["id"])
    if owned_task is not None:
        bind_owned_task(owned_task)
    return OrchestratorResponse(
        user_id=user_id, session_id=session_id, intent="create_task", target_endpoint="/tasks",
        parsed={**creation.request_json, "task_id": task["id"], "current_task_id": task["id"], "current_task_title": task["title"]},
        message=f"任务单已创建：{task['title']}。",
        result={"tool_results": {"create_mission_task": {
            "success": True, "tool_name": "create_mission_task", "data": task,
        }}},
        agent_runtime={"mode": os.getenv("AGENT_RUNTIME_MODE", "legacy"), "status": "completed", "idempotency_recovered": True},
    )


def _flush_observation(observation, *, db: Session | None = None) -> bool:
    try:
        observation.flush(db=db)
        return True
    except Exception:
        if db is not None:
            db.rollback()
        logger.exception("Could not persist Agent Trace", extra={"trace_id": observation.trace_id})
        return False


def _attach_pg_planning_result(response: OrchestratorResponse) -> None:
    """Compose completed planning tools only. Never initiate another search."""
    if response.intent not in {"recommend", "compare"} or response.composed or not response.success:
        return
    from app.services import pg_knowledge
    from app.schemas import MultiLocationComparisonResponse, RecommendationResponse

    if not pg_knowledge.enabled(None) or (response.agent_runtime or {}).get("status") != "completed":
        return
    result = response.result or {}
    name = "compare_flight_locations" if response.intent == "compare" else "recommend_flight_windows"
    tool = (result.get("tool_results") or {}).get(name) or {}
    data = result.get("final_business_result") or tool.get("data") or result
    try:
        if isinstance(data, dict) and "recommendation" in data and not data.get("requires_clarification"):
            response.composed = compose_recommendation_response(RecommendationResponse.model_validate(data))
        elif isinstance(data, dict) and "top_k_locations" in data:
            response.composed = compose_comparison_response(MultiLocationComparisonResponse.model_validate(data))
        if response.composed and response.composed.details.get("knowledge_retrieval_status") == "error":
            response.warnings.append("知识建议暂不可用，已保留规划结果。")
    except Exception:
        logger.exception("Planning composition failed", extra={"trace_id": response.trace_id})
        response.warnings.append("知识建议或解释暂不可用，已保留规划结果。")


def _attach_evaluation_result(response: OrchestratorResponse) -> None:
    result = response.result or {}
    tools = result.get("tool_results", {})
    data = tools.get("evaluate_flight_risk", {}).get("data") if isinstance(tools, dict) else None
    if not isinstance(data, dict) and isinstance(tools, dict):
        data = next((item.get("data") for item in tools.values() if isinstance(item, dict)
                     and isinstance(item.get("data"), dict) and isinstance(item["data"].get("request"), dict)), None)
    if not isinstance(data, dict) and isinstance(result.get("request"), dict):
        data = result
    if not isinstance(data, dict):
        return
    request = data.get("request", {})
    response.request_id = request.get("request_id")
    if request.get("persistence_status") == "failed":
        response.warnings.append("评估已完成，但历史快照保存失败。")
    if response.intent != "evaluate" or response.composed is not None or "advice" not in data:
        return
    assessment = CruiseAssessmentResponse.model_validate(data)
    try:
        response.composed = compose_evaluation_response(assessment)
        if response.composed.details.get("knowledge_retrieval_status") == "error":
            response.warnings.append("知识建议暂不可用，已保留规则评估结论。")
            observation = current_observation()
            if observation:
                observation.emit("error", error_code="KNOWLEDGE_UNAVAILABLE")
    except Exception as exc:
        logger.exception("Evaluation composition failed", extra={"trace_id": response.trace_id})
        observation = current_observation()
        if observation:
            observation.emit("error", error_code="COMPOSITION_FAILED", metadata={"error_type": type(exc).__name__})
        response.warnings.append("知识建议或解释暂不可用，已保留规则评估结论。")
        from app.services.risk_output_templates import render_business_response_template

        composed = UnifiedBusinessResponse(
            scene="evaluate", summary=f"任务结论为 {assessment.advice.overall_decision}。",
            overall_decision=assessment.advice.overall_decision, allow_execute=assessment.advice.allow_cruise,
            risk_reasons=assessment.advice.summary_risk_factors, details={"request": assessment.request},
        )
        composed.explanation = render_business_response_template(composed)
        composed.explanation_source = "template"
        response.composed = composed


def _execute_task_query(
    query: str,
    *,
    session_id: str | None = None,
    user_id: str | None = None,
    db: Session | None = None,
) -> OrchestratorResponse:
    mode = os.getenv("AGENT_RUNTIME_MODE", "legacy").strip().lower()
    if semantic_parser.enabled():
        mode = "loop"  # The semantic contract includes Agent-owned state assembly.
    if mode not in SUPPORTED_AGENT_RUNTIME_MODES:
        logger.warning("Unsupported AGENT_RUNTIME_MODE=%s, fallback to legacy runtime", mode)
        mode = "legacy"

    if mode == "loop":
        try:
            return _orchestrate_task_query_with_agent_loop(query, session_id=session_id, user_id=user_id, db=db)
        except Exception:
            logger.exception("Agent runtime failed", extra={"session_id": session_id, "user_id": user_id})
            return OrchestratorResponse(
                success=False,
                session_id=session_id,
                user_id=normalize_user_id(user_id),
                intent="unknown",
                target_endpoint="/agent/query",
                parsed={},
                message="本轮请求处理失败。",
                fallback={"error_code": "AGENT_RUNTIME_ERROR"},
                agent_runtime={"mode": "loop", "fallback_used": False, "status": "failed"},
            )

    return _orchestrate_task_query_legacy(query, session_id=session_id, user_id=user_id, db=db)


def _orchestrate_task_query_legacy(
    query: str,
    *,
    session_id: str | None = None,
    user_id: str | None = None,
    db: Session | None = None,
) -> OrchestratorResponse:
    """Single natural-language entrypoint for evaluate/recommend/compare flows."""

    normalized_user_id = normalize_user_id(user_id)
    profile = get_or_create_user_profile(normalized_user_id)
    cached_context = session_memory_store.get(session_id, user_id=normalized_user_id) if session_id else None
    parser_context = merge_profile_context(session_context=cached_context, profile=profile)
    if cached_context and ((cached_context.get("pending_task") or {}).get("retry_reason") == "weather_unavailable"
                           or cached_context.get("semantic_pending")):
        parser_context = build_agent_parser_context(session_context=cached_context, profile=profile)
    try:
        parsed_result = _parse_task_query(query, context=parser_context)
    except SemanticConflictError as exc:
        return _handle_agent_parse_error(query=query, session_id=session_id, user_id=normalized_user_id, error=exc)

    try:
        if parsed_result.intent in {"recommend", "recommend_task", "compare_task"} and db is not None:
            return _legacy_recommendation_search(parsed_result, query=query, session_id=session_id,
                user_id=normalized_user_id, db=db, cached_context=cached_context)
        if parsed_result.intent == "evaluate":
            payload = CruiseEvaluateRequest.model_validate(parsed_result.parsed)
            artifacts = evaluate_cruise_request_with_artifacts(payload)
            response = artifacts.response
            request_id = persist_cruise_evaluation(payload=payload, artifacts=artifacts, user_id=normalized_user_id, db=db)
            response.request["request_id"] = request_id
            _save_context(session_id, normalized_user_id, parsed_result.intent, parsed_result.parsed, query=query)
            update_profile_from_parsed(user_id=normalized_user_id, parsed=parsed_result.parsed)
            return _with_conversation_record(
                query=query,
                user_id=normalized_user_id,
                response=OrchestratorResponse(
                    session_id=session_id,
                    user_id=normalized_user_id,
                    intent="evaluate",
                    target_endpoint=parsed_result.target_endpoint,
                    parser_source=parsed_result.parser_source,
                    semantic_validation=parsed_result.semantic_validation,
                    parsed=parsed_result.parsed,
                    context_used=parsed_result.context_used,
                    warnings=parsed_result.warnings,
                    message=f"已完成单地点评估，整体结论为 {response.advice.overall_decision}。",
                    composed=compose_evaluation_response(response),
                    result=response.model_dump(mode="json"),
                ),
            )

        if parsed_result.intent == "recommend":
            payload = RecommendationRequest.model_validate(parsed_result.parsed)
            response = build_recommendation_response(payload)
            _save_context(session_id, normalized_user_id, parsed_result.intent, parsed_result.parsed, query=query)
            update_profile_from_parsed(user_id=normalized_user_id, parsed=parsed_result.parsed)
            windows = response.recommendation.recommended_windows
            if windows:
                top_window = windows[0]
                message = (
                    f"已完成推荐，当前最优窗口为 {top_window.start_time} 到 {top_window.end_time}，"
                    f"结论为 {top_window.overall_decision}。"
                )
            else:
                message = "已完成推荐扫描，但未发现满足条件的推荐窗口。"
            return _with_conversation_record(
                query=query,
                user_id=normalized_user_id,
                response=OrchestratorResponse(
                    session_id=session_id,
                    user_id=normalized_user_id,
                    intent="recommend",
                    target_endpoint=parsed_result.target_endpoint,
                    parser_source=parsed_result.parser_source,
                    semantic_validation=parsed_result.semantic_validation,
                    parsed=parsed_result.parsed,
                    context_used=parsed_result.context_used,
                    warnings=parsed_result.warnings,
                    message=message,
                    composed=compose_recommendation_response(response),
                    result=response.model_dump(mode="json"),
                ),
            )

        if parsed_result.intent == "compare":
            payload = MultiLocationComparisonRequest.model_validate(parsed_result.parsed)
            response = compare_locations(payload)
            _save_context(session_id, normalized_user_id, parsed_result.intent, parsed_result.parsed, query=query)
            update_profile_from_parsed(user_id=normalized_user_id, parsed=parsed_result.parsed)
            recommended = response.recommended_location.location if response.recommended_location else None
            message = (
                f"已完成多地点比选，当前推荐优先地点为 {recommended}。"
                if recommended
                else "已完成多地点比选，但当前没有明确推荐地点。"
            )
            return _with_conversation_record(
                query=query,
                user_id=normalized_user_id,
                response=OrchestratorResponse(
                    session_id=session_id,
                    user_id=normalized_user_id,
                    intent="compare",
                    target_endpoint=parsed_result.target_endpoint,
                    parser_source=parsed_result.parser_source,
                    semantic_validation=parsed_result.semantic_validation,
                    parsed=parsed_result.parsed,
                    context_used=parsed_result.context_used,
                    warnings=parsed_result.warnings,
                    message=message,
                    composed=compose_comparison_response(response),
                    result=response.model_dump(mode="json"),
                ),
            )

        if _is_mission_task_intent(parsed_result.intent):
            return _handle_legacy_mission_task_intent(
                query=query,
                session_id=session_id,
                user_id=normalized_user_id,
                parsed_result=parsed_result,
                db=db,
                task_version=_trusted_task_version(cached_context, parsed_result.parsed),
                has_recommended_windows=_trusted_task_windows(cached_context, parsed_result.parsed),
            )

        return _with_conversation_record(
            query=query,
            user_id=normalized_user_id,
            response=OrchestratorResponse(
                success=False,
                session_id=session_id,
                user_id=normalized_user_id,
                intent=parsed_result.intent,
                target_endpoint=parsed_result.target_endpoint,
                parser_source=parsed_result.parser_source,
                semantic_validation=parsed_result.semantic_validation,
                parsed=parsed_result.parsed,
                context_used=parsed_result.context_used,
                warnings=parsed_result.warnings,
                message="已识别请求，但当前编排器还不支持该意图。",
                fallback={"suggestion": "请改用对应的结构化接口直接调用。"},
            ),
        )
    except (WeatherAuthenticationError, WeatherRequestError, WeatherResponseError) as exc:
        code = getattr(exc, "error_code", type(exc).__name__)
        message = str(exc) if hasattr(exc, "details") else "天气服务或返回数据暂时不可用，本次评估未完成。"
        response = OrchestratorResponse(
            success=False, session_id=session_id, user_id=normalized_user_id,
            intent=parsed_result.intent, target_endpoint=parsed_result.target_endpoint,
            parser_source=parsed_result.parser_source, parsed=parsed_result.parsed,
            semantic_validation=parsed_result.semantic_validation,
            context_used=parsed_result.context_used, warnings=parsed_result.warnings,
            message=message, fallback={"error_code": code, "details": getattr(exc, "details", []),
                                       "retryable": getattr(exc, "retryable", code != "WeatherAuthenticationError")},
        )
        observation = current_observation()
        if observation:
            observation.emit("error", error_code=code, message=message, metadata={"source": "weather", **response.fallback})
        _save_weather_retry_context(response, cached_context=cached_context, query=query)
        return _with_conversation_record(query=query, user_id=normalized_user_id, response=response)
    except Exception as exc:
        return _with_conversation_record(
            query=query,
            user_id=normalized_user_id,
            response=OrchestratorResponse(
                success=False,
                session_id=session_id,
                user_id=normalized_user_id,
                intent=parsed_result.intent,
                target_endpoint=parsed_result.target_endpoint,
                parser_source=parsed_result.parser_source,
                semantic_validation=parsed_result.semantic_validation,
                parsed=parsed_result.parsed,
                context_used=parsed_result.context_used,
                warnings=parsed_result.warnings,
                message="自然语言解析成功，但下游任务调用失败。",
                fallback={
                    "error": str(exc),
                    "suggestion": f"可改用 {parsed_result.target_endpoint} 直接提交结构化参数重试。",
                },
            ),
        )


def _legacy_recommendation_search(parsed_result, *, query, session_id, user_id, db, cached_context):
    route = get_business_route(parsed_result.intent)
    context = ToolExecutionContext(user_id=user_id, tenant_id="public", role="user", db=db,
        task_version=_trusted_task_version(cached_context, parsed_result.parsed),
        has_recommended_windows=_trusted_task_windows(cached_context, parsed_result.parsed))
    values = parsed_result.parsed
    if values.get("search_id"):
        tool_name = "recommend_alternative_windows"
        payload = {key: values[key] for key in ("search_id", "search_revision", "expected_version", "task_id", "allow_location_change", "candidate_locations") if key in values}
    else:
        tool_name = route.primary_tool
        payload = {**build_route_tool_input(route, values), "search_enabled": True}
    results = [default_tool_registry.call(tool_name, payload, context=context)]
    data = results[-1].data if results[-1].success and isinstance(results[-1].data, dict) else {}
    search = data.get("search") or {}
    if search.get("flow_status") == "alternative_ready":
        results.append(default_tool_registry.call("recommend_alternative_windows", {
            "search_id": search["search_id"], "search_revision": search["search_revision"],
            "task_id": search.get("task_id"), "expected_version": (data.get("request") or {}).get("task_version")}, context=context))
        data = results[-1].data if results[-1].success and isinstance(results[-1].data, dict) else {}
        search = data.get("search") or {}
    parsed = _enrich_task_session_context_from_results(values, results)
    clarification = bool(data.get("requires_clarification"))
    response = OrchestratorResponse(success=results[-1].success and not clarification,
        session_id=session_id, user_id=user_id, intent=parsed_result.intent, target_endpoint=parsed_result.target_endpoint,
        parser_source=parsed_result.parser_source, semantic_validation=parsed_result.semantic_validation, parsed=parsed,
        context_used=parsed_result.context_used, warnings=parsed_result.warnings,
        message=data.get("message") or results[-1].message or "本次推荐未完成。", result=data or None,
        agent_runtime={"mode": "legacy", "status": "needs_clarification" if clarification else "completed" if results[-1].success else "failed",
            "tool_results": [result.tool_name for result in results], "fallback_used": False})
    if clarification:
        field = "allow_location_change" if search.get("flow_status") == "awaiting_permission" else "candidate_locations"
        _save_pending_task(session_id=session_id, user_id=user_id, intent=parsed_result.intent, parsed=parsed,
            missing_fields=[field], query=query)
    elif response.success:
        _save_completed_context(response, query=query)
    return _with_conversation_record(query=query, user_id=user_id, response=response)


def _orchestrate_task_query_with_agent_loop(
    query: str,
    *,
    session_id: str | None = None,
    user_id: str | None = None,
    db: Session | None = None,
) -> OrchestratorResponse:
    normalized_user_id = normalize_user_id(user_id)
    with measure_stage("context_read"):
        profile = get_or_create_user_profile(normalized_user_id)
        cached_context = session_memory_store.get(session_id, user_id=normalized_user_id) if session_id else None
        parser_context = (semantic_parser.build_parser_context(cached_context, profile)
                          if semantic_parser.enabled() else build_agent_parser_context(session_context=cached_context, profile=profile))
    knowledge_city = cached_context.get("city") if cached_context else None
    try:
        from app.services.task_reference import resolve, unsafe_inheritance
        resolved = resolve(query, cached_context or {}, session_memory_store,
                           ToolExecutionContext(user_id=normalized_user_id, db=db), session_id)
        if isinstance(resolved, OrchestratorResponse):
            return resolved
        parsed_result = resolved or _parse_task_query(query, context=parser_context, defer_context_merge=True)
        meta = parsed_result.semantic_validation or {}
        if semantic_parser.v2_enabled() and meta.get("lookup"):
            resolved = resolve(query, cached_context or {}, session_memory_store,
                               ToolExecutionContext(user_id=normalized_user_id, db=db), session_id,
                               structured=(meta["lookup"]["intent"], meta["lookup"]["filters"]))
            if isinstance(resolved, OrchestratorResponse):
                resolved.parser_source = "semantic_v2"
                resolved.semantic_validation = {
                    **meta, "status": "ready" if resolved.success else "needs_clarification",
                    "requires_clarification": not resolved.success,
                    "missing_fields": [] if resolved.success else ["task_id"],
                    "field_sources": {"task_id": "task_search"} if resolved.success else {},
                }
                return resolved
            resolved.semantic_validation["raw_action"] = meta["raw_action"]
            resolved.semantic_validation["action"] = "switch"
            resolved.parser_source = "semantic_v2"
            parsed_result = resolved
        binding = (parsed_result.semantic_validation or {}).get("task_binding")
        if not semantic_parser.v2_enabled() and not resolved and unsafe_inheritance(query, parsed_result):
            return OrchestratorResponse(success=False, session_id=session_id, user_id=normalized_user_id,
                intent=parsed_result.intent, target_endpoint="/agent/query", parsed={},
                message="无法确认目标任务，请明确任务地点、创建日期和单项操作，或到任务单页面处理。",
                fallback={"page": "/tasks", "missing_fields": ["task_id"]},
                agent_runtime={"mode": "loop", "status": "needs_clarification", "fallback_used": False})
    except NaturalLanguageParseError as exc:
        return _handle_agent_parse_error(
            query=query,
            session_id=session_id,
            user_id=normalized_user_id,
            error=exc,
            knowledge_city=knowledge_city,
        )
    observation = current_observation()
    if observation:
        observation.emit("parse", output_payload=parsed_result.parsed, metadata={"intent": parsed_result.intent, "parser_source": parsed_result.parser_source})
    context_result = (semantic_parser.merge_final_candidate(parsed_result, prior_context=parser_context)
                      if semantic_parser.is_semantic(parsed_result.semantic_validation) else merge_agent_context(
        intent=parsed_result.intent,
        parsed=parsed_result.parsed,
        session_context=cached_context,
        profile=profile,
    ))
    if observation:
        # The legacy parsers may already have resolved time/place from the
        # session. Preserve this fact in Trace without changing execution inputs.
        sources = dict(context_result.field_sources)
        if parsed_result.inherited_fields:
            session_fields = build_agent_parser_context(session_context=cached_context, profile=None) or {}
            for key in parsed_result.inherited_fields:
                sources[key] = "session" if key in session_fields else "profile"
        observation.emit("state_update", output_payload=context_result.parsed, metadata={
            "source": "context_merge", "field_sources": sources,
            "missing_fields": context_result.missing_fields, "modified_fields": context_result.modified_fields,
            "invalidated_tools": context_result.invalidated_tools,
        })
    if parsed_result.intent == "knowledge":
        context_result.parsed["constraint_sources"] = {
            field: source for field, source in context_result.field_sources.items()
            if field in {"city", "province", "region", "as_of", "task_type", "warning_types", "warning_levels"}
        }
    parsed_result = parsed_result.__class__(
        intent=context_result.intent,
        target_endpoint=parsed_result.target_endpoint,
        parsed=context_result.parsed,
        warnings=parsed_result.warnings,
        context_used=parsed_result.context_used or context_result.context_used,
        parser_source=parsed_result.parser_source,
        semantic_validation=parsed_result.semantic_validation,
    )
    state = initialize_state(query, user_id=normalized_user_id, session_id=session_id)
    state = mark_parsed(
        state,
        intent=parsed_result.intent,
        parsed=parsed_result.parsed,
        missing_fields=context_result.missing_fields,
        parser_metadata=parsed_result.semantic_validation if semantic_parser.is_semantic(parsed_result.semantic_validation) else None,
    )
    if not binding and semantic_parser.is_semantic(parsed_result.semantic_validation):
        from app.agent.guardrail import check_input_guardrail
        if semantic_parser.v2_enabled() and observation:
            observation.emit("state_update", metadata={"source": "context_transition", **{
                k: meta.get(k) for k in ("raw_action", "action", "field_sources", "cleared_fields",
                                         "invalidated_fields", "clarification_reason", "missing_fields",
                                         "domain", "location_scope", "topic_mode", "knowledge_id")}})
        if check_input_guardrail(state).allowed:
            semantic_parser.save_context(session_memory_store, session_id=session_id, user_id=normalized_user_id, query=query,
                                         intent=parsed_result.intent, parsed=parsed_result.parsed, metadata=parsed_result.semantic_validation)

    def fallback_handler(_, __):
        return _orchestrate_task_query_legacy(query, session_id=session_id, user_id=user_id, db=db)

    route = get_business_route(parsed_result.intent)
    legacy_handler = fallback_handler if route and route.route_kind == AgentRouteKind.BUSINESS_COMPUTE else None
    loop_result = AgentLoop(fallback_handler=legacy_handler).run(
        state,
        context=ToolExecutionContext(user_id=normalized_user_id, tenant_id="public", role="user", db=db,
                                     task_version=binding["version"] if binding else _trusted_task_version(cached_context, parsed_result.parsed),
                                     has_recommended_windows=not binding and _trusted_task_windows(cached_context, parsed_result.parsed)),
    )
    if isinstance(loop_result.fallback_result, OrchestratorResponse):
        return _with_agent_runtime_debug(
            loop_result.fallback_result,
            _build_agent_runtime_debug(loop_result, mode="loop", context_result=context_result),
        )

    if loop_result.requires_clarification:
        pending_parsed = _enrich_task_session_context(parsed_result.parsed, loop_result)
        if parsed_result.intent == "create_task":
            pending_parsed = {
                key: value
                for key, value in pending_parsed.items()
                if context_result.field_sources[key] in {"session", "user_input"}
            }
        if not semantic_parser.is_semantic(parsed_result.semantic_validation):
            _save_pending_task(
                session_id=session_id,
                user_id=normalized_user_id,
                intent=parsed_result.intent,
                parsed=pending_parsed,
                missing_fields=loop_result.final_state.missing_fields,
                query=query,
                knowledge_city=knowledge_city,
            )
        return OrchestratorResponse(
            success=False,
            session_id=session_id,
            user_id=normalized_user_id,
            intent=parsed_result.intent,
            target_endpoint=parsed_result.target_endpoint,
            parser_source=parsed_result.parser_source,
            semantic_validation=parsed_result.semantic_validation,
            parsed=parsed_result.parsed,
            context_used=parsed_result.context_used,
            warnings=parsed_result.warnings,
            message=loop_result.message,
            fallback=loop_result.output if isinstance(loop_result.output, dict) else {"missing_fields": loop_result.final_state.missing_fields},
            agent_runtime=_build_agent_runtime_debug(loop_result, mode="loop", context_result=context_result),
        )

    session_parsed = _enrich_task_session_context(parsed_result.parsed, loop_result)
    response = OrchestratorResponse(
        success=loop_result.success,
        session_id=session_id,
        user_id=normalized_user_id,
        intent=parsed_result.intent,
        target_endpoint=parsed_result.target_endpoint,
        parser_source=parsed_result.parser_source,
        semantic_validation=parsed_result.semantic_validation,
        parsed=session_parsed,
        context_used=parsed_result.context_used,
        warnings=parsed_result.warnings,
        message=_build_agent_loop_message(loop_result),
        result=loop_result.output if isinstance(loop_result.output, dict) else {"output": loop_result.output},
        fallback=None if loop_result.success else loop_result.output if isinstance(loop_result.output, dict) else {"errors": loop_result.final_state.errors},
        agent_runtime=_build_agent_runtime_debug(loop_result, mode="loop", context_result=context_result),
    )
    conflict = next((item for item in loop_result.final_state.tool_results.values()
                     if item.error_code in {"TASK_VERSION_CONFLICT", "TASK_VERSION_REQUIRED"}), None)
    if conflict is not None:
        response.fallback = {"error_code": conflict.error_code, "retryable": False, "message": conflict.message}
    if parsed_result.intent == "knowledge" and context_result.field_sources.get("city") == "user_input":
        knowledge_city = session_parsed["city"]
    if binding:
        response.message = f"任务「{binding['title']}」 · {response.message}"
        response.agent_runtime["task_binding"] = binding
    if loop_result.success:
        _save_completed_context(response, query=query, knowledge_city=knowledge_city)
    elif not semantic_parser.v2_enabled() and any(result.error_code in WEATHER_FAILURE_CODES for result in loop_result.final_state.tool_results.values()):
        _save_weather_retry_context(response, cached_context=cached_context, query=query)
    return _with_conversation_record(query=query, user_id=normalized_user_id, response=response)


def _save_weather_retry_context(
    response: OrchestratorResponse, *, cached_context: dict[str, object] | None, query: str,
) -> None:
    if not response.session_id:
        return
    # Keep the previous completed context intact; a pending input draft takes
    # precedence for retry and is replaced only after a later successful run.
    context = dict(cached_context or {})
    retry_parsed = dict(response.parsed)
    if retry_parsed.get("task_id"):
        retry_parsed["current_task_id"] = retry_parsed["task_id"]
    context["pending_task"] = {
        "intent": response.intent, "parsed": retry_parsed,
        "missing_fields": [], "query": query, "retry_reason": "weather_unavailable",
    }
    try:
        with measure_stage("session_write"):
            session_memory_store.set(response.session_id, context, user_id=response.user_id, title=query[:80])
    except Exception:
        logger.exception("Could not save weather retry inputs")
        response.warnings.append("重试条件保存失败，请使用本次完整查询条件重新提交。")


def _handle_agent_parse_error(
    *,
    query: str,
    session_id: str | None,
    user_id: str,
    error: NaturalLanguageParseError,
    knowledge_city: object = None,
) -> OrchestratorResponse:
    intent = error.intent or "unknown"
    target_endpoint = error.target_endpoint or "/agent/query"
    parsed = _clean_context_fields(error.parsed)
    observation = current_observation()
    if observation:
        observation.emit("parse", output_payload=parsed, metadata={"intent": intent, "missing_fields": error.missing_fields})
    state = initialize_state(query, user_id=user_id, session_id=session_id)
    state = mark_parsed(state, intent=intent, parsed=parsed, missing_fields=error.missing_fields)
    loop_result = AgentLoop().run(state, context=ToolExecutionContext(user_id=user_id, tenant_id="public", role="user"))
    semantic_blocked = bool(error.semantic_validation and error.semantic_validation.get("requires_clarification"))
    if semantic_blocked:
        loop_result.message = str(error)
        if isinstance(loop_result.output, dict):
            loop_result.output.update(message=str(error), error_code="SEMANTIC_VALIDATION_REQUIRED")

    if semantic_parser.v2_enabled():
        loop_result.message = "未能可靠解析本轮输入，请重新描述。之前的任务未变更。"
    elif semantic_blocked:
        # An action/identity conflict must not replace the trusted current task.
        # For field corrections keep only validated values, without letting an
        # older completed value refill the field that still needs clarification.
        if session_id:
            pending = dict(session_memory_store.get(session_id, user_id=user_id) or {})
            if intent != "unknown" and "task_id" not in error.missing_fields:
                pending.update(build_pending_task_context(intent=intent, parsed=parsed,
                                                          missing_fields=error.missing_fields, query=query))
                for field in error.missing_fields:
                    pending.pop(field, None)
                if "location" in error.missing_fields or "locations" in error.missing_fields:
                    pending.pop("location", None)
                    pending.pop("locations", None)
            intent_check = next((c for c in error.semantic_validation["checks"] if c["field"] == "intent"), {})
            pending["semantic_pending"] = {"fields": error.missing_fields, "parsed": parsed,
                                           "intent": intent_check.get("expected") or error.intent, "query": query}
            session_memory_store.set(session_id, pending, user_id=user_id, title=query[:80])
    else:
        _save_pending_task(
            session_id=session_id,
            user_id=user_id,
            intent=intent,
            parsed=parsed,
            missing_fields=error.missing_fields,
            query=query,
            knowledge_city=knowledge_city,
        )

    return _with_conversation_record(
        query=query,
        user_id=user_id,
        response=OrchestratorResponse(
            success=False,
            session_id=session_id,
            user_id=user_id,
            intent=intent,
            target_endpoint=target_endpoint,
            parser_source=error.parser_source,
            semantic_validation=error.semantic_validation,
            parsed=parsed,
            context_used=False,
            warnings=error.warnings,
            message=loop_result.message,
            fallback=loop_result.output if isinstance(loop_result.output, dict) else {"missing_fields": error.missing_fields},
            agent_runtime=_build_agent_runtime_debug(loop_result, mode="loop"),
        ),
    )


def _handle_legacy_mission_task_intent(
    *,
    query: str,
    session_id: str | None,
    user_id: str,
    parsed_result: ParsedTaskRequest,
    db: Session | None,
    task_version: int | None = None,
    has_recommended_windows: bool = False,
) -> OrchestratorResponse:
    route = get_business_route(parsed_result.intent)
    if route is None:
        raise ValueError(f"unsupported mission task intent: {parsed_result.intent}")

    tool_input = build_route_tool_input(route, parsed_result.parsed)
    tool_result = default_tool_registry.call(
        route.primary_tool,
        tool_input,
        context=ToolExecutionContext(user_id=user_id, tenant_id="public", role="user", db=db, task_version=task_version,
                                     has_recommended_windows=has_recommended_windows),
    )
    session_parsed = _enrich_task_session_context_from_results(parsed_result.parsed, [tool_result])
    response = OrchestratorResponse(
        success=tool_result.success,
        session_id=session_id,
        user_id=user_id,
        intent=parsed_result.intent,
        target_endpoint=parsed_result.target_endpoint,
        parser_source=parsed_result.parser_source,
        semantic_validation=parsed_result.semantic_validation,
        parsed=session_parsed,
        context_used=parsed_result.context_used,
        warnings=parsed_result.warnings,
        message=_build_legacy_mission_task_message(parsed_result.intent, tool_result.success),
        result=tool_result.data if tool_result.success else None,
        fallback=None if tool_result.success else {
            "tool_name": tool_result.tool_name,
            "error_code": tool_result.error_code,
            "message": tool_result.message,
        },
    )
    if tool_result.success:
        _save_completed_context(response, query=query)
    return _with_conversation_record(query=query, user_id=user_id, response=response)


@timed_stage("session_write")
def _save_pending_task(
    *,
    session_id: str | None,
    user_id: str,
    intent: str,
    parsed: dict[str, object],
    missing_fields: list[str],
    query: str,
    knowledge_city: object = None,
) -> None:
    if not session_id or not missing_fields or intent == "unknown":
        return
    context = build_pending_task_context(
        intent=intent,
        parsed=parsed,
        missing_fields=missing_fields,
        query=query,
    )
    if knowledge_city:
        context["city"] = knowledge_city
    session_memory_store.set(session_id, context, user_id=user_id, title=query[:80])


def _clean_context_fields(values: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in values.items() if value not in (None, "", [])}


def _build_agent_loop_message(loop_result) -> str:
    if loop_result.requires_clarification or not loop_result.success:
        return loop_result.message
    latest = next(reversed(loop_result.final_state.tool_results.values()), None)
    if latest and isinstance(latest.data, dict) and latest.data.get("search"):
        return latest.data.get("message") or "已完成窗口推荐。"
    tool_names = list(loop_result.final_state.tool_results.keys())
    if tool_names:
        return f"Agent Runtime 已完成工具调用：{', '.join(tool_names)}。"
    return "Agent Runtime 已完成请求处理。"


def _build_agent_runtime_debug(loop_result, *, mode: str, context_result=None) -> dict[str, object]:
    debug = {
        "mode": mode,
        "trace_id": loop_result.final_state.trace_id,
        "run_id": loop_result.final_state.run_id,
        "status": loop_result.final_state.status.value,
        "fallback_used": loop_result.fallback_used,
        "plan_actions": [plan.action.value for plan in loop_result.plans],
        "tool_results": list(loop_result.final_state.tool_results.keys()),
        "errors": loop_result.final_state.errors,
    }
    if context_result is not None:
        debug["context_merge"] = {
            "field_sources": context_result.field_sources,
            "modified_fields": context_result.modified_fields,
            "invalidated_tools": context_result.invalidated_tools,
        }
    return debug


def _enrich_task_session_context(parsed: dict[str, object], loop_result) -> dict[str, object]:
    return _enrich_task_session_context_from_results(parsed, loop_result.final_state.tool_results.values())


def _enrich_task_session_context_from_results(parsed: dict[str, object], tool_results) -> dict[str, object]:
    enriched = dict(parsed)
    for result in tool_results:
        if not result.success or not isinstance(result.data, dict):
            continue
        data: dict[str, Any] = result.data
        search = data.get("search")
        if search:
            enriched.update(search_id=search["search_id"], search_revision=search["search_revision"])
            if not search.get("task_id"):
                for key in ("last_recommended_windows", "last_recommendation_task_id", "selected_window_rank", "current_task_version"):
                    enriched.pop(key, None)
            version = (data.get("request") or {}).get("task_version")
            if version:
                enriched.update(expected_version=version, current_task_version=version)
        if result.tool_name in {"create_mission_task", "select_mission_task_window", "evaluate_mission_task",
                                "preflight_check_mission_task", "recommend_mission_task_windows", "compare_mission_task_locations", "recommend_alternative_windows"}:
            result_task_id = data.get("id") or (data.get("request") or {}).get("task_id")
            if result_task_id and result_task_id != enriched.get("last_recommendation_task_id"):
                enriched.pop("last_recommended_windows", None)
                enriched.pop("last_recommendation_task_id", None)
                enriched.pop("selected_window_rank", None)
            version = data.get("version") or (data.get("request") or {}).get("task_version")
            enriched.pop("current_task_version", None)
            if isinstance(version, int) and not isinstance(version, bool) and version > 0:
                enriched["current_task_version"] = version
        if result.tool_name in {"create_mission_task", "select_mission_task_window"}:
            task_id = data.get("id")
            if task_id:
                enriched["task_id"] = task_id
                enriched["current_task_id"] = task_id
            title = data.get("title")
            if title:
                enriched["task_title"] = title
                enriched["current_task_title"] = title
            selected_window = data.get("selected_window")
            if isinstance(selected_window, dict) and selected_window.get("rank"):
                enriched["selected_window_rank"] = selected_window["rank"]
        if result.tool_name in {"recommend_mission_task_windows", "compare_mission_task_locations", "recommend_alternative_windows"} and (data.get("request") or {}).get("task_id"):
            enriched["last_recommendation_task_id"] = (data.get("request") or {}).get("task_id")
            recommendation = data.get("recommendation")
            if isinstance(recommendation, dict):
                windows = recommendation.get("recommended_windows")
                if isinstance(windows, list):
                    enriched["last_recommended_windows"] = windows
            request = data.get("request")
            if isinstance(request, dict) and request.get("task_id"):
                enriched["task_id"] = request["task_id"]
                enriched["current_task_id"] = request["task_id"]
        if result.tool_name in {"evaluate_mission_task", "preflight_check_mission_task"}:
            request = data.get("request")
            if isinstance(request, dict) and request.get("task_id"):
                enriched["task_id"] = request["task_id"]
                enriched["current_task_id"] = request["task_id"]
    return enriched


def _is_mission_task_intent(intent: str | None) -> bool:
    return intent in {
        "create_task",
        "evaluate_task",
        "recommend_task",
        "compare_task",
        "select_task_window",
        "preflight_check_task",
    }


def _build_legacy_mission_task_message(intent: str, success: bool) -> str:
    if not success:
        return "任务单工具调用失败。"
    messages = {
        "create_task": "已创建任务单。",
        "evaluate_task": "已完成任务单风险评估。",
        "recommend_task": "已完成任务单窗口推荐。",
        "compare_task": "已完成任务单地点比选。",
        "select_task_window": "已选择任务单执行窗口。",
        "preflight_check_task": "已完成任务单执行前复核。",
    }
    return messages.get(intent, "已完成任务单操作。")


def _with_agent_runtime_debug(response: OrchestratorResponse, debug: dict[str, object]) -> OrchestratorResponse:
    response.agent_runtime = debug
    return response


def _save_completed_context(
    response: OrchestratorResponse, *, query: str, knowledge_city: object = None
) -> None:
    check_execution_budget()
    if semantic_parser.is_semantic(response.semantic_validation):
        semantic_parser.save_context(session_memory_store, session_id=response.session_id, user_id=response.user_id,
                                     query=query, intent=response.intent, parsed=response.parsed, metadata=response.semantic_validation)
        return
    log_context = {"session_id": response.session_id, "user_id": response.user_id, "intent": response.intent}
    try:
        _save_context(
            response.session_id,
            response.user_id,
            response.intent,
            response.parsed,
            query=query,
            knowledge_city=knowledge_city,
        )
    except Exception:
        logger.exception("Could not save the completed request's Session", extra=log_context)
        response.warnings.append("会话上下文保存失败，下一轮可能需要重新补充信息。")
    try:
        update_profile_from_parsed(user_id=response.user_id, parsed=response.parsed)
    except Exception:
        logger.exception("Could not update Profile after a completed request", extra=log_context)
        response.warnings.append("用户偏好更新失败。")


@timed_stage("session_write")
def _save_context(
    session_id: str | None,
    user_id: str,
    intent: str,
    parsed: dict[str, object],
    *,
    query: str,
    knowledge_city: object = None,
) -> None:
    check_execution_budget()
    if not session_id:
        return
    context = build_session_context(intent, parsed, knowledge_city=knowledge_city)
    session_memory_store.set(session_id, context, user_id=user_id, title=query[:80])


@timed_stage("parser")
def _parse_task_query(
    query: str, *, context: dict[str, object] | None = None, defer_context_merge: bool = False
) -> ParsedTaskRequest:
    from app.services.recommendation_language import search_options, without_candidates, parse_search_followup, DURATION_PATTERN
    if semantic_parser.v2_enabled():
        return semantic_parser.parse_request(query, context=context, reference_time=now_in_app_timezone())
    followup = parse_search_followup(query, context)
    if followup:
        return followup
    if semantic_parser.enabled():
        return semantic_parser.parse_request(query, context=context, reference_time=now_in_app_timezone())
    # A new intent/request must not inherit a stale search identity.
    clean_context = {key: value for key, value in (context or {}).items() if key not in {"search_id", "search_revision", "expected_version"}}
    options = search_options(query)
    parse_query = without_candidates(query) if options.get("candidate_locations") else query
    if options and "推荐" in parse_query and "任务" not in parse_query:
        import re
        parse_query = re.sub(r"[，,]?\s*" + DURATION_PATTERN, "", parse_query)
        parse_query = re.sub(r"[，,]?\s*(?:只要适飞|仅适飞|不要慎飞|只接受适飞).*", "", parse_query)
        parse_query = re.sub(r"[，,]?\s*(?:不能换地点|不能更换地点|不换地点|不允许换地点|不要换地点|地点不能[变换]|允许换地点|可以换地点)", "", parse_query)
        parse_query = parse_query.replace("只能在", "在").replace("只在", "在")
        parse_query = re.sub(r"(?:的)?(?:飞行|执行)?窗口\s*[，,。]*$", "", parse_query)
    result = _parse_task_query_base(parse_query, context=clean_context or None, defer_context_merge=defer_context_merge)
    if result.intent in {"recommend", "recommend_task", "compare_task", "create_task"}:
        result.parsed.update(options)
        if result.intent == "compare_task" and options.get("candidate_locations"):
            import re
            if not re.search(r"不行|没.{0,3}窗口|无窗口|可以去", query) and len(options["candidate_locations"]) >= 2:
                result.parsed["locations"] = options["candidate_locations"]
                result.parsed.pop("candidate_locations", None)
        if result.intent == "recommend":
            from app.services.nl_parser import _detect_time_range, _detect_period_window
            start, end = _detect_time_range(query)
            if not (start and end):
                start, end = _detect_period_window(query)
            if start and end:
                result.parsed.update(start_time=start, end_time=end)
    if result.intent == "select_task_window" and context:
        windows = context.get("last_recommended_windows") or []
        rank = result.parsed.get("window_rank")
        window = next((w for w in windows if w.get("rank") == rank), {})
        if window.get("window_id"):
            result.parsed.update(search_id=context.get("search_id"), window_id=window["window_id"], recommendation_id=window["recommendation_id"])
    return result


def _parse_task_query_base(
    query: str, *, context: dict[str, object] | None = None, defer_context_merge: bool = False
) -> ParsedTaskRequest:
    check_execution_budget()
    parser_kwargs = {"context": context, "defer_context_merge": defer_context_merge}
    reference_time = now_in_app_timezone()

    def inspect_pending_rule(result):
        if context and context.get("semantic_pending_fields"):
            return validate_model_candidate(query, result, context=context, reference_time=reference_time)
        return result

    def parse_rules():
        try:
            return inspect_pending_rule(parse_natural_language_request(query, **parser_kwargs))
        except SemanticConflictError:
            raise
        except NaturalLanguageParseError as exc:
            if context and context.get("semantic_pending_fields"):
                partial = ParsedTaskRequest(exc.intent or context.get("intent") or "unknown",
                                            exc.target_endpoint or "/agent/query", exc.parsed, exc.warnings)
                inspect_pending_rule(partial)
            raise

    def parse_model():
        try:
            result = parse_natural_language_request_with_llm(query, **parser_kwargs)
        except NaturalLanguageParseError as exc:
            # Missing fields must not allow incorrect partial values into Session.
            if exc.intent and exc.parsed:
                partial = ParsedTaskRequest(exc.intent, exc.target_endpoint or "/agent/query", exc.parsed,
                                            exc.warnings, parser_source="llm", semantic_validation=exc.semantic_validation)
                validate_model_candidate(query, partial, context=context, reference_time=reference_time)
                exc.semantic_validation = partial.semantic_validation
            raise
        if result is not None:
            return validate_model_candidate(query, result, context=context, reference_time=reference_time)
        return None
    mode = os.getenv("NL_PARSER_MODE", "rule").strip().lower()
    if mode not in SUPPORTED_PARSER_MODES:
        logger.warning("Unsupported NL_PARSER_MODE=%s, fallback to rule parser", mode)
        parsed = parse_rules()
        parsed.warnings.append(f"Unsupported NL_PARSER_MODE={mode}, used rule parser")
        return parsed

    if mode == "rule":
        return parse_rules()

    if mode == "llm":
        try:
            parsed = parse_model()
        except NaturalLanguageParseError as exc:
            exc.parser_source = "llm"
            raise
        if parsed is None:
            raise NaturalLanguageParseError(
                "LLM parser is unavailable or disabled",
                missing_fields=["llm"],
                parser_source="llm",
            )
        return parsed

    rule_result = None
    if any(hint in query for hint in KNOWLEDGE_HINTS) or (context and context.get("intent") == "knowledge"):
        try:
            rule_result = parse_rules()
        except SemanticConflictError:
            raise
        except NaturalLanguageParseError:
            pass
        if rule_result is not None and rule_result.intent == "knowledge":
            # The existing LLM parser can fill ambiguous knowledge fields when enabled.
            from app.services.llm_client import is_llm_enabled

            if not is_llm_enabled() or not rule_result.parsed.get("required_context_fields"):
                return inspect_pending_rule(rule_result)

    llm_error: Exception | None = None
    try:
        parsed = parse_model()
        if parsed is not None:
            if rule_result is not None and rule_result.intent == "knowledge" and parsed.intent != "knowledge":
                return rule_result
            return parsed
    except (ExecutionTimeout, SemanticConflictError):
        raise
    except Exception as exc:
        llm_error = exc
        logger.warning("LLM parser failed, fallback to rule parser: %s", exc)

    parsed = rule_result or parse_rules()
    parsed.parser_source = "llm_fallback_rule"
    if llm_error:
        parsed.warnings.append(f"LLM parser failed, used rule parser: {llm_error}")
    else:
        parsed.warnings.append("LLM parser unavailable or disabled, used rule parser")
    return inspect_pending_rule(parsed)


def _with_conversation_record(
    *,
    query: str,
    user_id: str,
    response: OrchestratorResponse,
    final: bool = False,
    db: Session | None = None,
) -> OrchestratorResponse:
    if current_observation() is not None and not final:
        return response
    try:
        response.conversation_id = persist_conversation_record(query=query, response=response, user_id=user_id, db=db)
    except Exception as exc:
        response.conversation_id = None
        response.warnings.append("对话记录保存失败，本次业务结果仍可使用。")
        observation = current_observation()
        if observation:
            observation.emit("error", error_code="CONVERSATION_SAVE_FAILED", metadata={"error_type": type(exc).__name__})
        fallback = response.fallback or {}
        fallback["conversation_persistence_error"] = str(exc)
        response.fallback = fallback
    return response
