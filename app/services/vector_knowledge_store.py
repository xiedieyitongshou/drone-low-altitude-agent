import json
import os
import pickle
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from app.schemas.advice import (
    KnowledgeAccessContext,
    KnowledgeAdviceLibrary,
    KnowledgeAdviceItem,
    KnowledgeBusinessContext,
    KnowledgeReviewStatus,
    KnowledgeVisibility,
    RetrievedKnowledgeSnippet,
)
from app.utils.timezone import now_in_app_timezone


DEFAULT_INDEX_DIR = Path("data/knowledge/index")
DEFAULT_KNOWLEDGE_PATH = Path("data/knowledge/advice_rules.json")
DEFAULT_DB_KNOWLEDGE_PATH = DEFAULT_INDEX_DIR / "knowledge_documents_source.json"

# Published snapshots and imported seed rows may predate applicable_scenes.
# Explicit metadata (including an empty list) always takes precedence.
_LEGACY_SEED_SCENES = {
    "advice-recommend-window-001": ["recommend"],
    "advice-compare-topk-002": ["compare"],
}


def get_default_knowledge_path() -> Path:
    configured_path = os.getenv("KNOWLEDGE_SOURCE_PATH")
    if configured_path:
        return Path(configured_path)
    from app.services.knowledge_index_versions import published_admin_source

    published = published_admin_source(DEFAULT_DB_KNOWLEDGE_PATH.parent)
    if published is not None:
        return published
    if DEFAULT_DB_KNOWLEDGE_PATH.exists():
        return DEFAULT_DB_KNOWLEDGE_PATH
    configured_advice_path = os.getenv("ADVICE_KNOWLEDGE_PATH")
    if configured_advice_path:
        return Path(configured_advice_path)
    return DEFAULT_KNOWLEDGE_PATH


@dataclass
class IndexedKnowledgeDocument:
    id: str
    title: str
    content: str
    source: str | None
    source_url: str | None
    metadata: dict[str, object]


class LocalVectorKnowledgeStore:
    """Lightweight local vector index based on TF-IDF for Day 30."""

    index_kind = "tfidf"

    def __init__(self, *, knowledge_path: Path | None = None, index_dir: Path | None = None) -> None:
        self._default_location = knowledge_path is None and index_dir is None
        self._snapshot = None
        self.knowledge_path = knowledge_path or get_default_knowledge_path()
        self.index_dir = index_dir or DEFAULT_INDEX_DIR
        self.index_dir.mkdir(parents=True, exist_ok=True)
        self.vectorizer_path = self.index_dir / "tfidf_vectorizer.pkl"
        self.matrix_path = self.index_dir / "tfidf_matrix.pkl"
        self.metadata_path = self.index_dir / "documents.json"

    def build_index(self) -> int:
        from app.services.knowledge_index_versions import store_snapshot

        store = store_snapshot(self, force=True)
        return len(store._load_library().items)

    def _build_index(self) -> int:
        library = self._load_library()
        documents = build_indexed_documents(library)
        if not documents:
            with self.vectorizer_path.open("wb") as file:
                pickle.dump(None, file)
            with self.matrix_path.open("wb") as file:
                pickle.dump(None, file)
            self.metadata_path.write_text("[]", encoding="utf-8")
            return 0

        corpus = [doc.content for doc in documents]
        vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), lowercase=False)
        matrix = vectorizer.fit_transform(corpus)

        with self.vectorizer_path.open("wb") as file:
            pickle.dump(vectorizer, file)
        with self.matrix_path.open("wb") as file:
            pickle.dump(matrix, file)
        self.metadata_path.write_text(
            json.dumps([doc.__dict__ for doc in documents], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return len(documents)

    def retrieve(
        self,
        query_text: str,
        *,
        top_k: int = 5,
        access_context: KnowledgeAccessContext | None = None,
        business_context: KnowledgeBusinessContext | None = None,
    ) -> list[RetrievedKnowledgeSnippet]:
        from app.services.knowledge_index_versions import store_snapshot
        from app.services.knowledge_runtime_control import filter_runtime_results, store_retrieval_paused

        if store_retrieval_paused(self):
            return []
        store = store_snapshot(self)
        results = store._retrieve(query_text, top_k=top_k, access_context=access_context, business_context=business_context)
        results = [item.model_copy(update={"metadata": {**item.metadata, "index_version": store._snapshot.version}}) for item in results]
        return filter_runtime_results(results, access_context, root=store._snapshot.root)

    def _retrieve(self, query_text, *, top_k=5, access_context=None, business_context=None):
        from app.services.knowledge_runtime_control import document_allowed, read_control

        control = read_control(self._snapshot.root)
        self._ensure_index()
        documents = [IndexedKnowledgeDocument(**item) for item in json.loads(self.metadata_path.read_text(encoding="utf-8-sig"))]
        if not documents:
            return []
        with self.vectorizer_path.open("rb") as file:
            vectorizer: TfidfVectorizer = pickle.load(file)
        with self.matrix_path.open("rb") as file:
            matrix = pickle.load(file)
        if vectorizer is None or matrix is None:
            raise ValueError("Nonempty TF-IDF documents require an index")
        if matrix.shape[0] != len(documents) or matrix.shape[1] != len(vectorizer.vocabulary_):
            raise ValueError("TF-IDF index/document mismatch")

        query_vector = vectorizer.transform([query_text])
        scores = cosine_similarity(query_vector, matrix).flatten()
        ranked_indices = scores.argsort()[::-1]

        results: list[RetrievedKnowledgeSnippet] = []
        for index in ranked_indices:
            if len(results) >= top_k:
                break
            score = float(scores[index])
            if score <= 0:
                continue
            doc = documents[index]
            if not document_allowed(doc.id, access_context, control, self._snapshot.version):
                continue
            if not is_document_retrievable(doc.metadata, access_context, business_context, document_id=doc.id):
                continue
            results.append(
                RetrievedKnowledgeSnippet(
                    id=doc.id,
                    title=doc.title,
                    content=doc.content,
                    score=round(score, 6),
                    source=doc.source,
                    source_url=doc.source_url,
                    metadata=doc.metadata,
                )
            )
        return results

    def _ensure_index(self) -> None:
        if not self.vectorizer_path.exists() or not self.matrix_path.exists() or not self.metadata_path.exists():
            raise RuntimeError("知识索引版本不完整，请重新发布。")

    def _load_library(self) -> KnowledgeAdviceLibrary:
        payload = json.loads(self.knowledge_path.read_text(encoding="utf-8-sig"))
        return KnowledgeAdviceLibrary.model_validate(payload)


def is_document_visible(
    metadata: dict[str, object],
    access_context: KnowledgeAccessContext | None = None,
) -> bool:
    visibility = str(metadata.get("visibility") or KnowledgeVisibility.PUBLIC.value)
    if visibility == KnowledgeVisibility.PUBLIC.value:
        return True

    if access_context is None:
        return False

    if visibility == KnowledgeVisibility.TENANT.value:
        document_tenant_id = metadata.get("tenant_id")
        return bool(access_context.tenant_id) and document_tenant_id == access_context.tenant_id

    if visibility == KnowledgeVisibility.PRIVATE.value:
        document_user_id = metadata.get("user_id")
        return bool(access_context.user_id) and document_user_id == access_context.user_id

    return False


def is_document_applicable(
    metadata: dict[str, object],
    business_context: KnowledgeBusinessContext | None = None,
    *,
    today: date | None = None,
) -> bool:
    return not document_rejection_reasons(metadata, business_context, today=today)


def document_rejection_reasons(
    metadata: dict[str, object],
    business_context: KnowledgeBusinessContext | None = None,
    *,
    today: date | None = None,
    document_id: str | None = None,
) -> list[str]:
    reference_date = today or (business_context.as_of if business_context else None) or now_in_app_timezone().date()
    reasons: list[str] = []
    if metadata.get("review_status") != KnowledgeReviewStatus.APPROVED.value:
        reasons.append("not_approved")
    for key in ("effective_at", "expires_at"):
        value = metadata.get(key)
        if value in (None, ""):
            continue
        try:
            boundary = date.fromisoformat(str(value))
        except ValueError:
            reasons.append("invalid_validity_date")
            continue
        if key == "effective_at" and boundary > reference_date:
            reasons.append("not_yet_effective")
        if key == "expires_at" and boundary < reference_date:
            reasons.append("expired")

    business_context = business_context or KnowledgeBusinessContext()
    scenes = metadata.get("applicable_scenes")
    if scenes is None:
        key = metadata.get("knowledge_id") or metadata.get("id") or document_id
        scenes = _LEGACY_SEED_SCENES.get(str(key))
    if scenes and business_context.scene not in _to_string_list(scenes):
        reasons.append("scene_mismatch")
    if business_context.scene != "knowledge" and metadata.get("knowledge_type") not in ("risk_advice", "sop"):
        reasons.append("knowledge_type_mismatch")

    if not _matches_task_type(metadata.get("task_type"), business_context.task_type):
        reasons.append("task_type_mismatch")

    if not _matches_risk_tags(metadata.get("risk_type"), business_context.risk_tags):
        reasons.append("risk_mismatch")
    if metadata.get("risk_type") and not business_context.risk_tags and (
        business_context.overall_decision or business_context.scene != "knowledge"
    ):
        reasons.append("risk_not_present")
    decision = {"适飞": "allow", "慎飞": "caution", "谨慎飞行": "caution", "禁飞": "reject"}.get(
        business_context.overall_decision, business_context.overall_decision
    )
    scopes = _to_string_list(metadata.get("decision_scope"))
    if decision and scopes and decision not in scopes:
        reasons.append("decision_mismatch")
    types = set(_to_string_list(metadata.get("warning_type")))
    levels = set(_to_string_list(metadata.get("warning_level")))
    # Without a selected window or location only actual warnings can support
    # a scoped suggestion. Never assume a missing decision means all scopes.
    if not decision and business_context.scene in {"recommend", "compare"} and not (types or levels):
        if scopes or not metadata.get("risk_type"):
            reasons.append("missing_decision")
    if business_context.warning_pairs is not None:
        if (types or levels) and not any(
            (not types or event in types) and (not levels or level in levels)
            for event, level in business_context.warning_pairs
        ):
            reasons.append("warning_pair_mismatch")
    else:
        # Knowledge questions can constrain a topic or a level independently.
        check_types = business_context.scene != "knowledge" or business_context.warning_types is not None
        check_levels = business_context.scene != "knowledge" or business_context.warning_levels is not None
        if types and check_types and types.isdisjoint(business_context.warning_types or []):
            reasons.append("warning_type_mismatch")
        if levels and check_levels and levels.isdisjoint(business_context.warning_levels or []):
            reasons.append("warning_level_mismatch")

    if not _matches_region(
        region=metadata.get("region"),
        province=metadata.get("province"),
        city=metadata.get("city"),
        business_context=business_context,
    ):
        reasons.append("region_mismatch")

    return reasons


def is_document_retrievable(
    metadata: dict[str, object],
    access_context: KnowledgeAccessContext | None,
    business_context: KnowledgeBusinessContext | None,
    *,
    document_id: str,
) -> bool:
    visible = is_document_visible(metadata, access_context)
    reasons = document_rejection_reasons(metadata, business_context, document_id=document_id) if visible else ["access_denied"]
    if business_context is not None and reasons:
        for reason in reasons:
            business_context.rejection_counts[reason] = business_context.rejection_counts.get(reason, 0) + 1
        # Keep private document identifiers out of retrieval diagnostics.
        if visible:
            business_context.rejected_candidates.append({"id": document_id, "reasons": reasons})
    return not reasons


def _matches_task_type(value: object, task_type: str | None) -> bool:
    task_types = _to_string_list(value)
    if not task_types or "all" in task_types or not task_type:
        return True
    return task_type in task_types


def _matches_risk_tags(value: object, risk_tags: list[str]) -> bool:
    document_risk_tags = set(_to_string_list(value))
    if not document_risk_tags or not risk_tags:
        return True
    return bool(document_risk_tags & set(risk_tags))


def _matches_region(
    *,
    region: object,
    province: object,
    city: object,
    business_context: KnowledgeBusinessContext,
) -> bool:
    doc_region, doc_province, doc_city = map(_region_name, (region, province, city))
    local = _region_name(business_context.region)
    context_city = _region_name(business_context.city)
    context_province = _region_name(business_context.province)

    # A district name cannot override a known, different parent city.
    if doc_city and doc_city != (context_city or local):
        return False
    if doc_province and context_province and doc_province != context_province:
        return False
    if doc_province and not doc_city and doc_province != (context_province or local or context_city):
        return False
    if not doc_region or doc_region in (doc_city, doc_province):
        return True
    if doc_region in {local, context_city, context_province}:
        return True
    # Weather providers may omit the district suffix. Never compare a stripped
    # district name against an upper-level city (e.g. 朝阳区 vs 朝阳市).
    if not local or not context_city or local == context_city:
        return False
    return any(doc_region == local + suffix or local == doc_region + suffix for suffix in ("区", "县"))


def _region_name(value: object) -> str | None:
    name = str(value or "").strip()
    if not name or name == "全国":
        return None
    if len(name) > 2 and name.endswith(("省", "市")):
        return name[:-1]
    return name


def _to_string_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if item not in (None, "")]
    return [str(value)]


def build_retrieval_query(
    *,
    task_type: str,
    overall_decision: str | None,
    risk_reasons: list[str],
    warning_types: list[str],
    warning_levels: list[str],
    region: str | None = None,
    province: str | None = None,
    city: str | None = None,
) -> str:
    return "\n".join(
        [
            f"任务类型: {task_type}",
            f"总体结论: {overall_decision or ''}",
            f"风险原因: {' '.join(risk_reasons)}",
            f"预警类型: {' '.join(warning_types)}",
            f"预警等级: {' '.join(warning_levels)}",
            f"任务地区: {' '.join(value for value in [province, city, region] if value)}",
        ]
    )


def build_indexed_documents(library: KnowledgeAdviceLibrary) -> list[IndexedKnowledgeDocument]:
    return [_to_document(item) for item in library.items]


def _to_document(item: KnowledgeAdviceItem) -> IndexedKnowledgeDocument:
    metadata = {
        **({"applicable_scenes": item.applicable_scenes} if item.applicable_scenes is not None else {}),
        "category": item.category.value,
        "knowledge_type": item.knowledge_type.value,
        "risk_type": item.risk_type,
        "task_type": item.task_type,
        "warning_type": item.warning_type,
        "warning_level": item.warning_level,
        "decision_scope": item.decision_scope,
        "region": item.region,
        "province": item.province,
        "city": item.city,
        "visibility": item.visibility.value,
        "tenant_id": item.tenant_id,
        "user_id": item.user_id,
        "version": item.version,
        "effective_at": item.effective_at,
        "expires_at": item.expires_at,
        "review_status": item.review_status.value,
        "priority": item.priority.value,
        "action_type": item.action_type.value if item.action_type else None,
        "keywords": item.keywords,
        "spoken_questions": item.spoken_questions,
        "topic_tags": item.topic_tags,
    }
    content = "\n".join(
        [
            f"标题: {item.title}",
            f"建议: {item.advice_text}",
            f"知识类型: {item.knowledge_type}",
            f"任务类型: {' '.join(item.task_type)}",
            f"风险标签: {' '.join(item.risk_type)}",
            f"预警类型: {' '.join(item.warning_type)}",
            f"预警等级: {' '.join(item.warning_level)}",
            f"适用结论: {' '.join(item.decision_scope)}",
            f"适用地区: {' '.join(value for value in [item.province, item.city, item.region] if value)}",
            f"关键词: {' '.join(item.keywords)}",
            f"备注: {item.notes or ''}",
        ]
    )
    return IndexedKnowledgeDocument(
        id=item.id,
        title=item.title,
        content=content,
        source=item.source,
        source_url=item.source_url,
        metadata=metadata,
    )
