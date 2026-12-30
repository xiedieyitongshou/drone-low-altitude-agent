"""Project adapter for the frozen semantic parser (prompt + assembly + state).

The semantic core owns language interpretation. This adapter owns provider I/O,
trusted task binding, project route compatibility and SessionMemory persistence.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import json
import os

import httpx
from pydantic import ValidationError

from app.services import semantic_parser_core as core
from app.services import semantic_assembly as assembly
from app.services.execution_budget import check_execution_budget, remaining_timeout
from app.services.llm_client import load_llm_config
from app.services.nl_parser import NaturalLanguageParseError, ParsedTaskRequest
from app.services.run_observability import record_model_usage, timed_stage, trace_dependency
from app.utils.timezone import now_in_app_timezone

CONTRACT = "semantic_v1"
STATE_KEY = "_semantic_state"


def v2_enabled() -> bool:
    return os.getenv("NL_PARSER_STRATEGY", "").strip().lower() == "semantic_v2" and enabled()


def enabled() -> bool:
    return (os.getenv("NL_PARSER_STRATEGY", "legacy").strip().lower() in {CONTRACT, "semantic_v2"}
            and os.getenv("NL_PARSER_MODE", "rule").strip().lower() in {"llm", "hybrid"})


def is_semantic(metadata: dict | None) -> bool:
    return bool(metadata and metadata.get("contract") in {CONTRACT, "semantic_v2"})


def build_parser_context(session_context: dict | None, profile=None) -> dict | None:
    source = session_context or {}
    if v2_enabled():
        from app.agent.context_resolution import project
        return project(source)
    draft = source.get("_semantic_pending")
    if isinstance(draft, dict):
        reusable = assembly.allowed(draft["intent"]) | {"current_task_id", "task_id", "last_recommended_windows", "candidate_locations"}
        context = {k: deepcopy(v) for k, v in (draft.get("parsed") or {}).items() if k in reusable}
        context["_request_fields"] = sorted(context)
        context.update(intent=draft["intent"], pending_task_intent=draft["intent"],
                       _pending_fields=list(draft.get("missing_fields") or []))
        bound = context.get("task_id")
        if bound and bound == (source.get("current_task_id") or source.get("task_id")):
            for key in ("current_task_id", "current_task_version", "last_recommended_windows"):
                if key in source: context[key] = deepcopy(source[key])
        return context
    if isinstance(source.get(STATE_KEY), dict):
        context = deepcopy(source[STATE_KEY])
        if source.get("_semantic_request_fields"):
            context["_request_fields"] = list(source["_semantic_request_fields"])
        pending = source.get("pending_task")
        if context.get("pending_task_intent") and isinstance(pending, dict):
            context["_pending_fields"] = list(pending.get("missing_fields") or [])
        for key in ("search_id", "search_revision", "expected_version", "current_task_version"):
            if key in source:
                context[key] = deepcopy(source[key])
        return context or None
    # One-time import of an existing project session; thereafter the complete
    # previous semantic state is kept explicitly instead of rebuilt by regexes.
    context = {k: deepcopy(v) for k, v in source.items() if not k.startswith("_") and k not in {"pending_task", "semantic_pending"}}
    pending = source.get("pending_task")
    if isinstance(pending, dict):
        context.update(deepcopy(pending.get("parsed") or {}))
        if pending.get("intent"):
            context.update(intent=pending["intent"], pending_task_intent=pending["intent"], _pending_fields=list(pending.get("missing_fields") or []))
    return context or None


def model_context(context: dict) -> dict:
    """Describe completed state as history; only a pending draft is active."""
    projected = deepcopy(context)
    if v2_enabled():
        projected.pop("request_id", None)
        return projected
    if projected.get("intent") and not projected.get("pending_task_intent"):
        projected["previous_intent"] = projected.pop("intent")
    return projected


def _generate(query: str, context: dict, reference_time) -> dict:
    check_execution_budget()
    config = load_llm_config()
    if os.getenv("PARSER_LLM_ENABLED", str(config.enabled)).strip().lower() != "true":
        raise RuntimeError("Semantic parser model is disabled")
    provider = os.getenv("PARSER_LLM_PROVIDER", config.provider).strip().lower()
    model = os.getenv("PARSER_LLM_MODEL", config.model).strip()
    base = os.getenv("PARSER_LLM_BASE_URL", config.base_url).rstrip("/")
    key = os.getenv("PARSER_LLM_API_KEY") or config.api_key
    timeout = float(os.getenv("PARSER_LLM_TIMEOUT_SECONDS", str(config.timeout_seconds)))
    native = provider == "ollama" or ("127.0.0.1:11434" in base or "localhost:11434" in base)
    if not model or (not native and not key):
        raise RuntimeError("Semantic parser model configuration is incomplete")
    today = reference_time.date()
    protocol = core
    if v2_enabled():
        from app.agent import context_resolution as protocol
    schema = protocol.output_schema()
    request = {"query": query, "context": model_context(context), "current_date": today.isoformat(),
               "relative_dates": {word: (today + timedelta(days=n)).isoformat() for n, word in enumerate(("今天", "明天", "后天", "大后天"))},
               "output_schema": schema}
    from app.agent import knowledge_context
    prompt = protocol.PROMPT + (knowledge_context.PROMPT if v2_enabled() and knowledge_context.enabled() else "")
    messages = [{"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps(request, ensure_ascii=False)}]
    if native:
        endpoint = base.removesuffix("/v1").removesuffix("/api") + "/api/chat"
        payload = {"model": model, "messages": messages, "format": schema, "stream": False, "think": False,
                   "options": dict(core.OPTIONS), "keep_alive": "10m"}
    else:
        endpoint = base + "/chat/completions"
        payload = {"model": model, "messages": messages, "temperature": core.OPTIONS["temperature"],
                   "max_tokens": core.OPTIONS["num_predict"], "response_format": {"type": "json_object"},
                   "thinking": {"type": "disabled"}}
    headers = {"Content-Type": "application/json"}
    if key and not native:
        headers["Authorization"] = "Bearer " + key
    with trace_dependency("llm", model=model, provider="ollama" if native else provider) as details:
        with httpx.Client(timeout=remaining_timeout(timeout)) as client:
            response = client.post(endpoint, headers=headers, content=json.dumps(payload, ensure_ascii=False), timeout=remaining_timeout(timeout))
        details["http_status"] = response.status_code
        response.raise_for_status()
        data = response.json()
        record_model_usage(details, data)
    check_execution_budget()
    if native:
        content = data.get("message", {}).get("content")
        finish = data.get("done_reason")
    else:
        choice = (data.get("choices") or [{}])[0]
        content = choice.get("message", {}).get("content")
        finish = choice.get("finish_reason")
    if finish == "length":
        raise RuntimeError("Semantic model output was truncated")
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("Semantic model returned empty content")
    return json.loads(content)


def parse_request(query: str, *, context: dict | None = None, reference_time=None) -> ParsedTaskRequest:
    reference_time = reference_time or now_in_app_timezone()
    contract = "semantic_v2" if v2_enabled() else CONTRACT
    metadata = {"contract": contract, "checks": [], "requires_clarification": False}
    if not isinstance(query, str) or not query.strip():
        raise NaturalLanguageParseError("请输入具体请求。", missing_fields=["query"], parser_source=contract,
                                        semantic_validation={**metadata, "error_kind": "input"})
    try:
        raw = _generate(query, deepcopy(context or {}), reference_time)
    except Exception as exc:
        kind = "output_contract" if isinstance(exc, (json.JSONDecodeError, TypeError, ValueError)) else "transport"
        raise NaturalLanguageParseError(str(exc), missing_fields=["intent"], parser_source=contract,
                                        semantic_validation={**metadata, "error_kind": kind, "status": "failed"}) from exc
    diagnostics = {"rejected_fields": [], "current_date": reference_time.date().isoformat()}
    try:
        if contract == "semantic_v2":
            from app.agent.context_resolution import transition
            parsed, sources, status = transition(raw, query, context or {}, diagnostics)
            metadata.update(diagnostics["transition"])
            if metadata.get("resume_search"):
                from app.services.recommendation_language import parse_search_followup
                followup = parse_search_followup(query, context)
                if followup:
                    fields = {k: v for k, v in followup.parsed.items() if k in {
                        "task_id", "search_id", "search_revision", "expected_version", "allow_location_change",
                        "candidate_locations", "location", "date", "start_time", "end_time", "task_type"}}
                    sources = {k: "context" if (context or {}).get(k) == v else "query" for k,v in fields.items()}
                    metadata.update(action="resume_search", status="ready", field_sources=sources,
                                    missing_fields=[], preserve=False, clarification_message=None)
                    return ParsedTaskRequest(followup.intent, followup.target_endpoint, fields, [], context_used=True,
                                             parser_source=contract, semantic_validation=metadata)
        else:
            parsed, sources, status = assembly.assemble(raw, query, deepcopy(context or {}), diagnostics=diagnostics)
        # Validate the final project contract without taking Pydantic's implicit
        # location/locations copying back into the already assembled payload.
        from app.services.llm_task_parser import LLMParsedTaskPayload
        LLMParsedTaskPayload.model_validate(parsed)
    except (core.ParseFailure, ValueError, TypeError) as exc:
        domain = any(s in str(exc) for s in ("Invalid clock", "End time must", "positive integer", "out of range", "month must", "day must", "hour must", "Invalid isoformat", "does not match format"))
        kind = "business_value" if domain and not isinstance(exc, ValidationError) else "output_contract"
        raise NaturalLanguageParseError(str(exc), missing_fields=["intent"], parser_source=contract,
                                        semantic_validation={**metadata, "error_kind": kind, "status": "rejected", "diagnostics": diagnostics}) from exc
    intent = parsed.pop("intent") or "unknown"
    missing = parsed.pop("missing_fields")
    if intent == "create_task":
        parsed["task_title"] = query[:80]
    if intent == "knowledge":
        parsed["query"] = metadata.get("retrieval_query", query)
    if intent == "select_task_window":
        window = next((w for w in (context or {}).get("last_recommended_windows", [])
                       if w.get("rank") == parsed.get("window_rank")), None)
        if window:
            for key in ("window_id", "recommendation_id"):
                if window.get(key):
                    parsed[key] = window[key]
            if (context or {}).get("search_id"):
                parsed["search_id"] = context["search_id"]
    metadata.update(action=diagnostics.get("effective_action", raw.get("action")), status=status, field_sources=sources,
                    missing_fields=missing, diagnostics=diagnostics, assembly_revision=5,
                    state_commit=diagnostics.get("state_commit", status == "ready"),
                    pending_allowed=diagnostics.get("pending_allowed", status == "needs_clarification"))
    issues = diagnostics.get("validation_issues") or []
    if issues:
        metadata["clarification_message"] = "；".join(dict.fromkeys(p["message"] for p in issues))
    from app.agent.business_routes import get_business_route
    route = get_business_route(intent)
    return ParsedTaskRequest(intent, route.target_endpoint if route else "/agent/query", parsed, [],
                             context_used=any(v == "context" for v in sources.values()),
                             parser_source=contract, semantic_validation=metadata)


@timed_stage("context_merge")
def merge_final_candidate(result: ParsedTaskRequest, *, prior_context: dict | None = None):
    from app.agent.context_manager import AgentContextMergeResult, resolve_invalidated_tools
    metadata = result.semantic_validation
    source_names = {"context": "session", "task_search": "task_search"}
    sources = {k: source_names.get(v, "user_input") for k, v in metadata["field_sources"].items()}
    for key in result.parsed:
        sources.setdefault(key, "user_input")
    # The semantic core already merged these values. Report the diff only,
    # without applying the legacy merge or modifying the candidate.
    modified = []
    if metadata.get("action") == "modify" and prior_context:
        modified = [k for k, value in result.parsed.items() if sources[k] == "user_input"
                    and k in prior_context and value != prior_context[k]]
    return AgentContextMergeResult(intent=result.intent, parsed=deepcopy(result.parsed),
        missing_fields=list(metadata["missing_fields"]), field_sources=sources,
        modified_fields=modified,
        invalidated_tools=resolve_invalidated_tools(intent=result.intent, modified_fields=modified),
        context_used=result.context_used)


def advance_context(context: dict, intent: str, parsed: dict, status: str) -> dict:
    """Port of the original complete parser's rolling-state policy, without gold."""
    if status not in {"ready", "needs_clarification"} or intent in {"knowledge", "unknown"}:
        return deepcopy(context)
    reusable = assembly.allowed(intent) | {"current_task_id", "task_id", "last_recommended_windows", "candidate_locations"}
    fields = {k: deepcopy(v) for k, v in parsed.items() if k in reusable}
    refs = {k: deepcopy(v) for k, v in context.items() if k in {"current_task_id", "task_id", "last_recommended_windows", "candidate_locations"}}
    if intent in core.TASK_ACTIONS:
        updated = {**deepcopy(context), **fields, "intent": intent}
    else:
        updated = {**refs, **fields, "intent": intent}
    updated.pop("pending_task_intent", None)
    updated.pop("_pending_fields", None)
    updated.pop("_request_fields", None)
    if status == "needs_clarification":
        updated["pending_task_intent"] = intent
    return updated


def save_context(store, *, session_id, user_id, query, intent, parsed, metadata):
    if not session_id or not is_semantic(metadata):
        return
    if metadata["contract"] == "semantic_v2":
        from app.agent.context_resolution import save
        return save(store, session_id, user_id, query, intent, parsed, metadata)
    if metadata.get("status") not in {"ready", "needs_clarification"}:
        return
    if intent == "knowledge":
        return  # A side question must preserve both the active request and draft.
    previous = store.get(session_id, user_id=user_id) or {}
    if not metadata.get("state_commit", metadata["status"] == "ready"):
        if not metadata.get("pending_allowed", True) or intent == "unknown": return
        active = deepcopy(previous.get(STATE_KEY, {} if previous.get("pending_task") else previous))
        record = deepcopy(previous)
        missing = list(metadata.get("missing_fields") or [])
        for field in missing:
            if field not in {"task_id", "current_task_id"}: record.pop(field, None)
        from app.agent.context_manager import build_pending_task_context
        record.update(build_pending_task_context(intent=intent, parsed=parsed, missing_fields=missing, query=query))
        record[STATE_KEY] = active
        record["_semantic_pending"] = {"intent": intent, "parsed": deepcopy(parsed), "missing_fields": missing,
                                       "issues": deepcopy(metadata.get("diagnostics", {}).get("validation_issues", []))}
        store.set(session_id, record, user_id=user_id, title=query[:80])
        return
    if metadata.get("task_binding"):
        # A newly resolved operation starts without previous windows, drafts or search permissions.
        previous = {}
    current = build_parser_context(previous) or {}
    state = advance_context(current, intent, parsed, metadata["status"])
    if parsed.get("task_id") and intent in core.TASK_ACTIONS | {"create_task"}:
        state["current_task_id"] = parsed["task_id"]
    trusted_keys = {"current_task_version", "last_recommendation_task_id", "search_id", "search_revision", "expected_version"}
    trusted = {k: deepcopy(v) for k, v in previous.items() if k in trusted_keys}
    old_id = previous.get("current_task_id") or previous.get("task_id")
    new_id = state.get("current_task_id") or state.get("task_id")
    if old_id and new_id and old_id != new_id:
        trusted = {}
    if not parsed.get("search_id") and metadata.get("action") != "retry":
        for key in ("search_id", "search_revision", "expected_version"):
            trusted.pop(key, None)
            state.pop(key, None)
    trusted.update({k: deepcopy(v) for k, v in parsed.items() if k in trusted_keys})
    for key in trusted_keys:
        state.pop(key, None)
    state.update(deepcopy(trusted))
    record = {**deepcopy(state), STATE_KEY: state,
              "_semantic_request_fields": sorted(assembly.allowed(intent) & set(parsed))}
    if metadata["status"] == "needs_clarification" and intent != "unknown":
        from app.agent.context_manager import build_pending_task_context
        record.update(build_pending_task_context(intent=intent, parsed=parsed, missing_fields=metadata["missing_fields"], query=query))
    store.set(session_id, record, user_id=user_id, title=query[:80])


def invalidate_task_references(context: dict) -> dict:
    """Invalidate every semantic copy after a real optimistic-version conflict."""
    updated=deepcopy(context)
    stale={'current_task_version','expected_version','search_id','search_revision',
           'last_recommended_windows','last_recommendation_task_id','selected_window_rank'}
    copies=[updated]
    if isinstance(updated.get(STATE_KEY),dict):copies.append(updated[STATE_KEY])
    draft=updated.get('_semantic_pending')
    if isinstance(draft,dict) and isinstance(draft.get('parsed'),dict):copies.append(draft['parsed'])
    for snapshot in copies:
        for key in stale:snapshot.pop(key,None)
    return updated


def execution_payload(intent: str, parsed: dict, metadata: dict) -> dict:
    """Business defaults apply at execution, outside extracted semantic fields."""
    result = dict(parsed)
    if intent in {"knowledge", "evaluate", "recommend", "compare"} and not result.get("task_type"):
        result["task_type"] = "cruise"
    return result
