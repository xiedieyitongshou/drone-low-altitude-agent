from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from app.agent.business_routes import build_route_tool_input, get_business_route, normalize_business_intent, resolve_route_missing_fields
from app.agent.rag_policy import decide_rag_tool_policy, rag_policy_metadata
from app.agent.state import AgentState, AgentStatus
from app.agent.tools import ToolRegistry, default_tool_registry


class AgentPlanAction(StrEnum):
    ASK_CLARIFICATION = "ask_clarification"
    CALL_TOOL = "call_tool"
    RESPOND_DIRECTLY = "respond_directly"
    FALLBACK = "fallback"


class AgentPlan(BaseModel):
    action: AgentPlanAction
    reason: str
    tool_name: str | None = None
    tool_input: dict[str, Any] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


def plan_next_step(
    state: AgentState,
    *,
    tool_registry: ToolRegistry = default_tool_registry,
) -> AgentPlan:
    if state.status == AgentStatus.COMPLETED:
        return AgentPlan(
            action=AgentPlanAction.RESPOND_DIRECTLY,
            reason="agent state is already completed",
        )

    if state.status == AgentStatus.FAILED:
        return AgentPlan(
            action=AgentPlanAction.FALLBACK,
            reason="agent state is failed and requires fallback response",
            metadata={"errors": state.errors},
        )

    if state.status == AgentStatus.TOOL_RUNNING:
        return AgentPlan(
            action=AgentPlanAction.FALLBACK,
            reason="agent state is already running a tool",
        )

    if state.status == AgentStatus.TOOL_COMPLETED:
        latest = next(reversed(state.tool_results.values()), None)
        data = latest.data if latest and isinstance(latest.data, dict) else {}
        search = data.get("search") or {}
        if search.get("flow_status", "").startswith("awaiting_"):
            field = "allow_location_change" if search["flow_status"] == "awaiting_permission" else "candidate_locations"
            return AgentPlan(action=AgentPlanAction.ASK_CLARIFICATION, reason=data.get("message") or "需要补充推荐条件。",
                missing_fields=[field], metadata={"clarification_message": data.get("message"), "search": search})
        if search.get("flow_status") == "alternative_ready" and search.get("alternative_search_count") == 0:
            return AgentPlan(action=AgentPlanAction.CALL_TOOL, tool_name="recommend_alternative_windows",
                reason="原地点正常完成但无可行窗口，用户已授权一次备选地点搜索。",
                tool_input={"search_id": search["search_id"], "search_revision": search["search_revision"],
                    "task_id": search.get("task_id"), "expected_version": (data.get("request") or {}).get("task_version")})
        return AgentPlan(
            action=AgentPlanAction.RESPOND_DIRECTLY,
            reason="tool result exists and final response can be composed",
            metadata={"tool_results": list(state.tool_results.keys())},
        )

    missing_fields = _resolve_missing_fields(state)
    if state.status == AgentStatus.NEEDS_CLARIFICATION or missing_fields:
        return AgentPlan(
            action=AgentPlanAction.ASK_CLARIFICATION,
            reason="required fields are missing before tool planning",
            missing_fields=missing_fields,
            **({"metadata": {"clarification_message": state.parser_metadata["clarification_message"]}}
               if state.parser_metadata.get("clarification_message") else {}),
        )

    intent = normalize_business_intent(state.current_intent)
    if intent is None:
        return AgentPlan(
            action=AgentPlanAction.FALLBACK,
            reason="intent is not available in agent state",
        )

    route = get_business_route(intent)
    if route is None:
        return AgentPlan(
            action=AgentPlanAction.FALLBACK,
            reason=f"unsupported intent: {intent}",
            metadata={"intent": intent},
        )
    tool_name = route.primary_tool
    if intent in {"recommend", "recommend_task", "compare_task"} and state.task_draft.get("search_id"):
        return AgentPlan(action=AgentPlanAction.CALL_TOOL, tool_name="recommend_alternative_windows", reason="继续当前推荐链路，不重复查询原地点。",
            tool_input={key: state.task_draft[key] for key in ("search_id", "search_revision", "task_id", "expected_version", "allow_location_change", "candidate_locations") if key in state.task_draft})
    rag_policy = decide_rag_tool_policy(intent=intent, query=state.query)

    if tool_name in state.tool_results:
        return AgentPlan(
            action=AgentPlanAction.RESPOND_DIRECTLY,
            reason=f"tool result already exists for intent: {intent}",
            metadata={"tool_name": tool_name},
        )

    try:
        tool_spec = tool_registry.get(tool_name).spec
    except Exception:
        return AgentPlan(
            action=AgentPlanAction.FALLBACK,
            reason=f"planned tool is not registered: {tool_name}",
            metadata={"intent": intent, "tool_name": tool_name},
        )

    return AgentPlan(
        action=AgentPlanAction.CALL_TOOL,
        tool_name=tool_name,
        tool_input={**_route_input(state, route),
            **({"search_enabled": True} if state.user_id and intent in {"recommend", "recommend_task", "compare_task"} else {})},
        reason=f"intent={intent} is ready and maps to tool={tool_name}",
        metadata={
            "intent": intent,
            "route_kind": route.route_kind.value,
            "target_endpoint": route.target_endpoint,
            "side_effect": tool_spec.side_effect,
            "risk_level": tool_spec.risk_level,
            **rag_policy_metadata(rag_policy),
        },
    )


def _resolve_missing_fields(state: AgentState) -> list[str]:
    explicit_missing_fields = [field for field in state.missing_fields if field]
    if explicit_missing_fields:
        return explicit_missing_fields

    intent = normalize_business_intent(state.current_intent)
    route = get_business_route(intent)
    if route is None:
        return []
    return resolve_route_missing_fields(route, _route_input(state, route))


def _route_input(state, route):
    payload = build_route_tool_input(route, state.task_draft)
    if state.parser_metadata.get("contract") in {"semantic_v1", "semantic_v2"}:
        from app.services.semantic_task_parser import execution_payload
        payload = execution_payload(route.intent, payload, state.parser_metadata)
    return payload
