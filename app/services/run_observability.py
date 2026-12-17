"""Request-scoped Trace collection and monotonic stage timing for the Agent."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from time import perf_counter
from threading import RLock
from typing import Any
from uuid import uuid4

from app.services import langsmith_observer


@dataclass
class RunObservation:
    user_id: str
    session_id: str | None
    trace_id: str = field(default_factory=lambda: str(uuid4()))
    run_id: str = field(default_factory=lambda: str(uuid4()))
    started: float = field(default_factory=perf_counter)
    events: list[Any] = field(default_factory=list)
    samples: list[dict[str, Any]] = field(default_factory=list)
    stack: list[dict[str, Any]] = field(default_factory=list)
    entrypoint: str = "/agent/query"
    task_id: str | None = None
    closed: bool = False
    persistence_status: str = "pending"
    _lock: Any = field(default_factory=RLock, repr=False)
    _flush_lock: Any = field(default_factory=RLock, repr=False)

    def record(self, event: Any) -> None:
        from app.agent.trace import summarize_payload

        with self._lock:
            if self.closed:
                return
            # Identity belongs to the run, never to an untrusted tool payload.
            event.trace_id, event.run_id = self.trace_id, self.run_id
            event.user_id, event.session_id = self.user_id, self.session_id
            event.task_id = event.task_id or self.task_id
            event.metadata = {"schema_version": 1, "entrypoint": self.entrypoint,
                              **_event_context.get(), **event.metadata}
            if event.step_index is not None:
                event.metadata = {**event.metadata, "agent_step": event.step_index}
            event.metadata["schema_version"] = 1
            event.metadata["entrypoint"] = self.entrypoint
            event.metadata = summarize_payload(event.metadata)
            event.step_index = len(self.events) + 1
            self.events.append(event)

    def start(self, *, input_payload: Any = None) -> None:
        if not self.events:
            self.emit("state_update", status_after="initialized", input_payload=input_payload,
                      metadata={"phase": "started"})

    def bind_task(self, task_id: str) -> None:
        """Only call after the business service has verified existence and ownership."""
        with self._lock:
            if self.closed:
                return
            self.task_id = task_id
            for event in self.events:
                event.task_id = event.task_id or task_id

    def finish(self, *, outcome: str, status: str | None = None, output_payload: Any = None,
               error_code: str | None = None, metadata: dict | None = None,
               replace_unpersisted: bool = False) -> None:
        with self._lock:
            if self.closed:
                if not replace_unpersisted or self.persistence_status in {"saving", "saved"}:
                    return
                self.events = [event for event in self.events if event.event_type != "final_response"]
                self.closed = False
            if error_code:
                self.emit("error", error_code=error_code, metadata=metadata or {})
            pending = []
            for event in self.events:
                if event.event_type == "dependency" and event.metadata.get("phase") == "started":
                    call_id = event.metadata["call_id"]
                    if not any(item.event_type == "dependency" and item.metadata.get("call_id") == call_id
                               and item.metadata.get("phase") in {"completed", "failed"} for item in self.events):
                        pending.append({"kind": "dependency", "call_id": call_id})
                if event.event_type == "tool_call" and not any(
                    item.tool_name == event.tool_name and item.event_type in {"tool_result", "error"}
                    for item in self.events
                ):
                    pending.append({"kind": "tool", "tool_name": event.tool_name})
            self.emit("final_response", status_after=status or (
                "completed" if outcome in {"success", "degraded"} else
                "needs_clarification" if outcome == "clarification" else "failed"),
                error_code=error_code, output_payload=output_payload,
                metadata={"outcome": outcome, "timings": self.timing_summary(),
                          "unfinished_calls": pending,
                          "interrupted": bool(pending) or any(event.error_code in {
                              "TOOL_TIMEOUT", "REQUEST_DEADLINE_EXCEEDED",
                          } for event in self.events), **(metadata or {})})
            self.closed = True

    def emit(self, event_type: str, **kwargs: Any) -> None:
        from app.agent.trace import build_trace_event

        self.record(build_trace_event(
            trace_id=self.trace_id, run_id=self.run_id, user_id=self.user_id,
            session_id=self.session_id, event_type=event_type, **kwargs,
        ))

    def timing_summary(self) -> dict[str, Any]:
        stages: dict[str, dict[str, float | int]] = {}
        for sample in self.samples:
            item = stages.setdefault(sample["stage"], {"calls": 0, "failures": 0, "duration_ms": 0.0, "self_ms": 0.0})
            item["calls"] += 1
            item["failures"] += int(not sample["ok"])
            item["duration_ms"] += sample["duration_ms"]
            item["self_ms"] += sample["self_ms"]
        for item in stages.values():
            for key in ("duration_ms", "self_ms"):
                item[key] = round(item[key], 3)
        return {
            "processing_ms": round((perf_counter() - self.started) * 1000, 3),
            "stages": stages,
            "scope": "agent_processing_before_conversation_and_trace_commit",
        }

    def flush(self, *, db: Any = None) -> None:
        from app.services.agent_trace import is_trace_persisted, record_trace_events

        # Database IO must never hold the collection lock: a deadline must be
        # able to close collection even while a commit acknowledgement is late.
        with self._flush_lock:
            with self._lock:
                if self.persistence_status == "saved":
                    return
                retrying = self.persistence_status == "failed"
                self.persistence_status = "saving"
                events = list(self.events)
            try:
                if not retrying or not is_trace_persisted(self.trace_id, self.run_id, db=db):
                    record_trace_events(events, db=db)
            except Exception:
                self.persistence_status = "failed"
                raise
            self.persistence_status = "saved"


_current_run: ContextVar[RunObservation | None] = ContextVar("agent_observation", default=None)
_event_context: ContextVar[dict] = ContextVar("trace_event_context", default={})


def current_observation() -> RunObservation | None:
    return _current_run.get()


@contextmanager
def observe_run(*, user_id: str, session_id: str | None, entrypoint: str = "/agent/query",
                reuse_existing: bool = False, tenant_id: str = "public") -> Iterator[RunObservation]:
    from app.services.execution_budget import current_budget

    if reuse_existing and current_observation() is not None:
        yield current_observation()
        return
    observation = RunObservation(user_id=user_id, session_id=session_id, entrypoint=entrypoint)
    budget = current_budget()
    if budget is not None:
        observation.trace_id, observation.run_id = budget.trace_id, budget.run_id
    token = _current_run.set(observation)
    try:
        with langsmith_observer.observe(observation, tenant_id):
            yield observation
    finally:
        _current_run.reset(token)


@contextmanager
def isolated_tool_observation() -> Iterator[RunObservation | None]:
    """A late worker must not mutate the caller's Trace or timing stack."""
    parent = current_observation()
    child = RunObservation(user_id=parent.user_id, session_id=parent.session_id,
                           trace_id=parent.trace_id, run_id=parent.run_id,
                           started=parent.started, entrypoint=parent.entrypoint,
                           task_id=parent.task_id) if parent else None
    token = _current_run.set(child)
    try:
        yield child
    finally:
        _current_run.reset(token)


def merge_tool_observation(child: RunObservation | None) -> None:
    parent = current_observation()
    if parent is None or child is None or parent.closed:
        return
    if child.task_id:
        parent.bind_task(child.task_id)
    frame = parent.stack[-1] if parent.stack else None
    for sample in child.samples:
        if sample["parent_stage"] is None and frame:
            frame["children"] += sample["duration_ms"] / 1000
            sample["parent_stage"] = frame["stage"]
        parent.samples.append(sample)
    for event in child.events:
        if frame and event.event_type == "stage" and event.metadata.get("parent_stage") is None:
            event.metadata["parent_stage"] = frame["stage"]
        # The child's sequence is local to its buffer, not an Agent step number.
        event.step_index = None
        parent.record(event)


@contextmanager
def measure_stage(stage: str, *, tool_name: str | None = None) -> Iterator[dict]:
    observation = current_observation()
    if observation is None:
        yield {}
        return
    frame = {"stage": stage, "started": perf_counter(), "children": 0.0}
    parent = observation.stack[-1] if observation.stack else None
    observation.stack.append(frame)
    ok = False
    try:
        if stage in langsmith_observer.STAGES:
            with langsmith_observer.span(stage, tool_name=tool_name) as details:
                yield details
        else:
            yield {}
        ok = True
    finally:
        elapsed = perf_counter() - frame["started"]
        observation.stack.pop()
        if parent is not None:
            parent["children"] += elapsed
        sample = {
            "stage": stage, "duration_ms": elapsed * 1000,
            "self_ms": max(elapsed - frame["children"], 0) * 1000,
            "start_offset_ms": round((frame["started"] - observation.started) * 1000, 3),
            "parent_stage": parent["stage"] if parent else None, "ok": ok,
        }
        if not observation.closed:
            observation.samples.append(sample)
        observation.emit("stage", latency_ms=round(sample["duration_ms"]), metadata={
            **sample, "duration_ms": round(sample["duration_ms"], 3), "self_ms": round(sample["self_ms"], 3),
        })


def timed_stage(stage: str) -> Callable:
    def decorate(function: Callable) -> Callable:
        @wraps(function)
        def measured(*args: Any, **kwargs: Any) -> Any:
            with measure_stage(stage):
                return function(*args, **kwargs)
        return measured
    return decorate


def emit_trace_event(event: Any, recorder: Callable) -> None:
    observation = current_observation()
    if observation is not None:
        observation.record(event)
    else:
        recorder(event)


@contextmanager
def trace_context(**metadata: Any):
    token = _event_context.set({**_event_context.get(), **metadata})
    try:
        if "branch_id" in metadata:
            with langsmith_observer.span("location_branch", branch_id=metadata["branch_id"]) as branch:
                yield branch
        else:
            yield {}
    finally:
        _event_context.reset(token)


def trace_summary(source: str, **metadata: Any) -> None:
    observation = current_observation()
    if observation:
        observation.emit("state_update", metadata={"source": source, **metadata})


def bind_owned_task(task: Any) -> None:
    observation = current_observation()
    if observation and task.user_id == observation.user_id:
        observation.bind_task(task.id)


def record_model_usage(details: dict, response: Any) -> None:
    """Only provider counters. Missing counts stay absent, including the total."""
    if not isinstance(response, dict):
        return
    usage = response.get("usage")
    if isinstance(usage, dict):
        counts = {"input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
                  "total_tokens": usage.get("total_tokens")}
    else:
        counts = {"input_tokens": response.get("prompt_eval_count"), "output_tokens": response.get("eval_count")}
    valid = {k: v for k, v in counts.items() if type(v) is int and 0 <= v < 2**31}
    if valid:
        details["usage_metadata"] = valid


@contextmanager
def trace_dependency(name: str, *, input_payload: Any = None, **metadata: Any):
    """Capture one actual attempt without recording credentials or raw bodies."""
    observation = current_observation()
    if name == "llm":
        metadata["purpose"] = _event_context.get().get("llm_purpose") or next((
            frame["stage"] for frame in reversed(observation.stack if observation else [])
            if frame["stage"] != "llm"
        ), "unspecified")
    call_id = str(uuid4())
    details: dict[str, Any] = {}
    if observation:
        observation.emit("dependency", input_payload=input_payload,
                         metadata={"dependency": name, "call_id": call_id, "phase": "started", **metadata})
    try:
        if name in langsmith_observer.DEPENDENCIES:
            with langsmith_observer.span(name, details=details, **metadata):
                yield details
        else:
            yield details
    except Exception as exc:
        if observation:
            observation.emit("dependency", error_code=getattr(exc, "error_code", type(exc).__name__),
                             metadata={"dependency": name, "call_id": call_id, "phase": "failed",
                                       "error_type": type(exc).__name__,
                                       "cause_type": type(exc.__cause__).__name__ if exc.__cause__ else None,
                                       **metadata, **details})
        raise
    else:
        if observation:
            observation.emit("dependency", output_payload=details,
                             metadata={"dependency": name, "call_id": call_id, "phase": "completed", **metadata})
