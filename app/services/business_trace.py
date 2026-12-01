"""Trace adapter for authenticated, structured task HTTP operations."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

from fastapi import Response
from sqlalchemy.orm import Session

from app.services.run_observability import RunObservation, current_observation, observe_run

logger = logging.getLogger(__name__)
Result = TypeVar("Result")


@contextmanager
def business_trace(*, user_id: str, operation: str, db: Session, response: Response,
                   payload: Any = None) -> Iterator[RunObservation]:
    if current_observation() is not None:
        yield current_observation()
        return
    with observe_run(user_id=user_id, session_id=None, entrypoint=operation) as observation:
        headers = {"X-Trace-Id": observation.trace_id}
        observation.start(input_payload=payload)
        observation.emit("tool_call", tool_name=operation, input_payload=payload)
        failure = None
        try:
            yield observation
        except Exception as exc:
            failure = exc
            db.rollback()
            reason = exc.__cause__ or exc
            code = getattr(exc, "error_code", getattr(reason, "error_code", type(reason).__name__))
            observation.emit("tool_result", tool_name=operation, error_code=code,
                             output_payload={"success": False}, metadata={"http_status": getattr(exc, "status_code", None)})
            observation.finish(outcome="failed", error_code=code, metadata={
                "http_status": getattr(exc, "status_code", None),
                "detail": getattr(exc, "detail", type(reason).__name__),
            })
            raise
        else:
            if not any(event.event_type == "tool_result" and event.tool_name == operation for event in observation.events):
                observation.emit("tool_result", tool_name=operation, output_payload={"success": True})
            observation.finish(outcome="success")
        finally:
            try:
                observation.flush(db=db)
            except Exception:
                db.rollback()
                logger.exception("Could not save task operation Trace", extra={"trace_id": observation.trace_id})
            headers["X-Trace-Persistence"] = observation.persistence_status
            response.headers.update(headers)
            if failure is not None:
                # Preserve trace discovery on translated HTTP failures too.
                failure.trace_headers = headers
                if hasattr(failure, "headers"):
                    failure.headers = {**(failure.headers or {}), **headers}


def business_result(result: Result) -> Result:
    observation = current_observation()
    if observation:
        observation.emit("tool_result", tool_name=observation.entrypoint, output_payload=result)
    return result
