"""
REST API router for academic courses (`courses`).

Endpoints:
- GET    /api/courses                      Paginated, searchable, sortable list.
- GET    /api/courses/summaries            Paginated list with live subject/ECTS/exam/topic counts.
- GET    /api/courses/{course_id}          Single course detail.
- GET    /api/courses/{course_id}/summary  Single course with aggregated academic counts.
- GET    /api/courses/{course_id}/subjects Subjects belonging to one course (optional semester filter).
- POST   /api/courses                      Create course (returns 201 + Location header).
- PUT    /api/courses/{course_id}          Full replacement with row-level lock (`FOR UPDATE`).
- PATCH  /api/courses/{course_id}          Partial update over whitelisted columns only.
- DELETE /api/courses/{course_id}          Delete course (cascades to dependent records).

Performance & reliability highlights:
- At most ONE connection pool checkout per HTTP request (including multi-step writes).
- Early short-circuit on list queries when `total == 0` or `offset >= total`.
- Late row lookup on `/summaries`: paginate courses first, aggregate via indexed scalar
  subqueries second (zero Cartesian products, zero full-table GROUP BY scans).
- Mode-independent `LIKE` wildcard escaping (`ESCAPE '!'`).
- Deterministic tie-breaking (`id ASC`) on every sortable column to prevent pagination drift.
"""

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
    MYSQL_ERR_FOREIGN_KEY_PARENT,
    db_cursor,
    db_transaction,
    describe_database_error,
    execute_write,
    is_mysql_error_code,
)
from app.models.academic import (
    CourseCreate,
    CourseFilterParams,
    CoursePatch,
    CourseResponse,
    CourseSortField,
    CourseSummaryResponse,
    CourseUpdate,
    DEFAULT_PAGINATION_SIZE,
    DeleteResponse,
    ErrorResponse,
    MAX_PAGINATION_PAGE,
    MAX_PAGINATION_SIZE,
    PaginatedResponse,
    SortOrder,
    SubjectResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/courses", tags=["Courses"])

_LIKE_ESCAPE_CHAR = "!"
_COURSE_SELECT_COLUMNS = (
    "id, name, academic_year, description, is_active, created_at, updated_at"
)
_SUBJECT_SELECT_COLUMNS = (
    "id, course_id, name, code, teacher_name, semester, ects_credits, color_hex"
)

# Strict whitelists guarantee no untrusted identifier can ever reach SQL.
_PATCHABLE_COLUMNS: frozenset[str] = frozenset(
    {"name", "academic_year", "description", "is_active"}
)
_SORT_COLUMN_MAP: dict[str, str] = {
    CourseSortField.ID.value: "id",
    CourseSortField.NAME.value: "name",
    CourseSortField.ACADEMIC_YEAR.value: "academic_year",
    CourseSortField.IS_ACTIVE.value: "is_active",
    CourseSortField.CREATED_AT.value: "created_at",
    CourseSortField.UPDATED_AT.value: "updated_at",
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
    404: {"model": ErrorResponse, "description": "Course not found."},
}
_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Duplicate course or dependent records."},
}

CourseIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the course."),
]


# ==========================================
# INTERNAL HELPERS (SQL SAFETY & MAPPING)
# ==========================================
def _escape_like_pattern(term: str) -> str:
    """
    Escapes LIKE wildcards using '!' so matching works reliably regardless of
    MySQL `NO_BACKSLASH_ESCAPES` SQL mode.
    """
    escaped = (
        term.replace(_LIKE_ESCAPE_CHAR, _LIKE_ESCAPE_CHAR * 2)
        .replace("%", f"{_LIKE_ESCAPE_CHAR}%")
        .replace("_", f"{_LIKE_ESCAPE_CHAR}_")
    )
    return f"%{escaped}%"


def _resolve_order_by(
    sort_by: CourseSortField | str,
    sort_order: SortOrder | str,
    *,
    alias: str = "c",
) -> str:
    """Builds a whitelisted ORDER BY clause with `id ASC` tie-breaking."""
    raw_col = sort_by.value if isinstance(sort_by, CourseSortField) else str(sort_by)
    raw_dir = sort_order.value if isinstance(sort_order, SortOrder) else str(sort_order)

    col_name = _SORT_COLUMN_MAP.get(raw_col, "id")
    direction = _SORT_DIRECTION_MAP.get(raw_dir, "ASC")

    primary = f"{alias}.{col_name} {direction}"
    if col_name != "id":
        return f"{primary}, {alias}.id ASC"
    return primary


def _build_where_clause(
    filters: CourseFilterParams,
    *,
    alias: str = "c",
) -> tuple[str, list[Any]]:
    """Constructs a parameterized WHERE clause from validated filter inputs."""
    clauses: list[str] = []
    params: list[Any] = []

    if filters.academic_year is not None:
        clauses.append(f"{alias}.academic_year = %s")
        params.append(filters.academic_year)

    if filters.is_active is not None:
        clauses.append(f"{alias}.is_active = %s")
        params.append(1 if filters.is_active else 0)

    if filters.search is not None:
        like_term = _escape_like_pattern(filters.search)
        clauses.append(
            f"({alias}.name LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}' "
            f"OR {alias}.description LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}')"
        )
        params.extend([like_term, like_term])

    if not clauses:
        return "", params
    return "WHERE " + " AND ".join(clauses), params


def _format_validation_error(exc: ValidationError) -> str:
    """Converts Pydantic ValidationError into a JSON-safe summary string."""
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(segment) for segment in err.get("loc", ()))
        msg = str(err.get("msg", "Invalid value."))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "Invalid query parameters."


def _get_course_filters(
    search: Optional[str] = Query(
        default=None,
        max_length=120,
        description="Search term matched against course name and description.",
    ),
    academic_year: Optional[str] = Query(
        default=None,
        max_length=20,
        description="Filter by academic year (accepts '2026-2027', '2026/2027', or '2026-27').",
    ),
    is_active: Optional[bool] = Query(
        default=None,
        description="Filter by active status (`true` or `false`).",
    ),
    sort_by: CourseSortField = Query(
        default=CourseSortField.ID,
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
        description="Number of courses per page (1-100).",
    ),
) -> CourseFilterParams:
    """Validates and normalizes query parameters into `CourseFilterParams`."""
    try:
        return CourseFilterParams(
            search=search,
            academic_year=academic_year,
            is_active=is_active,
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


def _map_course_row(row: dict[str, Any]) -> CourseResponse:
    return CourseResponse(
        id=int(row["id"]),
        name=row["name"],
        academic_year=row["academic_year"],
        description=row["description"],
        is_active=bool(row["is_active"]),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


def _map_course_summary_row(row: dict[str, Any]) -> CourseSummaryResponse:
    return CourseSummaryResponse(
        id=int(row["id"]),
        name=row["name"],
        academic_year=row["academic_year"],
        description=row["description"],
        is_active=bool(row["is_active"]),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
        total_subjects=int(row.get("total_subjects") or 0),
        total_ects=float(row.get("total_ects") or 0.0),
        total_exams=int(row.get("total_exams") or 0),
        total_topics=int(row.get("total_topics") or 0),
    )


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


def _translate_db_error(
    err: mysql_errors.Error,
    *,
    operation: str,
    duplicate_detail: str = "A course with that name and academic year already exists.",
    fk_parent_detail: str = "Cannot delete course because dependent records exist.",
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
        detail="Unexpected database error while processing the course request.",
    )


# ==========================================
# READ ENDPOINTS (STATIC ROUTES FIRST!)
# ==========================================
@router.get(
    "",
    response_model=PaginatedResponse[CourseResponse],
    summary="List courses",
    description="Returns a paginated, filterable, and deterministically sorted list of courses.",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_courses(
    filters: Annotated[CourseFilterParams, Depends(_get_course_filters)],
) -> PaginatedResponse[CourseResponse]:
    where_sql, params = _build_where_clause(filters, alias="c")
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="c")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM courses c {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            # Avoid a wasted data query when no rows match or the page is past the end.
            if total == 0 or filters.offset >= total:
                return PaginatedResponse[CourseResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_COURSE_SELECT_COLUMNS}
                FROM courses c
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_courses") from err

    return PaginatedResponse[CourseResponse].build(
        items=[_map_course_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/summaries",
    response_model=PaginatedResponse[CourseSummaryResponse],
    summary="List courses with academic counts",
    description=(
        "Returns paginated courses enriched with total subjects, ECTS credits, "
        "exams, and topics. Paginates first and aggregates only the visible page "
        "via indexed scalar subqueries."
    ),
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_course_summaries(
    filters: Annotated[CourseFilterParams, Depends(_get_course_filters)],
) -> PaginatedResponse[CourseSummaryResponse]:
    where_sql, params = _build_where_clause(filters, alias="c")
    inner_order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="c")
    outer_order_by_sql = _resolve_order_by(
        filters.sort_by, filters.sort_order, alias="page_c"
    )

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM courses c {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            if total == 0 or filters.offset >= total:
                return PaginatedResponse[CourseSummaryResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            summary_sql = f"""
                SELECT
                    page_c.id,
                    page_c.name,
                    page_c.academic_year,
                    page_c.description,
                    page_c.is_active,
                    page_c.created_at,
                    page_c.updated_at,
                    (
                        SELECT COUNT(*)
                        FROM subjects s
                        WHERE s.course_id = page_c.id
                    ) AS total_subjects,
                    (
                        SELECT COALESCE(SUM(s.ects_credits), 0.0)
                        FROM subjects s
                        WHERE s.course_id = page_c.id
                    ) AS total_ects,
                    (
                        SELECT COUNT(*)
                        FROM exams e
                        INNER JOIN subjects s ON s.id = e.subject_id
                        WHERE s.course_id = page_c.id
                    ) AS total_exams,
                    (
                        SELECT COUNT(*)
                        FROM topics t
                        INNER JOIN exams e ON e.id = t.exam_id
                        INNER JOIN subjects s ON s.id = e.subject_id
                        WHERE s.course_id = page_c.id
                    ) AS total_topics
                FROM (
                    SELECT {_COURSE_SELECT_COLUMNS}
                    FROM courses c
                    {where_sql}
                    ORDER BY {inner_order_by_sql}
                    LIMIT %s OFFSET %s
                ) AS page_c
                ORDER BY {outer_order_by_sql}
            """
            cursor.execute(summary_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_course_summaries") from err

    return PaginatedResponse[CourseSummaryResponse].build(
        items=[_map_course_summary_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/{course_id}",
    response_model=CourseResponse,
    summary="Get a course by ID",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_course(course_id: CourseIdPath) -> CourseResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_COURSE_SELECT_COLUMNS} FROM courses WHERE id = %s",
                (course_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_course") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Course not found.")
    return _map_course_row(row)


@router.get(
    "/{course_id}/summary",
    response_model=CourseSummaryResponse,
    summary="Get course summary metrics",
    description="Returns one course together with its exact counts of subjects, ECTS, exams, and topics.",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_course_summary(course_id: CourseIdPath) -> CourseSummaryResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                """
                SELECT
                    c.id,
                    c.name,
                    c.academic_year,
                    c.description,
                    c.is_active,
                    c.created_at,
                    c.updated_at,
                    (
                        SELECT COUNT(*)
                        FROM subjects s
                        WHERE s.course_id = c.id
                    ) AS total_subjects,
                    (
                        SELECT COALESCE(SUM(s.ects_credits), 0.0)
                        FROM subjects s
                        WHERE s.course_id = c.id
                    ) AS total_ects,
                    (
                        SELECT COUNT(*)
                        FROM exams e
                        INNER JOIN subjects s ON s.id = e.subject_id
                        WHERE s.course_id = c.id
                    ) AS total_exams,
                    (
                        SELECT COUNT(*)
                        FROM topics t
                        INNER JOIN exams e ON e.id = t.exam_id
                        INNER JOIN subjects s ON s.id = e.subject_id
                        WHERE s.course_id = c.id
                    ) AS total_topics
                FROM courses c
                WHERE c.id = %s
                """,
                (course_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_course_summary") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Course not found.")
    return _map_course_summary_row(row)


@router.get(
    "/{course_id}/subjects",
    response_model=list[SubjectResponse],
    summary="List subjects in a course",
    description="Returns all subjects belonging to the specified course, optionally filtered by semester.",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def list_course_subjects(
    course_id: CourseIdPath,
    semester: Optional[int] = Query(
        default=None,
        ge=1,
        le=2,
        description="Optional semester filter (`1` or `2`).",
    ),
) -> list[SubjectResponse]:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute("SELECT id FROM courses WHERE id = %s", (course_id,))
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Course not found.")

            if semester is not None:
                cursor.execute(
                    f"""
                    SELECT {_SUBJECT_SELECT_COLUMNS}
                    FROM subjects
                    WHERE course_id = %s AND semester = %s
                    ORDER BY id ASC
                    """,
                    (course_id, semester),
                )
            else:
                cursor.execute(
                    f"""
                    SELECT {_SUBJECT_SELECT_COLUMNS}
                    FROM subjects
                    WHERE course_id = %s
                    ORDER BY semester IS NULL, semester ASC, id ASC
                    """,
                    (course_id,),
                )
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_course_subjects") from err

    return [_map_subject_row(row) for row in rows]


# ==========================================
# WRITE ENDPOINTS (ATOMIC SINGLE-CHECKOUT)
# ==========================================
@router.post(
    "",
    response_model=CourseResponse,
    status_code=201,
    summary="Create a new course",
    description="Inserts a new academic course and returns the created record with a `Location` header.",
    responses={**_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def create_course(data: CourseCreate, response: Response) -> CourseResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                INSERT INTO courses (name, academic_year, description, is_active)
                VALUES (%s, %s, %s, %s)
                """,
                (data.name, data.academic_year, data.description, data.is_active),
            )
            new_id = int(cursor.lastrowid)

            cursor.execute(
                f"SELECT {_COURSE_SELECT_COLUMNS} FROM courses WHERE id = %s",
                (new_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="create_course") from err

    if row is None:
        logger.error("Course %d inserted but could not be reloaded.", new_id)
        raise HTTPException(
            status_code=500,
            detail="Course was created but could not be retrieved.",
        )

    created = _map_course_row(row)
    response.headers["Location"] = f"/api/courses/{created.id}"
    return created


@router.put(
    "/{course_id}",
    response_model=CourseResponse,
    summary="Replace a course",
    description="Performs a full replacement of an existing course inside a single row-locked transaction.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_course(course_id: CourseIdPath, data: CourseUpdate) -> CourseResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM courses WHERE id = %s FOR UPDATE",
                (course_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Course not found.")

            cursor.execute(
                """
                UPDATE courses
                SET name = %s, academic_year = %s, description = %s, is_active = %s
                WHERE id = %s
                """,
                (
                    data.name,
                    data.academic_year,
                    data.description,
                    data.is_active,
                    course_id,
                ),
            )

            cursor.execute(
                f"SELECT {_COURSE_SELECT_COLUMNS} FROM courses WHERE id = %s",
                (course_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_course") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Course not found.")
    return _map_course_row(row)


@router.patch(
    "/{course_id}",
    response_model=CourseResponse,
    summary="Partially update a course",
    description=(
        "Updates only the fields explicitly supplied in the JSON body. "
        "Nullable columns such as `description` can be cleared with `null`; "
        "required columns reject explicit `null`."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def patch_course(course_id: CourseIdPath, data: CoursePatch) -> CourseResponse:
    updates = data.to_update_dict()
    safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]
    if not safe_fields:
        raise HTTPException(status_code=422, detail="No updatable fields provided.")

    set_clause = ", ".join(f"{field} = %s" for field in safe_fields)
    update_params = tuple(updates[field] for field in safe_fields) + (course_id,)

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM courses WHERE id = %s FOR UPDATE",
                (course_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Course not found.")

            cursor.execute(
                f"UPDATE courses SET {set_clause} WHERE id = %s",
                update_params,
            )

            cursor.execute(
                f"SELECT {_COURSE_SELECT_COLUMNS} FROM courses WHERE id = %s",
                (course_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="patch_course") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Course not found.")
    return _map_course_row(row)


@router.delete(
    "/{course_id}",
    response_model=DeleteResponse,
    summary="Delete a course",
    description=(
        "Deletes a course by ID. WARNING: depending on schema foreign keys "
        "(`ON DELETE CASCADE`), child subjects, exams, topics, and related records "
        "may also be deleted permanently."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_course(course_id: CourseIdPath) -> DeleteResponse:
    try:
        result = execute_write("DELETE FROM courses WHERE id = %s", (course_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_course") from err

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Course not found.")

    return DeleteResponse(
        message="Course deleted successfully.",
        deleted_id=course_id,
        resource="course",
    )


# ==========================================
# SELF-TEST (python -m app.routers.courses)
# ==========================================
if __name__ == "__main__":
    # Pure unit checks (no database connection required)
    assert _escape_like_pattern("100%_a!b") == "%100!%!_a!!b%"
    assert _resolve_order_by(CourseSortField.ID, SortOrder.DESC, alias="c") == "c.id DESC"
    assert (
        _resolve_order_by(CourseSortField.NAME, SortOrder.ASC, alias="page_c")
        == "page_c.name ASC, page_c.id ASC"
    )
    sample_filters = CourseFilterParams(
        search="100%_AI",
        academic_year="2026/27",
        is_active=True,
        page=1,
        page_size=10,
    )
    sql_where, sql_params = _build_where_clause(sample_filters, alias="c")
    assert "c.academic_year = %s" in sql_where
    assert "c.is_active = %s" in sql_where
    assert "ESCAPE '!'" in sql_where
    assert sql_params == ["2026-2027", 1, "%100!%!_AI%", "%100!%!_AI%"]

    # Confirm static `/summaries` is registered before dynamic `/{course_id}`
    route_paths = [route.path for route in router.routes]
    assert route_paths.index("/api/courses/summaries") < route_paths.index(
        "/api/courses/{course_id}"
    )

    print("All courses router self-tests passed.")