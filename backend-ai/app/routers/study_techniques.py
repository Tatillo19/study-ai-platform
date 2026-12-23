"""
REST API router for study techniques (`study_techniques`).

Endpoints:
- GET    /api/study-techniques                 Paginated, filterable, sortable list.
- GET    /api/study-techniques/stats           Usage & focus/duration analytics per technique.
- GET    /api/study-techniques/{technique_id}  Single technique lookup by primary key.
- POST   /api/study-techniques                 Create technique (returns 201 + Location header).
- PUT    /api/study-techniques/{technique_id}  Full replacement with row-level lock (`FOR UPDATE`).
- PATCH  /api/study-techniques/{technique_id}  Partial update over whitelisted columns only.
- DELETE /api/study-techniques/{technique_id}  Delete technique (nullifies/cascades per schema FK).

Performance & reliability highlights:
- Single connection pool checkout per HTTP request across reads and multi-step writes.
- Early short-circuit on list queries when `total == 0` or `offset >= total`.
- Batched O(1) aggregation on `/stats`: paginates techniques first and aggregates
  `study_sessions` in a single indexed `IN (...)` + `GROUP BY technique_id` query.
- Mode-independent `LIKE` wildcard escaping (`ESCAPE '!'`) and deterministic `id ASC` tie-breaking.
"""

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
    StudyTechniqueCreate,
    StudyTechniqueFilterParams,
    StudyTechniquePatch,
    StudyTechniqueResponse,
    StudyTechniqueSortField,
    StudyTechniqueUpdate,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/study-techniques", tags=["Study Techniques"])

_LIKE_ESCAPE_CHAR = "!"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")

_TECHNIQUE_SELECT_COLUMNS = "id, name, description, is_active"

# Strict whitelists guarantee no untrusted identifier can ever reach SQL.
_PATCHABLE_COLUMNS: frozenset[str] = frozenset({"name", "description", "is_active"})
_SORT_COLUMN_MAP: dict[str, str] = {
    StudyTechniqueSortField.ID.value: "id",
    StudyTechniqueSortField.NAME.value: "name",
    StudyTechniqueSortField.IS_ACTIVE.value: "is_active",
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
    404: {"model": ErrorResponse, "description": "Study technique not found."},
}
_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Duplicate technique or FK conflict."},
}

TechniqueIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the study technique."),
]


# ==========================================
# ROUTER-LOCAL SCHEMAS (USAGE STATS)
# ==========================================
class StudyTechniqueStatsResponse(StudyTechniqueResponse):
    """Technique enriched with logged study session volume and focus metrics."""

    sessions_count: int = Field(default=0, ge=0)
    total_minutes: int = Field(default=0, ge=0)
    average_focus_score: Optional[float] = None

    @computed_field
    @property
    def total_hours(self) -> float:
        return round(self.total_minutes / 60.0, 2)


class StudyTechniqueStatsSummary(AcademicResponseModel):
    """Top-level usage snapshot across matching techniques."""

    total_sessions_tracked: int = Field(ge=0)
    total_minutes_tracked: int = Field(ge=0)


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


def _resolve_order_by(
    sort_by: StudyTechniqueSortField | str,
    sort_order: SortOrder | str,
    *,
    alias: str = "st",
) -> str:
    """Builds a whitelisted ORDER BY clause with `id ASC` tie-breaking."""
    raw_col = (
        sort_by.value if isinstance(sort_by, StudyTechniqueSortField) else str(sort_by)
    )
    raw_dir = sort_order.value if isinstance(sort_order, SortOrder) else str(sort_order)

    col_name = _SORT_COLUMN_MAP.get(raw_col, "name")
    direction = _SORT_DIRECTION_MAP.get(raw_dir, "ASC")

    primary = f"{alias}.{col_name} {direction}"
    if col_name != "id":
        return f"{primary}, {alias}.id ASC"
    return primary


def _build_where_clause(
    filters: StudyTechniqueFilterParams,
    *,
    search: Optional[str],
    alias: str = "st",
) -> tuple[str, list[Any]]:
    """Constructs a parameterized WHERE clause from validated filter inputs."""
    clauses: list[str] = []
    params: list[Any] = []

    if filters.is_active is not None:
        clauses.append(f"{alias}.is_active = %s")
        params.append(1 if filters.is_active else 0)

    if search is not None:
        like_term = _escape_like_pattern(search)
        clauses.append(
            f"({alias}.name LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}' "
            f"OR {alias}.description LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}')"
        )
        params.extend([like_term, like_term])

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


def _get_technique_filters(
    search: Optional[str] = Query(
        default=None,
        max_length=100,
        description="Search term matched against technique name and description.",
    ),
    is_active: Optional[bool] = Query(
        default=None,
        description="Filter by active status (`true` or `false`).",
    ),
    sort_by: StudyTechniqueSortField = Query(
        default=StudyTechniqueSortField.NAME,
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
        description="Number of study techniques per page (1-100).",
    ),
) -> StudyTechniqueFilterParams:
    """Validates and normalizes query parameters into `StudyTechniqueFilterParams`."""
    try:
        return StudyTechniqueFilterParams(
            search=search,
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


def _map_technique_row(row: dict[str, Any]) -> StudyTechniqueResponse:
    return StudyTechniqueResponse(
        id=int(row["id"]),
        name=row["name"],
        description=row["description"],
        is_active=bool(row["is_active"]),
    )


def _translate_db_error(
    err: mysql_errors.Error,
    *,
    operation: str,
    duplicate_detail: str = "A study technique with that name already exists.",
    fk_parent_detail: str = "Cannot delete study technique because dependent records exist.",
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
        detail="Unexpected database error while processing the study technique request.",
    )


# ==========================================
# READ ENDPOINTS (STATIC ROUTES FIRST!)
# ==========================================
@router.get(
    "",
    response_model=PaginatedResponse[StudyTechniqueResponse],
    summary="List study techniques",
    description="Returns a paginated, filterable, and deterministically sorted list of study techniques.",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_study_techniques(
    filters: Annotated[StudyTechniqueFilterParams, Depends(_get_technique_filters)],
) -> PaginatedResponse[StudyTechniqueResponse]:
    cleaned_search = _normalize_search_term(filters.search)
    where_sql, params = _build_where_clause(filters, search=cleaned_search, alias="st")
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="st")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM study_techniques st {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            # Avoid a wasted data query when no rows match or the page is past the end.
            if total == 0 or filters.offset >= total:
                return PaginatedResponse[StudyTechniqueResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_TECHNIQUE_SELECT_COLUMNS}
                FROM study_techniques st
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_study_techniques") from err

    return PaginatedResponse[StudyTechniqueResponse].build(
        items=[_map_technique_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/stats",
    response_model=PaginatedResponse[StudyTechniqueStatsResponse],
    summary="List study techniques with usage metrics",
    description=(
        "Returns paginated study techniques enriched with logged session counts, "
        "total study minutes/hours, and average focus score via a single batched "
        "`IN (...)` aggregation query."
    ),
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_study_technique_stats(
    filters: Annotated[StudyTechniqueFilterParams, Depends(_get_technique_filters)],
) -> PaginatedResponse[StudyTechniqueStatsResponse]:
    cleaned_search = _normalize_search_term(filters.search)
    where_sql, params = _build_where_clause(filters, search=cleaned_search, alias="st")
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="st")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM study_techniques st {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            if total == 0 or filters.offset >= total:
                return PaginatedResponse[StudyTechniqueStatsResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_TECHNIQUE_SELECT_COLUMNS}
                FROM study_techniques st
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()

            technique_ids = tuple(int(row["id"]) for row in rows)
            placeholders = _build_in_placeholders(len(technique_ids))
            cursor.execute(
                f"""
                SELECT
                    technique_id,
                    COUNT(*) AS sessions_count,
                    COALESCE(SUM(COALESCE(duration_minutes, 0)), 0) AS total_minutes,
                    AVG(focus_score) AS average_focus_score
                FROM study_sessions
                WHERE technique_id IN ({placeholders})
                GROUP BY technique_id
                """,
                technique_ids,
            )
            stats_by_id: dict[int, tuple[int, int, Optional[float]]] = {}
            for stat_row in cursor.fetchall():
                raw_avg = stat_row.get("average_focus_score")
                stats_by_id[int(stat_row["technique_id"])] = (
                    int(stat_row["sessions_count"] or 0),
                    int(stat_row["total_minutes"] or 0),
                    round(float(raw_avg), 2) if raw_avg is not None else None,
                )
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_study_technique_stats") from err

    enriched: list[StudyTechniqueStatsResponse] = []
    for row in rows:
        tech_id = int(row["id"])
        sessions_count, total_minutes, avg_focus = stats_by_id.get(
            tech_id, (0, 0, None)
        )
        enriched.append(
            StudyTechniqueStatsResponse(
                id=tech_id,
                name=row["name"],
                description=row["description"],
                is_active=bool(row["is_active"]),
                sessions_count=sessions_count,
                total_minutes=total_minutes,
                average_focus_score=avg_focus,
            )
        )

    return PaginatedResponse[StudyTechniqueStatsResponse].build(
        items=enriched,
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/{technique_id}",
    response_model=StudyTechniqueResponse,
    summary="Get a study technique by ID",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_study_technique(technique_id: TechniqueIdPath) -> StudyTechniqueResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_TECHNIQUE_SELECT_COLUMNS} FROM study_techniques WHERE id = %s",
                (technique_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_study_technique") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study technique not found.")
    return _map_technique_row(row)


# ==========================================
# WRITE ENDPOINTS (ATOMIC SINGLE-CHECKOUT)
# ==========================================
@router.post(
    "",
    response_model=StudyTechniqueResponse,
    status_code=201,
    summary="Create a new study technique",
    description="Creates a new study technique and returns a `Location` header.",
    responses={**_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def create_study_technique(
    data: StudyTechniqueCreate,
    response: Response,
) -> StudyTechniqueResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                INSERT INTO study_techniques (name, description, is_active)
                VALUES (%s, %s, %s)
                """,
                (data.name, data.description, data.is_active),
            )
            new_id = int(cursor.lastrowid)

            cursor.execute(
                f"SELECT {_TECHNIQUE_SELECT_COLUMNS} FROM study_techniques WHERE id = %s",
                (new_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="create_study_technique") from err

    if row is None:
        logger.error("Study technique %d inserted but could not be reloaded.", new_id)
        raise HTTPException(
            status_code=500,
            detail="Study technique was created but could not be retrieved.",
        )

    created = _map_technique_row(row)
    response.headers["Location"] = f"/api/study-techniques/{created.id}"
    return created


@router.put(
    "/{technique_id}",
    response_model=StudyTechniqueResponse,
    summary="Replace a study technique",
    description="Performs a full replacement of an existing study technique inside a single row-locked transaction.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_study_technique(
    technique_id: TechniqueIdPath,
    data: StudyTechniqueUpdate,
) -> StudyTechniqueResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM study_techniques WHERE id = %s FOR UPDATE",
                (technique_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Study technique not found.")

            cursor.execute(
                """
                UPDATE study_techniques
                SET name = %s, description = %s, is_active = %s
                WHERE id = %s
                """,
                (data.name, data.description, data.is_active, technique_id),
            )

            cursor.execute(
                f"SELECT {_TECHNIQUE_SELECT_COLUMNS} FROM study_techniques WHERE id = %s",
                (technique_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_study_technique") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study technique not found.")
    return _map_technique_row(row)


@router.patch(
    "/{technique_id}",
    response_model=StudyTechniqueResponse,
    summary="Partially update a study technique",
    description=(
        "Updates only the fields explicitly supplied in the JSON body. "
        "`description` can be cleared with `null`; `name` and `is_active` reject explicit `null`."
    ),
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def patch_study_technique(
    technique_id: TechniqueIdPath,
    data: StudyTechniquePatch,
) -> StudyTechniqueResponse:
    updates = data.to_update_dict()
    safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]
    if not safe_fields:
        raise HTTPException(status_code=422, detail="No updatable fields provided.")

    set_clause = ", ".join(f"{field} = %s" for field in safe_fields)
    update_params = tuple(updates[field] for field in safe_fields) + (technique_id,)

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM study_techniques WHERE id = %s FOR UPDATE",
                (technique_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Study technique not found.")

            cursor.execute(
                f"UPDATE study_techniques SET {set_clause} WHERE id = %s",
                update_params,
            )

            cursor.execute(
                f"SELECT {_TECHNIQUE_SELECT_COLUMNS} FROM study_techniques WHERE id = %s",
                (technique_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="patch_study_technique") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study technique not found.")
    return _map_technique_row(row)


@router.delete(
    "/{technique_id}",
    response_model=DeleteResponse,
    summary="Delete a study technique",
    description="Deletes a study technique by primary key.",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_study_technique(technique_id: TechniqueIdPath) -> DeleteResponse:
    try:
        result = execute_write(
            "DELETE FROM study_techniques WHERE id = %s", (technique_id,)
        )
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_study_technique") from err

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Study technique not found.")

    return DeleteResponse(
        message="Study technique deleted successfully.",
        deleted_id=technique_id,
        resource="study_technique",
    )


# ==========================================
# SELF-TEST (python -m app.routers.study_techniques)
# ==========================================
if __name__ == "__main__":
    assert _escape_like_pattern("25/5%_a!b") == "%25/5!%!_a!!b%"
    assert _normalize_search_term("   ") is None
    assert _normalize_search_term("  active   recall ") == "active recall"
    assert _build_in_placeholders(2) == "%s, %s"

    assert (
        _resolve_order_by(StudyTechniqueSortField.ID, SortOrder.DESC, alias="st")
        == "st.id DESC"
    )
    assert (
        _resolve_order_by(StudyTechniqueSortField.NAME, SortOrder.ASC, alias="st")
        == "st.name ASC, st.id ASC"
    )

    filters = StudyTechniqueFilterParams(
        search="100%_pom",
        is_active=True,
        sort_by=StudyTechniqueSortField.IS_ACTIVE,
        sort_order=SortOrder.DESC,
    )
    where_sql, params = _build_where_clause(
        filters, search=_normalize_search_term(filters.search), alias="st"
    )
    assert "st.is_active = %s" in where_sql
    assert "ESCAPE '!'" in where_sql
    assert params == [1, "%100!%!_pom%", "%100!%!_pom%"]

    stats_item = StudyTechniqueStatsResponse(
        id=1,
        name="Pomodoro (25/5)",
        description=None,
        is_active=True,
        sessions_count=3,
        total_minutes=150,
        average_focus_score=4.33,
    )
    assert stats_item.total_hours == 2.5

    get_paths = [
        route.path for route in router.routes if "GET" in getattr(route, "methods", set())
    ]
    assert get_paths.index("/api/study-techniques/stats") < get_paths.index(
        "/api/study-techniques/{technique_id}"
    )

    print("All study_techniques router self-tests passed.")