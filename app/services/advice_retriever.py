import json
import os
import pickle
from functools import lru_cache
from contextlib import nullcontext
from app.services.run_observability import timed_stage, trace_summary
from pathlib import Path

from app.services import rag_bge, rag_e1_plus, rag_ef1b, rag_evidence, rag_llm_review
from app.schemas.advice import (
    AdviceRetrievalContext,
    AdviceSuggestion,
    KnowledgeAccessContext,
    KnowledgeAdviceLibrary,
    KnowledgeBusinessContext,
    KnowledgeRetrievalRequest,
    KnowledgeRetrievalResponse,
    KnowledgeType,
)
from app.schemas.warning import normalize_warning_level
from app.services.knowledge_retrievers import (
    KnowledgeRetriever,
    build_knowledge_retrieval_query,
    create_default_knowledge_retriever,
)
from app.services.knowledge_reranker import assess_candidate_relevance
from app.services.rag_context_mapper import risk_tags_for_terms
from app.services.vector_knowledge_store import (
    document_rejection_reasons,
    get_default_knowledge_path,
    is_document_visible,
)
from app.services.rag_fallback import (
    build_rag_fallback_message,
    evaluate_rag_confidence,
    rewrite_rag_query,
)


DEFAULT_KNOWLEDGE_PATH = Path(os.getenv("ADVICE_KNOWLEDGE_PATH", "data/knowledge/advice_rules.json"))
PRIORITY_SCORE = {"high": 3, "medium": 2, "low": 1}
DECISION_SCOPE_MAP = {
    "适飞": "allow",
    "慎飞": "caution",
    "禁飞": "reject",
}
GENERIC_RISK_TAGS = {"weather_warning", "severe_weather", "cloudy_or_light_rain"}


def load_advice_library(path: str | None = None) -> KnowledgeAdviceLibrary:
    from app.services.knowledge_index_versions import pinned_default_source

    knowledge_path = Path(path) if path else pinned_default_source() or get_default_knowledge_path()
    return _load_advice_library(str(knowledge_path.resolve()))


@lru_cache(maxsize=8)
def _load_advice_library(path: str) -> KnowledgeAdviceLibrary:
    knowledge_path = Path(path)
    payload = json.loads(knowledge_path.read_text(encoding="utf-8-sig"))
    return KnowledgeAdviceLibrary.model_validate(payload)


load_advice_library.cache_clear = _load_advice_library.cache_clear


def infer_risk_tags(risk_reasons: list[str]) -> list[str]:
    text = "\n".join(risk_reasons).strip()
    if not text:
        return []
    # Keep dictionary initialization off the structured path and out of BM25.
    import jieba

    return risk_tags_for_terms(set(jieba.cut(text)))


def merge_risk_tags(*tag_groups: list[str]) -> list[str]:
    merged: list[str] = []
    for tags in tag_groups:
        for tag in tags:
            normalized = str(tag).strip()
            if normalized and normalized not in merged:
                merged.append(normalized)
    return merged


def _resolve_risk_tags(
    tags: list[str], events: list[str], reasons: list[str], decision: str | None,
) -> list[str]:
    structured = merge_risk_tags(tags, risk_tags_for_terms({event.strip() for event in events}))
    if {"precipitation", "precipitation_probability"}.intersection(structured):
        structured = merge_risk_tags(structured, ["rainfall"])
    # A suitable window also carries a summary such as “窗口内小时结果均为适飞”.
    if decision in {"适飞", "allow"} or set(structured) - GENERIC_RISK_TAGS:
        return structured
    if not any(reason.strip() for reason in reasons):
        return structured
    return merge_risk_tags(structured, infer_risk_tags(reasons))


def retrieve_advice(
    context: AdviceRetrievalContext, *, path: str | None = None,
    library: KnowledgeAdviceLibrary | None = None,
    document_versions: dict[str, str] | None = None,
    business_context: KnowledgeBusinessContext | None = None, access_context: KnowledgeAccessContext | None = None,
) -> list[AdviceSuggestion]:
    if not (context.overall_decision or context.risk_tags or context.warning_types or context.warning_levels):
        return []
    supplied_library = library is not None
    if not supplied_library:
        library = load_advice_library(path)
    decision_scope = DECISION_SCOPE_MAP.get(context.overall_decision or "")
    candidates: list[tuple[int, AdviceSuggestion]] = []
    business_context = business_context or KnowledgeBusinessContext(
        scene="evaluate",
        task_type=context.task_type, risk_tags=context.risk_tags, overall_decision=context.overall_decision,
        warning_types=context.warning_types,
        warning_levels=context.warning_levels,
    )

    for item in library.items:
        if item.knowledge_type == KnowledgeType.POLICY_HINT:
            continue
        metadata = item.model_dump(mode="json")
        if not is_document_visible(metadata, access_context) or document_rejection_reasons(metadata, business_context):
            continue

        matched_by: list[str] = []
        score = 0

        if item.task_type and "all" not in item.task_type and context.task_type not in item.task_type:
            continue
        if item.task_type:
            score += 1
            matched_by.append("task_type")

        if decision_scope:
            if item.decision_scope and decision_scope in item.decision_scope:
                score += 3
                matched_by.append("decision_scope")
            elif item.decision_scope:
                continue

        if context.risk_tags:
            overlap_risk = sorted(set(item.risk_type) & set(context.risk_tags))
            if overlap_risk:
                score += 3
                matched_by.append(f"risk_type:{','.join(overlap_risk)}")

        if context.warning_types:
            overlap_warning = sorted(set(item.warning_type) & set(context.warning_types))
            if overlap_warning:
                score += 2
                matched_by.append(f"warning_type:{','.join(overlap_warning)}")

        if context.warning_levels:
            overlap_levels = sorted(set(item.warning_level) & set(context.warning_levels))
            if overlap_levels:
                score += 2
                matched_by.append(f"warning_level:{','.join(overlap_levels)}")

        if not matched_by:
            continue

        score += PRIORITY_SCORE[item.priority.value]
        candidates.append(
            (
                score,
                AdviceSuggestion(
                    id=item.id,
                    title=item.title,
                    advice_text=item.advice_text,
                    priority=item.priority,
                    action_type=item.action_type,
                    source=item.source,
                    source_url=item.source_url,
                    matched_by=matched_by,
                ),
            )
        )

    candidates.sort(key=lambda item: (-item[0], item[1].title))
    from app.services.knowledge_runtime_control import filter_runtime_results
    from app.services.knowledge_index_versions import pinned_default_source

    version = library.version
    if not supplied_library:
        source = Path(path) if path else pinned_default_source() or get_default_knowledge_path()
        version = source.parent.name if source.parent.parent.name == "versions" else None
    suggestions = [item.model_copy(update={"index_version": (document_versions or {}).get(item.id, version)})
                   for _, item in candidates[: context.limit]]
    return filter_runtime_results(suggestions, access_context)


def build_advice_context(
    *,
    task_type: str,
    overall_decision: str | None,
    risk_reasons: list[str],
    warning_items: list[dict[str, object]] | None = None,
    limit: int = 5,
) -> AdviceRetrievalContext:
    warning_items = warning_items or []
    warning_types = sorted({str(item.get("event_type")) for item in warning_items if item.get("event_type")})
    warning_levels = sorted(
        {
            level
            for item in warning_items
            for level in [normalize_warning_level(str(item.get("warning_level")) if item.get("warning_level") else None)]
            if level
        }
    )
    return AdviceRetrievalContext(
        task_type=task_type,
        overall_decision=overall_decision,
        risk_tags=_resolve_risk_tags([], warning_types, risk_reasons, overall_decision),
        warning_types=warning_types,
        warning_levels=warning_levels,
        limit=limit,
    )


def _missing_context_fields(payload: KnowledgeRetrievalRequest) -> list[str]:
    return [field for field in payload.required_context_fields if field in {"city", "as_of"} and not getattr(payload, field)]


def skip_empty_retrieval(payload: KnowledgeRetrievalRequest) -> KnowledgeRetrievalResponse | None:
    """A location and task type alone don't justify any operational advice."""
    if (payload.query or "").strip() or (payload.overall_decision or "").strip() or _missing_context_fields(payload):
        return None
    if any(value.strip() for value in (*payload.risk_tags, *payload.risk_reasons)):
        return None
    if payload.warning_pairs is not None:
        if any((event or "").strip() or normalize_warning_level(level) for event, level in payload.warning_pairs):
            return None
    elif any(event.strip() for event in payload.warning_types or []) or any(
        normalize_warning_level(level) for level in payload.warning_levels or []
    ):
        return None
    return _record_retrieval(KnowledgeRetrievalResponse(
        context=AdviceRetrievalContext(task_type=payload.task_type, limit=payload.top_k),
        retrieval_status="skipped",
        retrieval_message="缺少决策、风险或预警信息，暂无对应的知识库建议。",
        retrieval_metadata={"reason_code": "missing_business_context", "attempts": [], "query_rewritten": False},
    ))


@timed_stage("knowledge")
def retrieve_knowledge_by_request(
    payload: KnowledgeRetrievalRequest,
    *,
    access_context: KnowledgeAccessContext | None = None,
    retriever: KnowledgeRetriever | None = None,
) -> KnowledgeRetrievalResponse:
    from app.services.knowledge_index_versions import pin_default_snapshot
    from app.services.knowledge_runtime_control import finalize_retrieval, read_control

    try:
        control = read_control()
        if control["paused"]:
            return _record_retrieval(finalize_retrieval(KnowledgeRetrievalResponse(
                context=AdviceRetrievalContext(task_type=payload.task_type),
            ), access_context))
        if skipped := skip_empty_retrieval(payload):
            return skipped
        from app.services import pg_knowledge

        if retriever is None and pg_knowledge.enabled(payload.query):
            retriever = pg_knowledge.PgRetriever(structured=not payload.query)
        with pin_default_snapshot() if retriever is None else nullcontext() as snapshot:
            response = _retrieve_knowledge_by_request(payload, access_context=access_context, retriever=retriever)
            if snapshot:
                response.retrieval_metadata["index_version"] = snapshot.version
            elif isinstance(retriever, pg_knowledge.PgRetriever):
                response.retrieval_metadata["index_version"] = retriever.version
            return _record_retrieval(finalize_retrieval(response, access_context))
    except (OSError, ValueError, TypeError, RuntimeError, EOFError, IndexError, pickle.UnpicklingError) as exc:
        return _record_retrieval(KnowledgeRetrievalResponse(
            context=AdviceRetrievalContext(task_type=payload.task_type),
            retrieval_status="error", retrieval_message="知识检索暂时不可用，请稍后重试。",
            retrieval_metadata={"reason_code": "retrieval_error", "error_type": type(exc).__name__},
        ))


def _record_retrieval(response: KnowledgeRetrievalResponse) -> KnowledgeRetrievalResponse:
    metadata = response.retrieval_metadata
    trace_summary("knowledge", retrieval_status=response.retrieval_status,
                  reason_code=metadata.get("reason_code"), retriever=metadata.get("retriever"),
                  index_version=metadata.get("index_version"),
                  attempts=[{key: value for key, value in attempt.items() if key not in {"query", "rejected_candidates"}}
                            for attempt in metadata.get("attempts", [])],
                  query_rewritten=bool(metadata.get("query_rewritten")),
                  result_count=len(response.snippets), evidence_ids=[item.id for item in response.snippets])
    return response


def _retrieve_knowledge_by_request(
    payload: KnowledgeRetrievalRequest,
    *,
    access_context: KnowledgeAccessContext | None = None,
    retriever: KnowledgeRetriever | None = None,
) -> KnowledgeRetrievalResponse:
    pairs = payload.warning_pairs
    if pairs is not None:
        pairs = [((event or "").strip() or None, normalize_warning_level(level)) for event, level in pairs]
        warning_types = [event for event, _ in pairs if event]
        warning_levels = [level for _, level in pairs if level]
    else:
        warning_types = payload.warning_types
        warning_levels = None if payload.warning_levels is None else [
            level for item in payload.warning_levels if (level := normalize_warning_level(item))
        ]
    context = AdviceRetrievalContext(
        task_type=payload.task_type,
        overall_decision=payload.overall_decision,
        risk_tags=_resolve_risk_tags(payload.risk_tags, warning_types or [], payload.risk_reasons, payload.overall_decision),
        warning_types=warning_types or [],
        warning_levels=warning_levels or [],
        limit=payload.top_k,
    )
    business_context = KnowledgeBusinessContext(
        scene=payload.scene,
        task_type=context.task_type,
        risk_tags=context.risk_tags,
        region=payload.region,
        province=payload.province,
        city=payload.city,
        as_of=payload.as_of,
        overall_decision=payload.overall_decision,
        warning_types=warning_types,
        warning_levels=warning_levels,
        warning_pairs=pairs,
    )
    advice: list[AdviceSuggestion] = []
    retrieval_metadata: dict[str, object] = {
        "query_rewritten": False, "attempts": [], "reason_code": None,
        "constraint_sources": payload.constraint_sources,
    }
    missing_fields = _missing_context_fields(payload)
    if missing_fields:
        retrieval_metadata.update(reason_code="clarification_required", missing_fields=missing_fields)
        return KnowledgeRetrievalResponse(
            context=context, retrieval_status="fallback", retrieval_metadata=retrieval_metadata,
            retrieval_message="请补充查询所需的地区或适用日期。",
        )
    ef1b = rag_ef1b.enabled()
    single_pass = bool(ef1b and payload.query and payload.query.strip() and rag_ef1b.single_pass_enabled())
    from app.services.pg_knowledge import PgRetriever
    managed = retriever is None or isinstance(retriever, PgRetriever)
    question_recall = bool(
        ef1b and managed and payload.query and payload.query.strip()
        and (single_pass or rag_ef1b.question_recall_enabled())
    )
    if question_recall:
        retrieval_metadata["question_recall"] = True
    e1_plus = ef1b or rag_e1_plus.enabled()
    question = payload.query
    if single_pass:
        retrieval_metadata["pipeline"] = "single_pass"
        question = " ".join(question.split())
    elif e1_plus:
        retrieval_metadata["pipeline"] = "ef1b" if ef1b else "e1_plus"
        if question:
            question = rag_e1_plus.normalize(question)
    query_text = build_knowledge_retrieval_query(
        task_type=context.task_type,
        overall_decision=context.overall_decision,
        risk_reasons=payload.risk_reasons,
        warning_types=context.warning_types,
        warning_levels=context.warning_levels,
        region=payload.region,
        province=payload.province,
        city=payload.city,
        query=question,
    )
    try:
        active_retriever = retriever or (
            rag_ef1b.create_retriever(question_recall=question_recall) if ef1b else
            rag_bge.create_bge_retriever() if e1_plus else create_default_knowledge_retriever()
        )
        retrieval_metadata["retriever"] = active_retriever.name
        if single_pass and managed:
            # Only add structured context to the lexical query, without rewriting user intent.
            terms = [*payload.risk_reasons, *context.warning_types, *context.warning_levels]
            extra = list(dict.fromkeys(t for t in terms if t and t not in query_text))
            if extra:
                active_retriever.bm25_query = " ".join([query_text, *extra])
                retrieval_metadata["bm25_expanded"] = True
        if not payload.query and not isinstance(active_retriever, PgRetriever):
            advice = retrieve_advice(context, business_context=business_context, access_context=access_context)
        candidate_limit = max(10, payload.top_k * 3)
        retrieval_metadata["candidate_limit"] = candidate_limit
        pools = []
        for attempt in ((1,) if single_pass else (1, 2)):
            business_context.rejection_counts.clear()
            business_context.rejected_candidates.clear()
            snippets = active_retriever.retrieve(
                query_text, top_k=candidate_limit, access_context=access_context, business_context=business_context,
            )
            if not payload.query and isinstance(active_retriever, PgRetriever):
                advice = retrieve_advice(context, business_context=business_context, access_context=access_context,
                                         library=active_retriever.library,
                                         document_versions=active_retriever.document_versions)
            from app.services.knowledge_runtime_control import filter_runtime_results

            snippets = filter_runtime_results(snippets, access_context)
            if single_pass:
                # Both stores already applied visibility and applicability before scoring.
                hints = active_retriever.matched_questions if isinstance(active_retriever, PgRetriever) else None
                if hints:
                    snippets = rag_ef1b.rerank_bodies(question, snippets, matched_questions=hints)
                else:
                    snippets = rag_ef1b.rerank_bodies(question, snippets)
            decision = evaluate_rag_confidence(snippets)
            accepted = []
            rejections = list(business_context.rejected_candidates)
            for snippet in snippets:
                if not is_document_visible(snippet.metadata, access_context):
                    continue
                reasons = document_rejection_reasons(snippet.metadata, business_context, document_id=snippet.id)
                if not evaluate_rag_confidence([snippet]).is_confident:
                    reasons.append("low_score")
                if reasons:
                    rejections.append({"id": str(snippet.metadata.get("chunk_id") or snippet.id), "reasons": reasons})
                else:
                    accepted.append(snippet)
            review_status = "not_needed"
            if question and not single_pass:
                if e1_plus:
                    # Save only candidates that passed applicability, access and confidence checks.
                    pools.append(accepted)
                    accepted, irrelevant, review_status = assess_candidate_relevance(
                        question, accepted, business_context, allow_llm=False,
                    )
                    if not accepted and attempt == 2:
                        scorer = active_retriever.embedding_store.score_candidates if ef1b and retriever is None else None
                        accepted, pool = rag_e1_plus.supplement(
                            question, pools, access_context, score_candidates=scorer,
                        )
                        retrieval_metadata["rerank_pool"] = pool
                else:
                    accepted, irrelevant, review_status = assess_candidate_relevance(question, accepted, business_context)
                rejections.extend(irrelevant)
            reason = "accepted" if accepted else "no_candidates"
            status = "success" if accepted else decision.status
            if snippets and not accepted and decision.is_confident:
                reason, status = "insufficient_relevance", "no_answer"
            elif snippets and not decision.is_confident:
                reason = "low_confidence"
            # Preserve the legacy response when disabled. In E1+ rejected siblings
            # do not invalidate an accepted lexical match or a recovered result.
            elif business_context.rejection_counts and not (e1_plus and accepted):
                reason = "no_applicable_knowledge"
            retrieval_metadata["reason_code"] = reason
            retrieval_metadata["attempts"].append({
                "attempt": attempt, "query": query_text, "status": status, "reason": reason,
                "top_score": decision.top_score, "result_count": len(accepted), "threshold": decision.threshold,
                "candidate_count": len(snippets), "rejected_candidates": rejections,
                "filter_counts": dict(business_context.rejection_counts), "llm_review_status": review_status,
            })
            if accepted:
                selected = accepted[:payload.top_k]
                if e1_plus and not single_pass and payload.query:
                    selected, evidence = rag_e1_plus.check_evidence(payload.query, selected)
                    retrieval_metadata["evidence_check"] = evidence
                    if not selected:
                        retrieval_metadata["reason_code"] = "insufficient_numeric_evidence"
                        return KnowledgeRetrievalResponse(
                            context=context, retrieval_status="fallback", retrieval_metadata=retrieval_metadata,
                            retrieval_message="当前知识库没有找到能支持所问数值的依据，请补充具体指标或查询条件。",
                        )
                if payload.query and payload.query.strip() and rag_llm_review.enabled():
                    selected, verdict = rag_llm_review.review(payload.query, selected)
                    retrieval_metadata["llm_evidence_status"] = verdict
                    if not selected:
                        rejected = verdict in {"insufficient", "uncertain"}
                        retrieval_metadata["reason_code"] = (
                            "insufficient_llm_evidence" if rejected else "llm_evidence_error"
                        )
                        return KnowledgeRetrievalResponse(
                            context=context, retrieval_status="fallback" if rejected else "error",
                            retrieval_metadata=retrieval_metadata,
                            retrieval_message=(
                                "当前知识库没有足够依据回答该问题，请补充具体对象或条件。"
                                if rejected else "知识证据校验暂时不可用，请稍后重试。"
                            ),
                        )
                if question_recall or single_pass:
                    selected = [
                        s.model_copy(update={"content": rag_evidence.passage_body(s.content).strip()})
                        for s in selected
                    ]
                return KnowledgeRetrievalResponse(
                    context=context, advice=advice,
                    snippets=_mark_rag_attempt(selected, attempt=attempt, query_rewritten=attempt == 2),
                    retrieval_status="success" if attempt == 1 else "rewritten_success",
                    retrieval_metadata=retrieval_metadata,
                )
            if attempt == 1 and not single_pass:
                query_text = rewrite_rag_query(
                    query_text, business_context=business_context, risk_reasons=payload.risk_reasons,
                    warning_types=context.warning_types, warning_levels=context.warning_levels,
                )
                retrieval_metadata.update(query_rewritten=True, rewrite_query=query_text)
    except rag_bge.BgeUnavailable as exc:
        retrieval_metadata.update(reason_code="bge_unavailable", stage=str(exc), error_type=type(exc.__cause__).__name__)
        return KnowledgeRetrievalResponse(
            context=context, advice=advice, retrieval_status="error", retrieval_metadata=retrieval_metadata,
            retrieval_message="本地知识检索模型暂时不可用，请联系管理员检查模型与依赖。",
        )
    except (OSError, ValueError, TypeError, RuntimeError, EOFError, IndexError, pickle.UnpicklingError) as exc:
        retrieval_metadata.update(reason_code="retrieval_error", error_type=type(exc).__name__)
        return KnowledgeRetrievalResponse(
            context=context, advice=advice, retrieval_status="error", retrieval_metadata=retrieval_metadata,
            retrieval_message="知识检索暂时不可用，请稍后重试。",
        )
    return KnowledgeRetrievalResponse(
        context=context,
        snippets=[],
        advice=advice,
        retrieval_status="fallback",
        retrieval_message=(build_rag_fallback_message(decision) if retrieval_metadata["reason_code"] == "low_confidence"
                           else "当前知识库没有找到足以回答本次问题的适用依据，请补充具体对象或查询条件。"),
        retrieval_metadata=retrieval_metadata,
    )


def _mark_rag_attempt(
    snippets: list,
    *,
    attempt: int,
    query_rewritten: bool,
) -> list:
    return [
        snippet.model_copy(
            update={
                "metadata": {
                    **snippet.metadata,
                    "rag_attempt": attempt,
                    "query_rewritten": query_rewritten,
                }
            }
        )
        for snippet in snippets
    ]
