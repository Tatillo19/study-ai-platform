"""
REST API router for study materials (`study_materials`).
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
from app.models.materials import (
    MaterialType,
    StudyMaterialCreate,
    StudyMaterialFilterParams,
    StudyMaterialPatch,
    StudyMaterialResponse,
    StudyMaterialSortField,
    StudyMaterialUpdate,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/study-materials", tags=["Study Materials"])

_LIKE_ESCAPE_CHAR = "!"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")

_MATERIAL_SELECT_COLUMNS = (
    "id, subject_id, topic_id, title, material_type, source_url, "
    "file_size_bytes, summary_text, notes, created_at"
)
_MATERIAL_ALIASED_COLUMNS = (
    "sm.id, sm.subject_id, sm.topic_id, sm.title, sm.material_type, sm.source_url, "
    "sm.file_size_bytes, sm.summary_text, sm.notes, sm.created_at"
)

_PATCHABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "subject_id",
        "topic_id",
        "title",
        "material_type",
        "source_url",
        "file_size_bytes",
        "summary_text",
        "notes",
    }
)
_SORT_COLUMN_MAP: dict[str, str] = {
    StudyMaterialSortField.ID.value: "id",
    StudyMaterialSortField.SUBJECT_ID.value: "subject_id",
    StudyMaterialSortField.TOPIC_ID.value: "topic_id",
    StudyMaterialSortField.TITLE.value: "title",
    StudyMaterialSortField.MATERIAL_TYPE.value: "material_type",
    StudyMaterialSortField.FILE_SIZE_BYTES.value: "file_size_bytes",
    StudyMaterialSortField.CREATED_AT.value: "created_at",
}
_NULLABLE_SORT_COLUMNS: frozenset[str] = frozenset(
    {"topic_id", "file_size_bytes", "created_at"}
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
    404: {"model": ErrorResponse, "description": "Study material or referenced entity not found."},
}
_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Conflict or dependent records."},
}

MaterialIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the study material."),
]


class StudyMaterialSummaryResponse(AcademicResponseModel):
    course_id: Optional[int] = None
    subject_id: Optional[int] = None
    topic_id: Optional[int] = None
    semester: Optional[int] = None
    total_materials: int = Field(ge=0)
    with_summary: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    by_type: dict[str, int] = Field(default_factory=dict)

    @computed_field
    @property
    def total_mb(self) -> float:
        return round(self.total_bytes / (1024 * 1024), 2)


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


def _resolve_order_by(
    sort_by: StudyMaterialSortField | str,
    sort_order: SortOrder | str,
    *,
    alias: str = "sm",
) -> str:
    raw_col = (
        sort_by.value if isinstance(sort_by, StudyMaterialSortField) else str(sort_by)
    )
    raw_dir = sort_order.value if isinstance(sort_order, SortOrder) else str(sort_order)

    col_name = _SORT_COLUMN_MAP.get(raw_col, "created_at")
    direction = _SORT_DIRECTION_MAP.get(raw_dir, "DESC")

    parts: list[str] = []
    if col_name in _NULLABLE_SORT_COLUMNS and direction == "ASC":
        parts.append(f"{alias}.{col_name} IS NULL")
    parts.append(f"{alias}.{col_name} {direction}")
    if col_name != "id":
        parts.append(f"{alias}.id ASC")
    return ", ".join(parts)


def _build_query_clauses(
    filters: StudyMaterialFilterParams,
    *,
    course_id: Optional[int] = None,
    semester: Optional[int] = None,
    search: Optional[str] = None,
    alias: str = "sm",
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

    if filters.subject_id is not None:
        clauses.append(f"{alias}.subject_id = %s")
        params.append(filters.subject_id)
    if filters.topic_id is not None:
        clauses.append(f"{alias}.topic_id = %s")
        params.append(filters.topic_id)
    if filters.material_type is not None:
        raw_type = (
            filters.material_type.value
            if isinstance(filters.material_type, MaterialType)
            else str(filters.material_type)
        )
        clauses.append(f"{alias}.material_type = %s")
        params.append(raw_type)

    if filters.has_summary is True:
        clauses.append(
            f"({alias}.summary_text IS NOT NULL AND TRIM({alias}.summary_text) <> '')"
        )
    elif filters.has_summary is False:
        clauses.append(
            f"({alias}.summary_text IS NULL OR TRIM({alias}.summary_text) = '')"
        )

    if filters.min_size_bytes is not None:
        clauses.append(f"{alias}.file_size_bytes >= %s")
        params.append(filters.min_size_bytes)
    if filters.max_size_bytes is not None:
        clauses.append(f"{alias}.file_size_bytes <= %s")
        params.append(filters.max_size_bytes)

    if search is not None:
        pattern = _escape_like_pattern(search)
        clauses.append(
            f"({alias}.title LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}' "
            f"OR {alias}.notes LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}')"
        )
        params.extend([pattern, pattern])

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


def _get_material_filters(
    subject_id: Optional[int] = Query(default=None, gt=0, description="Filter by subject ID."),
    topic_id: Optional[int] = Query(default=None, gt=0, description="Filter by topic ID."),
    material_type: Optional[MaterialType] = Query(default=None, description="Filter by material type."),
    has_summary: Optional[bool] = Query(default=None, description="Filter by presence of summary text."),
    min_size_bytes: Optional[int] = Query(default=None, ge=0, description="Minimum file size in bytes."),
    max_size_bytes: Optional[int] = Query(default=None, ge=0, description="Maximum file size in bytes."),
    search: Optional[str] = Query(default=None, max_length=180, description="Search title or notes."),
    sort_by: StudyMaterialSortField = Query(default=StudyMaterialSortField.CREATED_AT, description="Sort column."),
    sort_order: SortOrder = Query(default=SortOrder.DESC, description="Sort direction."),
    page: int = Query(default=1, ge=1, le=MAX_PAGINATION_PAGE, description="1-based page number."),
    page_size: int = Query(
        default=DEFAULT_PAGINATION_SIZE,
        ge=1,
        le=MAX_PAGINATION_SIZE,
        description="Number of materials per page (1-100).",
    ),
) -> StudyMaterialFilterParams:
    try:
        return StudyMaterialFilterParams(
            subject_id=subject_id,
            topic_id=topic_id,
            material_type=material_type,
            has_summary=has_summary,
            min_size_bytes=min_size_bytes,
            max_size_bytes=max_size_bytes,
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


def _map_material_row(row: dict[str, Any]) -> StudyMaterialResponse:
    return StudyMaterialResponse(
        id=int(row["id"]),
        subject_id=int(row["subject_id"]),
        topic_id=int(row["topic_id"]) if row["topic_id"] is not None else None,
        title=str(row["title"]),
        material_type=MaterialType(str(row["material_type"])),
        source_url=row["source_url"],
        file_size_bytes=(
            int(row["file_size_bytes"]) if row["file_size_bytes"] is not None else None
        ),
        summary_text=row["summary_text"],
        notes=row["notes"],
        created_at=row.get("created_at"),
    )


def _validate_material_references(
    cursor: Any,
    *,
    subject_id: int,
    topic_id: Optional[int],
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


def _translate_db_error(
    err: mysql_errors.Error,
    *,
    operation: str,
    duplicate_detail: str = "A study material conflict occurred.",
    fk_child_detail: str = "Referenced subject or topic does not exist.",
    fk_parent_detail: str = "Cannot delete study material because dependent records exist.",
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
        detail="Unexpected database error while processing the study material request.",
    )


@router.get(
    "",
    response_model=PaginatedResponse[StudyMaterialResponse],
    summary="List study materials",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_study_materials(
    filters: Annotated[StudyMaterialFilterParams, Depends(_get_material_filters)],
    course_id: Optional[int] = Query(default=None, gt=0, description="Optional course ID filter."),
    semester: Optional[int] = Query(default=None, ge=1, le=2, description="Optional semester filter."),
) -> PaginatedResponse[StudyMaterialResponse]:
    cleaned_search = _normalize_search_term(filters.search)
    join_sql, where_sql, params = _build_query_clauses(
        filters,
        course_id=course_id,
        semester=semester,
        search=cleaned_search,
        alias="sm",
        subject_alias="s",
    )
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="sm")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM study_materials sm {join_sql} {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            if total == 0 or filters.offset >= total:
                return PaginatedResponse[StudyMaterialResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_MATERIAL_ALIASED_COLUMNS}
                FROM study_materials sm
                {join_sql}
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_study_materials") from err

    return PaginatedResponse[StudyMaterialResponse].build(
        items=[_map_material_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/summary",
    response_model=StudyMaterialSummaryResponse,
    summary="Summarize study materials",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def get_study_materials_summary(
    course_id: Optional[int] = Query(default=None, gt=0, description="Optional course ID scope."),
    subject_id: Optional[int] = Query(default=None, gt=0, description="Optional subject ID scope."),
    topic_id: Optional[int] = Query(default=None, gt=0, description="Optional topic ID scope."),
    semester: Optional[int] = Query(default=None, ge=1, le=2, description="Optional semester filter."),
) -> StudyMaterialSummaryResponse:
    base_filters = StudyMaterialFilterParams(
        subject_id=subject_id,
        topic_id=topic_id,
    )
    join_sql, where_sql, params = _build_query_clauses(
        base_filters,
        course_id=course_id,
        semester=semester,
        alias="sm",
        subject_alias="s",
    )

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            totals_sql = f"""
                SELECT
                    COUNT(sm.id) AS total_materials,
                    COALESCE(
                        SUM(
                            CASE
                                WHEN sm.summary_text IS NOT NULL AND TRIM(sm.summary_text) <> ''
                                THEN 1 ELSE 0
                            END
                        ),
                        0
                    ) AS with_summary,
                    COALESCE(SUM(COALESCE(sm.file_size_bytes, 0)), 0) AS total_bytes
                FROM study_materials sm
                {join_sql}
                {where_sql}
            """
            cursor.execute(totals_sql, tuple(params))
            totals_row = cursor.fetchone()

            by_type_sql = f"""
                SELECT sm.material_type, COUNT(sm.id) AS cnt
                FROM study_materials sm
                {join_sql}
                {where_sql}
                GROUP BY sm.material_type
            """
            cursor.execute(by_type_sql, tuple(params))
            type_rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_study_materials_summary") from err

    by_type = {
        str(r["material_type"]): int(r["cnt"] or 0)
        for r in type_rows
        if r.get("material_type") is not None
    }
    return StudyMaterialSummaryResponse(
        course_id=course_id,
        subject_id=subject_id,
        topic_id=topic_id,
        semester=semester,
        total_materials=int((totals_row or {}).get("total_materials") or 0),
        with_summary=int((totals_row or {}).get("with_summary") or 0),
        total_bytes=int((totals_row or {}).get("total_bytes") or 0),
        by_type=by_type,
    )


@router.get(
    "/{material_id}",
    response_model=StudyMaterialResponse,
    summary="Get a study material by ID",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_study_material(material_id: MaterialIdPath) -> StudyMaterialResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_MATERIAL_SELECT_COLUMNS} FROM study_materials WHERE id = %s",
                (material_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_study_material") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study material not found.")
    return _map_material_row(row)


@router.post(
    "",
    response_model=StudyMaterialResponse,
    status_code=201,
    summary="Create a study material",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def create_study_material(
    data: StudyMaterialCreate,
    response: Response,
) -> StudyMaterialResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            _validate_material_references(
                cursor,
                subject_id=data.subject_id,
                topic_id=data.topic_id,
            )

            cursor.execute(
                """
                INSERT INTO study_materials (
                    subject_id, topic_id, title, material_type, source_url,
                    file_size_bytes, summary_text, notes
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    data.subject_id,
                    data.topic_id,
                    data.title,
                    data.material_type.value,
                    data.source_url,
                    data.file_size_bytes,
                    data.summary_text,
                    data.notes,
                ),
            )
            new_id = int(cursor.lastrowid)

            cursor.execute(
                f"SELECT {_MATERIAL_SELECT_COLUMNS} FROM study_materials WHERE id = %s",
                (new_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="create_study_material") from err

    if row is None:
        logger.error("Study material %d inserted but could not be reloaded.", new_id)
        raise HTTPException(
            status_code=500,
            detail="Study material was created but could not be retrieved.",
        )

    created = _map_material_row(row)
    response.headers["Location"] = f"/api/study-materials/{created.id}"
    return created


@router.put(
    "/{material_id}",
    response_model=StudyMaterialResponse,
    summary="Replace a study material",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_study_material(
    material_id: MaterialIdPath,
    data: StudyMaterialUpdate,
) -> StudyMaterialResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM study_materials WHERE id = %s FOR UPDATE",
                (material_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Study material not found.")

            _validate_material_references(
                cursor,
                subject_id=data.subject_id,
                topic_id=data.topic_id,
            )

            cursor.execute(
                """
                UPDATE study_materials
                SET subject_id = %s, topic_id = %s, title = %s, material_type = %s,
                    source_url = %s, file_size_bytes = %s, summary_text = %s, notes = %s
                WHERE id = %s
                """,
                (
                    data.subject_id,
                    data.topic_id,
                    data.title,
                    data.material_type.value,
                    data.source_url,
                    data.file_size_bytes,
                    data.summary_text,
                    data.notes,
                    material_id,
                ),
            )

            cursor.execute(
                f"SELECT {_MATERIAL_SELECT_COLUMNS} FROM study_materials WHERE id = %s",
                (material_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_study_material") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study material not found.")
    return _map_material_row(row)


@router.patch(
    "/{material_id}",
    response_model=StudyMaterialResponse,
    summary="Partially update a study material",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def patch_study_material(
    material_id: MaterialIdPath,
    data: StudyMaterialPatch,
) -> StudyMaterialResponse:
    updates = data.to_update_dict()
    safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]
    if not safe_fields:
        raise HTTPException(status_code=422, detail="No updatable fields provided.")

    if "material_type" in updates and isinstance(updates["material_type"], MaterialType):
        updates["material_type"] = updates["material_type"].value

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                SELECT id, subject_id, topic_id, material_type, source_url
                FROM study_materials
                WHERE id = %s
                FOR UPDATE
                """,
                (material_id,),
            )
            existing = cursor.fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Study material not found.")

            effective_subject_id = int(updates.get("subject_id", existing["subject_id"]))
            effective_topic_id = (
                updates["topic_id"] if "topic_id" in updates else existing["topic_id"]
            )
            effective_type = updates.get("material_type", existing["material_type"])
            effective_url = (
                updates["source_url"] if "source_url" in updates else existing["source_url"]
            )

            if effective_type == MaterialType.LINK.value and not effective_url:
                raise HTTPException(
                    status_code=422,
                    detail="'source_url' is required when 'material_type' is 'link'.",
                )

            if "subject_id" in updates or "topic_id" in updates:
                _validate_material_references(
                    cursor,
                    subject_id=effective_subject_id,
                    topic_id=effective_topic_id,
                )

            set_clause = ", ".join(f"{field} = %s" for field in safe_fields)
            update_params = tuple(updates[field] for field in safe_fields) + (material_id,)

            cursor.execute(
                f"UPDATE study_materials SET {set_clause} WHERE id = %s",
                update_params,
            )

            cursor.execute(
                f"SELECT {_MATERIAL_SELECT_COLUMNS} FROM study_materials WHERE id = %s",
                (material_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="patch_study_material") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study material not found.")
    return _map_material_row(row)


@router.delete(
    "/{material_id}",
    response_model=DeleteResponse,
    summary="Delete a study material",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_study_material(material_id: MaterialIdPath) -> DeleteResponse:
    try:
        result = execute_write("DELETE FROM study_materials WHERE id = %s", (material_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_study_material") from err

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Study material not found.")

    return DeleteResponse(
        message="Study material deleted successfully.",
        deleted_id=material_id,
        resource="study_material",
    )


if __name__ == "__main__":
    assert _escape_like_pattern("50%_s!n") == "%50!%!_s!!n%"
    assert _normalize_search_term("   ") is None
    assert _normalize_search_term("  tema   1 ") == "tema 1"

    assert (
        _resolve_order_by(StudyMaterialSortField.ID, SortOrder.DESC, alias="sm")
        == "sm.id DESC"
    )
    assert (
        _resolve_order_by(StudyMaterialSortField.FILE_SIZE_BYTES, SortOrder.ASC, alias="sm")
        == "sm.file_size_bytes IS NULL, sm.file_size_bytes ASC, sm.id ASC"
    )

    empty_join, empty_where, empty_params = _build_query_clauses(
        StudyMaterialFilterParams()
    )
    assert empty_join == ""
    assert empty_where == ""
    assert empty_params == []

    scoped_join, scoped_where, scoped_params = _build_query_clauses(
        StudyMaterialFilterParams(
            subject_id=1,
            material_type=MaterialType.PDF,
            has_summary=True,
        ),
        course_id=1,
        semester=2,
        search="100%_alg",
    )
    assert scoped_join == "INNER JOIN subjects s ON s.id = sm.subject_id"
    assert "ESCAPE '!'" in scoped_where
    assert scoped_params == [1, 2, 1, "pdf", "%100!%!_alg%", "%100!%!_alg%"]

    summary = StudyMaterialSummaryResponse(
        total_materials=4,
        with_summary=2,
        total_bytes=2 * 1024 * 1024,
        by_type={"pdf": 2, "notes": 2},
    )
    assert summary.total_mb == 2.0

    get_paths = [
        route.path for route in router.routes if "GET" in getattr(route, "methods", set())
    ]
    assert get_paths.index("/api/study-materials/summary") < get_paths.index(
        "/api/study-materials/{material_id}"
    )

    print("All study_materials router self-tests passed.")
