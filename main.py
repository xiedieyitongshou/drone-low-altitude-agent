import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError
from redis.exceptions import RedisError

from app.core.config import load_environment
from app.services.langsmith_transport import dispatcher as langsmith_dispatcher
from app.services.business_trace import business_result, business_trace
from app.services.idempotency import IdempotencyError
from app.services.mission_task_versioning import MissionTaskVersionConflictError, require_task_version
from app.schemas.mission_task import MissionTaskVersionRequest, MissionTaskCompareRequest
from app.services.mission_task_comparison import compare_mission_task_locations
from app.db.models import User
from app.db.migrations import upgrade_database_to_head
from app.dependencies import get_current_user, get_db
from app.dependencies.auth import bearer_scheme, require_admin_user
from app.schemas.recommendation import RecommendationSearchRequest, RecommendationSearchContinue
from app.schemas import (
    AdminConversationDetailResponse,
    AdminConversationListResponse,
    AdminTaskStatsResponse,
    AdminUserListResponse,
    AdminUserResponse,
    AdminUserRoleUpdateRequest,
    AdminUserStatusUpdateRequest,
    AgentTraceDetailResponse,
    CruiseAssessmentResponse,
    CruiseEvaluateRequest,
    CruiseHistoryResponse,
    ConversationDetailResponse,
    ConversationListResponse,
    ErrorDetail,
    ErrorResponse,
    KnowledgeDocumentCreate,
    KnowledgeDocumentListResponse,
    KnowledgeDocumentResponse,
    KnowledgeDocumentStatusUpdate,
    KnowledgeDocumentUpdate,
    KnowledgeIndexJobListResponse,
    KnowledgeIndexJobResponse,
    KnowledgeRetrievalRequest,
    KnowledgeRetrievalResponse,
    MissionTaskCreateRequest,
    MissionTaskDetailResponse,
    MissionTaskListResponse,
    MissionTaskRecommendRequest,
    MissionTaskResponse,
    MissionTaskSelectWindowRequest,
    MissionTaskStatusUpdateRequest,
    MissionTaskUpdateRequest,
    MultiLocationComparisonRequest,
    MultiLocationComparisonResponse,
    NaturalLanguageParseRequest,
    NaturalLanguageParseResponse,
    OrchestratorRequest,
    OrchestratorResponse,
    RecommendationRequest,
    RecommendationResponse,
    RuleItemCreate,
    RuleItemUpdate,
    RuleSetCreate,
    RuleSetListResponse,
    RuleSetResponse,
    RuleSetUpdate,
    TokenResponse,
    UnifiedBusinessResponse,
    UserLoginRequest,
    UserProfileResponse,
    UserProfileUpdateRequest,
    UserRegisterRequest,
    UserResponse,
    WeatherFetchResponse,
)
from app.services.admin_conversation_audit import get_admin_conversation_detail, list_admin_conversations
from app.schemas.knowledge import QuestionDraft
from app.services.knowledge_questions import suggest_questions
from app.services.admin_knowledge_management import (
    KnowledgeDocumentNotFoundError,
    create_knowledge_document,
    get_knowledge_document,
    list_knowledge_documents,
    soft_delete_knowledge_document,
    update_knowledge_document,
    update_knowledge_document_status,
)
from app.services.admin_knowledge_indexing import list_knowledge_index_jobs, reindex_knowledge_documents
from app.schemas.knowledge import KnowledgeRetrievalControlResponse, KnowledgeRetrievalControlUpdate
from app.services.knowledge_index_versions import KnowledgeIndexBusyError, current_snapshot, default_index_root
from app.services.knowledge_runtime_control import read_control, set_retrieval_maintenance
from app.services import knowledge_publication_recovery
from app.services.admin_stats import get_admin_task_stats
from app.services.admin_user_management import (
    AdminUserNotFoundError,
    LastActiveAdminError,
    list_admin_users,
    update_user_role,
    update_user_status,
)
from app.services.auth_service import create_access_token, hash_password, verify_password
from app.services.advice_retriever import retrieve_knowledge_by_request
from app.services.agent_trace import get_user_trace_detail
from app.services.comparison import compare_locations
from app.services.conversation_query import get_user_conversation_detail, list_user_conversations
from app.services.cruise_evaluator import evaluate_cruise_request_with_artifacts
from app.services.history_persistence import persist_cruise_evaluation
from app.services.history_query import get_cruise_history
from app.services.mission_task_execution import (
    MissionTaskMissingFieldsError,
    MissionTaskWindowSelectionError,
    evaluate_mission_task,
    preflight_check_mission_task,
    recommend_mission_task_windows,
    select_mission_task_window,
)
from app.services.mission_task_management import (
    MissionTaskLockedError,
    MissionTaskNotFoundError,
    MissionTaskPermissionError,
    create_mission_task,
    get_mission_task_detail,
    list_mission_tasks,
    update_mission_task,
    update_mission_task_status,
)
from app.services.mission_task_state import MissionTaskStatusTransitionError
from app.services.nl_parser import NaturalLanguageParseError, parse_natural_language_request
from app.services.profile_memory import get_user_profile_response, update_user_profile
from app.services.recommendation_executor import build_recommendation_response
from app.services.response_composer import compose_history_response
from app.services.rule_set_management import (
    RuleSetActivationError,
    RuleSetNotFoundError,
    RuleSetPermissionError,
    activate_rule_set,
    add_rule_item,
    create_rule_set,
    delete_rule_item,
    get_rule_set,
    list_rule_sets,
    update_rule_item,
    update_rule_set,
    validate_and_store_rule_set,
)
from app.services.session_memory import (
    anonymous_session_memory_store,
    build_session_context,
    run_database_session_cleanup,
)
from app.services.task_orchestrator import orchestrate_task_query
from app.services.weather import (
    GeoLocation,
    HourlyWeatherResponse,
    LocationNotFoundError,
    QWeatherService,
    WeatherAuthenticationError,
    WeatherRequestError,
    WeatherResponseError,
    WeatherDataError,
    WeatherSampleStore,
    WeatherServiceError,
    WeatherWarningResponse,
    to_location_info,
    to_warning_data_bundle,
    to_weather_data_bundle,
)


load_environment()


def parse_csv_env(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


class Settings(BaseModel):
    app_name: str = os.getenv("APP_NAME", "drone-low-altitude-agent")
    app_env: str = os.getenv("APP_ENV", "local")
    app_port: int = int(os.getenv("APP_PORT", "8000"))
    log_level: str = os.getenv("LOG_LEVEL", "INFO").upper()
    cors_allowed_origins: list[str] = parse_csv_env(
        os.getenv(
            "CORS_ALLOWED_ORIGINS",
            "http://localhost:5173,http://127.0.0.1:5173",
        )
    )


def setup_logging(log_level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


settings = Settings()
setup_logging(settings.log_level)
logger = logging.getLogger(settings.app_name)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.info("Application starting")
    if os.getenv("AUTO_MIGRATE_ON_STARTUP", "true").lower() == "true":
        await asyncio.to_thread(upgrade_database_to_head)
    await asyncio.to_thread(knowledge_publication_recovery.recover_pending_knowledge_publications)
    cleanup_task = asyncio.create_task(run_database_session_cleanup())
    publication_recovery_task = asyncio.create_task(knowledge_publication_recovery.run_knowledge_publication_recovery())
    from app.services import pg_knowledge_worker
    tasks = [cleanup_task, publication_recovery_task]
    if pg_knowledge_worker.enabled():
        from app.db.session import SessionLocal
        tasks.append(asyncio.create_task(pg_knowledge_worker.run(SessionLocal)))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        await asyncio.to_thread(langsmith_dispatcher.drain)


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Trace-Id", "X-Trace-Persistence"],
)
sample_store = WeatherSampleStore()


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    details = []
    for error in exc.errors():
        location = error.get("loc", [])
        field = ".".join(str(item) for item in location if item != "body") or None
        details.append(ErrorDetail(field=field, message=error.get("msg", "invalid input")).model_dump())

    payload = ErrorResponse(
        error_code="INVALID_REQUEST",
        message="request validation failed",
        details=details,
    )
    return JSONResponse(status_code=422, headers=getattr(exc, "trace_headers", None), content=payload.model_dump())


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled application error")
    payload = ErrorResponse(
        error_code="INTERNAL_SERVER_ERROR",
        message="internal server error",
    )
    return JSONResponse(status_code=500, headers=getattr(exc, "trace_headers", None), content=payload.model_dump())


@app.exception_handler(KnowledgeIndexBusyError)
async def knowledge_index_busy_handler(request: Request, exc: KnowledgeIndexBusyError):
    return JSONResponse(status_code=409, headers=getattr(exc, "trace_headers", None), content={"detail": str(exc)})


@app.exception_handler(MissionTaskVersionConflictError)
async def task_version_exception_handler(request: Request, exc: MissionTaskVersionConflictError) -> JSONResponse:
    payload = ErrorResponse(error_code=exc.error_code, message=str(exc))
    return JSONResponse(status_code=exc.status_code, headers=getattr(exc, "trace_headers", None), content=payload.model_dump())


@app.exception_handler(IdempotencyError)
async def idempotency_exception_handler(request: Request, exc: IdempotencyError) -> JSONResponse:
    payload = ErrorResponse(error_code=exc.error_code, message=str(exc))
    return JSONResponse(status_code=409, headers=getattr(exc, "trace_headers", None), content=payload.model_dump())


@app.exception_handler(WeatherDataError)
async def weather_data_exception_handler(request: Request, exc: WeatherDataError) -> JSONResponse:
    logger.warning("Weather data cannot support assessment", extra={"error_code": exc.error_code, "details": exc.details})
    payload = ErrorResponse(error_code=exc.error_code, message=str(exc), details=exc.details)
    return JSONResponse(status_code=exc.status_code, headers=getattr(exc, "trace_headers", None), content={**payload.model_dump(), "retryable": exc.retryable})


@app.exception_handler(WeatherAuthenticationError)
async def weather_auth_exception_handler(request: Request, exc: WeatherAuthenticationError) -> JSONResponse:
    payload = ErrorResponse(
        error_code="WEATHER_AUTH_ERROR",
        message="天气服务配置异常，本次无法完成评估，请联系管理员处理。",
    )
    return JSONResponse(status_code=500, headers=getattr(exc, "trace_headers", None), content=payload.model_dump())


@app.exception_handler(OperationalError)
async def database_unavailable_handler(request: Request, exc: OperationalError) -> JSONResponse:
    logger.warning("Database unavailable", exc_info=True)
    payload = ErrorResponse(error_code="DATABASE_UNAVAILABLE", message="数据库暂时不可用，请稍后重试。")
    return JSONResponse(status_code=503, headers=getattr(exc, "trace_headers", None), content=payload.model_dump())


@app.exception_handler(RedisError)
async def session_storage_unavailable_handler(request: Request, exc: RedisError) -> JSONResponse:
    logger.warning("Redis Session storage unavailable", exc_info=True)
    payload = ErrorResponse(error_code="SESSION_STORAGE_UNAVAILABLE", message="会话存储暂时不可用，请稍后重试。")
    return JSONResponse(status_code=503, headers=getattr(exc, "trace_headers", None), content=payload.model_dump())


@app.exception_handler(LocationNotFoundError)
async def location_not_found_exception_handler(request: Request, exc: LocationNotFoundError) -> JSONResponse:
    payload = ErrorResponse(
        error_code="LOCATION_NOT_FOUND",
        message=str(exc),
    )
    return JSONResponse(status_code=404, headers=getattr(exc, "trace_headers", None), content=payload.model_dump())


@app.exception_handler(WeatherRequestError)
@app.exception_handler(WeatherResponseError)
async def weather_request_exception_handler(request: Request, exc: WeatherServiceError) -> JSONResponse:
    payload = ErrorResponse(
        error_code="WEATHER_REQUEST_ERROR",
        message="天气服务或返回数据暂时不可用，本次评估未完成，请稍后重试。",
    )
    return JSONResponse(status_code=502, headers=getattr(exc, "trace_headers", None), content=payload.model_dump())


@app.exception_handler(NaturalLanguageParseError)
async def natural_language_parse_exception_handler(request: Request, exc: NaturalLanguageParseError) -> JSONResponse:
    payload = ErrorResponse(
        error_code="NATURAL_LANGUAGE_PARSE_ERROR",
        message=str(exc),
        details=[
            ErrorDetail(field=field, message="required information not detected").model_dump()
            for field in exc.missing_fields
        ],
    )
    return JSONResponse(status_code=422, headers=getattr(exc, "trace_headers", None), content=payload.model_dump())


@app.get("/")
def read_root() -> dict[str, str]:
    return {
        "message": "drone-low-altitude-agent is running",
        "app_env": settings.app_env,
    }


@app.get("/health")
def health_check() -> dict[str, str]:
    return {
        "status": "ok",
        "service": settings.app_name,
        "environment": settings.app_env,
    }


def to_user_response(user: User) -> UserResponse:
    return UserResponse(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        role=user.role,
        is_active=user.is_active,
    )


def parse_datetime_query(value: str | None, field_name: str) -> datetime | None:
    if value is None or not value.strip():
        return None

    try:
        return datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{field_name} must be an ISO datetime",
        ) from exc


@app.post("/auth/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def register_user(payload: UserRegisterRequest, db: Session = Depends(get_db)) -> UserResponse:
    username = payload.username.strip()
    if not username:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="username cannot be blank")

    existing_user = db.scalar(select(User).where(User.username == username))
    if existing_user is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="username already exists")

    user = User(
        username=username,
        password_hash=hash_password(payload.password),
        display_name=payload.display_name.strip() if payload.display_name else username,
        role="user",
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    return to_user_response(user)


@app.post("/auth/login", response_model=TokenResponse)
def login_user(payload: UserLoginRequest, db: Session = Depends(get_db)) -> TokenResponse:
    username = payload.username.strip()
    user = db.scalar(select(User).where(User.username == username))
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid username or password")

    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="user is disabled")

    return TokenResponse(
        access_token=create_access_token(user.id),
        user=to_user_response(user),
    )


@app.get("/auth/me", response_model=UserResponse)
def get_me(current_user: User = Depends(get_current_user)) -> UserResponse:
    return to_user_response(current_user)


def handle_mission_task_error(exc: Exception) -> None:
    from pydantic import ValidationError
    if isinstance(exc, ValidationError):
        raise HTTPException(status_code=422, detail={"message": "任务推荐条件不满足要求，请检查时间范围和最短连续时长。", "errors": exc.errors(include_context=False)}) from exc
    from app.services.recommendation_search import RecommendationSearchError
    if isinstance(exc, RecommendationSearchError):
        raise HTTPException(status_code=exc.status_code, detail={"error_code": exc.error_code, "message": str(exc)}) from exc
    if isinstance(exc, MissionTaskNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if isinstance(exc, MissionTaskPermissionError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if isinstance(exc, MissionTaskLockedError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if isinstance(exc, MissionTaskStatusTransitionError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if isinstance(exc, MissionTaskMissingFieldsError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": str(exc), "missing_fields": exc.missing_fields},
        ) from exc
    if isinstance(exc, MissionTaskWindowSelectionError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    raise exc


@app.get("/tasks", response_model=MissionTaskListResponse)
def list_my_mission_tasks(
    page: int = 1,
    page_size: int = 20,
    task_status: str | None = Query(default=None, alias="status"),
    keyword: str | None = None,
    user_id: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MissionTaskListResponse:
    try:
        return list_mission_tasks(
            db=db,
            current_user=current_user,
            page=page,
            page_size=page_size,
            status=task_status,
            keyword=keyword,
            user_id=user_id,
        )
    except Exception as exc:
        handle_mission_task_error(exc)


@app.post("/tasks", response_model=MissionTaskResponse, status_code=status.HTTP_201_CREATED)
def create_my_mission_task(
    response: Response,
    payload: MissionTaskCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"),
) -> MissionTaskResponse:
    with business_trace(user_id=current_user.id, operation="tasks.create", db=db,
        response=response, payload=payload.model_dump(mode="json") if payload is not None else None):
        try:
            return business_result(create_mission_task(db=db, current_user=current_user, payload=payload, idempotency_key=idempotency_key))
        except Exception as exc:
            handle_mission_task_error(exc)


@app.get("/tasks/{task_id}", response_model=MissionTaskDetailResponse)
def get_my_mission_task(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MissionTaskDetailResponse:
    try:
        return get_mission_task_detail(db=db, current_user=current_user, task_id=task_id)
    except Exception as exc:
        handle_mission_task_error(exc)


@app.patch("/tasks/{task_id}", response_model=MissionTaskResponse)
def patch_my_mission_task(
    response: Response,
    task_id: str,
    payload: MissionTaskUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MissionTaskResponse:
    with business_trace(user_id=current_user.id, operation="tasks.update", db=db,
        response=response, payload={"task_id": task_id, "parameters": payload.model_dump(mode="json") if payload is not None else None}):
        try:
            require_task_version(payload.expected_version)
            return business_result(update_mission_task(db=db, current_user=current_user, task_id=task_id, payload=payload))
        except Exception as exc:
            handle_mission_task_error(exc)


@app.patch("/tasks/{task_id}/status", response_model=MissionTaskResponse)
def patch_my_mission_task_status(
    response: Response,
    task_id: str,
    payload: MissionTaskStatusUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MissionTaskResponse:
    with business_trace(user_id=current_user.id, operation="tasks.status", db=db,
        response=response, payload={"task_id": task_id, "parameters": payload.model_dump(mode="json") if payload is not None else None}):
        try:
            require_task_version(payload.expected_version)
            return business_result(update_mission_task_status(db=db, current_user=current_user, task_id=task_id, payload=payload))
        except Exception as exc:
            handle_mission_task_error(exc)


@app.post("/tasks/{task_id}/evaluate", response_model=CruiseAssessmentResponse)
def evaluate_my_mission_task(
    response: Response,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    payload: MissionTaskVersionRequest | None = None,
) -> CruiseAssessmentResponse:
    with business_trace(user_id=current_user.id, operation="tasks.evaluate", db=db,
        response=response, payload={"task_id": task_id, "parameters": payload.model_dump(mode="json") if payload is not None else None}):
        try:
            version = require_task_version(payload.expected_version if payload else None)
            return business_result(evaluate_mission_task(db=db, current_user=current_user, task_id=task_id, expected_version=version))
        except Exception as exc:
            handle_mission_task_error(exc)


@app.post("/tasks/{task_id}/recommend", response_model=RecommendationResponse)
def recommend_my_mission_task_windows(
    response: Response,
    task_id: str,
    payload: MissionTaskRecommendRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> RecommendationResponse:
    with business_trace(user_id=current_user.id, operation="tasks.recommend", db=db,
        response=response, payload={"task_id": task_id, "parameters": payload.model_dump(mode="json") if payload is not None else None}):
        try:
            require_task_version(payload.expected_version if payload else None)
            if payload and payload.search_enabled and not idempotency_key:
                raise HTTPException(status_code=428, detail="本次推荐需要 Idempotency-Key")
            return business_result(_search_result(lambda: recommend_mission_task_windows(
                db=db,
                current_user=current_user,
                task_id=task_id,
                payload=payload or MissionTaskRecommendRequest(),
                operation_key=idempotency_key,
            )))
        except Exception as exc:
            handle_mission_task_error(exc)


@app.post("/tasks/{task_id}/compare", response_model=RecommendationResponse)
def compare_my_mission_task_locations(response: Response, task_id: str, payload: MissionTaskCompareRequest,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    with business_trace(user_id=current_user.id, operation="tasks.compare", db=db, response=response,
        payload={"task_id": task_id, "parameters": payload.model_dump(mode="json")}):
        try:
            require_task_version(payload.expected_version)
            if not idempotency_key:
                raise HTTPException(status_code=428, detail="本次比选需要 Idempotency-Key")
            return business_result(_search_result(lambda: compare_mission_task_locations(db=db, current_user=current_user,
                task_id=task_id, payload=payload, operation_key=idempotency_key)))
        except Exception as exc:
            handle_mission_task_error(exc)


@app.post("/tasks/{task_id}/select-window", response_model=MissionTaskResponse)
def select_my_mission_task_window(
    response: Response,
    task_id: str,
    payload: MissionTaskSelectWindowRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> MissionTaskResponse:
    with business_trace(user_id=current_user.id, operation="tasks.select_window", db=db,
        response=response, payload={"task_id": task_id, "parameters": payload.model_dump(mode="json") if payload is not None else None}):
        try:
            require_task_version(payload.expected_version)
            return business_result(select_mission_task_window(db=db, current_user=current_user, task_id=task_id, payload=payload, operation_key=idempotency_key))
        except Exception as exc:
            handle_mission_task_error(exc)


@app.post("/tasks/{task_id}/preflight-check", response_model=CruiseAssessmentResponse)
def preflight_check_my_mission_task(
    response: Response,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    payload: MissionTaskVersionRequest | None = None,
) -> CruiseAssessmentResponse:
    with business_trace(user_id=current_user.id, operation="tasks.preflight", db=db,
        response=response, payload={"task_id": task_id, "parameters": payload.model_dump(mode="json") if payload is not None else None}):
        try:
            version = require_task_version(payload.expected_version if payload else None)
            return business_result(preflight_check_mission_task(db=db, current_user=current_user, task_id=task_id, expected_version=version))
        except Exception as exc:
            handle_mission_task_error(exc)


def handle_rule_set_error(exc: Exception) -> None:
    if isinstance(exc, RuleSetNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if isinstance(exc, RuleSetPermissionError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if isinstance(exc, RuleSetActivationError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(exc), "errors": exc.errors},
        ) from exc
    raise exc


@app.get("/rule-sets", response_model=RuleSetListResponse)
def list_my_rule_sets(
    page: int = 1,
    page_size: int = 20,
    rule_status: str | None = Query(default=None, alias="status"),
    visibility: str | None = None,
    task_type: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RuleSetListResponse:
    return list_rule_sets(
        db=db,
        current_user=current_user,
        page=page,
        page_size=page_size,
        status=rule_status,
        visibility=visibility,
        task_type=task_type,
    )


@app.post("/rule-sets", response_model=RuleSetResponse, status_code=status.HTTP_201_CREATED)
def create_my_rule_set(
    payload: RuleSetCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RuleSetResponse:
    try:
        return create_rule_set(db=db, current_user=current_user, payload=payload)
    except Exception as exc:
        handle_rule_set_error(exc)


@app.get("/rule-sets/{rule_set_id}", response_model=RuleSetResponse)
def get_my_rule_set(
    rule_set_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RuleSetResponse:
    try:
        return get_rule_set(db=db, current_user=current_user, rule_set_id=rule_set_id)
    except Exception as exc:
        handle_rule_set_error(exc)


@app.patch("/rule-sets/{rule_set_id}", response_model=RuleSetResponse)
def patch_my_rule_set(
    rule_set_id: str,
    payload: RuleSetUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RuleSetResponse:
    try:
        return update_rule_set(db=db, current_user=current_user, rule_set_id=rule_set_id, payload=payload)
    except Exception as exc:
        handle_rule_set_error(exc)


@app.post("/rule-sets/{rule_set_id}/items", response_model=RuleSetResponse, status_code=status.HTTP_201_CREATED)
def create_rule_set_item(
    rule_set_id: str,
    payload: RuleItemCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RuleSetResponse:
    try:
        return add_rule_item(db=db, current_user=current_user, rule_set_id=rule_set_id, payload=payload)
    except Exception as exc:
        handle_rule_set_error(exc)


@app.patch("/rule-sets/{rule_set_id}/items/{item_id}", response_model=RuleSetResponse)
def patch_rule_set_item(
    rule_set_id: str,
    item_id: str,
    payload: RuleItemUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RuleSetResponse:
    try:
        return update_rule_item(
            db=db,
            current_user=current_user,
            rule_set_id=rule_set_id,
            item_id=item_id,
            payload=payload,
        )
    except Exception as exc:
        handle_rule_set_error(exc)


@app.delete("/rule-sets/{rule_set_id}/items/{item_id}", response_model=RuleSetResponse)
def remove_rule_set_item(
    rule_set_id: str,
    item_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RuleSetResponse:
    try:
        return delete_rule_item(db=db, current_user=current_user, rule_set_id=rule_set_id, item_id=item_id)
    except Exception as exc:
        handle_rule_set_error(exc)


@app.post("/rule-sets/{rule_set_id}/validate", response_model=RuleSetResponse)
def validate_my_rule_set(
    rule_set_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RuleSetResponse:
    try:
        return validate_and_store_rule_set(db=db, current_user=current_user, rule_set_id=rule_set_id)
    except Exception as exc:
        handle_rule_set_error(exc)


@app.post("/rule-sets/{rule_set_id}/activate", response_model=RuleSetResponse)
def activate_my_rule_set(
    rule_set_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RuleSetResponse:
    try:
        return activate_rule_set(db=db, current_user=current_user, rule_set_id=rule_set_id)
    except Exception as exc:
        handle_rule_set_error(exc)


@app.get("/admin/knowledge", response_model=KnowledgeDocumentListResponse)
def admin_list_knowledge(
    page: int = 1,
    page_size: int = 20,
    keyword: str | None = None,
    knowledge_type: str | None = None,
    review_status: str | None = None,
    is_active: bool | None = None,
    visibility: str | None = None,
    tenant_id: str | None = None,
    city: str | None = None,
    index_dirty: bool | None = None,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> KnowledgeDocumentListResponse:
    _ = current_user
    return list_knowledge_documents(
        db=db,
        page=page,
        page_size=page_size,
        keyword=keyword,
        knowledge_type=knowledge_type,
        review_status=review_status,
        is_active=is_active,
        visibility=visibility,
        tenant_id=tenant_id,
        city=city,
        index_dirty=index_dirty,
    )


@app.post("/admin/knowledge", response_model=KnowledgeDocumentResponse, status_code=status.HTTP_201_CREATED)
def admin_create_knowledge(
    payload: KnowledgeDocumentCreate,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> KnowledgeDocumentResponse:
    _ = current_user
    return create_knowledge_document(db=db, payload=payload)


@app.post("/admin/knowledge/suggest-questions")
def admin_suggest_questions(
    payload: QuestionDraft,
    current_user: User = Depends(require_admin_user),
) -> dict[str, list[str]]:
    try:
        return {"questions": suggest_questions(payload)}
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="AI 生成失败，请稍后重试或手动填写") from exc


@app.post("/admin/knowledge/reindex", response_model=KnowledgeIndexJobResponse)
def admin_reindex_knowledge(
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> KnowledgeIndexJobResponse:
    return reindex_knowledge_documents(db=db, triggered_by_user_id=current_user.id)


@app.post("/admin/knowledge/{knowledge_id}/retry")
def admin_retry_knowledge(knowledge_id: str, current_user: User = Depends(require_admin_user),
                          db: Session = Depends(get_db)):
    from app.services import pg_knowledge_admin

    if not pg_knowledge_admin.active() or not pg_knowledge_admin.retry(db, knowledge_id):
        raise HTTPException(status_code=409, detail="当前版本没有等待重试的索引任务，请刷新查看。")
    return {"queued": True}


@app.get("/admin/knowledge/index-jobs", response_model=KnowledgeIndexJobListResponse)
def admin_list_knowledge_index_jobs(
    page: int = 1,
    page_size: int = 20,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> KnowledgeIndexJobListResponse:
    _ = current_user
    return list_knowledge_index_jobs(db=db, page=page, page_size=page_size)


def _knowledge_control_response(db) -> KnowledgeRetrievalControlResponse:
    from app.services import pg_knowledge, pg_knowledge_admin
    control = read_control()
    if pg_knowledge_admin.active():
        rows = pg_knowledge_admin.states(db)
        published = {k: r.generation for k, r in rows.items() if r.state == "published"}
        return KnowledgeRetrievalControlResponse(
            automatic_index=True, paused=control["paused"], message=control["message"],
            updated_at=control.get("updated_at"), updated_by=control.get("updated_by"),
            published_version=pg_knowledge.version_for(published) if published else None,
            withdrawn_count=sum(r.state == "withdrawn" for r in rows.values()),
            pending_count=sum(r.state in {"pending", "retrying"} for r in rows.values()),
            retry_count=sum(r.state == "retrying" for r in rows.values()))
    snapshot = current_snapshot(default_index_root())
    return KnowledgeRetrievalControlResponse(
        paused=control["paused"], message=control["message"],
        updated_at=control.get("updated_at"), updated_by=control.get("updated_by"),
        published_version=snapshot.version if snapshot else None,
        withdrawn_count=sum(1 for item in control["documents"].values() if item["blocked"]),
    )


@app.get("/admin/knowledge/retrieval-control", response_model=KnowledgeRetrievalControlResponse)
def admin_get_knowledge_retrieval_control(current_user: User = Depends(require_admin_user), db: Session = Depends(get_db)):
    return _knowledge_control_response(db)


@app.put("/admin/knowledge/retrieval-control", response_model=KnowledgeRetrievalControlResponse)
def admin_set_knowledge_retrieval_control(
    payload: KnowledgeRetrievalControlUpdate,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
):
    set_retrieval_maintenance(paused=payload.paused, message=payload.message, actor=current_user.id)
    return _knowledge_control_response(db)


@app.get("/admin/knowledge/{knowledge_id}", response_model=KnowledgeDocumentResponse)
def admin_get_knowledge(
    knowledge_id: str,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> KnowledgeDocumentResponse:
    _ = current_user
    try:
        return get_knowledge_document(db=db, knowledge_id=knowledge_id)
    except KnowledgeDocumentNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@app.patch("/admin/knowledge/{knowledge_id}", response_model=KnowledgeDocumentResponse)
def admin_update_knowledge(
    knowledge_id: str,
    payload: KnowledgeDocumentUpdate,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> KnowledgeDocumentResponse:
    _ = current_user
    try:
        return update_knowledge_document(db=db, knowledge_id=knowledge_id, payload=payload, actor=current_user.id)
    except KnowledgeDocumentNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@app.delete("/admin/knowledge/{knowledge_id}", response_model=KnowledgeDocumentResponse)
def admin_delete_knowledge(
    knowledge_id: str,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> KnowledgeDocumentResponse:
    _ = current_user
    try:
        return soft_delete_knowledge_document(db=db, knowledge_id=knowledge_id, actor=current_user.id)
    except KnowledgeDocumentNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@app.post("/admin/knowledge/{knowledge_id}/status", response_model=KnowledgeDocumentResponse)
def admin_update_knowledge_status(
    knowledge_id: str,
    payload: KnowledgeDocumentStatusUpdate,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> KnowledgeDocumentResponse:
    _ = current_user
    try:
        return update_knowledge_document_status(db=db, knowledge_id=knowledge_id, payload=payload, actor=current_user.id)
    except KnowledgeDocumentNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@app.get("/admin/users", response_model=AdminUserListResponse)
def admin_list_users(
    page: int = 1,
    page_size: int = 20,
    username: str | None = None,
    role: str | None = None,
    is_active: bool | None = None,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> AdminUserListResponse:
    _ = current_user
    if role is not None and role not in {"user", "admin"}:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="role must be user or admin")

    return list_admin_users(
        db=db,
        page=page,
        page_size=page_size,
        username=username,
        role=role,
        is_active=is_active,
    )


@app.patch("/admin/users/{user_id}/status", response_model=AdminUserResponse)
def admin_update_user_status(
    user_id: str,
    payload: AdminUserStatusUpdateRequest,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> AdminUserResponse:
    _ = current_user
    try:
        return update_user_status(db=db, user_id=user_id, is_active=payload.is_active)
    except AdminUserNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except LastActiveAdminError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@app.patch("/admin/users/{user_id}/role", response_model=AdminUserResponse)
def admin_update_user_role(
    user_id: str,
    payload: AdminUserRoleUpdateRequest,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> AdminUserResponse:
    _ = current_user
    try:
        return update_user_role(db=db, user_id=user_id, role=payload.role)
    except AdminUserNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except LastActiveAdminError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@app.get("/admin/stats/tasks", response_model=AdminTaskStatsResponse)
def admin_get_task_stats(
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> AdminTaskStatsResponse:
    _ = current_user
    return get_admin_task_stats(db=db)


@app.get("/admin/conversations", response_model=AdminConversationListResponse)
def admin_list_conversations(
    page: int = 1,
    page_size: int = 20,
    user_id: str | None = None,
    session_id: str | None = None,
    intent: str | None = None,
    parser_source: str | None = None,
    success: bool | None = None,
    keyword: str | None = None,
    created_from: str | None = None,
    created_to: str | None = None,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> AdminConversationListResponse:
    _ = current_user
    return list_admin_conversations(
        db=db,
        page=page,
        page_size=page_size,
        user_id=user_id,
        session_id=session_id,
        intent=intent,
        parser_source=parser_source,
        success=success,
        keyword=keyword,
        created_from=parse_datetime_query(created_from, "created_from"),
        created_to=parse_datetime_query(created_to, "created_to"),
    )


@app.get("/admin/conversations/{conversation_id}", response_model=AdminConversationDetailResponse)
def admin_get_conversation_detail(
    conversation_id: str,
    current_user: User = Depends(require_admin_user),
    db: Session = Depends(get_db),
) -> AdminConversationDetailResponse:
    _ = current_user
    detail = get_admin_conversation_detail(db=db, conversation_id=conversation_id)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="conversation not found")
    return detail


@app.get("/users/me/profile", response_model=UserProfileResponse)
def get_my_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserProfileResponse:
    profile = get_user_profile_response(session=db, user_id=current_user.id)
    db.commit()
    return profile


@app.patch("/users/me/profile", response_model=UserProfileResponse)
def update_my_profile(
    payload: UserProfileUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserProfileResponse:
    return update_user_profile(session=db, user_id=current_user.id, payload=payload)


@app.get("/agent/conversations", response_model=ConversationListResponse)
def list_conversations(
    page: int = 1,
    page_size: int = 20,
    keyword: str | None = None,
    session_id: str | None = None,
    intent: str | None = None,
    parser_source: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ConversationListResponse:
    return list_user_conversations(
        db=db,
        user_id=current_user.id,
        page=page,
        page_size=page_size,
        keyword=keyword,
        session_id=session_id,
        intent=intent,
        parser_source=parser_source,
    )


@app.get("/agent/conversations/{conversation_id}", response_model=ConversationDetailResponse)
def get_conversation_detail(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ConversationDetailResponse:
    detail = get_user_conversation_detail(db=db, user_id=current_user.id, conversation_id=conversation_id)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="conversation not found")
    return detail


@app.get("/agent/traces/{trace_id}", response_model=AgentTraceDetailResponse)
def get_agent_trace_detail(
    trace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AgentTraceDetailResponse:
    detail = get_user_trace_detail(db=db, trace_id=trace_id, user_id=current_user.id)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="trace not found")
    return detail


@app.post("/knowledge/advice/retrieve", response_model=KnowledgeRetrievalResponse)
def retrieve_knowledge(payload: KnowledgeRetrievalRequest) -> KnowledgeRetrievalResponse:
    logger.info("Starting knowledge retrieval", extra={"task_type": payload.task_type, "top_k": payload.top_k})
    result = retrieve_knowledge_by_request(payload)
    logger.info("Knowledge retrieval completed", extra={"snippet_count": len(result.snippets), "advice_count": len(result.advice)})
    return result


@app.post("/nl/parse", response_model=NaturalLanguageParseResponse)
def parse_natural_language(payload: NaturalLanguageParseRequest) -> NaturalLanguageParseResponse:
    logger.info("Starting natural language parse")
    context = anonymous_session_memory_store.get(payload.session_id) if payload.session_id else None
    result = parse_natural_language_request(payload.query, context=context)
    logger.info(
        "Natural language parse completed",
        extra={
            "intent": result.intent,
            "target_endpoint": result.target_endpoint,
            "session_id": payload.session_id,
            "context_used": result.context_used,
        },
    )
    if payload.session_id:
        anonymous_session_memory_store.set(payload.session_id, build_session_context(result.intent, result.parsed))

    return NaturalLanguageParseResponse(
        session_id=payload.session_id,
        intent=result.intent,
        target_endpoint=result.target_endpoint,
        parser_source=result.parser_source,
        parsed=result.parsed,
        context_used=result.context_used,
        warnings=result.warnings,
    )


@app.post("/agent/query", response_model=OrchestratorResponse)
def orchestrate_task(
    payload: OrchestratorRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"),
) -> OrchestratorResponse:
    logger.info("Starting task orchestration")
    options = {"idempotency_key": idempotency_key} if idempotency_key is not None else {}
    result = orchestrate_task_query(payload.query, session_id=payload.session_id, user_id=current_user.id, db=db, **options)
    logger.info(
        "Task orchestration completed",
        extra={
            "intent": result.intent,
            "success": result.success,
            "target_endpoint": result.target_endpoint,
            "session_id": payload.session_id,
            "user_id": result.user_id,
            "conversation_id": result.conversation_id,
            "context_used": result.context_used,
        },
    )
    return result


@app.post("/cruise/evaluate", response_model=CruiseAssessmentResponse)
def evaluate_cruise(payload: CruiseEvaluateRequest) -> CruiseAssessmentResponse:
    logger.info(
        "Starting cruise evaluation",
        extra={
            "location": payload.location,
            "date": payload.normalized_date,
            "start_time": payload.normalized_start_time,
            "end_time": payload.normalized_end_time,
            "task_type": payload.task_type,
        },
    )

    artifacts = evaluate_cruise_request_with_artifacts(payload)
    result = artifacts.response
    request_id = persist_cruise_evaluation(payload=payload, artifacts=artifacts)
    result.request["request_id"] = request_id
    logger.info(
        "Cruise evaluation completed",
        extra={
            "request_id": request_id,
            "selected_hour_count": len(result.advice.hourly_assessment),
            "warning_count": result.warnings.warning_count if result.warnings else 0,
            "overall_decision": result.advice.overall_decision,
        },
    )
    return result


@app.get("/cruise/history/{request_id}", response_model=CruiseHistoryResponse)
def read_cruise_history(
    request_id: str,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> CruiseHistoryResponse:
    logger.info("Reading cruise history", extra={"request_id": request_id})
    result = get_cruise_history(request_id, credentials=credentials)
    logger.info(
        "Cruise history loaded",
        extra={
            "request_id": request_id,
            "hour_count": len(result.advice.hourly_assessment),
            "warning_count": result.warnings.warning_count if result.warnings else 0,
        },
    )
    return result


@app.get("/cruise/history/{request_id}/composed", response_model=UnifiedBusinessResponse)
def read_cruise_history_composed(
    request_id: str,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> UnifiedBusinessResponse:
    logger.info("Reading composed cruise history", extra={"request_id": request_id})
    result = get_cruise_history(request_id, credentials=credentials)
    return compose_history_response(result)


@app.post("/cruise/compare", response_model=MultiLocationComparisonResponse)
def compare_cruise_locations(payload: MultiLocationComparisonRequest) -> MultiLocationComparisonResponse:
    logger.info(
        "Starting location comparison",
        extra={
            "locations": payload.locations,
            "date": payload.date,
            "start_time": payload.start_time,
            "end_time": payload.end_time,
            "task_type": payload.task_type,
        },
    )
    result = compare_locations(payload)
    logger.info(
        "Location comparison completed",
        extra={
            "location_count": len(payload.locations),
            "recommended_location": result.recommended_location.location if result.recommended_location else None,
        },
    )
    return result


@app.post("/cruise/recommend", response_model=RecommendationResponse)
def recommend_execution_windows(payload: RecommendationRequest) -> RecommendationResponse:
    logger.info(
        "Starting recommendation scan",
        extra={
            "location": payload.location,
            "date": payload.date,
            "task_type": payload.task_type,
            "scan_hours": payload.scan_hours,
            "min_window_hours": payload.min_window_hours,
        },
    )

    result = build_recommendation_response(payload)
    logger.info(
        "Recommendation scan completed",
        extra={
            "scanned_hour_count": len(result.weather.hourly_weather) if result.weather else 0,
            "recommended_window_count": len(result.recommendation.recommended_windows),
        },
    )
    return result


def _search_result(callback):
    from app.services.recommendation_search import RecommendationSearchError
    from app.services.execution_budget import ExecutionBudget, current_budget, use_execution_budget
    try:
        with use_execution_budget(current_budget() or ExecutionBudget.start(45000)):
            return callback()
    except RecommendationSearchError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"error_code": exc.error_code, "message": str(exc)}) from exc
    except Exception as exc:
        if getattr(exc, "error_code", None) in {"REQUEST_DEADLINE_EXCEEDED", "TOOL_TIMEOUT"}:
            raise HTTPException(status_code=504, detail={"error_code": exc.error_code, "message": str(exc)}) from exc
        if getattr(exc, "error_code", None) == "IDEMPOTENCY_KEY_REUSED":
            raise HTTPException(status_code=409, detail={"error_code": exc.error_code, "message": str(exc)}) from exc
        handle_mission_task_error(exc)


@app.post("/cruise/recommend/search", response_model=RecommendationResponse)
def start_recommendation_search(payload: RecommendationSearchRequest, response: Response,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")):
    from app.services.recommendation_search import start_search
    with business_trace(user_id=current_user.id, operation="recommendation.search", db=db, response=response,
                        payload=payload.model_dump(mode="json")):
        return business_result(_search_result(lambda: start_search(db=db, user_id=current_user.id,
            payload=payload, operation_key=idempotency_key)))


@app.get("/cruise/recommend/search/{search_id}", response_model=RecommendationResponse)
def read_recommendation_search(search_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.recommendation_search import get_search
    return _search_result(lambda: get_search(db=db, user_id=current_user.id, search_id=search_id))


@app.post("/cruise/recommend/search/{search_id}/continue", response_model=RecommendationResponse)
def continue_recommendation_search(search_id: str, payload: RecommendationSearchContinue,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")):
    from app.services.recommendation_search import continue_search
    return _search_result(lambda: continue_search(db=db, user_id=current_user.id, search_id=search_id,
        payload=payload, operation_key=idempotency_key))


@app.post("/tasks/{task_id}/recommend/continue", response_model=RecommendationResponse)
def continue_task_recommendation(task_id: str, search_id: str, payload: RecommendationSearchContinue,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")):
    from app.services.recommendation_search import continue_search
    require_task_version(payload.expected_version)
    return _search_result(lambda: continue_search(db=db, user_id=current_user.id, search_id=search_id,
        task_id=task_id, payload=payload, operation_key=idempotency_key))


@app.post("/cruise/weather-fetch", response_model=WeatherFetchResponse)
def fetch_weather_data(payload: CruiseEvaluateRequest) -> WeatherFetchResponse:
    logger.info(
        "Starting weather fetch",
        extra={
            "location": payload.location,
            "date": payload.normalized_date,
            "start_time": payload.normalized_start_time,
            "end_time": payload.normalized_end_time,
        },
    )

    weather_service = QWeatherService()
    try:
        location_payload = weather_service.lookup_location_payload(payload.location, number=1)
        locations = [GeoLocation.model_validate(item) for item in location_payload.get("location", [])]
        if not locations:
            raise LocationNotFoundError(f"No matching location found for: {payload.location}")
        selected_location = locations[0]

        logger.info(
            "Location resolved",
            extra={
                "location": payload.location,
                "location_id": selected_location.location_id,
                "latitude": selected_location.latitude,
                "longitude": selected_location.longitude,
            },
        )

        hourly_payload = weather_service.get_hourly_weather_payload(selected_location.location_id, hours="72h")
        warning_payload = weather_service.get_weather_warning_payload(
            latitude=selected_location.latitude,
            longitude=selected_location.longitude,
        )
        hourly_response = HourlyWeatherResponse.model_validate(hourly_payload)
        warning_response = WeatherWarningResponse.model_validate(warning_payload)

        logger.info(
            "Weather fetch completed",
            extra={
                "location_id": selected_location.location_id,
                "hourly_count": len(hourly_payload.get("hourly", [])),
                "warning_count": len(warning_payload.get("alerts", [])),
            },
        )

        standardized_location = to_location_info(selected_location)
        standardized_weather = to_weather_data_bundle(selected_location, hourly_response)
        standardized_warnings = to_warning_data_bundle(warning_response)

        sample_path = sample_store.save(
            location=payload.location,
            payload={
                "request": payload.model_dump(),
                "location_payload": location_payload,
                "hourly_payload": hourly_payload,
                "warning_payload": warning_payload,
                "standardized_location": standardized_location.model_dump(),
                "standardized_weather": standardized_weather.model_dump(),
                "standardized_warnings": standardized_warnings.model_dump(),
            },
        )

        return WeatherFetchResponse(
            request={
                "location": payload.location,
                "date": payload.normalized_date,
                "start_time": payload.normalized_start_time,
                "end_time": payload.normalized_end_time,
                "task_type": payload.task_type,
                "purpose": payload.purpose,
                "spans_next_day": payload.spans_next_day,
                "start_datetime": payload.start_datetime,
                "end_datetime": payload.end_datetime,
            },
            location=location_payload,
            weather=hourly_payload,
            warnings=warning_payload,
            standardized_location=standardized_location,
            standardized_weather=standardized_weather,
            standardized_warnings=standardized_warnings,
            sample_path=sample_path,
        )
    finally:
        with suppress(Exception):
            weather_service.close()


def main() -> None:
    uvicorn.run("main:app", host="127.0.0.1", port=settings.app_port, reload=True)


if __name__ == "__main__":
    main()
