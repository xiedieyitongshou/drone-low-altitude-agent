"""Development-only projection of the local Agent trace. Never serialize raw events."""
import hmac
import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from threading import Lock
from uuid import UUID, uuid4

from app.services.langsmith_transport import dispatcher, warn_once

STAGES = {"parser", "context_merge", "planner", "tool", "knowledge", "composition"}
DEPENDENCIES = {"llm", "weather_http"}
_TYPES = {"tool": "tool", "knowledge": "retriever", "llm": "llm"}
_ERRORS = set("""
AGENT_REQUEST_FAILED DANGEROUS_INPUT TOOL_EXECUTION_FAILED TOOL_VALIDATION_FAILED
TOOL_GUARDRAIL_BLOCKED TOOL_CAPACITY_EXCEEDED INPUT_EMPTY
AGENT_PLAN_FALLBACK AGENT_LOOP_MAX_ITERATIONS INVALID_PLAN PERMISSION_DENIED
INPUT_GUARDRAIL_BLOCKED OUTPUT_GUARDRAIL_BLOCKED
REQUEST_DEADLINE_EXCEEDED REQUEST_CAPACITY_EXCEEDED SESSION_BUSY DATABASE_UNAVAILABLE
COMPOSITION_FAILED CONVERSATION_SAVE_FAILED ORCHESTRATION_FAILED SEMANTIC_VALIDATION_REQUIRED
WEATHER_API_ERROR WEATHER_UNAVAILABLE WEATHER_REQUEST_FAILED WEATHER_TIMEOUT WEATHER_SERVICE_ERROR
TASK_VERSION_CONFLICT UNSAFE_FINAL_RESPONSE MISSING_POLICY_EVIDENCE_FOR_LLM
ReadTimeout ConnectTimeout ConnectError HTTPStatusError LLMClientError ExecutionTimeout
""".split())
_PROVIDERS = {"openai_compatible", "openai", "deepseek", "dashscope", "groq", "ollama"}
_ACTIONS = {"ask_clarification", "call_tool", "respond_directly", "fallback"}
_OUTCOMES = {"success", "clarification", "degraded", "failed"}
_cursor = ContextVar("langsmith_parent", default=None)


def _enum(value, allowed):
    return value if isinstance(value, str) and value in allowed else "other"


def _tool(name):
    from app.agent.tools import default_tool_registry

    return _enum(name, {spec.name for spec in default_tool_registry.list_specs()})


def _error(code):
    from app.agent.failure_policy import ERROR_CODE_FAILURE_TYPES
    from app.services.weather.exceptions import WEATHER_DATA_ERROR_CODES

    return _enum(code, _ERRORS | ERROR_CODE_FAILURE_TYPES.keys() | WEATHER_DATA_ERROR_CODES)


def _thread(observation, secret, tenant_id):
    if not (observation.session_id or "").strip():
        return {}
    identity = json.dumps([os.getenv("LANGSMITH_WORKSPACE_ID", ""), tenant_id, observation.user_id,
                           observation.session_id], separators=(",", ":"))
    return {"thread_id": hmac.digest(secret.encode(), identity.encode(), "sha256").hex()}


def _context(metadata):
    from app.agent.business_routes import list_business_routes

    fields = {key for route in list_business_routes() for key in route.required_fields + route.optional_fields}
    sources = metadata.get("field_sources") or {}
    return {
        "field_sources": {k: _enum(v, {"default", "session", "profile", "user_input"})
                          for k, v in sources.items() if k in fields},
        "modified_fields": [k for k in metadata.get("modified_fields", []) if k in fields],
        "missing_fields": [k for k in metadata.get("missing_fields", []) if k in fields],
        "invalidated_tools": [_tool(k) for k in metadata.get("invalidated_tools", [])],
    }


def _result(observation):
    """Read only the final local state, including any deadline replacement."""
    from app.agent.business_routes import BUSINESS_ROUTES

    result = {"outcome": "failed", "persistence_status": _enum(
        observation.persistence_status, {"pending", "saving", "saved", "failed"})}
    for event in observation.events:
        meta = event.metadata
        if event.event_type == "parse":
            result["intent"] = _enum(meta.get("intent"), BUSINESS_ROUTES)
            if meta.get("missing_fields"):
                result["missing_fields"] = _context(meta)["missing_fields"]
        elif event.event_type == "state_update" and meta.get("source") == "context_merge":
            result.update(_context(meta))
        elif event.event_type == "plan" and isinstance(event.output_summary, dict):
            plan = {"action": _enum(event.output_summary.get("action"), _ACTIONS)}
            if event.tool_name:
                plan["tool"] = _tool(event.tool_name)
            result.setdefault("plans", []).append(plan)
        elif event.event_type == "fallback" and event.error_code:
            result["fallback_code"] = _error(event.error_code)
        elif event.event_type == "error":
            if meta.get("source") in {"agent_guardrail", "tool_guardrail"}:
                result["denied"] = True
                if event.tool_name:
                    result["denied_tool"] = _tool(event.tool_name)
            if event.error_code:
                code = _error(event.error_code)
                errors = result.setdefault("errors", [])
                if not errors or errors[-1] != code:
                    errors.append(code)
        elif event.event_type == "stage" and meta.get("ok") is False:
            stage = _enum(meta.get("stage"), STAGES | DEPENDENCIES)
            result.setdefault("failed_stages", []).append(stage)
        elif event.event_type == "final_response":
            result.update(outcome=_enum(meta.get("outcome"), _OUTCOMES),
                          fallback_used=meta.get("fallback_used") is True,
                          interrupted=meta.get("interrupted") is True)
            if result["outcome"] == "degraded":
                result["degradation_reason"] = (
                    "fallback" if result["fallback_used"] else
                    "stage_failure" if result.get("failed_stages") else "warning")
    return result


def _usage(usage):
    if not isinstance(usage, dict):
        return {}
    return {key: value for key, value in usage.items()
            if key in {"input_tokens", "output_tokens", "total_tokens"}
            and type(value) is int and 0 <= value < 2**31}


def _node(stage, parent, metadata):
    start = datetime.now(timezone.utc)
    uid = str(uuid4())
    order = start.strftime("%Y%m%dT%H%M%S%fZ") + uid
    node = {"id": uid, "name": stage, "run_type": _TYPES.get(stage, "chain"),
            "start_time": start.isoformat(), "inputs": {}, "outputs": {},
            "trace_id": uid, "dotted_order": order, "extra": {"metadata": {}}}
    tags = node["extra"]["metadata"]
    if parent:
        node.update(trace_id=parent["trace_id"], parent_run_id=parent["id"],
                    dotted_order=parent["dotted_order"] + "." + order)
        if "branch_id" in parent["extra"]["metadata"]:
            tags["branch_id"] = parent["extra"]["metadata"]["branch_id"]
    if stage == "location_branch":
        tags["branch_id"] = str(UUID(metadata["branch_id"]))
    elif stage == "tool":
        node["name"] = tags["tool_name"] = _tool(metadata.get("tool_name"))
    elif stage == "weather_http":
        attempt = metadata.get("attempt")
        if type(attempt) is int and 0 < attempt < 100:
            node["inputs"]["attempt"] = attempt
    elif stage == "llm":
        model = metadata.get("model")
        configured = {os.getenv(k, "").strip() for k in ("LLM_MODEL", "PARSER_LLM_MODEL")}
        tags["ls_provider"] = _enum(metadata.get("provider"), _PROVIDERS)
        tags["ls_model_name"] = (model if isinstance(model, str) and model in configured
                                 and re.fullmatch(r"[\w./:-]{1,100}", model, re.ASCII) else "other")
        tags["purpose"] = _enum(metadata.get("purpose"), {
            "task_parser", "parser", "knowledge_relevance", "response_explanation", "composition"})
    return node


def _finish(node, details, error):
    output = node["outputs"]
    code = error or details.get("error_code")
    output["success"] = not code and details.get("success", True) is True
    if not output["success"]:
        node["error"] = output["error_code"] = _error(code)
    status = details.get("http_status")
    if type(status) is int and 100 <= status <= 599:
        output["http_status"] = status
    if node["run_type"] == "llm" and (usage := _usage(details.get("usage_metadata"))):
        output["usage_metadata"] = usage
    node["end_time"] = datetime.now(timezone.utc).isoformat()


class _Tree:
    """Parent pointers come from copy_context, never from event order."""

    def __init__(self, observation, secret, tenant_id):
        self.lock = Lock()
        self.shared = _thread(observation, secret, tenant_id)
        self.root = _node("agent.query", None, {})
        self.runs = [self.root]
        self.active = {self.root["id"]: self.root}

    def start(self, parent, stage, metadata):
        with self.lock:
            if parent["id"] not in self.active:
                return None
            node = _node(stage, parent, metadata)
            self.active[node["id"]] = node
            self.runs.append(node)
            return node

    def end(self, node, details, error):
        with self.lock:
            if node["id"] not in self.active:
                return
            _finish(node, details, error)
            del self.active[node["id"]]
            # A timed-out worker may still hold this context. Freeze its subtree.
            for child in list(self.active.values()):
                if child["dotted_order"].startswith(node["dotted_order"] + "."):
                    child.update(end_time=node["end_time"], error="interrupted",
                                 outputs={"success": False, "interrupted": True})
                    del self.active[child["id"]]

    def close(self, observation):
        self.end(self.root, {}, None)
        result = self.root["outputs"] = _result(observation)
        if result["outcome"] == "failed":
            self.root["error"] = result.get("errors", ["failed"])[-1]
        self.shared["local_trace_id"] = str(UUID(observation.trace_id))
        for node in self.runs:
            node["extra"]["metadata"].update(self.shared)
        self.root["extra"]["metadata"]["outcome"] = result["outcome"]
        dispatcher.submit(self.runs)


@contextmanager
def observe(observation, tenant_id):
    tree = None
    if observation.entrypoint == "/agent/query" and os.getenv("LANGSMITH_TRACING", "").lower() == "true":
        try:
            secret = os.getenv("LANGSMITH_THREAD_SECRET", "").strip()
            key = os.getenv("LANGSMITH_API_KEY", "").strip()
            if (os.getenv("LANGSMITH_AGENT_ENVIRONMENT", "development").lower() != "development"
                    or os.getenv("APP_ENV", "local").lower() not in {"local", "dev", "development", "docker", "test"}):
                warn_once("development only")
            elif len(secret) < 32 or not key or key == secret:
                warn_once("missing key or thread secret")
            else:
                tree = _Tree(observation, secret, tenant_id)
        except Exception:
            warn_once("initialization failed")
    token = _cursor.set((tree, tree.root) if tree else None)
    try:
        yield
    finally:
        _cursor.reset(token)
        if tree:
            try:
                tree.close(observation)
            except Exception:
                warn_once("finalization failed")


@contextmanager
def span(stage, *, details=None, **metadata):
    parent = _cursor.get()
    if details is None:
        details = {}
    node = None
    if parent:
        tree, previous = parent
        try:
            node = tree.start(previous, stage, metadata)
        except Exception:
            warn_once("span initialization failed")
    if not node:
        yield details
        return
    token = _cursor.set((tree, node))
    error = None
    try:
        yield details
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        _cursor.reset(token)
        try:
            tree.end(node, details, error)
        except Exception:
            warn_once("span finalization failed")
