"""Docker acceptance against disposable ParadeDB and real BGE. Offline unless explicitly enabled."""
import os
import json
from time import perf_counter
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text


pytestmark = pytest.mark.skipif(os.getenv("PG_AGENT_LIVE") != "1", reason="opt-in real services")


def test_pg_agent_live(monkeypatch):
    from scripts.import_knowledge_json import import_knowledge_json
    from app.db.session import SessionLocal, engine
    from app.services import advice_retriever, knowledge_index_versions, pg_knowledge
    from app.utils.timezone import now_in_app_timezone
    from main import app

    assert engine.url.database == "rag_index_test" and engine.url.host.startswith("rag-test-")
    assert pg_knowledge.backend() == "parade"
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT to_regclass('public.knowledge_documents')")) is None
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
    import_knowledge_json()
    if os.getenv("PG_AGENT_EXTERNAL") != "1":
        assert not os.getenv("DEEPSEEK_API_KEY") and not os.getenv("QWEATHER_API_KEY")
        start = now_in_app_timezone().replace(minute=0, second=0, microsecond=0)

        from app.services.weather import QWeatherService

        class Forecast(QWeatherService):
            def __init__(self):
                pass

            def lookup_location_payload(self, location, number=1):
                return {"code": "200", "location": [{"id": location, "name": location,
                        "lat": "22.54", "lon": "114.05"}]}

            def get_hourly_weather_payload(self, location_id, hours="72h"):
                return {"code": "200", "updateTime": start.isoformat(), "hourly": [
                    {"fxTime": (start + timedelta(hours=i)).isoformat(), "temp": "20", "text": "晴",
                     "windSpeed": speed, "windScale": scale,
                     "humidity": "50", "precip": "0", "pop": "0"}
                    for i in range(121)]}

            def get_weather_warning_payload(self, latitude, longitude):
                return {"metadata": {"zeroResult": True}, "alerts": []}

            def close(self):
                pass

        monkeypatch.setattr("app.services.cruise_evaluator.QWeatherService", Forecast)
        monkeypatch.setattr("app.services.recommendation_executor.QWeatherService", Forecast)
    with SessionLocal.begin() as db:
        stats = pg_knowledge.rebuild(db)
    print(stats, flush=True)
    calls = []
    record = advice_retriever._record_retrieval

    def observe(result):
        meta = result.retrieval_metadata
        print("retrieval", meta.get("reason_code"), [(a.get("query"), a.get("top_score"),
              a.get("filter_counts")) for a in meta.get("attempts", [])], flush=True)
        calls.append((meta.get("retriever"), meta.get("index_version"), result.retrieval_status,
                      meta.get("llm_evidence_status"), [s.id for s in result.snippets],
                      [s.id for s in result.advice]))
        return record(result)

    def reject_file(*args, **kwargs):
        pytest.fail("unexpected file knowledge retrieval")

    monkeypatch.setattr(knowledge_index_versions, "pin_default_snapshot", reject_file)
    monkeypatch.setattr(advice_retriever, "load_advice_library", reject_file)
    monkeypatch.setattr(advice_retriever, "_record_retrieval", observe)
    day = (now_in_app_timezone() + timedelta(days=1)).strftime("%Y年%m月%d日")
    cases = [
        ("policy", "深圳无人机作业报备政策有哪些注意事项？", "knowledge"),
        ("follow", "本地报备政策", None),
        ("follow", "深圳", "knowledge"),
        ("full", "本地无人机作业报备政策有哪些注意事项？", None),
        ("full", "深圳", "knowledge"),
        ("risk", f"深圳{day}14:00到16:00无人机巡检", "evaluate"),
        ("wind", f"深圳{day}14:00到16:00无人机巡检", "evaluate"),
        ("reject", f"深圳{day}14:00到16:00无人机巡检", "evaluate"),
        ("window", f"推荐广州{day}14:00到18:00的巡检窗口，至少连续2小时，只要适飞", "recommend"),
        ("compare", f"对比深圳和广州{day}14:00到16:00哪个地点更适合无人机巡检？", "compare"),
    ]
    errors = []
    external = os.getenv("PG_AGENT_EXTERNAL") == "1"
    traffic = []
    if external:
        import httpx
        send = httpx.Client.send

        def observe_http(client, request, **kwargs):
            host = request.url.host
            if host != "api.deepseek.com" and not host.endswith(".qweatherapi.com"):
                return send(client, request, **kwargs)
            service = ("deepseek" if host == "api.deepseek.com" else
                       "hourly" if "/weather/" in request.url.path else
                       "geo" if "lookup" in request.url.path else "warning")
            event = {"service": service}
            traffic.append(event)
            try:
                res = send(client, request, **kwargs)
            except httpx.HTTPError as exc:
                event["error"] = type(exc).__name__
                raise
            event["status"] = res.status_code
            if res.is_success:
                body = res.json()
                if service == "deepseek":
                    event.update(model=body.get("model"), received=bool(body["choices"][0]["message"]["content"]))
                else:
                    event.update(code=body.get("code"), updated=body.get("updateTime"),
                                 hours=len(body.get("hourly", [])), alerts=len(body.get("alerts", [])))
            return res

        monkeypatch.setattr(httpx.Client, "send", observe_http)
        cases = [(sid, query, intent) for sid, query, intent in cases if sid not in {"wind", "reject"}]
        cases.extend([("morning", f"广州{day}09:00到11:00无人机巡检", "evaluate"),
                      ("survey", f"深圳{day}10:00到12:00无人机测绘", "evaluate")])
        if os.getenv("PG_AGENT_CONTROLS") == "1":
            cases = [
                ("airspace", "在深圳执行无人机任务前，应核查哪些空域和区域？", "knowledge"),
                ("storm", "知识库：出现雷暴或强对流风险时，应怎样调整原定的无人机任务窗口？", "knowledge"),
                ("clarify", f"{day}14:00到16:00适合做无人机巡检吗？", None),
                ("clarify", "地点是深圳，其他条件不变", "evaluate"),
            ]
    dialogue = external and os.getenv("PG_DIALOGUE_TEST") == "1"
    if dialogue:
        from app.agent import tools
        recorded = []
        original = tools.retrieve_knowledge_by_request
        def capture(request, **kwargs):
            recorded.append((request.query, request.city))
            return original(request, **kwargs)
        monkeypatch.setattr(tools, "retrieve_knowledge_by_request", capture)
        flight_requests = []
        evaluate = tools.evaluate_cruise_request_with_artifacts

        def capture_flight(request):
            flight_requests.append(request.location)
            return evaluate(request)

        monkeypatch.setattr(tools, "evaluate_cruise_request_with_artifacts", capture_flight)
        cases = [
            ("short", "本地报备政策", None), ("short", "深圳", "knowledge"),
            ("full", "本地无人机作业报备政策有哪些注意事项？", None),
            ("full", "深圳", "knowledge"), ("full", "广州呢？", "knowledge"),
            ("mixed", "明天14:00到16:00适合做无人机巡检吗？", None),
            ("mixed", "本地报备政策", None), ("mixed", "深圳", "knowledge"),
            ("mixed", "飞行地点填广州", "evaluate"),
        ]
    with TestClient(app, raise_server_exceptions=False) as client:
        credentials = dict(username="pg_smoke", password=uuid4().hex)
        assert client.post("/auth/register", json=credentials).status_code == 201
        token = client.post("/auth/login", json=credentials).json()["access_token"]
        headers = {"Authorization": "Bearer " + token}
        for sid, query, intent in cases:
            if dialogue:
                recorded.clear()
            speed, scale = {"wind": ("18", "3"), "reject": ("60", "7-8")}.get(sid, ("5", "1-2"))
            calls.clear()
            traffic.clear()
            started = perf_counter()
            response = client.post("/agent/query", json=dict(query=query, session_id=sid),
                                   headers=headers)
            data = response.json() if response.status_code == 200 else {}
            status = (data.get("agent_runtime") or {}).get("status")
            result = data.get("result") or {}
            if external:
                composed = data.get("composed") or {}
                print("LIVE", json.dumps(dict(sid=sid, query=query, http=response.status_code,
                    intent=data.get("intent"), parser=data.get("parser_source"), status=status,
                    decision=composed.get("overall_decision"), windows=len(composed.get("recommended_windows") or []),
                    tools=list(result.get("tool_results", {})), trace=data.get("trace_id"), calls=calls,
                    traffic=traffic, seconds=round(perf_counter()-started, 2)), ensure_ascii=False), flush=True)
            if not data.get("trace_id"):
                errors.append((sid, "missing trace"))
                continue
            trace = client.get(f"/agent/traces/{data['trace_id']}", headers=headers)
            assert trace.status_code == 200
            tools = list(result.get("tool_results", {}))
            assert not tools or any(e["event_type"] == "tool_call" for e in trace.json()["events"])
            print("tools", tools, flush=True)
            print(sid, response.status_code, data.get("intent"), status, data.get("parser_source"),
                  (data.get("fallback") or {}).get("error_code"), calls, flush=True)
            if intent is None:
                ok = status == "needs_clarification" and not calls
            else:
                ok = data.get("intent") == intent and data.get("success") and bool(calls) and all(
                    c[0] == "pg_hybrid" and c[1] == stats["generation"] and c[2] != "error" for c in calls)
                if dialogue and intent == "knowledge":
                    print("KNOWLEDGE_REQUEST", recorded, "success", data.get("success"), "calls", calls)
                    city = "广州" if query == "广州呢？" else "深圳"
                    topic = "本地无人机作业报备政策有哪些注意事项？" if sid == "full" else "本地报备政策"
                    assert recorded == [(topic, city)] and not flight_requests
                elif dialogue and intent == "evaluate":
                    print("FLIGHT_REQUEST", flight_requests, flush=True)
                    assert flight_requests == ["广州"] and not recorded
                    ok = (data.get("success") and data["parsed"].get("location") == "广州"
                          and data["parsed"].get("task_type") == "inspection" and "evaluate_flight_risk" in tools)
                elif sid == "follow" and calls and calls[-1][2] == "fallback":
                    # The original BGE also abstains at 0.109566 for this short follow-up.
                    meta = result["tool_results"]["query_knowledge_snippets"]["data"]["retrieval_metadata"]
                    ok = ok and meta["reason_code"] == "low_confidence" and not calls[-1][4] and not calls[-1][5]
                elif intent == "knowledge":
                    expected_id = ("advice-thunderstorm-delay-001" if sid == "storm"
                                   else "policy-shenzhen-airspace-check-001")
                    ok = ok and expected_id in calls[-1][4]
                elif sid in {"risk", "reject"} and os.getenv("PG_AGENT_EXTERNAL") != "1":
                    expected = "适飞" if sid == "risk" else "禁飞"
                    ok = ok and data["composed"]["overall_decision"] == expected and not calls[-1][5]
                elif sid in {"window", "compare", "wind"} and os.getenv("PG_AGENT_EXTERNAL") != "1":
                    details = (data.get("composed") or {}).get("details") or {}
                    print(sid, details.get("request", {}).get("location"), (data.get("composed") or {}).get("overall_decision"))
                    expected_id = {"window": "advice-recommend-window-001", "compare": "advice-compare-topk-002",
                                   "wind": "advice-high-wind-reduce-risk-001"}[sid]
                    ok = ok and [s["id"] for s in details["knowledge_snippets"]] == [expected_id]
                    ok = ok and [s["id"] for s in details["advice"]] == [expected_id]
                    ok = ok and details["advice"][0]["index_version"] == stats["generation"]
            if external:
                ok = ok and any(t.get("received") for t in traffic)
                if intent in {"evaluate", "recommend", "compare"}:
                    ok = ok and any(t.get("hours") and t.get("updated") for t in traffic)
            if dialogue and intent is None:
                expected_field = "location" if query.startswith("明天") else "city"
                ok = ok and not tools and expected_field in (data.get("semantic_validation") or {}).get("missing_fields", [])
            if not ok:
                errors.append((sid, intent))
    assert not errors, errors
