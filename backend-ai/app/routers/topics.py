"""
REST API router for exam topics (`topics`).

Endpoints:
- GET    /api/topics                        Paginated, filterable, sortable list.
- GET    /api/topics/summary                Aggregated mastery progress, difficulty & hours metrics.
- GET    /api/topics/{topic_id}             Single topic lookup by primary key.
- POST   /api/topics                        Create topic (returns 201 + Location header).
- POST   /api/topics/bulk                   Atomic batch creation into one exam (201).
- PUT    /api/topics/reorder                Two-phase atomic topic renumbering (prevents 1062 collisions).
- PUT    /api/topics/{topic_id}             Full replacement with row-level lock (`FOR UPDATE`).
- PATCH  /api/topics/{topic_id}             Partial update over whitelisted columns only.
- PATCH  /api/topics/{topic_id}/status      Lightweight status toggle for UI workflows.
- DELETE /api/topics/{topic_id}             Delete topic by primary key.

Performance & reliability highlights:
- Single connection pool checkout per HTTP request across reads and multi-step writes.
- Conditional JOINs (`exams` / `subjects`) on list & summary queries: zero JOIN cost
  unless filtering by `subject_id`, `course_id`, or `semester`.
- Early short-circuit on list queries when `total == 0` or `offset >= total`.
- Batch `executemany` insert on `/bulk` inside one parent-locked transaction.
- Two-phase temporary offset (`1_000_000 + pos`) during `/reorder` so swapping
  `(1 <-> 2)` never triggers `UNIQUE (exam_id, topic_number)` conflicts.
- Mode-independent `LIKE` wildcard escaping (`ESCAPE '!'`) and deterministic `id ASC` tie-breaking.
"""

import logging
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
    TopicBulkCreateRequest,
    TopicCreate,
    TopicFilterParams,
    TopicPatch,
    TopicReorderRequest,
    TopicResponse,
    TopicSortField,
    TopicStatus,
    TopicStatusUpdate,
    TopicUpdate,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/topics", tags=["Topics"])

_LIKE_ESCAPE_CHAR = "!"
_REORDER_TEMP_OFFSET = 1_000_000

_TOPIC_SELECT_COLUMNS = (
    "id, exam_id, topic_number, title, description, "
    "difficulty, exam_weight, estimated_hours, status"
)
_TOPIC_ALIASED_COLUMNS = (
    "t.id, t.exam_id, t.topic_number, t.title, t.description, "
    "t.difficulty, t.exam_weight, t.estimated_hours, t.status"
)

# Strict whitelists guarantee no untrusted identifier can ever reach SQL.
_PATCHABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "exam_id",
        "topic_number",
        "title",
        "description",
        "difficulty",
        "exam_weight",
        "estimated_hours",
        "status",
    }
)
_SORT_COLUMN_MAP: dict[str, str] = {
    TopicSortField.ID.value: "id",
    TopicSortField.EXAM_ID.value: "exam_id",
    TopicSortField.TOPIC_NUMBER.value: "topic_number",
    TopicSortField.TITLE.value: "title",
    TopicSortField.DIFFICULTY.value: "difficulty",
    TopicSortField.EXAM_WEIGHT.value: "exam_weight",
    TopicSortField.ESTIMATED_HOURS.value: "estimated_hours",
    TopicSortField.STATUS.value: "status",
}
_NULLABLE_SORT_COLUMNS: frozenset[str] = frozenset({"estimated_hours"})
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
    404: {"model": ErrorResponse, "description": "Topic, exam, subject, or course not found."},
}
_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Duplicate topic_number or dependent records."},
}

TopicIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the topic."),
]


# ==========================================
# ROUTER-LOCAL SCHEMAS (SUMMARY)
# ==========================================
class TopicAggregateResponse(AcademicResponseModel):
    """Aggregated topic progress, difficulty, and study effort metrics."""

    course_id: Optional[int] = None
    subject_id: Optional[int] = None
    exam_id: Optional[int] = None
    semester: Optional[int] = None
    total_topics: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    in_progress_count: int = Field(ge=0)
    mastered_count: int = Field(ge=0)
    total_exam_weight: float = Field(ge=0.0)
    total_estimated_hours: Optional[float] = None
    average_difficulty: Optional[float] = None

    @computed_field
    @property
    def completion_rate_percent(self) -> float:
        if self.total_topics == 0:
            return 0.0
        return round((self.mastered_count / self.total_topics) * 100.0, 2)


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


def _to_optional_rounded_float(value: Any, *, decimals: int = 2) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), decimals)


def _resolve_order_by(
    sort_by: TopicSortField | str,
    sort_order: SortOrder | str,
    *,
    alias: str = "t",
) -> str:
    """
    Builds a whitelisted ORDER BY clause with `id ASC` tie-breaking.
    Nullable columns (`estimated_hours`) push NULL values to the bottom on ASC as well as DESC.
    """
    raw_col = sort_by.value if isinstance(sort_by, TopicSortField) else str(sort_by)
    raw_dir = sort_order.value if isinstance(sort_order, SortOrder) else str(sort_order)

    col_name = _SORT_COLUMN_MAP.get(raw_col, "topic_number")
    direction = _SORT_DIRECTION_MAP.get(raw_dir, "ASC")

    parts: list[str] = []
    if col_name in _NULLABLE_SORT_COLUMNS and direction == "ASC":
        parts.append(f"{alias}.{col_name} IS NULL")
    parts.append(f"{alias}.{col_name} {direction}")
    if col_name != "id":
        parts.append(f"{alias}.id ASC")
    return ", ".join(parts)


def _build_query_clauses(
    filters: TopicFilterParams,
    *,
    subject_id: Optional[int] = None,
    course_id: Optional[int] = None,
    semester: Optional[int] = None,
    alias: str = "t",
    exam_alias: str = "e",
    subject_alias: str = "s",
) -> tuple[str, str, list[Any]]:
    """
    Constructs conditional JOINs, parameterized WHERE clause, and bind parameters.
    Joins `exams` / `subjects` only when parent-level filters are requested.
    """
    clauses: list[str] = []
    params: list[Any] = []
    join_parts: list[str] = []

    needs_subject_join = course_id is not None or semester is not None
    needs_exam_join = needs_subject_join or subject_id is not None

    if needs_exam_join:
        join_parts.append(
            f"INNER JOIN exams {exam_alias} ON {exam_alias}.id = {alias}.exam_id"
        )
    if needs_subject_join:
        join_parts.append(
            f"INNER JOIN subjects {subject_alias} ON {subject_alias}.id = {exam_alias}.subject_id"
        )

    if course_id is not None:
        clauses.append(f"{subject_alias}.course_id = %s")
        params.append(course_id)
    if semester is not None:
        clauses.append(f"{subject_alias}.semester = %s")
        params.append(semester)
    if subject_id is not None:
        clauses.append(f"{exam_alias}.subject_id = %s")
        params.append(subject_id)

    if filters.exam_id is not None:
        clauses.append(f"{alias}.exam_id = %s")
        params.append(filters.exam_id)

    if filters.status is not None:
        raw_status = (
            filters.status.value
            if isinstance(filters.status, TopicStatus)
            else str(filters.status)
        )
        clauses.append(f"{alias}.status = %s")
        params.append(raw_status)

    if filters.min_difficulty is not None:
        clauses.append(f"{alias}.difficulty >= %s")
        params.append(filters.min_difficulty)

    if filters.max_difficulty is not None:
        clauses.append(f"{alias}.difficulty <= %s")
        params.append(filters.max_difficulty)

    if filters.min_weight is not None:
        clauses.append(f"{alias}.exam_weight >= %s")
        params.append(filters.min_weight)

    if filters.max_weight is not None:
        clauses.append(f"{alias}.exam_weight <= %s")
        params.append(filters.max_weight)

    if filters.search is not None:
        like_term = _escape_like_pattern(filters.search)
        clauses.append(
            f"({alias}.title LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}' "
            f"OR {alias}.description LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}')"
        )
        params.extend([like_term, like_term])

    join_sql = " ".join(join_parts)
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


def _get_topic_filters(
    exam_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Filter topics belonging to a specific exam ID.",
    ),
    status: Optional[TopicStatus] = Query(
        default=None,
        description="Filter by mastery status (`pending`, `in_progress`, `mastered`).",
    ),
    min_difficulty: Optional[int] = Query(
        default=None,
        ge=1,
        le=5,
        description="Minimum difficulty level (1-5, inclusive).",
    ),
    max_difficulty: Optional[int] = Query(
        default=None,
        ge=1,
        le=5,
        description="Maximum difficulty level (1-5, inclusive).",
    ),
    min_weight: Optional[float] = Query(
        default=None,
        ge=0,
        le=100,
        description="Minimum exam weight percentage (inclusive, up to 2 decimal places).",
    ),
    max_weight: Optional[float] = Query(
        default=None,
        ge=0,
        le=100,
        description="Maximum exam weight percentage (inclusive, up to 2 decimal places).",
    ),
    search: Optional[str] = Query(
        default=None,
        max_length=160,
        description="Search term matched against topic title and description.",
    ),
    sort_by: TopicSortField = Query(
        default=TopicSortField.TOPIC_NUMBER,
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
        description="Number of topics per page (1-100).",
    ),
) -> TopicFilterParams:
    """Validates and normalizes query parameters into `TopicFilterParams`."""
    try:
        return TopicFilterParams(
            exam_id=exam_id,
            status=status,
            min_difficulty=min_difficulty,
            max_difficulty=max_difficulty,
            min_weight=min_weight,
            max_weight=max_weight,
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


def _translate_db_error(
    err: mysql_errors.Error,
    *,
    operation: str,
    duplicate_detail: str = "A topic with that number already exists in this exam.",
    fk_child_detail: str = "Referenced exam does not exist.",
    fk_parent_detail: str = "Cannot delete topic because dependent records exist.",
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
        detail="Unexpected database error while processing the topic request.",
    )


# ==========================================
# READ ENDPOINTS (STATIC ROUTES FIRST!)
# ==========================================
@router.get(
    "",
    response_model=PaginatedResponse[TopicResponse],
    summary="List topics",
    description=(
        "Returns a paginated, filterable, and deterministically sorted list of topics. "
        "Joins parent tables only when `subject_id`, `course_id`, or `semester` filters are provided."
    ),
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_topics(
    filters: Annotated[TopicFilterParams, Depends(_get_topic_filters)],
    subject_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional filter by parent subject ID.",
    ),
    course_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional filter by parent course ID.",
    ),
    semester: Optional[int] = Query(
        default=None,
        ge=1,
        le=2,
        description="Optional filter by parent subject semester (`1` or `2`).",
    ),
) -> PaginatedResponse[TopicResponse]:
    join_sql, where_sql, params = _build_query_clauses(
        filters,
        subject_id=subject_id,
        course_id=course_id,
        semester=semester,
        alias="t",
        exam_alias="e",
        subject_alias="s",
    )
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="t")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM topics t {join_sql} {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            # Avoid a wasted data query when no rows match or the page is past the end.
            if total == 0 or filters.offset >= total:
                return PaginatedResponse[TopicResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_TOPIC_ALIASED_COLUMNS}
                FROM topics t
                {join_sql}
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_topics") from err

    return PaginatedResponse[TopicResponse].build(
        items=[_map_topic_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/summary",
    response_model=TopicAggregateResponse,
    summary="Summarize topic progress and workload",
    description=(
        "Computes mastery breakdown (`pending`, `in_progress`, `mastered`), "
        "total exam weight, estimated hours, and average difficulty in a single pass. "
        "Optionally scoped by `exam_id`, `subject_id`, `course_id`, and/or `semester`."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_topics_summary(
    exam_id: Optional[int] = Query(default=None, gt=0, description="Optional exam ID scope."),
    subject_id: Optional[int] = Query(default=None, gt=0, description="Optional subject ID scope."),
    course_id: Optional[int] = Query(default=None, gt=0, description="Optional course ID scope."),
    semester: Optional[int] = Query(default=None, ge=1, le=2, description="Optional semester filter (`1` or `2`)."),
) -> TopicAggregateResponse:
    base_filters = TopicFilterParams(exam_id=exam_id)
    join_sql, where_sql, params = _build_query_clauses(
        base_filters,
        subject_id=subject_id,
        course_id=course_id,
        semester=semester,
        alias="t",
        exam_alias="e",
        subject_alias="s",
    )

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            summary_sql = f"""
                SELECT
                    COUNT(t.id) AS total_topics,
                    COALESCE(SUM(CASE WHEN t.status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_count,
                    COALESCE(SUM(CASE WHEN t.status = 'in_progress' THEN 1 ELSE 0 END), 0) AS in_progress_count,
                    COALESCE(SUM(CASE WHEN t.status = 'mastered' THEN 1 ELSE 0 END), 0) AS mastered_count,
                    COALESCE(SUM(t.exam_weight), 0.0) AS total_exam_weight,
                    SUM(t.estimated_hours) AS total_estimated_hours,
                    AVG(t.difficulty) AS average_difficulty
                FROM topics t
                {join_sql}
                {where_sql}
            """
            if params:
                cursor.execute(summary_sql, tuple(params))
            else:
                cursor.execute(summary_sql)
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_topics_summary") from err

    if row is None:
        return TopicAggregateResponse(
            course_id=course_id,
            subject_id=subject_id,
            exam_id=exam_id,
            semester=semester,
            total_topics=0,
            pending_count=0,
            in_progress_count=0,
            mastered_count=0,
            total_exam_weight=0.0,
        )

    return TopicAggregateResponse(
        course_id=course_id,
        subject_id=subject_id,
        exam_id=exam_id,
        semester=semester,
        total_topics=int(row["total_topics"] or 0),
        pending_count=int(row["pending_count"] or 0),
        in_progress_count=int(row["in_progress_count"] or 0),
        mastered_count=int(row["mastered_count"] or 0),
        total_exam_weight=round(float(row["total_exam_weight"] or 0.0), 2),
        total_estimated_hours=_to_optional_rounded_float(row.get("total_estimated_hours")),
        average_difficulty=_to_optional_rounded_float(row.get("average_difficulty")),
    )


@router.get(
    "/{topic_id}",
    response_model=TopicResponse,
    summary="Get a topic by ID",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_topic(topic_id: TopicIdPath) -> TopicResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_TOPIC_SELECT_COLUMNS} FROM topics WHERE id = %s",
                (topic_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_topic") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Topic not found.")
    return _map_topic_row(row)


# ==========================================
# WRITE ENDPOINTS (ATOMIC SINGLE-CHECKOUT)
# ==========================================
@router.post(
    "",
    response_model=TopicResponse,
    status_code=201,
    summary="Create a new topic",
    description="Inserts a new topic into an existing exam and returns a `Location` header.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def create_topic(data: TopicCreate, response: Response) -> TopicResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                INSERT INTO topics (
                    exam_id, topic_number, title, description,
                    difficulty, exam_weight, estimated_hours, status
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    data.exam_id,
                    data.topic_number,
                    data.title,
                    data.description,
                    data.difficulty,
                    data.exam_weight,
                    data.estimated_hours,
                    data.status,
                ),
            )
            new_id = int(cursor.lastrowid)

            cursor.execute(
                f"SELECT {_TOPIC_SELECT_COLUMNS} FROM topics WHERE id = %s",
                (new_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="create_topic") from err

    if row is None:
        logger.error("Topic %d inserted but could not be reloaded.", new_id)
        raise HTTPException(
            status_code=500,
            detail="Topic was created but could not be retrieved.",
        )

    created = _map_topic_row(row)
    response.headers["Location"] = f"/api/topics/{created.id}"
    return created


@router.post(
    "/bulk",
    response_model=list[TopicResponse],
    status_code=201,
    summary="Bulk create topics for an exam",
    description=(
        "Atomically inserts multiple topics into a single exam using one `executemany` "
        "batch inside a parent-locked transaction. If any item conflicts, the entire "
        "batch rolls back."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def bulk_create_topics(data: TopicBulkCreateRequest) -> list[TopicResponse]:
    topic_numbers = tuple(item.topic_number for item in data.topics)
    params_seq = [
        (
            data.exam_id,
            item.topic_number,
            item.title,
            item.description,
            item.difficulty,
            item.exam_weight,
            item.estimated_hours,
            item.status,
        )
        for item in data.topics
    ]
    placeholders = _build_in_placeholders(len(topic_numbers))

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            # Lock parent exam row to serialize concurrent bulk imports cleanly.
            cursor.execute(
                "SELECT id FROM exams WHERE id = %s FOR UPDATE",
                (data.exam_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Referenced exam does not exist.")

            cursor.executemany(
                """
                INSERT INTO topics (
                    exam_id, topic_number, title, description,
                    difficulty, exam_weight, estimated_hours, status
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                params_seq,
            )

            cursor.execute(
                f"""
                SELECT {_TOPIC_SELECT_COLUMNS}
                FROM topics
                WHERE exam_id = %s AND topic_number IN ({placeholders})
                ORDER BY topic_number ASC, id ASC
                """,
                (data.exam_id, *topic_numbers),
            )
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(
            err,
            operation="bulk_create_topics",
            duplicate_detail="One or more topic numbers already exist in this exam.",
        ) from err

    return [_map_topic_row(row) for row in rows]


@router.put(
    "/reorder",
    response_model=list[TopicResponse],
    summary="Reorder topics within an exam",
    description=(
        "Atomically updates `topic_number` values for multiple topics belonging to the "
        "same exam using a two-phase offset (`1_000_000 + idx`) so swaps such as "
        "`1 <-> 2` never fail on the `UNIQUE (exam_id, topic_number)` constraint."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def reorder_topics(data: TopicReorderRequest) -> list[TopicResponse]:
    topic_ids = tuple(item.topic_id for item in data.items)
    placeholders = _build_in_placeholders(len(topic_ids))

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                f"""
                SELECT id, exam_id
                FROM topics
                WHERE id IN ({placeholders})
                FOR UPDATE
                """,
                topic_ids,
            )
            existing_rows = cursor.fetchall()

            if len(existing_rows) != len(topic_ids):
                found_ids = {int(row["id"]) for row in existing_rows}
                missing_ids = sorted(set(topic_ids) - found_ids)
                raise HTTPException(
                    status_code=404,
                    detail=f"Topics not found: {missing_ids}",
                )

            exam_ids = {int(row["exam_id"]) for row in existing_rows}
            if len(exam_ids) != 1:
                raise HTTPException(
                    status_code=422,
                    detail="All topics in a reorder request must belong to the same exam.",
                )
            target_exam_id = next(iter(exam_ids))

            # Phase 1: move targeted topics into a temporary disjoint range.
            temp_updates = [
                (_REORDER_TEMP_OFFSET + idx, item.topic_id)
                for idx, item in enumerate(data.items, start=1)
            ]
            cursor.executemany(
                "UPDATE topics SET topic_number = %s WHERE id = %s",
                temp_updates,
            )

            # Phase 2: apply the final topic numbers cleanly.
            final_updates = [
                (item.topic_number, item.topic_id)
                for item in data.items
            ]
            cursor.executemany(
                "UPDATE topics SET topic_number = %s WHERE id = %s",
                final_updates,
            )

            cursor.execute(
                f"""
                SELECT {_TOPIC_SELECT_COLUMNS}
                FROM topics
                WHERE exam_id = %s
                ORDER BY topic_number ASC, id ASC
                """,
                (target_exam_id,),
            )
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(
            err,
            operation="reorder_topics",
            duplicate_detail="One or more target topic numbers conflict with existing topics in this exam.",
        ) from err

    return [_map_topic_row(row) for row in rows]


@router.put(
    "/{topic_id}",
    response_model=TopicResponse,
    summary="Replace a topic",
    description="Performs a full replacement of an existing topic inside a single row-locked transaction.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_topic(topic_id: TopicIdPath, data: TopicUpdate) -> TopicResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM topics WHERE id = %s FOR UPDATE",
                (topic_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Topic not found.")

            cursor.execute(
                """
                UPDATE topics
                SET exam_id = %s, topic_number = %s, title = %s, description = %s,
                    difficulty = %s, exam_weight = %s, estimated_hours = %s, status = %s
                WHERE id = %s
                """,
                (
                    data.exam_id,
                    data.topic_number,
                    data.title,
                    data.description,
                    data.difficulty,
                    data.exam_weight,
                    data.estimated_hours,
                    data.status,
                    topic_id,
                ),
            )

            cursor.execute(
                f"SELECT {_TOPIC_SELECT_COLUMNS} FROM topics WHERE id = %s",
                (topic_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_topic") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Topic not found.")
    return _map_topic_row(row)


@router.patch(
    "/{topic_id}",
    response_model=TopicResponse,
    summary="Partially update a topic",
    description=(
        "Updates only the fields explicitly supplied in the JSON body. "
        "Nullable columns (`description`, `estimated_hours`) can be cleared with `null`; "
        "required columns reject explicit `null`."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def patch_topic(topic_id: TopicIdPath, data: TopicPatch) -> TopicResponse:
    updates = data.to_update_dict()
    safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]
    if not safe_fields:
        raise HTTPException(status_code=422, detail="No updatable fields provided.")

    set_clause = ", ".join(f"{field} = %s" for field in safe_fields)
    update_params = tuple(updates[field] for field in safe_fields) + (topic_id,)

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM topics WHERE id = %s FOR UPDATE",
                (topic_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Topic not found.")

            cursor.execute(
                f"UPDATE topics SET {set_clause} WHERE id = %s",
                update_params,
            )

            cursor.execute(
                f"SELECT {_TOPIC_SELECT_COLUMNS} FROM topics WHERE id = %s",
                (topic_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="patch_topic") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Topic not found.")
    return _map_topic_row(row)


@router.patch(
    "/{topic_id}/status",
    response_model=TopicResponse,
    summary="Toggle a topic's mastery status",
    description="Lightweight endpoint for updating only `status` (`pending`, `in_progress`, `mastered`).",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_topic_status(topic_id: TopicIdPath, data: TopicStatusUpdate) -> TopicResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM topics WHERE id = %s FOR UPDATE",
                (topic_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Topic not found.")

            cursor.execute(
                "UPDATE topics SET status = %s WHERE id = %s",
                (data.status, topic_id),
            )

            cursor.execute(
                f"SELECT {_TOPIC_SELECT_COLUMNS} FROM topics WHERE id = %s",
                (topic_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_topic_status") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Topic not found.")
    return _map_topic_row(row)


@router.delete(
    "/{topic_id}",
    response_model=DeleteResponse,
    summary="Delete a topic",
    description="Deletes a topic by primary key.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_topic(topic_id: TopicIdPath) -> DeleteResponse:
    try:
        result = execute_write("DELETE FROM topics WHERE id = %s", (topic_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_topic") from err

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Topic not found.")

    return DeleteResponse(
        message="Topic deleted successfully.",
        deleted_id=topic_id,
        resource="topic",
    )


# ==========================================
# SELF-TEST (python -m app.routers.topics)
# ==========================================
if __name__ == "__main__":
    from decimal import Decimal

    assert _escape_like_pattern("50%_t!x") == "%50!%!_t!!x%"
    assert _build_in_placeholders(3) == "%s, %s, %s"
    assert _resolve_order_by(TopicSortField.ID, SortOrder.DESC, alias="t") == "t.id DESC"
    assert (
        _resolve_order_by(TopicSortField.ESTIMATED_HOURS, SortOrder.ASC, alias="t")
        == "t.estimated_hours IS NULL, t.estimated_hours ASC, t.id ASC"
    )
    assert (
        _resolve_order_by(TopicSortField.ESTIMATED_HOURS, SortOrder.DESC, alias="t")
        == "t.estimated_hours DESC, t.id ASC"
    )

    # Conditional JOINs: none when filtering only topics columns
    empty_join, empty_where, empty_params = _build_query_clauses(TopicFilterParams())
    assert empty_join == ""
    assert empty_where == ""
    assert empty_params == []

    exam_join, exam_where, exam_params = _build_query_clauses(
        TopicFilterParams(status=TopicStatus.MASTERED),
        subject_id=1,
    )
    assert exam_join == "INNER JOIN exams e ON e.id = t.exam_id"
    assert "e.subject_id = %s" in exam_where
    assert exam_params == [1, "mastered"]

    full_join, full_where, full_params = _build_query_clauses(
        TopicFilterParams(
            exam_id=1,
            min_difficulty=2,
            max_difficulty=4,
            min_weight=10.0,
            max_weight=50.0,
            search="100%_vec",
        ),
        course_id=1,
        semester=1,
    )
    assert "INNER JOIN exams e ON e.id = t.exam_id" in full_join
    assert "INNER JOIN subjects s ON s.id = e.subject_id" in full_join
    assert "s.course_id = %s" in full_where
    assert "s.semester = %s" in full_where
    assert "ESCAPE '!'" in full_where
    assert full_params == [1, 1, 1, 2, 4, 10.0, 50.0, "%100!%!_vec%", "%100!%!_vec%"]

    # Mapper Decimal conversion check
    mapped = _map_topic_row(
        {
            "id": 1,
            "exam_id": 1,
            "topic_number": 1,
            "title": "Vector Spaces",
            "description": None,
            "difficulty": 3,
            "exam_weight": Decimal("25.00"),
            "estimated_hours": Decimal("5.50"),
            "status": "mastered",
        }
    )
    assert mapped.exam_weight == 25.0
    assert mapped.estimated_hours == 5.5

    # Aggregate computed field checks
    agg = TopicAggregateResponse(
        total_topics=4,
        pending_count=1,
        in_progress_count=1,
        mastered_count=2,
        total_exam_weight=100.0,
        total_estimated_hours=12.5,
        average_difficulty=3.25,
    )
    assert agg.completion_rate_percent == 50.0

    # Static routes must precede dynamic `/{topic_id}`
    get_paths = [
        route.path for route in router.routes if "GET" in getattr(route, "methods", set())
    ]
    assert get_paths.index("/api/topics/summary") < get_paths.index("/api/topics/{topic_id}")

    put_paths = [
        route.path for route in router.routes if "PUT" in getattr(route, "methods", set())
    ]
    assert put_paths.index("/api/topics/reorder") < put_paths.index("/api/topics/{topic_id}")

    print("All topics router self-tests passed.")