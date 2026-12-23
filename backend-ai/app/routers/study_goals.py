"""
REST API router for per-subject study goals (`study_goals`, 1:1 with `subjects`).

Endpoints:
- GET    /api/study-goals                          Paginated, filterable, sortable list.
- GET    /api/study-goals/summary                  Global/scoped hours, target score & coverage metrics.
- GET    /api/study-goals/by-subject/{subject_id}  Single-query lookup by subject ID.
- GET    /api/study-goals/{goal_id}                Single study goal lookup by primary key.
- POST   /api/study-goals                          Create study goal (201 + Location header).
- PUT    /api/study-goals/by-subject/{subject_id}  Race-free idempotent 1:1 upsert (201 or 200).
- PUT    /api/study-goals/{goal_id}                Full replacement with row-level lock (`FOR UPDATE`).
- PATCH  /api/study-goals/{goal_id}                Partial update over whitelisted columns only.
- DELETE /api/study-goals/by-subject/{subject_id}  Delete by subject ID with exact `deleted_id`.
- DELETE /api/study-goals/{goal_id}                Delete by primary key.

Performance & reliability highlights:
- Single connection pool checkout per HTTP request across reads and multi-step writes.
- Conditional `INNER JOIN subjects` on list queries (zero JOIN cost unless filtering
  by `course_id` or `semester`).
- Early short-circuit on list queries when `total == 0` or `offset >= total`.
- Single-query `subjects LEFT JOIN study_goals` for `/by-subject/{subject_id}` and `/summary`
  (1:0..1 cardinality prevents row fan-out and double counting).
- Parent-first `FOR UPDATE` locking (`subjects` -> `study_goals`) on idempotent upsert:
  eliminates duplicate-key races and avoids burning InnoDB `AUTO_INCREMENT` IDs on updates.
- Mode-independent `LIKE` wildcard escaping (`ESCAPE '!'`) and deterministic `id ASC` tie-breaking.
"""

import logging
import re
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from mysql.connector import errors as mysql_errors
from pydantic import ConfigDict, Field, ValidationError, computed_field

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
    AcademicInputModel,
    AcademicResponseModel,
    DEFAULT_PAGINATION_SIZE,
    DeleteResponse,
    ErrorResponse,
    MAX_PAGINATION_PAGE,
    MAX_PAGINATION_SIZE,
    PaginatedResponse,
    ShortNotesNullable,
    SortOrder,
    StudyGoalCreate,
    StudyGoalFilterParams,
    StudyGoalPatch,
    StudyGoalResponse,
    StudyGoalSortField,
    StudyGoalUpdate,
    TargetScore,
    WeeklyHoursTarget,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/study-goals", tags=["Study Goals"])

_LIKE_ESCAPE_CHAR = "!"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")

_STUDY_GOAL_SELECT_COLUMNS = (
    "id, subject_id, weekly_hours_target, target_score, notes"
)
_STUDY_GOAL_ALIASED_COLUMNS = (
    "sg.id, sg.subject_id, sg.weekly_hours_target, sg.target_score, sg.notes"
)

# Strict whitelists guarantee no untrusted identifier can ever reach SQL.
_PATCHABLE_COLUMNS: frozenset[str] = frozenset(
    {"subject_id", "weekly_hours_target", "target_score", "notes"}
)
_SORT_COLUMN_MAP: dict[str, str] = {
    StudyGoalSortField.ID.value: "id",
    StudyGoalSortField.SUBJECT_ID.value: "subject_id",
    StudyGoalSortField.WEEKLY_HOURS_TARGET.value: "weekly_hours_target",
    StudyGoalSortField.TARGET_SCORE.value: "target_score",
}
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
    404: {"model": ErrorResponse, "description": "Study goal, subject, or course not found."},
}
_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "A study goal already exists for this subject."},
}

GoalIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the study goal."),
]
SubjectIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the subject."),
]


# ==========================================
# ROUTER-LOCAL SCHEMAS (1:1 UPSERT & SUMMARY)
# ==========================================
class StudyGoalUpsertPayload(AcademicInputModel):
    """Payload for idempotent 1:1 upsert via `/by-subject/{subject_id}`."""

    weekly_hours_target: WeeklyHoursTarget
    target_score: TargetScore = 7.0
    notes: ShortNotesNullable = None

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "weekly_hours_target": 8.5,
                "target_score": 8.0,
                "notes": "Focus on problem sets and past exams.",
            }
        }
    )


class StudyGoalAggregateResponse(AcademicResponseModel):
    """Aggregated weekly study targets and goal coverage across subjects."""

    course_id: Optional[int] = None
    semester: Optional[int] = None
    total_subjects: int = Field(ge=0)
    configured_goals_count: int = Field(ge=0)
    total_weekly_hours_target: float = Field(ge=0.0)
    average_weekly_hours_target: Optional[float] = None
    min_weekly_hours_target: Optional[float] = None
    max_weekly_hours_target: Optional[float] = None
    average_target_score: Optional[float] = None

    @computed_field
    @property
    def missing_goals_count(self) -> int:
        return max(self.total_subjects - self.configured_goals_count, 0)

    @computed_field
    @property
    def coverage_percent(self) -> float:
        if self.total_subjects == 0:
            return 0.0
        return round((self.configured_goals_count / self.total_subjects) * 100.0, 2)

    @computed_field
    @property
    def estimated_daily_hours_avg(self) -> float:
        return round(self.total_weekly_hours_target / 7.0, 2)


# ==========================================
# INTERNAL HELPERS (SQL SAFETY & MAPPING)
# ==========================================
def _escape_like_pattern(term: str) -> str:
    """
    Escapes LIKE wildcards using '!' so matching behaves identically regardless
    of MySQL `NO_BACKSLASH_ESCAPES` SQL mode.
    """
    escaped = (
        term.replace(_LIKE_ESCAPE_CHAR, _LIKE_ESCAPE_CHAR * 2)
        .replace("%", f"{_LIKE_ESCAPE_CHAR}%")
        .replace("_", f"{_LIKE_ESCAPE_CHAR}_")
    )
    return f"%{escaped}%"


def _normalize_search_term(raw: Optional[str]) -> Optional[str]:
    """Collapses whitespace, turns blanks into None, and rejects control chars."""
    if raw is None:
        return None
    if _CONTROL_CHAR_RE.search(raw):
        raise HTTPException(
            status_code=422,
            detail="search: Text contains invalid control characters.",
        )
    cleaned = _WHITESPACE_RE.sub(" ", raw).strip()
    return cleaned if cleaned != "" else None


def _to_optional_rounded_float(value: Any, *, decimals: int = 2) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), decimals)


def _resolve_order_by(
    sort_by: StudyGoalSortField | str,
    sort_order: SortOrder | str,
    *,
    alias: str = "sg",
) -> str:
    """Builds a whitelisted ORDER BY clause with `id ASC` tie-breaking."""
    raw_col = sort_by.value if isinstance(sort_by, StudyGoalSortField) else str(sort_by)
    raw_dir = sort_order.value if isinstance(sort_order, SortOrder) else str(sort_order)

    col_name = _SORT_COLUMN_MAP.get(raw_col, "subject_id")
    direction = _SORT_DIRECTION_MAP.get(raw_dir, "ASC")

    primary = f"{alias}.{col_name} {direction}"
    if col_name != "id":
        return f"{primary}, {alias}.id ASC"
    return primary


def _build_query_clauses(
    filters: StudyGoalFilterParams,
    *,
    course_id: Optional[int] = None,
    semester: Optional[int] = None,
    search: Optional[str] = None,
    alias: str = "sg",
    subject_alias: str = "s",
) -> tuple[str, str, list[Any]]:
    """
    Constructs optional JOIN, parameterized WHERE clause, and bind parameters.
    Joins `subjects` only when `course_id` or `semester` filtering is requested.
    """
    clauses: list[str] = []
    params: list[Any] = []
    needs_subject_join = course_id is not None or semester is not None

    if course_id is not None:
        clauses.append(f"{subject_alias}.course_id = %s")
        params.append(course_id)

    if semester is not None:
        clauses.append(f"{subject_alias}.semester = %s")
        params.append(semester)

    if filters.subject_id is not None:
        clauses.append(f"{alias}.subject_id = %s")
        params.append(filters.subject_id)

    if filters.min_weekly_hours is not None:
        clauses.append(f"{alias}.weekly_hours_target >= %s")
        params.append(filters.min_weekly_hours)

    if filters.max_weekly_hours is not None:
        clauses.append(f"{alias}.weekly_hours_target <= %s")
        params.append(filters.max_weekly_hours)

    if filters.min_target_score is not None:
        clauses.append(f"{alias}.target_score >= %s")
        params.append(filters.min_target_score)

    if filters.max_target_score is not None:
        clauses.append(f"{alias}.target_score <= %s")
        params.append(filters.max_target_score)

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
    """Converts Pydantic ValidationError into a clean, client-safe summary."""
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(segment) for segment in err.get("loc", ()))
        msg = str(err.get("msg", "Invalid value."))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "Invalid query parameters."


def _get_study_goal_filters(
    subject_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Filter by subject ID.",
    ),
    min_weekly_hours: Optional[float] = Query(
        default=None,
        gt=0,
        le=168,
        description="Minimum weekly hours target (inclusive, up to 2 decimal places).",
    ),
    max_weekly_hours: Optional[float] = Query(
        default=None,
        gt=0,
        le=168,
        description="Maximum weekly hours target (inclusive, up to 2 decimal places).",
    ),
    min_target_score: Optional[float] = Query(
        default=None,
        ge=0,
        le=10,
        description="Minimum target score 0-10 (inclusive, up to 2 decimal places).",
    ),
    max_target_score: Optional[float] = Query(
        default=None,
        ge=0,
        le=10,
        description="Maximum target score 0-10 (inclusive, up to 2 decimal places).",
    ),
    sort_by: StudyGoalSortField = Query(
        default=StudyGoalSortField.SUBJECT_ID,
        description="Column used to sort results.",
    ),
    sort_order: SortOrder = Query(
        default=SortOrder.ASC,
        description="Sort direction (`asc` or `desc`).",
    ),
    page: int = Query(
        default=1,
        ge=1,
        le=MAX_PAGINATION_PAGE,
        description="1-based page number.",
    ),
    page_size: int = Query(
        default=DEFAULT_PAGINATION_SIZE,
        ge=1,
        le=MAX_PAGINATION_SIZE,
        description="Number of study goals per page (1-100).",
    ),
) -> StudyGoalFilterParams:
    """Validates and normalizes query parameters into `StudyGoalFilterParams`."""
    try:
        return StudyGoalFilterParams(
            subject_id=subject_id,
            min_weekly_hours=min_weekly_hours,
            max_weekly_hours=max_weekly_hours,
            min_target_score=min_target_score,
            max_target_score=max_target_score,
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


def _map_study_goal_row(row: dict[str, Any]) -> StudyGoalResponse:
    return StudyGoalResponse(
        id=int(row["id"]),
        subject_id=int(row["subject_id"]),
        weekly_hours_target=float(row["weekly_hours_target"]),
        target_score=float(row["target_score"]),
        notes=row["notes"],
    )


def _translate_db_error(
    err: mysql_errors.Error,
    *,
    operation: str,
    duplicate_detail: str = "A study goal already exists for this subject.",
    fk_child_detail: str = "Referenced subject does not exist.",
    fk_parent_detail: str = "Cannot delete study goal because dependent records exist.",
) -> HTTPException:
    """Maps MySQL exceptions to safe, accurate HTTP responses and logs internals."""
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
        detail="Unexpected database error while processing the study goal request.",
    )


# ==========================================
# READ ENDPOINTS (STATIC ROUTES FIRST!)
# ==========================================
@router.get(
    "",
    response_model=PaginatedResponse[StudyGoalResponse],
    summary="List study goals",
    description=(
        "Returns a paginated, filterable, and deterministically sorted list of study goals. "
        "Joins `subjects` only when `course_id` or `semester` filters are provided."
    ),
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_study_goals(
    filters: Annotated[StudyGoalFilterParams, Depends(_get_study_goal_filters)],
    course_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional filter to include only goals belonging to a specific course ID.",
    ),
    semester: Optional[int] = Query(
        default=None,
        ge=1,
        le=2,
        description="Optional filter by the subject's semester (`1` or `2`).",
    ),
    search: Optional[str] = Query(
        default=None,
        max_length=255,
        description="Optional search term matched against study goal notes.",
    ),
) -> PaginatedResponse[StudyGoalResponse]:
    cleaned_search = _normalize_search_term(search)
    join_sql, where_sql, params = _build_query_clauses(
        filters,
        course_id=course_id,
        semester=semester,
        search=cleaned_search,
        alias="sg",
        subject_alias="s",
    )
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="sg")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM study_goals sg {join_sql} {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            # Avoid a wasted data query when no rows match or the page is past the end.
            if total == 0 or filters.offset >= total:
                return PaginatedResponse[StudyGoalResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_STUDY_GOAL_ALIASED_COLUMNS}
                FROM study_goals sg
                {join_sql}
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_study_goals") from err

    return PaginatedResponse[StudyGoalResponse].build(
        items=[_map_study_goal_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/summary",
    response_model=StudyGoalAggregateResponse,
    summary="Summarize study goals and coverage",
    description=(
        "Computes total weekly target hours, score averages, and how many subjects "
        "already have a configured goal in a single LEFT JOIN pass. "
        "Optionally scoped by `course_id` and/or `semester`."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_study_goals_summary(
    course_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional course ID scope. Returns 404 if the course does not exist.",
    ),
    semester: Optional[int] = Query(
        default=None,
        ge=1,
        le=2,
        description="Optional semester filter (`1` or `2`).",
    ),
) -> StudyGoalAggregateResponse:
    clauses: list[str] = []
    params: list[Any] = []

    if course_id is not None:
        clauses.append("s.course_id = %s")
        params.append(course_id)
    if semester is not None:
        clauses.append("s.semester = %s")
        params.append(semester)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            if course_id is not None:
                cursor.execute("SELECT id FROM courses WHERE id = %s", (course_id,))
                if cursor.fetchone() is None:
                    raise HTTPException(status_code=404, detail="Course not found.")

            summary_sql = f"""
                SELECT
                    COUNT(s.id) AS total_subjects,
                    COUNT(sg.id) AS configured_goals_count,
                    COALESCE(SUM(sg.weekly_hours_target), 0.0) AS total_weekly_hours_target,
                    AVG(sg.weekly_hours_target) AS average_weekly_hours_target,
                    MIN(sg.weekly_hours_target) AS min_weekly_hours_target,
                    MAX(sg.weekly_hours_target) AS max_weekly_hours_target,
                    AVG(sg.target_score) AS average_target_score
                FROM subjects s
                LEFT JOIN study_goals sg ON sg.subject_id = s.id
                {where_sql}
            """
            if params:
                cursor.execute(summary_sql, tuple(params))
            else:
                cursor.execute(summary_sql)
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_study_goals_summary") from err

    if row is None:
        return StudyGoalAggregateResponse(
            course_id=course_id,
            semester=semester,
            total_subjects=0,
            configured_goals_count=0,
            total_weekly_hours_target=0.0,
        )

    return StudyGoalAggregateResponse(
        course_id=course_id,
        semester=semester,
        total_subjects=int(row["total_subjects"] or 0),
        configured_goals_count=int(row["configured_goals_count"] or 0),
        total_weekly_hours_target=round(
            float(row["total_weekly_hours_target"] or 0.0), 2
        ),
        average_weekly_hours_target=_to_optional_rounded_float(
            row.get("average_weekly_hours_target")
        ),
        min_weekly_hours_target=_to_optional_rounded_float(
            row.get("min_weekly_hours_target")
        ),
        max_weekly_hours_target=_to_optional_rounded_float(
            row.get("max_weekly_hours_target")
        ),
        average_target_score=_to_optional_rounded_float(
            row.get("average_target_score")
        ),
    )


@router.get(
    "/by-subject/{subject_id}",
    response_model=StudyGoalResponse,
    summary="Get study goal by subject ID",
    description=(
        "Fetches the 1:1 study goal attached to a subject in a single SQL query, "
        "distinguishing clearly between a missing subject and a missing goal."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_study_goal_by_subject(subject_id: SubjectIdPath) -> StudyGoalResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                """
                SELECT
                    s.id AS subject_exists_id,
                    sg.id,
                    sg.subject_id,
                    sg.weekly_hours_target,
                    sg.target_score,
                    sg.notes
                FROM subjects s
                LEFT JOIN study_goals sg ON sg.subject_id = s.id
                WHERE s.id = %s
                """,
                (subject_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_study_goal_by_subject") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Subject not found.")
    if row["id"] is None:
        raise HTTPException(
            status_code=404,
            detail="No study goal exists for this subject.",
        )
    return _map_study_goal_row(row)


@router.get(
    "/{goal_id}",
    response_model=StudyGoalResponse,
    summary="Get a study goal by ID",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_study_goal(goal_id: GoalIdPath) -> StudyGoalResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_STUDY_GOAL_SELECT_COLUMNS} FROM study_goals WHERE id = %s",
                (goal_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_study_goal") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study goal not found.")
    return _map_study_goal_row(row)


# ==========================================
# WRITE ENDPOINTS (ATOMIC SINGLE-CHECKOUT)
# ==========================================
@router.post(
    "",
    response_model=StudyGoalResponse,
    status_code=201,
    summary="Create a new study goal",
    description="Creates the 1:1 study goal for a subject and returns a `Location` header.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def create_study_goal(data: StudyGoalCreate, response: Response) -> StudyGoalResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                INSERT INTO study_goals (
                    subject_id, weekly_hours_target, target_score, notes
                )
                VALUES (%s, %s, %s, %s)
                """,
                (
                    data.subject_id,
                    data.weekly_hours_target,
                    data.target_score,
                    data.notes,
                ),
            )
            new_id = int(cursor.lastrowid)

            cursor.execute(
                f"SELECT {_STUDY_GOAL_SELECT_COLUMNS} FROM study_goals WHERE id = %s",
                (new_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="create_study_goal") from err

    if row is None:
        logger.error("Study goal %d inserted but could not be reloaded.", new_id)
        raise HTTPException(
            status_code=500,
            detail="Study goal was created but could not be retrieved.",
        )

    created = _map_study_goal_row(row)
    response.headers["Location"] = f"/api/study-goals/{created.id}"
    return created


@router.put(
    "/by-subject/{subject_id}",
    response_model=StudyGoalResponse,
    summary="Create or replace a subject's study goal (upsert)",
    description=(
        "Idempotently creates (`201 Created`) or replaces (`200 OK`) the 1:1 study goal "
        "for the specified subject. Serializes on the parent subject row lock first to "
        "prevent duplicate-key races and avoid wasting `AUTO_INCREMENT` IDs on updates."
    ),
    responses={
        200: {"model": StudyGoalResponse, "description": "Existing study goal updated."},
        201: {"model": StudyGoalResponse, "description": "New study goal created."},
        **_NOT_FOUND_RESPONSE,
        **_CONFLICT_RESPONSE,
        **_COMMON_DB_ERROR_RESPONSES,
    },
)
def upsert_study_goal_by_subject(
    subject_id: SubjectIdPath,
    data: StudyGoalUpsertPayload,
    response: Response,
) -> StudyGoalResponse:
    is_created = False
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            # Parent-first lock serializes concurrent upserts for the same subject cleanly.
            cursor.execute(
                "SELECT id FROM subjects WHERE id = %s FOR UPDATE",
                (subject_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Subject not found.")

            cursor.execute(
                "SELECT id FROM study_goals WHERE subject_id = %s FOR UPDATE",
                (subject_id,),
            )
            existing = cursor.fetchone()

            if existing is None:
                cursor.execute(
                    """
                    INSERT INTO study_goals (
                        subject_id, weekly_hours_target, target_score, notes
                    )
                    VALUES (%s, %s, %s, %s)
                    """,
                    (
                        subject_id,
                        data.weekly_hours_target,
                        data.target_score,
                        data.notes,
                    ),
                )
                target_id = int(cursor.lastrowid)
                is_created = True
            else:
                target_id = int(existing["id"])
                cursor.execute(
                    """
                    UPDATE study_goals
                    SET weekly_hours_target = %s, target_score = %s, notes = %s
                    WHERE id = %s
                    """,
                    (
                        data.weekly_hours_target,
                        data.target_score,
                        data.notes,
                        target_id,
                    ),
                )

            cursor.execute(
                f"SELECT {_STUDY_GOAL_SELECT_COLUMNS} FROM study_goals WHERE id = %s",
                (target_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="upsert_study_goal_by_subject") from err

    if row is None:
        logger.error("Study goal %d saved via upsert but could not be reloaded.", target_id)
        raise HTTPException(
            status_code=500,
            detail="Study goal was saved but could not be retrieved.",
        )

    goal = _map_study_goal_row(row)
    if is_created:
        response.status_code = 201
        response.headers["Location"] = f"/api/study-goals/{goal.id}"
    else:
        response.status_code = 200
    return goal


@router.put(
    "/{goal_id}",
    response_model=StudyGoalResponse,
    summary="Replace a study goal",
    description="Performs a full replacement of an existing study goal inside a single row-locked transaction.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_study_goal(goal_id: GoalIdPath, data: StudyGoalUpdate) -> StudyGoalResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM study_goals WHERE id = %s FOR UPDATE",
                (goal_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Study goal not found.")

            cursor.execute(
                """
                UPDATE study_goals
                SET subject_id = %s, weekly_hours_target = %s, target_score = %s, notes = %s
                WHERE id = %s
                """,
                (
                    data.subject_id,
                    data.weekly_hours_target,
                    data.target_score,
                    data.notes,
                    goal_id,
                ),
            )

            cursor.execute(
                f"SELECT {_STUDY_GOAL_SELECT_COLUMNS} FROM study_goals WHERE id = %s",
                (goal_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_study_goal") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study goal not found.")
    return _map_study_goal_row(row)


@router.patch(
    "/{goal_id}",
    response_model=StudyGoalResponse,
    summary="Partially update a study goal",
    description=(
        "Updates only the fields explicitly supplied in the JSON body. "
        "`notes` can be cleared with `null`; required columns reject explicit `null`."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def patch_study_goal(goal_id: GoalIdPath, data: StudyGoalPatch) -> StudyGoalResponse:
    updates = data.to_update_dict()
    safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]
    if not safe_fields:
        raise HTTPException(status_code=422, detail="No updatable fields provided.")

    set_clause = ", ".join(f"{field} = %s" for field in safe_fields)
    update_params = tuple(updates[field] for field in safe_fields) + (goal_id,)

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM study_goals WHERE id = %s FOR UPDATE",
                (goal_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Study goal not found.")

            cursor.execute(
                f"UPDATE study_goals SET {set_clause} WHERE id = %s",
                update_params,
            )

            cursor.execute(
                f"SELECT {_STUDY_GOAL_SELECT_COLUMNS} FROM study_goals WHERE id = %s",
                (goal_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="patch_study_goal") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study goal not found.")
    return _map_study_goal_row(row)


@router.delete(
    "/by-subject/{subject_id}",
    response_model=DeleteResponse,
    summary="Delete a study goal by subject ID",
    description="Deletes the 1:1 study goal attached to the specified subject, returning its primary key.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_study_goal_by_subject(subject_id: SubjectIdPath) -> DeleteResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM study_goals WHERE subject_id = %s FOR UPDATE",
                (subject_id,),
            )
            existing = cursor.fetchone()
            if existing is None:
                cursor.execute("SELECT id FROM subjects WHERE id = %s", (subject_id,))
                if cursor.fetchone() is None:
                    raise HTTPException(status_code=404, detail="Subject not found.")
                raise HTTPException(
                    status_code=404,
                    detail="No study goal exists for this subject.",
                )

            deleted_goal_id = int(existing["id"])
            cursor.execute("DELETE FROM study_goals WHERE id = %s", (deleted_goal_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_study_goal_by_subject") from err

    return DeleteResponse(
        message="Study goal deleted successfully.",
        deleted_id=deleted_goal_id,
        resource="study_goal",
    )


@router.delete(
    "/{goal_id}",
    response_model=DeleteResponse,
    summary="Delete a study goal",
    description="Deletes a study goal by its primary key.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_study_goal(goal_id: GoalIdPath) -> DeleteResponse:
    try:
        result = execute_write("DELETE FROM study_goals WHERE id = %s", (goal_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_study_goal") from err

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Study goal not found.")

    return DeleteResponse(
        message="Study goal deleted successfully.",
        deleted_id=goal_id,
        resource="study_goal",
    )


# ==========================================
# SELF-TEST (python -m app.routers.study_goals)
# ==========================================
if __name__ == "__main__":
    from decimal import Decimal

    # Pure unit checks (no database connection required)
    assert _escape_like_pattern("80%_h!x") == "%80!%!_h!!x%"
    assert _normalize_search_term("   ") is None
    assert _normalize_search_term("  past   exams ") == "past exams"

    assert (
        _resolve_order_by(StudyGoalSortField.ID, SortOrder.DESC, alias="sg")
        == "sg.id DESC"
    )
    assert (
        _resolve_order_by(StudyGoalSortField.TARGET_SCORE, SortOrder.DESC, alias="sg")
        == "sg.target_score DESC, sg.id ASC"
    )

    # No JOIN when only study_goals columns are filtered
    empty_join, empty_where, empty_params = _build_query_clauses(StudyGoalFilterParams())
    assert empty_join == ""
    assert empty_where == ""
    assert empty_params == []

    notes_join, notes_where, notes_params = _build_query_clauses(
        StudyGoalFilterParams(min_weekly_hours=4.0, max_target_score=9.5),
        search="100%_test",
    )
    assert notes_join == ""
    assert "sg.weekly_hours_target >= %s" in notes_where
    assert "sg.target_score <= %s" in notes_where
    assert "ESCAPE '!'" in notes_where
    assert notes_params == [4.0, 9.5, "%100!%!_test%"]

    # Conditional INNER JOIN activated when filtering by course_id or semester
    scoped_join, scoped_where, scoped_params = _build_query_clauses(
        StudyGoalFilterParams(subject_id=1),
        course_id=1,
        semester=2,
    )
    assert scoped_join == "INNER JOIN subjects s ON s.id = sg.subject_id"
    assert "s.course_id = %s" in scoped_where
    assert "s.semester = %s" in scoped_where
    assert "sg.subject_id = %s" in scoped_where
    assert scoped_params == [1, 2, 1]

    # Inverted ranges must translate to HTTP 422
    for label, kwargs in (
        ("hours", {"min_weekly_hours": 10.0, "max_weekly_hours": 5.0}),
        ("score", {"min_target_score": 9.0, "max_target_score": 6.0}),
    ):
        try:
            _get_study_goal_filters(
                subject_id=None,
                min_weekly_hours=kwargs.get("min_weekly_hours"),
                max_weekly_hours=kwargs.get("max_weekly_hours"),
                min_target_score=kwargs.get("min_target_score"),
                max_target_score=kwargs.get("max_target_score"),
                sort_by=StudyGoalSortField.SUBJECT_ID,
                sort_order=SortOrder.ASC,
                page=1,
                page_size=20,
            )
        except HTTPException as exc:
            assert exc.status_code == 422, label
        else:
            raise AssertionError(f"Expected HTTPException(422) for inverted {label} range.")

    # Mapper Decimal conversion & upsert payload validation
    mapped = _map_study_goal_row(
        {
            "id": 2,
            "subject_id": 1,
            "weekly_hours_target": Decimal("8.50"),
            "target_score": Decimal("8.00"),
            "notes": "Focus on exams.",
        }
    )
    assert mapped.weekly_hours_target == 8.5
    assert mapped.target_score == 8.0

    upsert_payload = StudyGoalUpsertPayload(weekly_hours_target=6.5, notes="   ")
    assert upsert_payload.weekly_hours_target == 6.5
    assert upsert_payload.target_score == 7.0
    assert upsert_payload.notes is None
    assert StudyGoalUpsertPayload.model_config.get("extra") == "forbid"
    try:
        StudyGoalUpsertPayload(weekly_hours_target=6.5, unknown=1)  # type: ignore[call-arg]
    except ValidationError:
        pass
    else:
        raise AssertionError("Expected ValidationError for extra field on upsert payload.")

    # Aggregate computed fields (normal and empty cases)
    agg = StudyGoalAggregateResponse(
        course_id=1,
        semester=1,
        total_subjects=4,
        configured_goals_count=3,
        total_weekly_hours_target=21.0,
        average_weekly_hours_target=7.0,
        min_weekly_hours_target=5.0,
        max_weekly_hours_target=9.0,
        average_target_score=8.25,
    )
    assert agg.missing_goals_count == 1
    assert agg.coverage_percent == 75.0
    assert agg.estimated_daily_hours_avg == 3.0

    empty_agg = StudyGoalAggregateResponse(
        total_subjects=0,
        configured_goals_count=0,
        total_weekly_hours_target=0.0,
    )
    assert empty_agg.missing_goals_count == 0
    assert empty_agg.coverage_percent == 0.0
    assert empty_agg.estimated_daily_hours_avg == 0.0

    # Confirm static routes are registered before dynamic `/{goal_id}`
    get_paths = [
        route.path for route in router.routes if "GET" in getattr(route, "methods", set())
    ]
    assert get_paths.index("/api/study-goals/summary") < get_paths.index(
        "/api/study-goals/{goal_id}"
    )
    assert get_paths.index("/api/study-goals/by-subject/{subject_id}") < get_paths.index(
        "/api/study-goals/{goal_id}"
    )

    print("All study_goals router self-tests passed.")