"""
REST API router for academic exams (`exams`).

Endpoints:
- GET    /api/exams                                    Paginated, filterable, sortable list.
- GET    /api/exams/upcoming                           Countdown feed with subject metadata and topic progress.
- GET    /api/exams/details                            Paginated list enriched with ordered topics & progress rollups.
- GET    /api/exams/subject-grade-weights/{subject_id} Checks if a subject's exam weights sum to 100%.
- GET    /api/exams/{exam_id}                          Single exam lookup by primary key.
- GET    /api/exams/{exam_id}/detail                   Single exam enriched with ordered topics and stats.
- GET    /api/exams/{exam_id}/weight-summary           Checks if an exam's topic weights sum to 100%.
- GET    /api/exams/{exam_id}/topics                   Ordered topics belonging to one exam (status/difficulty filters).
- POST   /api/exams                                    Create exam (returns 201 + Location header).
- PUT    /api/exams/{exam_id}                          Full replacement with row-level lock (`FOR UPDATE`).
- PATCH  /api/exams/{exam_id}                          Partial update over whitelisted columns only.
- DELETE /api/exams/{exam_id}                          Delete exam (cascades to dependent topics/materials).

Performance & reliability highlights:
- Single connection pool checkout per HTTP request across reads and multi-step writes.
- Conditional `INNER JOIN subjects` on list queries (zero JOIN cost unless filtering
  by `course_id` or `semester`).
- Early short-circuit on list endpoints when `total == 0` or `offset >= total`.
- Batched O(1) `IN (...)` enrichment on `/upcoming` and `/details` (zero N+1 loops).
- Single-query `exams LEFT JOIN topics` for `/weight-summary` (100% ONLY_FULL_GROUP_BY safe).
- Consistent `upcoming` boundary using Python's `date.today()` passed via `%s` so SQL
  filtering and `ExamResponse.is_upcoming` always agree.
- Mode-independent `LIKE` wildcard escaping (`ESCAPE '!'`) and deterministic `id ASC` tie-breaking.
"""

from datetime import date, datetime, timedelta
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
    ExamCreate,
    ExamDetailResponse,
    ExamFilterParams,
    ExamPatch,
    ExamResponse,
    ExamSortField,
    ExamType,
    ExamUpdate,
    ExamWeightSummary,
    MAX_PAGINATION_PAGE,
    MAX_PAGINATION_SIZE,
    PaginatedResponse,
    SortOrder,
    TopicResponse,
    TopicStatus,
    WEIGHT_BALANCE_TOLERANCE,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/exams", tags=["Exams"])

_LIKE_ESCAPE_CHAR = "!"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")

_EXAM_SELECT_COLUMNS = (
    "id, subject_id, name, exam_type, exam_date, "
    "duration_minutes, grade_weight, penalty_per_wrong, notes"
)
_EXAM_ALIASED_COLUMNS = (
    "e.id, e.subject_id, e.name, e.exam_type, e.exam_date, "
    "e.duration_minutes, e.grade_weight, e.penalty_per_wrong, e.notes"
)
_TOPIC_SELECT_COLUMNS = (
    "id, exam_id, topic_number, title, description, "
    "difficulty, exam_weight, estimated_hours, status"
)

# Strict whitelists guarantee no untrusted identifier can ever reach SQL.
_PATCHABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "subject_id",
        "name",
        "exam_type",
        "exam_date",
        "duration_minutes",
        "grade_weight",
        "penalty_per_wrong",
        "notes",
    }
)
_SORT_COLUMN_MAP: dict[str, str] = {
    ExamSortField.ID.value: "id",
    ExamSortField.SUBJECT_ID.value: "subject_id",
    ExamSortField.NAME.value: "name",
    ExamSortField.EXAM_TYPE.value: "exam_type",
    ExamSortField.EXAM_DATE.value: "exam_date",
    ExamSortField.DURATION_MINUTES.value: "duration_minutes",
    ExamSortField.GRADE_WEIGHT.value: "grade_weight",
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
    404: {"model": ErrorResponse, "description": "Exam or referenced subject not found."},
}
_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Duplicate exam or dependent records."},
}

ExamIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the exam."),
]
SubjectIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the subject."),
]


# ==========================================
# ROUTER-LOCAL SCHEMAS (UPCOMING & WEIGHT CHECK)
# ==========================================
class UpcomingExamResponse(ExamResponse):
    """Upcoming exam enriched with subject identity and live topic progress."""

    subject_name: str
    subject_code: Optional[str] = None
    subject_color_hex: str
    total_topics: int = Field(default=0, ge=0)
    mastered_topics: int = Field(default=0, ge=0)
    total_topic_weight: float = Field(default=0.0, ge=0.0)

    @computed_field
    @property
    def completion_rate_percent(self) -> float:
        if self.total_topics == 0:
            return 0.0
        return round((self.mastered_topics / self.total_topics) * 100.0, 2)


class SubjectGradeWeightItem(AcademicResponseModel):
    """Compact exam entry inside a subject's grade weight breakdown."""

    id: int
    name: str
    exam_type: ExamType
    exam_date: date
    grade_weight: float


class SubjectGradeWeightSummary(AcademicResponseModel):
    """Diagnostic checking whether a subject's exams total 100% of the final grade."""

    subject_id: int
    total_exams: int = Field(ge=0)
    total_grade_weight: float = Field(ge=0.0)
    exams: list[SubjectGradeWeightItem] = Field(default_factory=list)

    @computed_field
    @property
    def remaining_weight(self) -> float:
        return round(100.0 - self.total_grade_weight, 2)

    @computed_field
    @property
    def is_balanced(self) -> bool:
        return (
            self.total_exams > 0
            and abs(self.total_grade_weight - 100.0) <= WEIGHT_BALANCE_TOLERANCE
        )

    @computed_field
    @property
    def over_allocated(self) -> bool:
        return self.total_grade_weight > (100.0 + WEIGHT_BALANCE_TOLERANCE)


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


def _build_in_placeholders(count: int) -> str:
    """Generates a literal `%s, %s, ...` placeholder list of exact length `count`."""
    if count <= 0:
        raise ValueError("Placeholder count must be a positive integer.")
    return ", ".join(["%s"] * count)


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


def _coerce_date(raw_value: Any) -> date:
    if isinstance(raw_value, datetime):
        return raw_value.date()
    return raw_value


def _resolve_order_by(
    sort_by: ExamSortField | str,
    sort_order: SortOrder | str,
    *,
    alias: str = "e",
) -> str:
    """Builds a whitelisted ORDER BY clause with `id ASC` tie-breaking."""
    raw_col = sort_by.value if isinstance(sort_by, ExamSortField) else str(sort_by)
    raw_dir = sort_order.value if isinstance(sort_order, SortOrder) else str(sort_order)

    col_name = _SORT_COLUMN_MAP.get(raw_col, "exam_date")
    direction = _SORT_DIRECTION_MAP.get(raw_dir, "ASC")

    primary = f"{alias}.{col_name} {direction}"
    if col_name != "id":
        return f"{primary}, {alias}.id ASC"
    return primary


def _build_query_clauses(
    filters: ExamFilterParams,
    *,
    course_id: Optional[int] = None,
    semester: Optional[int] = None,
    reference_date: Optional[date] = None,
    alias: str = "e",
    subject_alias: str = "s",
) -> tuple[str, str, list[Any]]:
    """
    Constructs optional JOIN, parameterized WHERE clause, and bind parameters.
    Joins `subjects` only when `course_id` or `semester` filtering is requested.
    """
    clauses: list[str] = []
    params: list[Any] = []
    needs_subject_join = course_id is not None or semester is not None
    today = reference_date if reference_date is not None else date.today()

    if course_id is not None:
        clauses.append(f"{subject_alias}.course_id = %s")
        params.append(course_id)

    if semester is not None:
        clauses.append(f"{subject_alias}.semester = %s")
        params.append(semester)

    if filters.subject_id is not None:
        clauses.append(f"{alias}.subject_id = %s")
        params.append(filters.subject_id)

    if filters.exam_type is not None:
        raw_type = (
            filters.exam_type.value
            if isinstance(filters.exam_type, ExamType)
            else str(filters.exam_type)
        )
        clauses.append(f"{alias}.exam_type = %s")
        params.append(raw_type)

    if filters.exam_date_from is not None:
        clauses.append(f"{alias}.exam_date >= %s")
        params.append(filters.exam_date_from)

    if filters.exam_date_to is not None:
        clauses.append(f"{alias}.exam_date <= %s")
        params.append(filters.exam_date_to)

    if filters.upcoming_only is True:
        clauses.append(f"{alias}.exam_date >= %s")
        params.append(today)
    elif filters.upcoming_only is False:
        clauses.append(f"{alias}.exam_date < %s")
        params.append(today)

    if filters.min_grade_weight is not None:
        clauses.append(f"{alias}.grade_weight >= %s")
        params.append(filters.min_grade_weight)

    if filters.max_grade_weight is not None:
        clauses.append(f"{alias}.grade_weight <= %s")
        params.append(filters.max_grade_weight)

    if filters.search is not None:
        like_term = _escape_like_pattern(filters.search)
        clauses.append(
            f"({alias}.name LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}' "
            f"OR {alias}.notes LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}')"
        )
        params.extend([like_term, like_term])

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


def _get_exam_filters(
    subject_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Filter exams belonging to a specific subject ID.",
    ),
    exam_type: Optional[ExamType] = Query(
        default=None,
        description="Filter by exam type (`midterm`, `final`, `retake`, `quiz`, `assignment`).",
    ),
    exam_date_from: Optional[date] = Query(
        default=None,
        description="Lower inclusive exam date bound (`YYYY-MM-DD`).",
    ),
    exam_date_to: Optional[date] = Query(
        default=None,
        description="Upper inclusive exam date bound (`YYYY-MM-DD`).",
    ),
    upcoming_only: Optional[bool] = Query(
        default=None,
        description="If `true`, returns exams dated today or later; if `false`, only past exams.",
    ),
    min_grade_weight: Optional[float] = Query(
        default=None,
        ge=0,
        le=100,
        description="Minimum grade weight percentage (inclusive, up to 2 decimal places).",
    ),
    max_grade_weight: Optional[float] = Query(
        default=None,
        ge=0,
        le=100,
        description="Maximum grade weight percentage (inclusive, up to 2 decimal places).",
    ),
    search: Optional[str] = Query(
        default=None,
        max_length=120,
        description="Search term matched against exam name and notes.",
    ),
    sort_by: ExamSortField = Query(
        default=ExamSortField.EXAM_DATE,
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
        description="Number of exams per page (1-100).",
    ),
) -> ExamFilterParams:
    """Validates and normalizes query parameters into `ExamFilterParams`."""
    try:
        return ExamFilterParams(
            subject_id=subject_id,
            exam_type=exam_type,
            exam_date_from=exam_date_from,
            exam_date_to=exam_date_to,
            upcoming_only=upcoming_only,
            min_grade_weight=min_grade_weight,
            max_grade_weight=max_grade_weight,
            search=search,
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


def _map_exam_row(row: dict[str, Any]) -> ExamResponse:
    return ExamResponse(
        id=int(row["id"]),
        subject_id=int(row["subject_id"]),
        name=row["name"],
        exam_type=ExamType(row["exam_type"]),
        exam_date=_coerce_date(row["exam_date"]),
        duration_minutes=int(row["duration_minutes"]),
        grade_weight=float(row["grade_weight"]),
        penalty_per_wrong=float(row["penalty_per_wrong"]),
        notes=row["notes"],
    )


def _map_topic_row(row: dict[str, Any]) -> TopicResponse:
    return TopicResponse(
        id=int(row["id"]),
        exam_id=int(row["exam_id"]),
        topic_number=int(row["topic_number"]),
        title=row["title"],
        description=row["description"],
        difficulty=int(row["difficulty"]),
        exam_weight=float(row["exam_weight"]),
        estimated_hours=(
            float(row["estimated_hours"])
            if row["estimated_hours"] is not None
            else None
        ),
        status=TopicStatus(row["status"]),
    )


def _load_topics_by_exam_id(
    cursor: Any,
    exam_ids: tuple[int, ...],
) -> dict[int, list[TopicResponse]]:
    """Loads ordered topics for a batch of exam IDs in a single indexed query."""
    if not exam_ids:
        return {}

    placeholders = _build_in_placeholders(len(exam_ids))
    cursor.execute(
        f"""
        SELECT {_TOPIC_SELECT_COLUMNS}
        FROM topics
        WHERE exam_id IN ({placeholders})
        ORDER BY exam_id ASC, topic_number ASC, id ASC
        """,
        exam_ids,
    )
    grouped: dict[int, list[TopicResponse]] = {exam_id: [] for exam_id in exam_ids}
    for topic_row in cursor.fetchall():
        topic = _map_topic_row(topic_row)
        grouped.setdefault(topic.exam_id, []).append(topic)
    return grouped


def _build_exam_detail(
    row: dict[str, Any],
    topics: list[TopicResponse],
) -> ExamDetailResponse:
    return ExamDetailResponse(
        id=int(row["id"]),
        subject_id=int(row["subject_id"]),
        name=row["name"],
        exam_type=ExamType(row["exam_type"]),
        exam_date=_coerce_date(row["exam_date"]),
        duration_minutes=int(row["duration_minutes"]),
        grade_weight=float(row["grade_weight"]),
        penalty_per_wrong=float(row["penalty_per_wrong"]),
        notes=row["notes"],
        topics=topics,
    )


def _translate_db_error(
    err: mysql_errors.Error,
    *,
    operation: str,
    duplicate_detail: str = "An exam with that name already exists for this subject.",
    fk_child_detail: str = "Referenced subject does not exist.",
    fk_parent_detail: str = "Cannot delete exam because dependent records exist.",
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
        detail="Unexpected database error while processing the exam request.",
    )


# ==========================================
# READ ENDPOINTS (STATIC ROUTES FIRST!)
# ==========================================
@router.get(
    "",
    response_model=PaginatedResponse[ExamResponse],
    summary="List exams",
    description=(
        "Returns a paginated, filterable, and deterministically sorted list of exams. "
        "Joins `subjects` only when `course_id` or `semester` filters are provided."
    ),
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_exams(
    filters: Annotated[ExamFilterParams, Depends(_get_exam_filters)],
    course_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional filter to include only exams belonging to a specific course ID.",
    ),
    semester: Optional[int] = Query(
        default=None,
        ge=1,
        le=2,
        description="Optional filter by the parent subject's semester (`1` or `2`).",
    ),
) -> PaginatedResponse[ExamResponse]:
    join_sql, where_sql, params = _build_query_clauses(
        filters,
        course_id=course_id,
        semester=semester,
        alias="e",
        subject_alias="s",
    )
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="e")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM exams e {join_sql} {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            # Avoid a wasted data query when no rows match or the page is past the end.
            if total == 0 or filters.offset >= total:
                return PaginatedResponse[ExamResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_EXAM_ALIASED_COLUMNS}
                FROM exams e
                {join_sql}
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_exams") from err

    return PaginatedResponse[ExamResponse].build(
        items=[_map_exam_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/upcoming",
    response_model=list[UpcomingExamResponse],
    summary="List upcoming exams countdown",
    description=(
        "Returns upcoming exams (dated today or later) ordered chronologically, "
        "enriched with parent subject identity and topic mastery progress in a single "
        "batched aggregation query."
    ),
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_upcoming_exams(
    course_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional course ID filter.",
    ),
    subject_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional subject ID filter.",
    ),
    exam_type: Optional[ExamType] = Query(
        default=None,
        description="Optional exam type filter.",
    ),
    within_days: Optional[int] = Query(
        default=None,
        ge=0,
        le=3650,
        description="If provided, restricts results to exams within the next N days (inclusive).",
    ),
    limit: int = Query(
        default=10,
        ge=1,
        le=50,
        description="Maximum number of upcoming exams to return (1-50).",
    ),
) -> list[UpcomingExamResponse]:
    today = date.today()
    clauses = ["e.exam_date >= %s"]
    params: list[Any] = [today]

    if within_days is not None:
        clauses.append("e.exam_date <= %s")
        params.append(today + timedelta(days=within_days))
    if course_id is not None:
        clauses.append("s.course_id = %s")
        params.append(course_id)
    if subject_id is not None:
        clauses.append("e.subject_id = %s")
        params.append(subject_id)
    if exam_type is not None:
        clauses.append("e.exam_type = %s")
        params.append(exam_type.value)

    where_sql = " AND ".join(clauses)

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"""
                SELECT
                    {_EXAM_ALIASED_COLUMNS},
                    s.name AS subject_name,
                    s.code AS subject_code,
                    s.color_hex AS subject_color_hex
                FROM exams e
                INNER JOIN subjects s ON s.id = e.subject_id
                WHERE {where_sql}
                ORDER BY e.exam_date ASC, e.id ASC
                LIMIT %s
                """,
                (*params, limit),
            )
            rows = cursor.fetchall()
            if not rows:
                return []

            exam_ids = tuple(int(row["id"]) for row in rows)
            placeholders = _build_in_placeholders(len(exam_ids))
            cursor.execute(
                f"""
                SELECT
                    exam_id,
                    COUNT(*) AS total_topics,
                    COALESCE(SUM(CASE WHEN status = 'mastered' THEN 1 ELSE 0 END), 0) AS mastered_topics,
                    COALESCE(SUM(exam_weight), 0.0) AS total_topic_weight
                FROM topics
                WHERE exam_id IN ({placeholders})
                GROUP BY exam_id
                """,
                exam_ids,
            )
            stats_by_exam: dict[int, tuple[int, int, float]] = {}
            for stat_row in cursor.fetchall():
                stats_by_exam[int(stat_row["exam_id"])] = (
                    int(stat_row["total_topics"] or 0),
                    int(stat_row["mastered_topics"] or 0),
                    round(float(stat_row["total_topic_weight"] or 0.0), 2),
                )
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_upcoming_exams") from err

    items: list[UpcomingExamResponse] = []
    for row in rows:
        exam_id = int(row["id"])
        total_topics, mastered_topics, total_topic_weight = stats_by_exam.get(
            exam_id, (0, 0, 0.0)
        )
        items.append(
            UpcomingExamResponse(
                id=exam_id,
                subject_id=int(row["subject_id"]),
                name=row["name"],
                exam_type=ExamType(row["exam_type"]),
                exam_date=_coerce_date(row["exam_date"]),
                duration_minutes=int(row["duration_minutes"]),
                grade_weight=float(row["grade_weight"]),
                penalty_per_wrong=float(row["penalty_per_wrong"]),
                notes=row["notes"],
                subject_name=row["subject_name"],
                subject_code=row["subject_code"],
                subject_color_hex=row["subject_color_hex"],
                total_topics=total_topics,
                mastered_topics=mastered_topics,
                total_topic_weight=total_topic_weight,
            )
        )
    return items


@router.get(
    "/details",
    response_model=PaginatedResponse[ExamDetailResponse],
    summary="List exams with nested topics and progress",
    description=(
        "Returns paginated exams enriched with their ordered topics, weight balance, "
        "estimated hours, and status breakdown. Paginates first and fetches topics "
        "for the visible page in one batched `IN (...)` query."
    ),
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_exam_details(
    filters: Annotated[ExamFilterParams, Depends(_get_exam_filters)],
    course_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional filter to include only exams belonging to a specific course ID.",
    ),
    semester: Optional[int] = Query(
        default=None,
        ge=1,
        le=2,
        description="Optional filter by the parent subject's semester (`1` or `2`).",
    ),
) -> PaginatedResponse[ExamDetailResponse]:
    join_sql, where_sql, params = _build_query_clauses(
        filters,
        course_id=course_id,
        semester=semester,
        alias="e",
        subject_alias="s",
    )
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="e")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM exams e {join_sql} {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            if total == 0 or filters.offset >= total:
                return PaginatedResponse[ExamDetailResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_EXAM_ALIASED_COLUMNS}
                FROM exams e
                {join_sql}
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
            exam_ids = tuple(int(row["id"]) for row in rows)
            topics_by_exam = _load_topics_by_exam_id(cursor, exam_ids)
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_exam_details") from err

    details = [
        _build_exam_detail(row, topics_by_exam.get(int(row["id"]), []))
        for row in rows
    ]
    return PaginatedResponse[ExamDetailResponse].build(
        items=details,
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/subject-grade-weights/{subject_id}",
    response_model=SubjectGradeWeightSummary,
    summary="Check subject grade weight balance",
    description=(
        "Verifies whether all exams configured for a subject sum to 100% of its final grade "
        "and returns the ordered breakdown."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_subject_grade_weight_summary(
    subject_id: SubjectIdPath,
) -> SubjectGradeWeightSummary:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute("SELECT id FROM subjects WHERE id = %s", (subject_id,))
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Subject not found.")

            cursor.execute(
                """
                SELECT id, name, exam_type, exam_date, grade_weight
                FROM exams
                WHERE subject_id = %s
                ORDER BY exam_date ASC, id ASC
                """,
                (subject_id,),
            )
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(
            err, operation="get_subject_grade_weight_summary"
        ) from err

    exam_items = [
        SubjectGradeWeightItem(
            id=int(row["id"]),
            name=row["name"],
            exam_type=ExamType(row["exam_type"]),
            exam_date=_coerce_date(row["exam_date"]),
            grade_weight=float(row["grade_weight"]),
        )
        for row in rows
    ]
    total_grade_weight = round(sum(item.grade_weight for item in exam_items), 2)

    return SubjectGradeWeightSummary(
        subject_id=subject_id,
        total_exams=len(exam_items),
        total_grade_weight=total_grade_weight,
        exams=exam_items,
    )


@router.get(
    "/{exam_id}",
    response_model=ExamResponse,
    summary="Get an exam by ID",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_exam(exam_id: ExamIdPath) -> ExamResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_EXAM_SELECT_COLUMNS} FROM exams WHERE id = %s",
                (exam_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_exam") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Exam not found.")
    return _map_exam_row(row)


@router.get(
    "/{exam_id}/detail",
    response_model=ExamDetailResponse,
    summary="Get exam detail with topics and progress",
    description="Returns one exam enriched with its ordered topics, weight balance, and completion stats.",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_exam_detail(exam_id: ExamIdPath) -> ExamDetailResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_EXAM_SELECT_COLUMNS} FROM exams WHERE id = %s",
                (exam_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Exam not found.")

            topics_by_exam = _load_topics_by_exam_id(cursor, (exam_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_exam_detail") from err

    return _build_exam_detail(row, topics_by_exam.get(exam_id, []))


@router.get(
    "/{exam_id}/weight-summary",
    response_model=ExamWeightSummary,
    summary="Check exam topic weight balance",
    description=(
        "Computes the sum of `exam_weight` across all topics attached to an exam in "
        "a single LEFT JOIN pass, flagging under- or over-allocated totals."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_exam_weight_summary(exam_id: ExamIdPath) -> ExamWeightSummary:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                """
                SELECT
                    e.id AS exam_exists_id,
                    COUNT(t.id) AS total_topics,
                    COALESCE(SUM(t.exam_weight), 0.0) AS total_exam_weight
                FROM exams e
                LEFT JOIN topics t ON t.exam_id = e.id
                WHERE e.id = %s
                GROUP BY e.id
                """,
                (exam_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_exam_weight_summary") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Exam not found.")

    return ExamWeightSummary(
        exam_id=exam_id,
        total_topics=int(row["total_topics"] or 0),
        total_exam_weight=round(float(row["total_exam_weight"] or 0.0), 2),
    )


@router.get(
    "/{exam_id}/topics",
    response_model=list[TopicResponse],
    summary="List topics in an exam",
    description="Returns ordered topics belonging to the specified exam with optional status and difficulty filters.",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def list_exam_topics(
    exam_id: ExamIdPath,
    status: Optional[TopicStatus] = Query(
        default=None,
        description="Optional filter by topic mastery status.",
    ),
    min_difficulty: Optional[int] = Query(
        default=None,
        ge=1,
        le=5,
        description="Minimum topic difficulty (1-5, inclusive).",
    ),
    max_difficulty: Optional[int] = Query(
        default=None,
        ge=1,
        le=5,
        description="Maximum topic difficulty (1-5, inclusive).",
    ),
) -> list[TopicResponse]:
    if (
        min_difficulty is not None
        and max_difficulty is not None
        and min_difficulty > max_difficulty
    ):
        raise HTTPException(
            status_code=422,
            detail="'min_difficulty' cannot be greater than 'max_difficulty'.",
        )

    clauses = ["exam_id = %s"]
    params: list[Any] = [exam_id]

    if status is not None:
        clauses.append("status = %s")
        params.append(status.value)
    if min_difficulty is not None:
        clauses.append("difficulty >= %s")
        params.append(min_difficulty)
    if max_difficulty is not None:
        clauses.append("difficulty <= %s")
        params.append(max_difficulty)

    where_sql = " AND ".join(clauses)

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute("SELECT id FROM exams WHERE id = %s", (exam_id,))
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Exam not found.")

            cursor.execute(
                f"""
                SELECT {_TOPIC_SELECT_COLUMNS}
                FROM topics
                WHERE {where_sql}
                ORDER BY topic_number ASC, id ASC
                """,
                tuple(params),
            )
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_exam_topics") from err

    return [_map_topic_row(row) for row in rows]


# ==========================================
# WRITE ENDPOINTS (ATOMIC SINGLE-CHECKOUT)
# ==========================================
@router.post(
    "",
    response_model=ExamResponse,
    status_code=201,
    summary="Create a new exam",
    description="Inserts a new exam into an existing subject and returns a `Location` header.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def create_exam(data: ExamCreate, response: Response) -> ExamResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                INSERT INTO exams (
                    subject_id, name, exam_type, exam_date,
                    duration_minutes, grade_weight, penalty_per_wrong, notes
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    data.subject_id,
                    data.name,
                    data.exam_type,
                    data.exam_date,
                    data.duration_minutes,
                    data.grade_weight,
                    data.penalty_per_wrong,
                    data.notes,
                ),
            )
            new_id = int(cursor.lastrowid)

            cursor.execute(
                f"SELECT {_EXAM_SELECT_COLUMNS} FROM exams WHERE id = %s",
                (new_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="create_exam") from err

    if row is None:
        logger.error("Exam %d inserted but could not be reloaded.", new_id)
        raise HTTPException(
            status_code=500,
            detail="Exam was created but could not be retrieved.",
        )

    created = _map_exam_row(row)
    response.headers["Location"] = f"/api/exams/{created.id}"
    return created


@router.put(
    "/{exam_id}",
    response_model=ExamResponse,
    summary="Replace an exam",
    description="Performs a full replacement of an existing exam inside a single row-locked transaction.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_exam(exam_id: ExamIdPath, data: ExamUpdate) -> ExamResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM exams WHERE id = %s FOR UPDATE",
                (exam_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Exam not found.")

            cursor.execute(
                """
                UPDATE exams
                SET subject_id = %s, name = %s, exam_type = %s, exam_date = %s,
                    duration_minutes = %s, grade_weight = %s, penalty_per_wrong = %s, notes = %s
                WHERE id = %s
                """,
                (
                    data.subject_id,
                    data.name,
                    data.exam_type,
                    data.exam_date,
                    data.duration_minutes,
                    data.grade_weight,
                    data.penalty_per_wrong,
                    data.notes,
                    exam_id,
                ),
            )

            cursor.execute(
                f"SELECT {_EXAM_SELECT_COLUMNS} FROM exams WHERE id = %s",
                (exam_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_exam") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Exam not found.")
    return _map_exam_row(row)


@router.patch(
    "/{exam_id}",
    response_model=ExamResponse,
    summary="Partially update an exam",
    description=(
        "Updates only the fields explicitly supplied in the JSON body. "
        "`notes` can be cleared with `null`; required columns reject explicit `null`."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def patch_exam(exam_id: ExamIdPath, data: ExamPatch) -> ExamResponse:
    updates = data.to_update_dict()
    safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]
    if not safe_fields:
        raise HTTPException(status_code=422, detail="No updatable fields provided.")

    set_clause = ", ".join(f"{field} = %s" for field in safe_fields)
    update_params = tuple(updates[field] for field in safe_fields) + (exam_id,)

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM exams WHERE id = %s FOR UPDATE",
                (exam_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Exam not found.")

            cursor.execute(
                f"UPDATE exams SET {set_clause} WHERE id = %s",
                update_params,
            )

            cursor.execute(
                f"SELECT {_EXAM_SELECT_COLUMNS} FROM exams WHERE id = %s",
                (exam_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="patch_exam") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Exam not found.")
    return _map_exam_row(row)


@router.delete(
    "/{exam_id}",
    response_model=DeleteResponse,
    summary="Delete an exam",
    description=(
        "Deletes an exam by ID. WARNING: depending on schema foreign keys "
        "(`ON DELETE CASCADE`), child topics and related records may also be "
        "deleted permanently."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_exam(exam_id: ExamIdPath) -> DeleteResponse:
    try:
        result = execute_write("DELETE FROM exams WHERE id = %s", (exam_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_exam") from err

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Exam not found.")

    return DeleteResponse(
        message="Exam deleted successfully.",
        deleted_id=exam_id,
        resource="exam",
    )


# ==========================================
# SELF-TEST (python -m app.routers.exams)
# ==========================================
if __name__ == "__main__":
    from decimal import Decimal

    # Pure unit checks (no database connection required)
    assert _escape_like_pattern("100%_a!b") == "%100!%!_a!!b%"
    assert _normalize_search_term("   ") is None
    assert _normalize_search_term("  january   final ") == "january final"
    assert _build_in_placeholders(3) == "%s, %s, %s"

    assert _resolve_order_by(ExamSortField.ID, SortOrder.DESC, alias="e") == "e.id DESC"
    assert (
        _resolve_order_by(ExamSortField.EXAM_DATE, SortOrder.ASC, alias="e")
        == "e.exam_date ASC, e.id ASC"
    )

    # No JOIN when only exams columns are filtered
    empty_join, empty_where, empty_params = _build_query_clauses(ExamFilterParams())
    assert empty_join == ""
    assert empty_where == ""
    assert empty_params == []

    ref_date = date(2027, 1, 10)
    full_join, full_where, full_params = _build_query_clauses(
        ExamFilterParams(
            subject_id=1,
            exam_type=ExamType.FINAL,
            exam_date_from=date(2027, 1, 1),
            exam_date_to=date(2027, 2, 1),
            upcoming_only=True,
            min_grade_weight=20.0,
            max_grade_weight=100.0,
            search="50%_fin",
        ),
        course_id=1,
        semester=1,
        reference_date=ref_date,
    )
    assert full_join == "INNER JOIN subjects s ON s.id = e.subject_id"
    assert "s.course_id = %s" in full_where
    assert "s.semester = %s" in full_where
    assert "e.subject_id = %s" in full_where
    assert "e.exam_type = %s" in full_where
    assert "e.exam_date >= %s" in full_where
    assert "e.exam_date <= %s" in full_where
    assert "e.grade_weight >= %s" in full_where
    assert "e.grade_weight <= %s" in full_where
    assert "ESCAPE '!'" in full_where
    assert full_params == [
        1,
        1,
        1,
        "final",
        date(2027, 1, 1),
        date(2027, 2, 1),
        ref_date,
        20.0,
        100.0,
        "%50!%!_fin%",
        "%50!%!_fin%",
    ]

    # Inverted date and weight ranges must translate to HTTP 422
    for label, kwargs in (
        (
            "date",
            {
                "exam_date_from": date(2027, 2, 10),
                "exam_date_to": date(2027, 1, 10),
            },
        ),
        (
            "grade_weight",
            {
                "min_grade_weight": 80.0,
                "max_grade_weight": 40.0,
            },
        ),
    ):
        try:
            _get_exam_filters(
                subject_id=None,
                exam_type=None,
                exam_date_from=kwargs.get("exam_date_from"),
                exam_date_to=kwargs.get("exam_date_to"),
                upcoming_only=None,
                min_grade_weight=kwargs.get("min_grade_weight"),
                max_grade_weight=kwargs.get("max_grade_weight"),
                search=None,
                sort_by=ExamSortField.EXAM_DATE,
                sort_order=SortOrder.ASC,
                page=1,
                page_size=20,
            )
        except HTTPException as exc:
            assert exc.status_code == 422, label
        else:
            raise AssertionError(f"Expected HTTPException(422) for inverted {label} range.")

    # Mapper Decimal and datetime -> date coercion checks
    mapped_exam = _map_exam_row(
        {
            "id": 1,
            "subject_id": 1,
            "name": "January Final",
            "exam_type": "final",
            "exam_date": datetime(2027, 1, 28, 9, 30),
            "duration_minutes": 120,
            "grade_weight": Decimal("80.00"),
            "penalty_per_wrong": Decimal("0.25"),
            "notes": None,
        }
    )
    assert mapped_exam.exam_date == date(2027, 1, 28)
    assert mapped_exam.grade_weight == 80.0
    assert mapped_exam.penalty_per_wrong == 0.25

    mapped_topic = _map_topic_row(
        {
            "id": 1,
            "exam_id": 1,
            "topic_number": 1,
            "title": "Vector Spaces",
            "description": None,
            "difficulty": 3,
            "exam_weight": Decimal("35.00"),
            "estimated_hours": None,
            "status": "in_progress",
        }
    )
    assert mapped_topic.exam_weight == 35.0
    assert mapped_topic.estimated_hours is None

    # Router-local summary computed fields
    balanced = SubjectGradeWeightSummary(
        subject_id=1,
        total_exams=2,
        total_grade_weight=100.0,
    )
    assert balanced.is_balanced is True
    assert balanced.over_allocated is False
    assert balanced.remaining_weight == 0.0

    over = SubjectGradeWeightSummary(
        subject_id=1,
        total_exams=2,
        total_grade_weight=110.0,
    )
    assert over.is_balanced is False
    assert over.over_allocated is True
    assert over.remaining_weight == -10.0

    empty_weights = SubjectGradeWeightSummary(
        subject_id=1,
        total_exams=0,
        total_grade_weight=0.0,
    )
    assert empty_weights.is_balanced is False
    assert empty_weights.remaining_weight == 100.0

    upcoming = UpcomingExamResponse(
        id=1,
        subject_id=1,
        name="January Final",
        exam_type=ExamType.FINAL,
        exam_date=date.today() + timedelta(days=5),
        duration_minutes=120,
        grade_weight=80.0,
        penalty_per_wrong=0.25,
        subject_name="Linear Algebra",
        subject_code="AI-101",
        subject_color_hex="#3B82F6",
        total_topics=4,
        mastered_topics=3,
        total_topic_weight=100.0,
    )
    assert upcoming.days_until_exam == 5
    assert upcoming.completion_rate_percent == 75.0

    # Confirm static routes are registered before dynamic `/{exam_id}`
    get_paths = [
        route.path for route in router.routes if "GET" in getattr(route, "methods", set())
    ]
    dynamic_index = get_paths.index("/api/exams/{exam_id}")
    assert get_paths.index("/api/exams/upcoming") < dynamic_index
    assert get_paths.index("/api/exams/details") < dynamic_index
    assert get_paths.index("/api/exams/subject-grade-weights/{subject_id}") < dynamic_index

    print("All exams router self-tests passed.")