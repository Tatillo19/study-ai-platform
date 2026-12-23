"""
REST API router for academic subjects (`subjects`).

Endpoints:
- GET    /api/subjects                      Paginated, searchable, sortable list.
- GET    /api/subjects/details              Paginated list enriched with study goal + exam/topic progress.
- GET    /api/subjects/{subject_id}         Single subject detail.
- GET    /api/subjects/{subject_id}/detail  Single subject enriched with goal and progress metrics.
- GET    /api/subjects/{subject_id}/study-goal  1:1 study goal attached to the subject.
- GET    /api/subjects/{subject_id}/exams   Exams belonging to one subject (type/upcoming filters).
- POST   /api/subjects                      Create subject (returns 201 + Location header).
- PUT    /api/subjects/{subject_id}         Full replacement with row-level lock (`FOR UPDATE`).
- PATCH  /api/subjects/{subject_id}         Partial update over whitelisted columns only.
- DELETE /api/subjects/{subject_id}         Delete subject (cascades to dependent records).

Performance & reliability highlights:
- Single connection pool checkout per HTTP request across reads and multi-step writes.
- Early short-circuit on list endpoints when `total == 0` or `offset >= total`.
- Batched enrichment on `/details` (at most 3 indexed `IN (...)` queries per page,
  zero N+1 loops, and separated exam/topic aggregations to prevent overcounting).
- Consistent `upcoming` boundary using Python's `date.today()` passed as `%s` so SQL
  aggregates and `ExamResponse.is_upcoming` always agree.
- Nullable sort columns (`code`, `semester`) sort NULLs last in ASC order too.
- Mode-independent `LIKE` escaping (`ESCAPE '!'`) and deterministic `id ASC` tie-breaking.
"""

from datetime import date
import logging
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from mysql.connector import errors as mysql_errors
from pydantic import ValidationError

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
    DEFAULT_PAGINATION_SIZE,
    DeleteResponse,
    ErrorResponse,
    ExamResponse,
    ExamType,
    MAX_PAGINATION_PAGE,
    MAX_PAGINATION_SIZE,
    PaginatedResponse,
    SortOrder,
    StudyGoalResponse,
    SubjectCreate,
    SubjectDetailResponse,
    SubjectFilterParams,
    SubjectPatch,
    SubjectResponse,
    SubjectSortField,
    SubjectUpdate,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/subjects", tags=["Subjects"])

_LIKE_ESCAPE_CHAR = "!"
_SUBJECT_SELECT_COLUMNS = (
    "id, course_id, name, code, teacher_name, semester, ects_credits, color_hex"
)
_STUDY_GOAL_SELECT_COLUMNS = (
    "id, subject_id, weekly_hours_target, target_score, notes"
)
_EXAM_SELECT_COLUMNS = (
    "id, subject_id, name, exam_type, exam_date, "
    "duration_minutes, grade_weight, penalty_per_wrong, notes"
)

# Strict whitelists prevent untrusted column names or directions from reaching SQL.
_PATCHABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "course_id",
        "name",
        "code",
        "teacher_name",
        "semester",
        "ects_credits",
        "color_hex",
    }
)
_SORT_COLUMN_MAP: dict[str, str] = {
    SubjectSortField.ID.value: "id",
    SubjectSortField.COURSE_ID.value: "course_id",
    SubjectSortField.NAME.value: "name",
    SubjectSortField.CODE.value: "code",
    SubjectSortField.SEMESTER.value: "semester",
    SubjectSortField.ECTS_CREDITS.value: "ects_credits",
}
_NULLABLE_SORT_COLUMNS: frozenset[str] = frozenset({"code", "semester"})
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
    404: {"model": ErrorResponse, "description": "Subject or referenced course not found."},
}
_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Duplicate subject or dependent records."},
}

SubjectIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the subject."),
]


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


def _resolve_order_by(
    sort_by: SubjectSortField | str,
    sort_order: SortOrder | str,
    *,
    alias: str = "s",
) -> str:
    """
    Builds a whitelisted ORDER BY clause with `id ASC` tie-breaking.
    Nullable columns (`code`, `semester`) push NULL values to the bottom on ASC
    as well as DESC (MySQL naturally places NULLs last on DESC).
    """
    raw_col = sort_by.value if isinstance(sort_by, SubjectSortField) else str(sort_by)
    raw_dir = sort_order.value if isinstance(sort_order, SortOrder) else str(sort_order)

    col_name = _SORT_COLUMN_MAP.get(raw_col, "id")
    direction = _SORT_DIRECTION_MAP.get(raw_dir, "ASC")

    parts: list[str] = []
    if col_name in _NULLABLE_SORT_COLUMNS and direction == "ASC":
        parts.append(f"{alias}.{col_name} IS NULL")
    parts.append(f"{alias}.{col_name} {direction}")
    if col_name != "id":
        parts.append(f"{alias}.id ASC")
    return ", ".join(parts)


def _build_where_clause(
    filters: SubjectFilterParams,
    *,
    alias: str = "s",
) -> tuple[str, list[Any]]:
    """Constructs a parameterized WHERE clause from validated filter inputs."""
    clauses: list[str] = []
    params: list[Any] = []

    if filters.course_id is not None:
        clauses.append(f"{alias}.course_id = %s")
        params.append(filters.course_id)

    if filters.semester is not None:
        clauses.append(f"{alias}.semester = %s")
        params.append(filters.semester)

    if filters.min_ects is not None:
        clauses.append(f"{alias}.ects_credits >= %s")
        params.append(filters.min_ects)

    if filters.max_ects is not None:
        clauses.append(f"{alias}.ects_credits <= %s")
        params.append(filters.max_ects)

    if filters.search is not None:
        like_term = _escape_like_pattern(filters.search)
        clauses.append(
            f"({alias}.name LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}' "
            f"OR {alias}.code LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}' "
            f"OR {alias}.teacher_name LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}')"
        )
        params.extend([like_term, like_term, like_term])

    if not clauses:
        return "", params
    return "WHERE " + " AND ".join(clauses), params


def _format_validation_error(exc: ValidationError) -> str:
    """Converts Pydantic ValidationError into a clean, client-safe summary."""
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(segment) for segment in err.get("loc", ()))
        msg = str(err.get("msg", "Invalid value."))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "Invalid query parameters."


def _get_subject_filters(
    course_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Filter subjects belonging to a specific course ID.",
    ),
    semester: Optional[int] = Query(
        default=None,
        ge=1,
        le=2,
        description="Filter by semester (`1` or `2`).",
    ),
    search: Optional[str] = Query(
        default=None,
        max_length=120,
        description="Search term matched against subject name, code, and teacher name.",
    ),
    min_ects: Optional[float] = Query(
        default=None,
        gt=0,
        le=60,
        description="Minimum ECTS credits (inclusive, up to 2 decimal places).",
    ),
    max_ects: Optional[float] = Query(
        default=None,
        gt=0,
        le=60,
        description="Maximum ECTS credits (inclusive, up to 2 decimal places).",
    ),
    sort_by: SubjectSortField = Query(
        default=SubjectSortField.ID,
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
        description="Number of subjects per page (1-100).",
    ),
) -> SubjectFilterParams:
    """Validates and normalizes query parameters into `SubjectFilterParams`."""
    try:
        return SubjectFilterParams(
            course_id=course_id,
            semester=semester,
            search=search,
            min_ects=min_ects,
            max_ects=max_ects,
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


def _map_subject_row(row: dict[str, Any]) -> SubjectResponse:
    return SubjectResponse(
        id=int(row["id"]),
        course_id=int(row["course_id"]),
        name=row["name"],
        code=row["code"],
        teacher_name=row["teacher_name"],
        semester=int(row["semester"]) if row["semester"] is not None else None,
        ects_credits=float(row["ects_credits"]),
        color_hex=row["color_hex"],
    )


def _map_study_goal_row(row: dict[str, Any]) -> StudyGoalResponse:
    return StudyGoalResponse(
        id=int(row["id"]),
        subject_id=int(row["subject_id"]),
        weekly_hours_target=float(row["weekly_hours_target"]),
        target_score=float(row["target_score"]),
        notes=row["notes"],
    )


def _map_exam_row(row: dict[str, Any]) -> ExamResponse:
    return ExamResponse(
        id=int(row["id"]),
        subject_id=int(row["subject_id"]),
        name=row["name"],
        exam_type=ExamType(row["exam_type"]),
        exam_date=row["exam_date"],
        duration_minutes=int(row["duration_minutes"]),
        grade_weight=float(row["grade_weight"]),
        penalty_per_wrong=float(row["penalty_per_wrong"]),
        notes=row["notes"],
    )


def _load_subject_details(
    cursor: Any,
    rows: list[dict[str, Any]],
) -> list[SubjectDetailResponse]:
    """
    Enriches subject rows with their 1:1 study goal and aggregated exam/topic
    progress using three batched indexed queries on the caller's existing cursor.

    Keeping exam and topic aggregations in separate queries guarantees exact
    `exams_count` values without JOIN inflation or `COUNT(DISTINCT ...)`.
    """
    if not rows:
        return []

    subject_ids = tuple(int(row["id"]) for row in rows)
    placeholders = _build_in_placeholders(len(subject_ids))
    today = date.today()

    # 1. Study goals (1:1 per subject)
    cursor.execute(
        f"""
        SELECT {_STUDY_GOAL_SELECT_COLUMNS}
        FROM study_goals
        WHERE subject_id IN ({placeholders})
        """,
        subject_ids,
    )
    goals_by_subject: dict[int, StudyGoalResponse] = {}
    for goal_row in cursor.fetchall():
        goal = _map_study_goal_row(goal_row)
        goals_by_subject[goal.subject_id] = goal

    # 2. Exam counts (exact; `today` matches ExamResponse.is_upcoming)
    cursor.execute(
        f"""
        SELECT
            subject_id,
            COUNT(*) AS exams_count,
            COALESCE(SUM(CASE WHEN exam_date >= %s THEN 1 ELSE 0 END), 0) AS upcoming_exams_count
        FROM exams
        WHERE subject_id IN ({placeholders})
        GROUP BY subject_id
        """,
        (today, *subject_ids),
    )
    exam_stats: dict[int, tuple[int, int]] = {}
    for stat_row in cursor.fetchall():
        exam_stats[int(stat_row["subject_id"])] = (
            int(stat_row["exams_count"] or 0),
            int(stat_row["upcoming_exams_count"] or 0),
        )

    # 3. Topic progress counts (INNER JOIN skips exams with zero topics)
    cursor.execute(
        f"""
        SELECT
            e.subject_id,
            COUNT(t.id) AS topics_count,
            COALESCE(SUM(CASE WHEN t.status = 'mastered' THEN 1 ELSE 0 END), 0) AS mastered_topics_count
        FROM exams e
        INNER JOIN topics t ON t.exam_id = e.id
        WHERE e.subject_id IN ({placeholders})
        GROUP BY e.subject_id
        """,
        subject_ids,
    )
    topic_stats: dict[int, tuple[int, int]] = {}
    for stat_row in cursor.fetchall():
        topic_stats[int(stat_row["subject_id"])] = (
            int(stat_row["topics_count"] or 0),
            int(stat_row["mastered_topics_count"] or 0),
        )

    details: list[SubjectDetailResponse] = []
    for row in rows:
        subject_id = int(row["id"])
        exams_count, upcoming_exams_count = exam_stats.get(subject_id, (0, 0))
        topics_count, mastered_topics_count = topic_stats.get(subject_id, (0, 0))
        details.append(
            SubjectDetailResponse(
                id=subject_id,
                course_id=int(row["course_id"]),
                name=row["name"],
                code=row["code"],
                teacher_name=row["teacher_name"],
                semester=int(row["semester"]) if row["semester"] is not None else None,
                ects_credits=float(row["ects_credits"]),
                color_hex=row["color_hex"],
                study_goal=goals_by_subject.get(subject_id),
                exams_count=exams_count,
                upcoming_exams_count=upcoming_exams_count,
                topics_count=topics_count,
                mastered_topics_count=mastered_topics_count,
            )
        )
    return details


def _translate_db_error(
    err: mysql_errors.Error,
    *,
    operation: str,
    duplicate_detail: str = "A subject with that name (or unique value) already exists in this course.",
    fk_child_detail: str = "Referenced course does not exist.",
    fk_parent_detail: str = "Cannot delete subject because dependent records exist.",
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
        detail="Unexpected database error while processing the subject request.",
    )


# ==========================================
# READ ENDPOINTS (STATIC ROUTES FIRST!)
# ==========================================
@router.get(
    "",
    response_model=PaginatedResponse[SubjectResponse],
    summary="List subjects",
    description="Returns a paginated, filterable, and deterministically sorted list of subjects.",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_subjects(
    filters: Annotated[SubjectFilterParams, Depends(_get_subject_filters)],
) -> PaginatedResponse[SubjectResponse]:
    where_sql, params = _build_where_clause(filters, alias="s")
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="s")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM subjects s {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            # Avoid a wasted data query when no rows match or the page is past the end.
            if total == 0 or filters.offset >= total:
                return PaginatedResponse[SubjectResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_SUBJECT_SELECT_COLUMNS}
                FROM subjects s
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_subjects") from err

    return PaginatedResponse[SubjectResponse].build(
        items=[_map_subject_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/details",
    response_model=PaginatedResponse[SubjectDetailResponse],
    summary="List subjects with goal and progress metrics",
    description=(
        "Returns paginated subjects enriched with their 1:1 study goal, total and "
        "upcoming exam counts, and topic mastery progress. Paginates first and "
        "aggregates only the visible page in O(1) batched queries."
    ),
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_subject_details(
    filters: Annotated[SubjectFilterParams, Depends(_get_subject_filters)],
) -> PaginatedResponse[SubjectDetailResponse]:
    where_sql, params = _build_where_clause(filters, alias="s")
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="s")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM subjects s {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            if total == 0 or filters.offset >= total:
                return PaginatedResponse[SubjectDetailResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_SUBJECT_SELECT_COLUMNS}
                FROM subjects s
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
            details = _load_subject_details(cursor, rows)
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_subject_details") from err

    return PaginatedResponse[SubjectDetailResponse].build(
        items=details,
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/{subject_id}",
    response_model=SubjectResponse,
    summary="Get a subject by ID",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_subject(subject_id: SubjectIdPath) -> SubjectResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_SUBJECT_SELECT_COLUMNS} FROM subjects WHERE id = %s",
                (subject_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_subject") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Subject not found.")
    return _map_subject_row(row)


@router.get(
    "/{subject_id}/detail",
    response_model=SubjectDetailResponse,
    summary="Get subject detail with goal and progress metrics",
    description="Returns one subject enriched with its 1:1 study goal, exam counts, and topic mastery rate.",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_subject_detail(subject_id: SubjectIdPath) -> SubjectDetailResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_SUBJECT_SELECT_COLUMNS} FROM subjects WHERE id = %s",
                (subject_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Subject not found.")
            details = _load_subject_details(cursor, [row])
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_subject_detail") from err

    return details[0]


@router.get(
    "/{subject_id}/study-goal",
    response_model=StudyGoalResponse,
    summary="Get a subject's study goal",
    description="Returns the 1:1 study goal assigned to the given subject.",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_subject_study_goal(subject_id: SubjectIdPath) -> StudyGoalResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute("SELECT id FROM subjects WHERE id = %s", (subject_id,))
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Subject not found.")

            cursor.execute(
                f"SELECT {_STUDY_GOAL_SELECT_COLUMNS} FROM study_goals WHERE subject_id = %s",
                (subject_id,),
            )
            goal_row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_subject_study_goal") from err

    if goal_row is None:
        raise HTTPException(
            status_code=404,
            detail="No study goal exists for this subject.",
        )
    return _map_study_goal_row(goal_row)


@router.get(
    "/{subject_id}/exams",
    response_model=list[ExamResponse],
    summary="List exams in a subject",
    description="Returns exams belonging to the specified subject, optionally filtered by type and upcoming status.",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def list_subject_exams(
    subject_id: SubjectIdPath,
    exam_type: Optional[ExamType] = Query(
        default=None,
        description="Optional filter by exam type.",
    ),
    upcoming_only: Optional[bool] = Query(
        default=None,
        description="If `true`, returns only exams dated today or later; if `false`, only past exams.",
    ),
) -> list[ExamResponse]:
    clauses = ["subject_id = %s"]
    params: list[Any] = [subject_id]

    if exam_type is not None:
        clauses.append("exam_type = %s")
        params.append(exam_type.value)

    if upcoming_only is True:
        clauses.append("exam_date >= %s")
        params.append(date.today())
    elif upcoming_only is False:
        clauses.append("exam_date < %s")
        params.append(date.today())

    where_sql = " AND ".join(clauses)

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute("SELECT id FROM subjects WHERE id = %s", (subject_id,))
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Subject not found.")

            cursor.execute(
                f"""
                SELECT {_EXAM_SELECT_COLUMNS}
                FROM exams
                WHERE {where_sql}
                ORDER BY exam_date ASC, id ASC
                """,
                tuple(params),
            )
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_subject_exams") from err

    return [_map_exam_row(row) for row in rows]


# ==========================================
# WRITE ENDPOINTS (ATOMIC SINGLE-CHECKOUT)
# ==========================================
@router.post(
    "",
    response_model=SubjectResponse,
    status_code=201,
    summary="Create a new subject",
    description="Inserts a new academic subject into an existing course and returns a `Location` header.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def create_subject(data: SubjectCreate, response: Response) -> SubjectResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                INSERT INTO subjects (
                    course_id, name, code, teacher_name, semester, ects_credits, color_hex
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    data.course_id,
                    data.name,
                    data.code,
                    data.teacher_name,
                    data.semester,
                    data.ects_credits,
                    data.color_hex,
                ),
            )
            new_id = int(cursor.lastrowid)

            cursor.execute(
                f"SELECT {_SUBJECT_SELECT_COLUMNS} FROM subjects WHERE id = %s",
                (new_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="create_subject") from err

    if row is None:
        logger.error("Subject %d inserted but could not be reloaded.", new_id)
        raise HTTPException(
            status_code=500,
            detail="Subject was created but could not be retrieved.",
        )

    created = _map_subject_row(row)
    response.headers["Location"] = f"/api/subjects/{created.id}"
    return created


@router.put(
    "/{subject_id}",
    response_model=SubjectResponse,
    summary="Replace a subject",
    description="Performs a full replacement of an existing subject inside a single row-locked transaction.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_subject(subject_id: SubjectIdPath, data: SubjectUpdate) -> SubjectResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM subjects WHERE id = %s FOR UPDATE",
                (subject_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Subject not found.")

            cursor.execute(
                """
                UPDATE subjects
                SET course_id = %s, name = %s, code = %s, teacher_name = %s,
                    semester = %s, ects_credits = %s, color_hex = %s
                WHERE id = %s
                """,
                (
                    data.course_id,
                    data.name,
                    data.code,
                    data.teacher_name,
                    data.semester,
                    data.ects_credits,
                    data.color_hex,
                    subject_id,
                ),
            )

            cursor.execute(
                f"SELECT {_SUBJECT_SELECT_COLUMNS} FROM subjects WHERE id = %s",
                (subject_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_subject") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Subject not found.")
    return _map_subject_row(row)


@router.patch(
    "/{subject_id}",
    response_model=SubjectResponse,
    summary="Partially update a subject",
    description=(
        "Updates only the fields explicitly supplied in the JSON body. "
        "Nullable columns (`code`, `teacher_name`, `semester`) can be cleared with `null`; "
        "required columns reject explicit `null`."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def patch_subject(subject_id: SubjectIdPath, data: SubjectPatch) -> SubjectResponse:
    updates = data.to_update_dict()
    safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]
    if not safe_fields:
        raise HTTPException(status_code=422, detail="No updatable fields provided.")

    set_clause = ", ".join(f"{field} = %s" for field in safe_fields)
    update_params = tuple(updates[field] for field in safe_fields) + (subject_id,)

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM subjects WHERE id = %s FOR UPDATE",
                (subject_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Subject not found.")

            cursor.execute(
                f"UPDATE subjects SET {set_clause} WHERE id = %s",
                update_params,
            )

            cursor.execute(
                f"SELECT {_SUBJECT_SELECT_COLUMNS} FROM subjects WHERE id = %s",
                (subject_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="patch_subject") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Subject not found.")
    return _map_subject_row(row)


@router.delete(
    "/{subject_id}",
    response_model=DeleteResponse,
    summary="Delete a subject",
    description=(
        "Deletes a subject by ID. WARNING: depending on schema foreign keys "
        "(`ON DELETE CASCADE`), child study goals, exams, topics, and related records "
        "may also be deleted permanently."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_subject(subject_id: SubjectIdPath) -> DeleteResponse:
    try:
        result = execute_write("DELETE FROM subjects WHERE id = %s", (subject_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_subject") from err

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Subject not found.")

    return DeleteResponse(
        message="Subject deleted successfully.",
        deleted_id=subject_id,
        resource="subject",
    )


# ==========================================
# SELF-TEST (python -m app.routers.subjects)
# ==========================================
if __name__ == "__main__":
    from decimal import Decimal

    # Pure unit checks (no database connection required)
    assert _escape_like_pattern("50%_x!y") == "%50!%!_x!!y%"
    assert _build_in_placeholders(3) == "%s, %s, %s"
    assert _resolve_order_by(SubjectSortField.ID, SortOrder.DESC, alias="s") == "s.id DESC"
    assert (
        _resolve_order_by(SubjectSortField.SEMESTER, SortOrder.ASC, alias="s")
        == "s.semester IS NULL, s.semester ASC, s.id ASC"
    )
    assert (
        _resolve_order_by(SubjectSortField.SEMESTER, SortOrder.DESC, alias="s")
        == "s.semester DESC, s.id ASC"
    )
    assert (
        _resolve_order_by(SubjectSortField.CODE, SortOrder.ASC, alias="s")
        == "s.code IS NULL, s.code ASC, s.id ASC"
    )

    sample_filters = SubjectFilterParams(
        course_id=1,
        semester=1,
        search="100%_AI",
        min_ects=3.0,
        max_ects=9.0,
        page=1,
        page_size=10,
    )
    sql_where, sql_params = _build_where_clause(sample_filters, alias="s")
    assert "s.course_id = %s" in sql_where
    assert "s.semester = %s" in sql_where
    assert "s.ects_credits >= %s" in sql_where
    assert "s.ects_credits <= %s" in sql_where
    assert "ESCAPE '!'" in sql_where
    assert sql_params == [1, 1, 3.0, 9.0, "%100!%!_AI%", "%100!%!_AI%", "%100!%!_AI%"]

    empty_where, empty_params = _build_where_clause(SubjectFilterParams())
    assert empty_where == ""
    assert empty_params == []

    # Invalid ECTS range must translate to HTTP 422
    try:
        _get_subject_filters(
            course_id=None,
            semester=None,
            search=None,
            min_ects=9.0,
            max_ects=6.0,
            sort_by=SubjectSortField.ID,
            sort_order=SortOrder.ASC,
            page=1,
            page_size=20,
        )
    except HTTPException as exc:
        assert exc.status_code == 422
    else:
        raise AssertionError("Expected HTTPException(422) for inverted ECTS range.")

    # Mapper Decimal conversion sanity check
    mapped_subject = _map_subject_row(
        {
            "id": 1,
            "course_id": 1,
            "name": "Linear Algebra",
            "code": "AI-101",
            "teacher_name": None,
            "semester": 1,
            "ects_credits": Decimal("6.00"),
            "color_hex": "#3B82F6",
        }
    )
    assert mapped_subject.ects_credits == 6.0

    mapped_goal = _map_study_goal_row(
        {
            "id": 1,
            "subject_id": 1,
            "weekly_hours_target": Decimal("8.50"),
            "target_score": Decimal("8.00"),
            "notes": None,
        }
    )
    assert mapped_goal.weekly_hours_target == 8.5

    mapped_exam = _map_exam_row(
        {
            "id": 1,
            "subject_id": 1,
            "name": "January Final",
            "exam_type": "final",
            "exam_date": date.today(),
            "duration_minutes": 120,
            "grade_weight": Decimal("80.00"),
            "penalty_per_wrong": Decimal("0.25"),
            "notes": None,
        }
    )
    assert mapped_exam.is_upcoming is True

    # Confirm static `/details` is registered before dynamic `/{subject_id}`
    route_paths = [route.path for route in router.routes]
    assert route_paths.index("/api/subjects/details") < route_paths.index(
        "/api/subjects/{subject_id}"
    )

    print("All subjects router self-tests passed.")