"""
REST API router for study tasks (`study_tasks`).

Endpoints:
- GET    /api/study-tasks                    Paginated, filterable, sortable list.
- GET    /api/study-tasks/overdue            List overdue pending/in-progress tasks.
- GET    /api/study-tasks/summary            Counts by status/priority, completion rate & estimated hours.
- GET    /api/study-tasks/{task_id}          Single task lookup by primary key.
- POST   /api/study-tasks                    Create task (201 + Location header).
- PUT    /api/study-tasks/{task_id}          Full replacement with row-level lock (`FOR UPDATE`).
- PATCH  /api/study-tasks/{task_id}          Partial update over whitelisted columns only.
- PATCH  /api/study-tasks/{task_id}/status   Quick status update for UI workflows.
- DELETE /api/study-tasks/{task_id}          Delete task by primary key.
"""

from datetime import date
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
    StudyTaskCreate,
    StudyTaskFilterParams,
    StudyTaskPatch,
    StudyTaskResponse,
    StudyTaskSortField,
    StudyTaskStatusUpdate,
    StudyTaskUpdate,
    TaskPriority,
    TaskStatus,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/study-tasks", tags=["Study Tasks"])

_LIKE_ESCAPE_CHAR = "!"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")

_TASK_SELECT_COLUMNS = (
    "id, subject_id, topic_id, title, description, "
    "priority, status, due_date, estimated_minutes"
)
_TASK_ALIASED_COLUMNS = (
    "st.id, st.subject_id, st.topic_id, st.title, st.description, "
    "st.priority, st.status, st.due_date, st.estimated_minutes"
)

_PATCHABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "subject_id",
        "topic_id",
        "title",
        "description",
        "priority",
        "status",
        "due_date",
        "estimated_minutes",
    }
)
_SORT_COLUMN_MAP: dict[str, str] = {
    StudyTaskSortField.ID.value: "id",
    StudyTaskSortField.SUBJECT_ID.value: "subject_id",
    StudyTaskSortField.TOPIC_ID.value: "topic_id",
    StudyTaskSortField.TITLE.value: "title",
    StudyTaskSortField.PRIORITY.value: "priority",
    StudyTaskSortField.STATUS.value: "status",
    StudyTaskSortField.DUE_DATE.value: "due_date",
    StudyTaskSortField.ESTIMATED_MINUTES.value: "estimated_minutes",
}
_NULLABLE_SORT_COLUMNS: frozenset[str] = frozenset(
    {"topic_id", "due_date", "estimated_minutes"}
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
    404: {"model": ErrorResponse, "description": "Study task or referenced entity not found."},
}
_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Conflict or dependent records."},
}

TaskIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the study task."),
]


class StudyTaskAggregateResponse(AcademicResponseModel):
    """Aggregated backlog counts, completion rate, and workload estimate."""

    course_id: Optional[int] = None
    subject_id: Optional[int] = None
    topic_id: Optional[int] = None
    semester: Optional[int] = None
    total_tasks: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    in_progress_count: int = Field(ge=0)
    completed_count: int = Field(ge=0)
    cancelled_count: int = Field(ge=0)
    overdue_count: int = Field(ge=0)
    high_priority_open_count: int = Field(ge=0)
    total_estimated_minutes: int = Field(ge=0)

    @computed_field
    @property
    def completion_rate_percent(self) -> float:
        if self.total_tasks == 0:
            return 0.0
        return round((self.completed_count / self.total_tasks) * 100.0, 2)

    @computed_field
    @property
    def total_estimated_hours(self) -> float:
        return round(self.total_estimated_minutes / 60.0, 2)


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
    sort_by: StudyTaskSortField | str,
    sort_order: SortOrder | str,
    *,
    alias: str = "st",
) -> str:
    raw_col = (
        sort_by.value if isinstance(sort_by, StudyTaskSortField) else str(sort_by)
    )
    raw_dir = sort_order.value if isinstance(sort_order, SortOrder) else str(sort_order)

    col_name = _SORT_COLUMN_MAP.get(raw_col, "due_date")
    direction = _SORT_DIRECTION_MAP.get(raw_dir, "ASC")

    parts: list[str] = []
    if col_name in _NULLABLE_SORT_COLUMNS and direction == "ASC":
        parts.append(f"{alias}.{col_name} IS NULL")
    parts.append(f"{alias}.{col_name} {direction}")
    if col_name != "id":
        parts.append(f"{alias}.id ASC")
    return ", ".join(parts)


def _build_query_clauses(
    filters: StudyTaskFilterParams,
    *,
    course_id: Optional[int] = None,
    semester: Optional[int] = None,
    reference_date: Optional[date] = None,
    alias: str = "st",
    subject_alias: str = "s",
) -> tuple[str, str, list[Any]]:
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
    if filters.topic_id is not None:
        clauses.append(f"{alias}.topic_id = %s")
        params.append(filters.topic_id)
    if filters.priority is not None:
        raw_priority = (
            filters.priority.value
            if isinstance(filters.priority, TaskPriority)
            else str(filters.priority)
        )
        clauses.append(f"{alias}.priority = %s")
        params.append(raw_priority)
    if filters.status is not None:
        raw_status = (
            filters.status.value
            if isinstance(filters.status, TaskStatus)
            else str(filters.status)
        )
        clauses.append(f"{alias}.status = %s")
        params.append(raw_status)
    if filters.due_from is not None:
        clauses.append(f"{alias}.due_date >= %s")
        params.append(filters.due_from)
    if filters.due_to is not None:
        clauses.append(f"{alias}.due_date <= %s")
        params.append(filters.due_to)

    if filters.overdue_only is True:
        clauses.append(
            f"{alias}.due_date IS NOT NULL AND {alias}.due_date < %s "
            f"AND {alias}.status NOT IN ('completed', 'cancelled')"
        )
        params.append(today)
    elif filters.overdue_only is False:
        clauses.append(
            f"({alias}.due_date IS NULL OR {alias}.due_date >= %s "
            f"OR {alias}.status IN ('completed', 'cancelled'))"
        )
        params.append(today)

    if filters.search is not None:
        like_term = _escape_like_pattern(filters.search)
        clauses.append(
            f"({alias}.title LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}' "
            f"OR {alias}.description LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}')"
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
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(segment) for segment in err.get("loc", ()))
        msg = str(err.get("msg", "Invalid value."))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "Invalid query parameters."


def _get_task_filters(
    subject_id: Optional[int] = Query(default=None, gt=0, description="Filter by subject ID."),
    topic_id: Optional[int] = Query(default=None, gt=0, description="Filter by topic ID."),
    priority: Optional[TaskPriority] = Query(default=None, description="Filter by priority."),
    status: Optional[TaskStatus] = Query(default=None, description="Filter by status."),
    due_from: Optional[date] = Query(default=None, description="Lower due date bound."),
    due_to: Optional[date] = Query(default=None, description="Upper due date bound."),
    overdue_only: Optional[bool] = Query(default=None, description="Filter overdue open tasks."),
    search: Optional[str] = Query(default=None, max_length=160, description="Search title/description."),
    sort_by: StudyTaskSortField = Query(default=StudyTaskSortField.DUE_DATE, description="Sort column."),
    sort_order: SortOrder = Query(default=SortOrder.ASC, description="Sort direction."),
    page: int = Query(default=1, ge=1, le=MAX_PAGINATION_PAGE, description="1-based page number."),
    page_size: int = Query(
        default=DEFAULT_PAGINATION_SIZE,
        ge=1,
        le=MAX_PAGINATION_SIZE,
        description="Number of tasks per page (1-100).",
    ),
) -> StudyTaskFilterParams:
    try:
        return StudyTaskFilterParams(
            subject_id=subject_id,
            topic_id=topic_id,
            priority=priority,
            status=status,
            due_from=due_from,
            due_to=due_to,
            overdue_only=overdue_only,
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


def _map_task_row(row: dict[str, Any]) -> StudyTaskResponse:
    return StudyTaskResponse(
        id=int(row["id"]),
        subject_id=int(row["subject_id"]),
        topic_id=int(row["topic_id"]) if row["topic_id"] is not None else None,
        title=row["title"],
        description=row["description"],
        priority=TaskPriority(row["priority"]),
        status=TaskStatus(row["status"]),
        due_date=row["due_date"],
        estimated_minutes=(
            int(row["estimated_minutes"])
            if row["estimated_minutes"] is not None
            else None
        ),
    )


def _validate_task_references(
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
    duplicate_detail: str = "A study task conflict occurred.",
    fk_child_detail: str = "Referenced subject or topic does not exist.",
    fk_parent_detail: str = "Cannot delete study task because dependent records exist.",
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
        detail="Unexpected database error while processing the study task request.",
    )


@router.get(
    "",
    response_model=PaginatedResponse[StudyTaskResponse],
    summary="List study tasks",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_study_tasks(
    filters: Annotated[StudyTaskFilterParams, Depends(_get_task_filters)],
    course_id: Optional[int] = Query(default=None, gt=0, description="Optional course ID filter."),
    semester: Optional[int] = Query(default=None, ge=1, le=2, description="Optional semester filter."),
) -> PaginatedResponse[StudyTaskResponse]:
    cleaned_search = _normalize_search_term(filters.search)
    effective_filters = filters.model_copy(update={"search": cleaned_search})
    join_sql, where_sql, params = _build_query_clauses(
        effective_filters,
        course_id=course_id,
        semester=semester,
        alias="st",
        subject_alias="s",
    )
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="st")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM study_tasks st {join_sql} {where_sql}"
            if params:
                cursor.execute(count_sql, tuple(params))
            else:
                cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            if total == 0 or filters.offset >= total:
                return PaginatedResponse[StudyTaskResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_TASK_ALIASED_COLUMNS}
                FROM study_tasks st
                {join_sql}
                {where_sql}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_study_tasks") from err

    return PaginatedResponse[StudyTaskResponse].build(
        items=[_map_task_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/overdue",
    response_model=list[StudyTaskResponse],
    summary="List overdue open study tasks",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_overdue_study_tasks(
    subject_id: Optional[int] = Query(default=None, gt=0, description="Optional subject ID filter."),
    priority: Optional[TaskPriority] = Query(default=None, description="Optional priority filter."),
    limit: int = Query(default=25, ge=1, le=100, description="Max rows to return."),
) -> list[StudyTaskResponse]:
    today = date.today()
    clauses = [
        "due_date IS NOT NULL",
        "due_date < %s",
        "status NOT IN ('completed', 'cancelled')",
    ]
    params: list[Any] = [today]
    if subject_id is not None:
        clauses.append("subject_id = %s")
        params.append(subject_id)
    if priority is not None:
        clauses.append("priority = %s")
        params.append(priority.value)

    where_sql = " AND ".join(clauses)
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"""
                SELECT {_TASK_SELECT_COLUMNS}
                FROM study_tasks
                WHERE {where_sql}
                ORDER BY due_date ASC, priority DESC, id ASC
                LIMIT %s
                """,
                (*params, limit),
            )
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_overdue_study_tasks") from err

    return [_map_task_row(row) for row in rows]


@router.get(
    "/summary",
    response_model=StudyTaskAggregateResponse,
    summary="Summarize study tasks and workload",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def get_study_tasks_summary(
    course_id: Optional[int] = Query(default=None, gt=0, description="Optional course ID scope."),
    subject_id: Optional[int] = Query(default=None, gt=0, description="Optional subject ID scope."),
    topic_id: Optional[int] = Query(default=None, gt=0, description="Optional topic ID scope."),
    semester: Optional[int] = Query(default=None, ge=1, le=2, description="Optional semester filter."),
) -> StudyTaskAggregateResponse:
    today = date.today()
    base_filters = StudyTaskFilterParams(subject_id=subject_id, topic_id=topic_id)
    join_sql, where_sql, params = _build_query_clauses(
        base_filters,
        course_id=course_id,
        semester=semester,
        reference_date=today,
        alias="st",
        subject_alias="s",
    )

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            summary_sql = f"""
                SELECT
                    COUNT(st.id) AS total_tasks,
                    COALESCE(SUM(CASE WHEN st.status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_count,
                    COALESCE(SUM(CASE WHEN st.status = 'in_progress' THEN 1 ELSE 0 END), 0) AS in_progress_count,
                    COALESCE(SUM(CASE WHEN st.status = 'completed' THEN 1 ELSE 0 END), 0) AS completed_count,
                    COALESCE(SUM(CASE WHEN st.status = 'cancelled' THEN 1 ELSE 0 END), 0) AS cancelled_count,
                    COALESCE(SUM(
                        CASE WHEN st.due_date IS NOT NULL AND st.due_date < %s
                             AND st.status NOT IN ('completed', 'cancelled') THEN 1 ELSE 0 END
                    ), 0) AS overdue_count,
                    COALESCE(SUM(
                        CASE WHEN st.priority = 'high'
                             AND st.status NOT IN ('completed', 'cancelled') THEN 1 ELSE 0 END
                    ), 0) AS high_priority_open_count,
                    COALESCE(SUM(COALESCE(st.estimated_minutes, 0)), 0) AS total_estimated_minutes
                FROM study_tasks st
                {join_sql}
                {where_sql}
            """
            cursor.execute(summary_sql, (today, *params))
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_study_tasks_summary") from err

    if row is None:
        return StudyTaskAggregateResponse(
            course_id=course_id,
            subject_id=subject_id,
            topic_id=topic_id,
            semester=semester,
            total_tasks=0,
            pending_count=0,
            in_progress_count=0,
            completed_count=0,
            cancelled_count=0,
            overdue_count=0,
            high_priority_open_count=0,
            total_estimated_minutes=0,
        )

    return StudyTaskAggregateResponse(
        course_id=course_id,
        subject_id=subject_id,
        topic_id=topic_id,
        semester=semester,
        total_tasks=int(row["total_tasks"] or 0),
        pending_count=int(row["pending_count"] or 0),
        in_progress_count=int(row["in_progress_count"] or 0),
        completed_count=int(row["completed_count"] or 0),
        cancelled_count=int(row["cancelled_count"] or 0),
        overdue_count=int(row["overdue_count"] or 0),
        high_priority_open_count=int(row["high_priority_open_count"] or 0),
        total_estimated_minutes=int(row["total_estimated_minutes"] or 0),
    )


@router.get(
    "/{task_id}",
    response_model=StudyTaskResponse,
    summary="Get a study task by ID",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_study_task(task_id: TaskIdPath) -> StudyTaskResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"SELECT {_TASK_SELECT_COLUMNS} FROM study_tasks WHERE id = %s",
                (task_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_study_task") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study task not found.")
    return _map_task_row(row)


@router.post(
    "",
    response_model=StudyTaskResponse,
    status_code=201,
    summary="Create a new study task",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def create_study_task(data: StudyTaskCreate, response: Response) -> StudyTaskResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            _validate_task_references(
                cursor,
                subject_id=data.subject_id,
                topic_id=data.topic_id,
            )
            cursor.execute(
                """
                INSERT INTO study_tasks (
                    subject_id, topic_id, title, description,
                    priority, status, due_date, estimated_minutes
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    data.subject_id,
                    data.topic_id,
                    data.title,
                    data.description,
                    data.priority,
                    data.status,
                    data.due_date,
                    data.estimated_minutes,
                ),
            )
            new_id = int(cursor.lastrowid)
            cursor.execute(
                f"SELECT {_TASK_SELECT_COLUMNS} FROM study_tasks WHERE id = %s",
                (new_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="create_study_task") from err

    if row is None:
        logger.error("Study task %d inserted but could not be reloaded.", new_id)
        raise HTTPException(
            status_code=500,
            detail="Study task was created but could not be retrieved.",
        )

    created = _map_task_row(row)
    response.headers["Location"] = f"/api/study-tasks/{created.id}"
    return created


@router.put(
    "/{task_id}",
    response_model=StudyTaskResponse,
    summary="Replace a study task",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_study_task(task_id: TaskIdPath, data: StudyTaskUpdate) -> StudyTaskResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM study_tasks WHERE id = %s FOR UPDATE",
                (task_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Study task not found.")

            _validate_task_references(
                cursor,
                subject_id=data.subject_id,
                topic_id=data.topic_id,
            )
            cursor.execute(
                """
                UPDATE study_tasks
                SET subject_id = %s, topic_id = %s, title = %s, description = %s,
                    priority = %s, status = %s, due_date = %s, estimated_minutes = %s
                WHERE id = %s
                """,
                (
                    data.subject_id,
                    data.topic_id,
                    data.title,
                    data.description,
                    data.priority,
                    data.status,
                    data.due_date,
                    data.estimated_minutes,
                    task_id,
                ),
            )
            cursor.execute(
                f"SELECT {_TASK_SELECT_COLUMNS} FROM study_tasks WHERE id = %s",
                (task_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_study_task") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study task not found.")
    return _map_task_row(row)


@router.patch(
    "/{task_id}",
    response_model=StudyTaskResponse,
    summary="Partially update a study task",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def patch_study_task(task_id: TaskIdPath, data: StudyTaskPatch) -> StudyTaskResponse:
    updates = data.to_update_dict()
    safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]
    if not safe_fields:
        raise HTTPException(status_code=422, detail="No updatable fields provided.")

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id, subject_id, topic_id FROM study_tasks WHERE id = %s FOR UPDATE",
                (task_id,),
            )
            existing = cursor.fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Study task not found.")

            if "subject_id" in updates or "topic_id" in updates:
                effective_subject_id = int(updates.get("subject_id", existing["subject_id"]))
                effective_topic_id = (
                    updates["topic_id"] if "topic_id" in updates else existing["topic_id"]
                )
                _validate_task_references(
                    cursor,
                    subject_id=effective_subject_id,
                    topic_id=effective_topic_id,
                )

            set_clause = ", ".join(f"{field} = %s" for field in safe_fields)
            update_params = tuple(updates[field] for field in safe_fields) + (task_id,)
            cursor.execute(
                f"UPDATE study_tasks SET {set_clause} WHERE id = %s",
                update_params,
            )
            cursor.execute(
                f"SELECT {_TASK_SELECT_COLUMNS} FROM study_tasks WHERE id = %s",
                (task_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="patch_study_task") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study task not found.")
    return _map_task_row(row)


@router.patch(
    "/{task_id}/status",
    response_model=StudyTaskResponse,
    summary="Update a study task status",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_study_task_status(
    task_id: TaskIdPath,
    data: StudyTaskStatusUpdate,
) -> StudyTaskResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                "SELECT id FROM study_tasks WHERE id = %s FOR UPDATE",
                (task_id,),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Study task not found.")

            cursor.execute(
                "UPDATE study_tasks SET status = %s WHERE id = %s",
                (data.status, task_id),
            )
            cursor.execute(
                f"SELECT {_TASK_SELECT_COLUMNS} FROM study_tasks WHERE id = %s",
                (task_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_study_task_status") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Study task not found.")
    return _map_task_row(row)


@router.delete(
    "/{task_id}",
    response_model=DeleteResponse,
    summary="Delete a study task",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_study_task(task_id: TaskIdPath) -> DeleteResponse:
    try:
        result = execute_write("DELETE FROM study_tasks WHERE id = %s", (task_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_study_task") from err

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Study task not found.")

    return DeleteResponse(
        message="Study task deleted successfully.",
        deleted_id=task_id,
        resource="study_task",
    )


if __name__ == "__main__":
    assert _escape_like_pattern("100%_t!k") == "%100!%!_t!!k%"
    assert _normalize_search_term("   ") is None
    assert _normalize_search_term("  matrix   set ") == "matrix set"

    assert (
        _resolve_order_by(StudyTaskSortField.DUE_DATE, SortOrder.ASC, alias="st")
        == "st.due_date IS NULL, st.due_date ASC, st.id ASC"
    )
    assert _resolve_order_by(StudyTaskSortField.ID, SortOrder.DESC, alias="st") == "st.id DESC"

    empty_join, empty_where, empty_params = _build_query_clauses(StudyTaskFilterParams())
    assert empty_join == ""
    assert empty_where == ""
    assert empty_params == []

    ref_date = date(2026, 12, 18)
    scoped_join, scoped_where, scoped_params = _build_query_clauses(
        StudyTaskFilterParams(priority=TaskPriority.HIGH, overdue_only=True, search="50%_p"),
        course_id=1,
        semester=1,
        reference_date=ref_date,
    )
    assert scoped_join == "INNER JOIN subjects s ON s.id = st.subject_id"
    assert "st.due_date < %s" in scoped_where
    assert "ESCAPE '!'" in scoped_where
    assert scoped_params == [1, 1, "high", ref_date, "%50!%!_p%", "%50!%!_p%"]

    agg = StudyTaskAggregateResponse(
        total_tasks=4,
        pending_count=1,
        in_progress_count=1,
        completed_count=2,
        cancelled_count=0,
        overdue_count=1,
        high_priority_open_count=1,
        total_estimated_minutes=180,
    )
    assert agg.completion_rate_percent == 50.0
    assert agg.total_estimated_hours == 3.0

    get_paths = [
        route.path for route in router.routes if "GET" in getattr(route, "methods", set())
    ]
    dynamic_idx = get_paths.index("/api/study-tasks/{task_id}")
    assert get_paths.index("/api/study-tasks/overdue") < dynamic_idx
    assert get_paths.index("/api/study-tasks/summary") < dynamic_idx

    print("All study_tasks router self-tests passed.")