from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.services.run_observability import current_observation, measure_stage, observe_run


def test_nested_stage_times_are_inclusive_and_have_separate_self_time(monkeypatch):
    clock = iter([0.0, 0.1, 0.2, 0.3, 0.4])
    monkeypatch.setattr("app.services.run_observability.perf_counter", lambda: next(clock))
    with observe_run(user_id="owner", session_id=None) as observation:
        observation.started = 0.0
        with measure_stage("parser"):
            with measure_stage("llm"):
                pass
        summary = observation.timing_summary()
    assert summary["processing_ms"] == 400
    assert summary["stages"]["parser"]["duration_ms"] == 300
    assert summary["stages"]["parser"]["self_ms"] == 200
    assert summary["stages"]["llm"]["duration_ms"] == 100


def test_failed_stage_does_not_leave_context_for_the_next_request():
    with pytest.raises(ValueError), observe_run(user_id="owner", session_id=None) as observation:
        with measure_stage("parser"):
            raise ValueError("failed")
    assert current_observation() is None
    assert observation.samples[0]["ok"] is False
    with observe_run(user_id="next-owner", session_id=None) as next_observation:
        assert next_observation.samples == []
        assert next_observation.trace_id != observation.trace_id


def test_parallel_requests_do_not_share_trace_or_timing_samples():
    barrier = Barrier(2)

    def run(owner):
        with observe_run(user_id=owner, session_id="same-session") as observation:
            with measure_stage(owner):
                barrier.wait(timeout=5)
            return observation

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = list(executor.map(run, ["first", "second"]))
    assert first.trace_id != second.trace_id
    assert [item["stage"] for item in first.samples] == ["first"]
    assert [item["stage"] for item in second.samples] == ["second"]
    assert all(event.user_id == "first" for event in first.events)
    assert all(event.user_id == "second" for event in second.events)


def test_uncertain_trace_commit_is_not_inserted_twice(api_session_factory, monkeypatch):
    from sqlalchemy import func, select
    from app.db.models import AgentTraceEventRecord
    from app.services import agent_trace

    original = agent_trace.record_trace_events

    def lost_acknowledgement(events, **kwargs):
        original(events, **kwargs)
        raise RuntimeError("commit acknowledgement lost")

    with observe_run(user_id="owner", session_id=None) as observation, api_session_factory() as db:
        observation.start()
        observation.finish(outcome="success")
        monkeypatch.setattr(agent_trace, "record_trace_events", lost_acknowledgement)
        with pytest.raises(RuntimeError):
            observation.flush(db=db)
        db.rollback()
        observation.flush(db=db)
        observation.emit("error", error_code="LATE_EVENT")
        assert observation.persistence_status == "saved"
        assert db.scalar(select(func.count()).select_from(AgentTraceEventRecord)) == 2
        assert len(observation.events) == 2


def test_rolled_back_creation_does_not_bind_a_nonexistent_task(api_session_factory, monkeypatch):
    from app.db.models import User
    from app.schemas import MissionTaskCreateRequest
    from app.services.mission_task_management import create_mission_task

    with api_session_factory() as db:
        user = User(id="owner", username="owner", password_hash="UNUSABLE_PASSWORD")
        db.add(user)
        db.commit()
        with observe_run(user_id="owner", session_id=None) as observation:
            observation.start()
            with monkeypatch.context() as patcher:
                patcher.setattr(db, "commit", lambda: (_ for _ in ()).throw(RuntimeError("before commit")))
                with pytest.raises(RuntimeError):
                    create_mission_task(db=db, current_user=user, payload=MissionTaskCreateRequest(title="Rolled back"))
            db.rollback()
            assert observation.task_id is None
            observation.finish(outcome="failed", error_code="CREATE_FAILED")
            observation.flush(db=db)
            assert observation.persistence_status == "saved"


def test_context_metadata_is_sanitized_and_run_identity_is_authoritative():
    from app.services.run_observability import trace_context

    with observe_run(user_id="owner", session_id="session") as observation:
        with trace_context(api_key="private-credential", location="X" * 500):
            observation.emit("state_update", metadata={"schema_version": 99, "entrypoint": "forged"})
        metadata = observation.events[0].metadata
        assert metadata["api_key"] == "[REDACTED]"
        assert len(metadata["location"]) < 500
        assert metadata["schema_version"] == 1
        assert metadata["entrypoint"] == "/agent/query"
