"""Optional LangSmith SDK transport. Only finished, sanitized trees enter the queue."""
import logging
import os
import re
from queue import Full, Queue
from threading import Event, Lock, Thread
from uuid import UUID

logger = logging.getLogger(__name__)
_ENDPOINTS = {f"https://{region}api.smith.langchain.com"
              for region in ("", "eu.", "apac.", "aws.", "azure.")}
_warned: set[str] = set()
_lock = Lock()


def warn_once(reason: str) -> None:
    # SDK and HTTP exception text can include response bodies or credentials.
    with _lock:
        if reason in _warned:
            return
        _warned.add(reason)
    logger.warning("LangSmith development tracing skipped (%s)", reason)


class DevelopmentSink:
    """Resolve an existing external agent. Never create a project on a typo."""

    def __init__(self):
        self.client = None
        self.session_id = None

    def _connect(self):
        from langsmith import Client
        from urllib3.util.retry import Retry

        endpoint = (os.getenv("LANGSMITH_ENDPOINT") or "https://api.smith.langchain.com").strip().rstrip("/")
        key = os.environ["LANGSMITH_API_KEY"].strip()
        workspace = os.getenv("LANGSMITH_WORKSPACE_ID", "").strip()
        agent = os.getenv("LANGSMITH_AGENT_ID", "drone-low-altitude-agent")
        if endpoint not in _ENDPOINTS or not key or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", agent):
            raise ValueError("Invalid development configuration")
        client = Client(api_url=endpoint + "/api/v1", api_key=key,
                        workspace_id=str(UUID(workspace)) if workspace else None,
                        auto_batch_tracing=False, omit_traced_runtime_info=True,
                        timeout_ms=(3000, 6000), retry_config=Retry(total=0))
        try:
            response = client.request_with_retries("GET", f"/agents/{agent}", allow_redirects=False)
            if response.status_code != 200:
                raise ValueError("Agent lookup failed")
            environment = next(item for item in response.json()["environments"]
                               if item["environment"] == "DEVELOPMENT" and not item.get("disabled"))
            self.session_id = str(UUID(environment["tracer_session_id"]))
        except Exception:
            client.close()
            raise
        self.client = client

    def send(self, runs: list[dict]) -> None:
        if self.client is None:
            self._connect()
        # Use the SDK's low-level request interface to control the exact wire payload.
        # Do not let decorators serialize arguments, exceptions or process metadata.
        payload = {"post": [dict(run, session_id=self.session_id) for run in runs], "patch": []}
        response = self.client.request_with_retries(
            "POST", "/runs/batch", json=payload, allow_redirects=False, stop_after_attempt=1,
        )
        if not 200 <= response.status_code < 300:
            raise ValueError("Batch was not accepted")


class Dispatcher:
    def __init__(self):
        self.queue = Queue(maxsize=64)
        self.worker = None
        self.sink = DevelopmentSink()
        self.lock = Lock()

    def submit(self, runs: list[dict]) -> None:
        with self.lock:
            if self.worker is None or not self.worker.is_alive():
                self.worker = Thread(target=self._run, name="langsmith-development", daemon=True)
                self.worker.start()
        try:
            self.queue.put_nowait(runs)
        except Full:
            warn_once("queue full")

    def _run(self):
        while True:
            item = self.queue.get()
            try:
                if isinstance(item, Event):
                    item.set()
                else:
                    self.sink.send(item)
            except ImportError:
                warn_once("optional SDK unavailable")
            except (KeyError, ValueError, StopIteration):
                warn_once("configuration or development environment unavailable")
            except Exception:
                warn_once("upload failed")
            finally:
                self.queue.task_done()

    def drain(self, timeout: float = 2) -> bool:
        """Best effort on process shutdown only. Never wait from a request."""
        if self.worker is None:
            return True
        done = Event()
        try:
            self.queue.put_nowait(done)
        except Full:
            return False
        return done.wait(timeout)


dispatcher = Dispatcher()
