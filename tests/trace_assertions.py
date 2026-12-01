"""Checks for recorded execution facts, independent of business decisions."""

from datetime import datetime


def assert_trace_complete(trace, *, user_id, task_id=None):
    events = trace["events"]
    assert events and trace["event_count"] == len(events)
    assert [event["step_index"] for event in events] == list(range(1, len(events) + 1))
    assert sum(event["event_type"] == "final_response" for event in events) == 1
    assert events[-1]["event_type"] == "final_response"
    assert trace["outcome"] in {"success", "degraded", "failed", "clarification"}
    for event in events:
        assert event["trace_id"] == trace["trace_id"]
        assert event["run_id"] == trace["run_id"]
        assert event["user_id"] == user_id
        assert event["session_id"] == trace["session_id"]
        assert datetime.fromisoformat(event["occurred_at"]).tzinfo is not None
        assert event["metadata"]["schema_version"] == 1
        assert event["metadata"]["entrypoint"]
        if task_id:
            assert event["task_id"] == task_id
    if task_id:
        assert trace["task_ids"] == [task_id]
    unfinished = events[-1]["metadata"]["unfinished_calls"]
    for event in events:
        if event["event_type"] == "dependency" and event["metadata"]["phase"] == "started":
            call_id = event["metadata"]["call_id"]
            ends = [item for item in events if item["event_type"] == "dependency"
                    and item["metadata"].get("call_id") == call_id
                    and item["metadata"]["phase"] in {"completed", "failed"}]
            assert len(ends) == 1 or {"kind": "dependency", "call_id": call_id} in unfinished
        if event["event_type"] == "tool_call":
            assert any(item["tool_name"] == event["tool_name"] and item["event_type"] in {"tool_result", "error"}
                       for item in events) or {"kind": "tool", "tool_name": event["tool_name"]} in unfinished
    if unfinished:
        assert trace["outcome"] == "failed"
