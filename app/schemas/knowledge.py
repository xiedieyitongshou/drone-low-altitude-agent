from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, StringConstraints, BaseModel, ConfigDict, Field, TypeAdapter

from app.schemas.advice import AdviceCategory, KnowledgeReviewStatus, KnowledgeScene, KnowledgeType, KnowledgeVisibility


_QUESTIONS = TypeAdapter(Annotated[list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]], Field(max_length=10)])
_TAGS = TypeAdapter(Annotated[list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]], Field(max_length=12)])


class QuestionDraft(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    title: str = Field(default="", max_length=500)
    content: str = Field(min_length=1, max_length=12000)


_SCENES = TypeAdapter(list[KnowledgeScene])


def _validate_scene_metadata(metadata: dict[str, object]) -> dict[str, object]:
    if "applicable_scenes" in metadata:
        _SCENES.validate_python(metadata["applicable_scenes"])
    for key, adapter in (("topic_tags", _TAGS), ("spoken_questions", _QUESTIONS)):
        if key in metadata:
            metadata[key] = list(dict.fromkeys(adapter.validate_python(metadata[key])))
    return metadata


KnowledgeMetadata = Annotated[dict[str, object], AfterValidator(_validate_scene_metadata)]


class KnowledgeIndexJobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"


class KnowledgeDocumentBase(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str
    content: str
    knowledge_type: KnowledgeType
    category: AdviceCategory | None = None
    region: str | None = None
    province: str | None = None
    city: str | None = None
    task_types: list[str] = Field(default_factory=list)
    risk_tags: list[str] = Field(default_factory=list)
    warning_types: list[str] = Field(default_factory=list)
    warning_levels: list[str] = Field(default_factory=list)
    decision_scopes: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    visibility: KnowledgeVisibility = KnowledgeVisibility.PUBLIC
    tenant_id: str = "public"
    user_id: str | None = None
    version: str = "v1"
    review_status: KnowledgeReviewStatus = KnowledgeReviewStatus.DRAFT
    is_active: bool = True
    index_dirty: bool = True
    effective_at: str | None = None
    expires_at: str | None = None
    source: str | None = None
    source_url: str | None = None
    metadata: KnowledgeMetadata = Field(default_factory=dict)


class KnowledgeDocumentCreate(KnowledgeDocumentBase):
    pass


class KnowledgeDocumentUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str | None = None
    content: str | None = None
    knowledge_type: KnowledgeType | None = None
    category: AdviceCategory | None = None
    region: str | None = None
    province: str | None = None
    city: str | None = None
    task_types: list[str] | None = None
    risk_tags: list[str] | None = None
    warning_types: list[str] | None = None
    warning_levels: list[str] | None = None
    decision_scopes: list[str] | None = None
    keywords: list[str] | None = None
    visibility: KnowledgeVisibility | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    version: str | None = None
    review_status: KnowledgeReviewStatus | None = None
    is_active: bool | None = None
    index_dirty: bool | None = None
    effective_at: str | None = None
    expires_at: str | None = None
    source: str | None = None
    source_url: str | None = None
    metadata: KnowledgeMetadata | None = None


class KnowledgeDocumentStatusUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    review_status: KnowledgeReviewStatus | None = None
    is_active: bool | None = None
    index_dirty: bool = True


class KnowledgeDocumentResponse(KnowledgeDocumentBase):
    index_status: str | None = None
    index_attempts: int = 0
    id: str
    created_at: str
    updated_at: str


class KnowledgeDocumentListResponse(BaseModel):
    items: list[KnowledgeDocumentResponse] = Field(default_factory=list)
    page: int = 1
    page_size: int = 20
    total: int = 0


class KnowledgeIndexJobResponse(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    id: str
    status: KnowledgeIndexJobStatus
    index_type: str = "hybrid"
    triggered_by_user_id: str | None = None
    document_count: int = 0
    chunk_count: int = 0
    error_message: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    created_at: str
    updated_at: str


class KnowledgeIndexJobListResponse(BaseModel):
    items: list[KnowledgeIndexJobResponse] = Field(default_factory=list)
    page: int = 1
    page_size: int = 20
    total: int = 0


class KnowledgeRetrievalControlUpdate(BaseModel):
    paused: bool
    message: str | None = Field(default=None, max_length=300)


class KnowledgeRetrievalControlResponse(BaseModel):
    automatic_index: bool = False
    pending_count: int = 0
    retry_count: int = 0
    paused: bool
    message: str
    updated_at: str | None = None
    updated_by: str | None = None
    published_version: str | None = None
    withdrawn_count: int = 0
