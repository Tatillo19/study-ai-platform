"""
REST API router for study sessions (`study_sessions`).
"""

from datetime import datetime, timedelta
import logging
import re
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from mysql.connector import errors as mysql_errors
from pydantic import Field, ValidationError, computed_field

from app.database import (
    MYSQL_ERR_CANNOT_CONNECT,
    MYSQL_ERR_CHECK_CONSTRAINT,
    MYSQL_ERR_DATA_TOO_LONG,
    MYSQL_ERR_DUPLICATE_ENTRY,
    MYSQL_ERR_FOREIGN_KEY_CHILD,
    MYSQL_ERR_FOREIGN_KEY_PARENT,
    db_cursor,
    db_transaction,
    describe_database_error,
    execute_write,
    is_mysql_error_code,
)
from app.models.academic import (
    AcademicResponseModel,
    DEFAULT_PAGINATION_SIZE,
    DeleteResponse,
    ErrorResponse,
    MAX_PAGINATION_PAGE,
    MAX_PAGINATION_SIZE,
    PaginatedResponse,
    SortOrder,
)
from app.models.study import (
    StudySessionCompleteRequest,
    StudySessionCreate,
    StudySessionFilterParams,
    StudySessionPatch,
    StudySessionResponse,
    StudySessionSortField,
    StudySessionUpdate,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/study-sessions", tags=["Study Sessions"])

_LIKE_ESCAPE_CHAR = "!"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")

_SESSION_SELECT_COLUMNS = (
    "id, subject_id, topic_id, technique_id, started_at, ended_at, "
    "duration_minutes, focus_score, notes"
)
_SESSION_ALIASED_COLUMNS = (
    "ss.id, ss.subject_id, ss.topic_id, ss.technique_id, ss.started_at, ss.ended_at, "
    "ss.duration_minutes, ss.focus_score, ss.notes"
)

_PATCHABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "subject_id",
        "topic_id",
        "technique_id",
        "started_at",
        "ended_at",
        "duration_minutes",
        "focus_score",
        "notes",
    }
)
_SORT_COLUMN_MAP: dict[str, str] = {
    StudySessionSortField.ID.value: "id",
    StudySessionSortField.SUBJECT_ID.value: "subject_id",
    StudySessionSortField.TOPIC_ID.value: "topic_id",
    StudySessionSortField.TECHNIQUE_ID.value: "technique_id",
    StudySessionSortField.STARTED_AT.value: "started_at",
    StudySessionSortField.DURATION_MINUTES.value: "duration_minutes",
    StudySessionSortField.FOCUS_SCORE.value: "focus_score",
}
_NULLABLE_SORT_COLUMNS: frozenset[str] = frozenset(
    {"topic_id", "technique_id", "duration_minutes", "focus_score"}
)
_SORT_DIRECTION_MAP: dict[str, str] = {
    SortOrder.ASC.value: "ASC",
    SortOrder.DESC.value: "DESC",
}

_COMMON_DB_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    422: {"model": ErrorResponse, "description": "Validation or constraint error."},
    500: {"model": ErrorResponse, "description": "Unexpected database error."},
    503: {"model": ErrorResponse, "description": "Database temporarily unavailable."},
}
_NOT_FOUND_RESPONSE: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Study session or referenced entity not found."},
}
_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Conflict or dependent records."},
}

SessionIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the study session."),
]


class StudySessionAggregateResponse(AcademicResponseModel):
    course_id: Optional[int] = None
    subject_id: Optional[int] = None
    topic_id: Optional[int] = None
    technique_id: Optional[int] = None
    semester: Optional[int] = None
    days: int = Field(ge=1)
    total_sessions: int = Field(ge=0)
    active_sessions: int = Field(ge=0)
    total_minutes: int = Field(ge=0)
    average_duration_minutes: Optional[float] = None
    average_focus_score: Optional[float] = None

    @computed_field
    @property
    def total_hours(self) -> float:
        return round(self.total_minutes / 60.0, 2)


def _escape_like_pattern(term: str) -> str:
    escaped = (
        term.replace(_LIKE_ESCAPE_CHAR, _LIKE_ESCAPE_CHAR * 2)
        .replace("%", f"{_LIKE_ESCAPE_CHAR}%")
        .replace("_", f"{_LIKE_ESCAPE_CHAR}_")
    )
    return f"%{escaped}%"


def _normalize_search_term(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    if _CONTROL_CHAR_RE.search(raw):
        raise HTTPException(
            status_code=422,
            detail="search: Text contains invalid control characters.",
        )
    cleaned = _WHITESPACE_RE.sub(" ", raw).strip()
    return cleaned if cleaned != "" else None


def _derive_duration_minutes(started_at: datetime, ended_at: datetime) -> int:
    if ended_at <= started_at:
        raise HTTPException(
            status_code=422,
            detail="'ended_at' must be later than 'started_at'.",
        )
    delta_minutes = int((ended_at - started_at).total_seconds() // 60)
    minutes = max(delta_minutes, 1)
    if minutes > 1_440:
        raise HTTPException(
            status_code=422,
            detail="Session duration cannot exceed 1440 minutes (24 hours).",
        )
    return minutes


def _resolve_order_by(
    sort_by: StudySessionSortField | str,
    sort_order: SortOrder | str,
    *,
    alias: str = "ss",
) -> str:
    raw_col = (
        sort_by.value if isinstance(sort_by, StudySessionSortField) else str(sort_by)
    )
    raw_dir = sort_order.value if isinstance(sort_order, SortOrder) else str(sort_order)

    col_name = _SORT_COLUMN_MAP.get(raw_col, "started_at")
    direction = _SORT_DIRECTION_MAP.get(raw_dir, "DESC")

    parts: list[str] = []
    if col_name in _NULLABLE_SORT_COLUMNS and direction == "ASC":
        parts.append(f"{alias}.{col_name} IS NULL")
    parts.append(f"{alias}.{col_name} {direction}")
    if col_name != "id":
        parts.append(f"{alias}.id ASC")
    return ", ".join(parts)


def _build_query_clauses(
    filters: StudySessionFilterParams,
    *,
    course_id: Optional[int] = None,
    semester: Optional[int] = None,
    active_only: bool = False,
    search: Optional[str] = None,
    alias: str = "ss",
    subject_alias: str = "s",
) -> tuple[str, str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    needs_subject_join = course_id is not None or semester is not None

    if course_id is not None:
        clauses.append(f"{subject_alias}.course_id = %s")
        params.append(course_id)
    if semester is not None:
        clauses.append(f"{subject_alias}.semester = %s")
        params.append(semester)

    if active_only:
        clauses.append(f"{alias}.ended_at IS NULL")

    if filters.subject_id is not None:
        clauses.append(f"{alias}.subject_id = %s")
        params.append(filters.subject_id)
    if filters.topic_id is not None:
        clauses.append(f"{alias}.topic_id = %s")
        params.append(filters.topic_id)
    if filters.technique_id is not None:
        clauses.append(f"{alias}.technique_id = %s")
        params.append(filters.technique_id)

    if filters.started_from is not None:
        clauses.append(f"{alias}.started_at >= %s")
        params.append(filters.started_from)
    if filters.started_to is not None:
        clauses.append(f"{alias}.started_at <= %s")
        params.append(filters.started_to)

    if filters.min_focus_score is not None:
        clauses.append(f"{alias}.focus_score >= %s")
        params.append(filters.min_focus_score)
    if filters.max_focus_score is not None:
        clauses.append(f"{alias}.focus_score <= %s")
        params.append(filters.max_focus_score)

    if search is not None:
        clauses.append(f"{alias}.notes LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}'")
        params.append(_escape_like_pattern(search))

    join_sql = (
        f"INNER JOIN subjects {subject_alias} ON {subject_alias}.id = {alias}.subject_id"
        if needs_subject_join
        else ""
    )
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return join_sql, where_sql, params


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(segment) for segment in err.get("loc", ()))
        msg = str(err.get("msg", "Invalid value."))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "Invalid query parameters."


def _get_session_filters(
    subject_id: Optional[int] = Query(default=None, gt=0, description="Filter by subject ID."),
    topic_id: Optional[int] = Query(default=None, gt=0, description="Filter by topic ID."),
    technique_id: Optional[int] = Query(default=None, gt=0, description="Filter by technique ID."),
    started_from: Optional[datetime] = Query(default=None, description="Lower bound for `started_at`."),
    started_to: Optional[datetime] = Query(default=None, description="Upper bound for `started_at`."),
    min_focus_score: Optional[int] = Query(default=None, ge=1, le=5, description="Minimum focus score (1-5)."),
    max_focus_score: Optional[int] = Query(default=None, ge=1, le=5, description="Maximum focus score (1-5)."),
    sort_by: StudySessionSortField = Query(default=StudySessionSortField.STARTED_AT, description="Sort column."),
    sort_order: SortOrder = Query(default=SortOrder.DESC, description="Sort direction."),
    page: int = Query(default=1, ge=1, le=MAX_PAGINATION_PAGE, description="1-based page number."),
    page_size: int = Query(
        default=DEFAULT_PAGINATION_SIZE,
        ge=1,
        le=MAX_PAGINATION_SIZE,
        description="Number of study sessions per page (1-100).",
    ),
) -> StudySessionFilterParams:
    try:
        return StudySessionFilterParams(
            subject_id=subject_id,
            topic_id=topic_id,
            technique_id=technique_id,
            started_from=started_from,
            started_to=started_to,
            min_focus_score=min_focus_score,
            max_focus_score=max_focus_score,
            sort_by=sort_by,
            sort_order=sort_order,
            page=page,
            page_size=page_size,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=_format_validation_error(exc),
        ) from exc


def _map_session_row(row: dict[str, Any]) -> StudySessionResponse:
    return StudySessionResponse(
        id=int(row["id"]),
        subject_id=int(row["subject_id"]),
        topic_id=int(row["topic_id"]) if row["topic_id"] is not None else None,
        technique_id=(
            int(row["technique_id"]) if row["technique_id"] is not None else None
        ),
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        duration_minutes=(
            int(row["duration_minutes"])
            if row["duration_minutes"] is not None
            else None
        ),
        focus_score=(
            int(row["focus_score"]) if row["focus_score"] is not None else None
        ),
        notes=row["notes"],
    )


def _validate_session_references(
    cursor: Any,
    *,
    subject_id: int,
    topic_id: Optional[int],
    technique_id: Optional[int],
) -> None:
    cursor.execute("SELECT id FROM subjects WHERE id = %s", (subject_id,))
    if cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Referenced subject does not exist.")

    if topic_id is not None:
        cursor.execute(
            """
            SELECT t.id, e.subject_id
            FROM topics t
            INNER JOIN exams e ON e.id = t.exam_id
            WHERE t.id = %s
            """,
            (topic_id,),
        )
        topic_row = cursor.fetchone()
        if topic_row is None:
            raise HTTPException(status_code=404, detail="Referenced topic does not exist.")
        if int(topic_row["subject_id"]) != subject_id:
            raise HTTPException(
                status_code=422,
                detail="Referenced topic does not belong to the specified subject.",
            )

    if technique_id is not None:
        cursor.execute("SELECT id FROM study_techniques WHERE id = %s", (technique_id,))
        if cursor.fetchone() is None:
            raise HTTPException(
                status_code=404, detail="Referenced study technique does not exist."
            )


def _translate_db_error(
    err: mysql_errors.Error,
    *,
    operation: str,
    duplicate_detail: str = "A study session conflict occurred.",
    fk_child_detail: str = "Referenced subject, topic, or study technique does not exist.",
    fk_parent_detail: str = "Cannot delete study session because dependent records exist.",
) -> HTTPException:
    if isinstance(err, mysql_errors.PoolError) or is_mysql_error_code(
        err, MYSQL_ERR_CANNOT_CONNECT
    ):
        logger.warning("Database unavailable during %s: %s", operation, err)
        return HTTPException(
            status_code=503,
            detail=describe_database_error(err),
            headers={"Retry-After": "1"},
        )

    if is_mysql_error_code(err, MYSQL_ERR_FOREIGN_KEY_CHILD):
        return HTTPException(status_code=404, detail=fk_child_detail)

    if is_mysql_error_code(err, MYSQL_ERR_DUPLICATE_ENTRY):
        return HTTPException(status_code=409, detail=duplicate_detail)

    if is_mysql_error_code(err, MYSQL_ERR_FOREIGN_KEY_PARENT):
        return HTTPException(status_code=409, detail=fk_parent_detail)

    if is_mysql_error_code(err, MYSQL_ERR_DATA_TOO_LONG):
        return HTTPException(status_code=400, detail=describe_database_error(err))

    if is_mysql_error_code(err, MYSQL_ERR_CHECK_CONSTRAINT):
        return HTTPException(status_code=422, detail=describe_database_error(err))

    logger.exception("Unhandled MySQL error during %s.", operation)
    return HTTPException(
        status_code=500,
        detail="Unexpected database error while processing the study session request.",
    )


@router.get(
    "",
    response_model=PaginatedResponse[StudySessionResponse],
    summary="List study sessions",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_study_sessions(
    filters: Annotated[StudySessionFilterParams, Depends(_get_session_filters)],
    course_id: Optional[int] = Query(default=None, gt=0, description="Optional course ID filter."),
    semester: Optional[int] = Query(default=None, ge=1, le=2, description="Optional semester filter."),
    search: Optional[str] = Query(default=None, max_length=255, description="Search notes."),
) -> PaginatedResponse[StudySessionResponse]:
    cleaned_search = _normalize_search_term(search)
    join_sql, where_sql, params = _build_query_clauses(
        filters,
        course_id=course_id,
        semester=semester,
        search=cleaned_search,
        alias="ss",
        subject_alias="s",
    )
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="ss")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM study_sessions ss {join_sql} {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            if total == 0 or filters.offset >= total:
                return PaginatedResponse[StudySessionResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_SESSION_ALIASED_COLUMNS}
                FROM study_sessions ss
                {join_sql}
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_study_sessions") from err

    return PaginatedResponse[StudySessionResponse].build(
        items=[_map_session_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/active",
    response_model=list[StudySessionResponse],
    summary="List active (open) study sessions",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_active_study_sessions(
    subject_id: Optional[int] = Query(default=None, gt=0, description="Optional subject ID filter."),
    limit: int = Query(default=20, ge=1, le=100, description="Max rows to return."),
) -> list[StudySessionResponse]:
    clauses = ["ended_at IS NULL"]
    params: list[Any] = []
    if subject_id is not None:
        clauses.append("subject_id = %s")
        params.append(subject_id)

    where_sql = " AND ".join(clauses)
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"""
                SELECT {_SESSION_SELECT_COLUMNS}
                FROM study_sessions
                WHERE {where_sql}
                ORDER BY started_at DESC, id DESC
                LIMIT %s
                """,
                (*params, limit),
            )
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_active_study_sessions") from err

    return [_map_session_row(row) for row in rows]


@router.get(
    "/summary",
    response_model=StudySessionAggregateResponse,
    summary="Summarize study sessions over a rolling window",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def get_study_sessions_summary(
    days: int = Query(default=30, ge=1, le=3650, description="Rolling window in days."),
    course_id: Optional[int] = Query(default=None, gt=0, description="Optional course ID scope."),
    subject_id: Optional[int] = Query(default=None, gt=0, description="Optional subject ID scope."),
    topic_id: Optional[int] = Query(default=None, gt=0, description="Optional topic ID scope."),
    technique_id: Optional[int] = Query(default=None, gt=0, description="Optional technique ID scope."),
    semester: Optional[int] = Query(default=None, ge=1, le=2, description="Optional semester filter."),
) -> StudySessionAggregateResponse:
    cutoff = datetime.now() - timedelta(days=days)
    base_filters = StudySessionFilterParams(
        subject_id=subject_id,
        topic_id=topic_id,
        technique_id=technique_id,
        started_from=cutoff,
    )
    join_sql, where_sql, params = _build_query_clauses(
        base_filters,
        course_id=course_id,
        semester=semester,
        alias="ss",
        subject_alias="s",
    )

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            summary_sql = f"""
                SELECT
                    COUNT(ss.id) AS total_sessions,
                    COALESCE(SUM(CASE WHEN ss.ended_at IS NULL THEN 1 ELSE 0 END), 0) AS active_sessions,
                    COALESCE(SUM(COALESCE(ss.duration_minutes, 0)), 0) AS total_minutes,
                    AVG(ss.duration_minutes) AS average_duration_minutes,
                    AVG(ss.focus_score) AS average_focus_score
                FROM study_sessions ss
                {join_sql}
                {where_sql}
            """
            cursor.execute(summary_sql, tuple(params))
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_study_sessions_summary") from err

    if row is None:
        return StudySessionAggregateResponse(
            course_id=course_id,
            subject_id=subject_id,
            topic_id=topic_id,
            technique_id=technique_id,
            semester=semester,
            days=days,
            total_sessions=0,
            active_sessions=0,
            total_minutes=0,
        )

    raw_avg_dur = row.get("average_duration_minutes")
    raw_avg_focus = row.get("average_focus_score")
    return StudySessionAggregateResponse(
        course_id=course_id,
        subject_id=subject_id,
        topic_id=topic_id,
        technique_id=technique_id,
        semester=semester,
        days=days,
        total_sessions=int(row["total_sessions"] or 0),
        active_sessions=int(row["active_sessions"] or 0),
        total_minutes=int(row["total_minutes"] or 0),
        average_duration_minutes=(
            round(float(raw_avg_dur), 2) if raw_avg_dur is not None else None
        ),
        average_focus_score=(
            round(float(raw_avg_focus), 2) if raw_avg_focus is not None else None
        ),
    )


@router.get(
    "/{session_id}",
    response_model=StudySessionResponse,
    summary="Get a study session by ID",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_study_session(session_id: SessionIdPath) -> StudySessionResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_SESSION_SELECT_COLUMNS} FROM study_sessions WHERE id = %s",
                (session_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_study_session") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study session not found.")
    return _map_session_row(row)


@router.post(
    "",
    response_model=StudySessionResponse,
    status_code=201,
    summary="Create a new study session",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def create_study_session(
    data: StudySessionCreate,
    response: Response,
) -> StudySessionResponse:
    computed_duration = data.duration_minutes
    if computed_duration is None and data.ended_at is not None:
        computed_duration = _derive_duration_minutes(data.started_at, data.ended_at)

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            _validate_session_references(
                cursor,
                subject_id=data.subject_id,
                topic_id=data.topic_id,
                technique_id=data.technique_id,
            )

            cursor.execute(
                """
                INSERT INTO study_sessions (
                    subject_id, topic_id, technique_id, started_at, ended_at,
                    duration_minutes, focus_score, notes
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    data.subject_id,
                    data.topic_id,
                    data.technique_id,
                    data.started_at,
                    data.ended_at,
                    computed_duration,
                    data.focus_score,
                    data.notes,
                ),
            )
            new_id = int(cursor.lastrowid)

            cursor.execute(
                f"SELECT {_SESSION_SELECT_COLUMNS} FROM study_sessions WHERE id = %s",
                (new_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="create_study_session") from err

    if row is None:
        logger.error("Study session %d inserted but could not be reloaded.", new_id)
        raise HTTPException(
            status_code=500,
            detail="Study session was created but could not be retrieved.",
        )

    created = _map_session_row(row)
    response.headers["Location"] = f"/api/study-sessions/{created.id}"
    return created


@router.post(
    "/{session_id}/complete",
    response_model=StudySessionResponse,
    summary="Close an active study session",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def complete_study_session(
    session_id: SessionIdPath,
    data: StudySessionCompleteRequest,
) -> StudySessionResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                SELECT id, started_at, ended_at, notes
                FROM study_sessions
                WHERE id = %s
                FOR UPDATE
                """,
                (session_id,),
            )
            existing = cursor.fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Study session not found.")
            if existing["ended_at"] is not None:
                raise HTTPException(
                    status_code=409,
                    detail="Study session is already closed.",
                )

            started_at = existing["started_at"]
            duration_minutes = _derive_duration_minutes(started_at, data.ended_at)
            final_notes = data.notes if data.notes is not None else existing["notes"]

            cursor.execute(
                """
                UPDATE study_sessions
                SET ended_at = %s,
                    duration_minutes = %s,
                    focus_score = COALESCE(%s, focus_score),
                    notes = %s
                WHERE id = %s
                """,
                (
                    data.ended_at,
                    duration_minutes,
                    data.focus_score,
                    final_notes,
                    session_id,
                ),
            )

            cursor.execute(
                f"SELECT {_SESSION_SELECT_COLUMNS} FROM study_sessions WHERE id = %s",
                (session_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="complete_study_session") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study session not found.")
    return _map_session_row(row)


@router.put(
    "/{session_id}",
    response_model=StudySessionResponse,
    summary="Replace a study session",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_study_session(
    session_id: SessionIdPath,
    data: StudySessionUpdate,
) -> StudySessionResponse:
    computed_duration = data.duration_minutes
    if computed_duration is None and data.ended_at is not None:
        computed_duration = _derive_duration_minutes(data.started_at, data.ended_at)

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM study_sessions WHERE id = %s FOR UPDATE",
                (session_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Study session not found.")

            _validate_session_references(
                cursor,
                subject_id=data.subject_id,
                topic_id=data.topic_id,
                technique_id=data.technique_id,
            )

            cursor.execute(
                """
                UPDATE study_sessions
                SET subject_id = %s, topic_id = %s, technique_id = %s,
                    started_at = %s, ended_at = %s, duration_minutes = %s,
                    focus_score = %s, notes = %s
                WHERE id = %s
                """,
                (
                    data.subject_id,
                    data.topic_id,
                    data.technique_id,
                    data.started_at,
                    data.ended_at,
                    computed_duration,
                    data.focus_score,
                    data.notes,
                    session_id,
                ),
            )

            cursor.execute(
                f"SELECT {_SESSION_SELECT_COLUMNS} FROM study_sessions WHERE id = %s",
                (session_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_study_session") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study session not found.")
    return _map_session_row(row)


@router.patch(
    "/{session_id}",
    response_model=StudySessionResponse,
    summary="Partially update a study session",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def patch_study_session(
    session_id: SessionIdPath,
    data: StudySessionPatch,
) -> StudySessionResponse:
    updates = data.to_update_dict()
    safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]
    if not safe_fields:
        raise HTTPException(status_code=422, detail="No updatable fields provided.")

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                SELECT id, subject_id, topic_id, technique_id, started_at, ended_at
                FROM study_sessions
                WHERE id = %s
                FOR UPDATE
                """,
                (session_id,),
            )
            existing = cursor.fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Study session not found.")

            effective_subject_id = int(updates.get("subject_id", existing["subject_id"]))
            effective_topic_id = (
                updates["topic_id"] if "topic_id" in updates else existing["topic_id"]
            )
            effective_technique_id = (
                updates["technique_id"]
                if "technique_id" in updates
                else existing["technique_id"]
            )
            effective_started_at = updates.get("started_at", existing["started_at"])
            effective_ended_at = (
                updates["ended_at"] if "ended_at" in updates else existing["ended_at"]
            )

            if (
                "subject_id" in updates
                or "topic_id" in updates
                or "technique_id" in updates
            ):
                _validate_session_references(
                    cursor,
                    subject_id=effective_subject_id,
                    topic_id=effective_topic_id,
                    technique_id=effective_technique_id,
                )

            if effective_ended_at is not None and effective_ended_at <= effective_started_at:
                raise HTTPException(
                    status_code=422,
                    detail="'ended_at' must be later than 'started_at'.",
                )

            if (
                "duration_minutes" not in updates
                and ("started_at" in updates or "ended_at" in updates)
                and effective_ended_at is not None
            ):
                updates["duration_minutes"] = _derive_duration_minutes(
                    effective_started_at, effective_ended_at
                )
                safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]

            set_clause = ", ".join(f"{field} = %s" for field in safe_fields)
            update_params = tuple(updates[field] for field in safe_fields) + (session_id,)

            cursor.execute(
                f"UPDATE study_sessions SET {set_clause} WHERE id = %s",
                update_params,
            )

            cursor.execute(
                f"SELECT {_SESSION_SELECT_COLUMNS} FROM study_sessions WHERE id = %s",
                (session_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="patch_study_session") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study session not found.")
    return _map_session_row(row)


@router.delete(
    "/{session_id}",
    response_model=DeleteResponse,
    summary="Delete a study session",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_study_session(session_id: SessionIdPath) -> DeleteResponse:
    try:
        result = execute_write("DELETE FROM study_sessions WHERE id = %s", (session_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_study_session") from err

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Study session not found.")

    return DeleteResponse(
        message="Study session deleted successfully.",
        deleted_id=session_id,
        resource="study_session",
    )


if __name__ == "__main__":
    assert _escape_like_pattern("50%_s!n") == "%50!%!_s!!n%"
    assert _normalize_search_term("   ") is None
    assert _normalize_search_term("  vector   notes ") == "vector notes"

    t0 = datetime(2026, 12, 18, 9, 0, 0)
    assert _derive_duration_minutes(t0, t0 + timedelta(minutes=75)) == 75
    assert _derive_duration_minutes(t0, t0 + timedelta(seconds=10)) == 1

    assert (
        _resolve_order_by(StudySessionSortField.ID, SortOrder.DESC, alias="ss")
        == "ss.id DESC"
    )
    assert (
        _resolve_order_by(StudySessionSortField.FOCUS_SCORE, SortOrder.ASC, alias="ss")
        == "ss.focus_score IS NULL, ss.focus_score ASC, ss.id ASC"
    )

    empty_join, empty_where, empty_params = _build_query_clauses(
        StudySessionFilterParams()
    )
    assert empty_join == ""
    assert empty_where == ""
    assert empty_params == []

    scoped_join, scoped_where, scoped_params = _build_query_clauses(
        StudySessionFilterParams(subject_id=1, min_focus_score=4),
        course_id=1,
        semester=1,
        active_only=True,
        search="100%_alg",
    )
    assert scoped_join == "INNER JOIN subjects s ON s.id = ss.subject_id"
    assert "ss.ended_at IS NULL" in scoped_where
    assert "ESCAPE '!'" in scoped_where
    assert scoped_params == [1, 1, 1, 4, "%100!%!_alg%"]

    agg = StudySessionAggregateResponse(
        days=7,
        total_sessions=5,
        active_sessions=1,
        total_minutes=300,
        average_duration_minutes=60.0,
        average_focus_score=4.2,
    )
    assert agg.total_hours == 5.0

    get_paths = [
        route.path for route in router.routes if "GET" in getattr(route, "methods", set())
    ]
    dynamic_idx = get_paths.index("/api/study-sessions/{session_id}")
    assert get_paths.index("/api/study-sessions/active") < dynamic_idx
    assert get_paths.index("/api/study-sessions/summary") < dynamic_idx

    print("All study_sessions router self-tests passed.")
