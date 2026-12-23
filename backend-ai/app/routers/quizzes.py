"""
REST API router for quizzes (`quizzes`), questions (`quiz_questions`),
and attempts (`quiz_attempts`).
"""

import logging
import re
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from mysql.connector import errors as mysql_errors
from pydantic import Field, ValidationError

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
from app.models.quizzes import (
    QuestionType,
    QuizAttemptCreate,
    QuizAttemptResponse,
    QuizCreate,
    QuizFilterParams,
    QuizPatch,
    QuizResponse,
    QuizSortField,
    QuizUpdate,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/quizzes", tags=["Quizzes"])

_LIKE_ESCAPE_CHAR = "!"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")

_QUIZ_SELECT_COLUMNS = (
    "q.id, q.subject_id, q.topic_id, q.material_id, q.title, q.description, "
    "q.generated_by_ai, q.time_limit_seconds, q.created_at, "
    "COUNT(qq.id) AS question_count"
)
_PATCHABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "subject_id",
        "topic_id",
        "material_id",
        "title",
        "description",
        "generated_by_ai",
        "time_limit_seconds",
    }
)
_SORT_COLUMN_MAP: dict[str, str] = {
    QuizSortField.ID.value: "id",
    QuizSortField.SUBJECT_ID.value: "subject_id",
    QuizSortField.TOPIC_ID.value: "topic_id",
    QuizSortField.TITLE.value: "title",
    QuizSortField.CREATED_AT.value: "created_at",
}
_NULLABLE_SORT_COLUMNS: frozenset[str] = frozenset({"topic_id", "created_at"})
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
    404: {"model": ErrorResponse, "description": "Quiz or referenced entity not found."},
}
_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Conflict or dependent records."},
}

QuizIdPath = Annotated[
    int,
    Path(gt=0, description="Positive integer identifier of the quiz."),
]


class QuizSummaryResponse(AcademicResponseModel):
    subject_id: Optional[int] = None
    topic_id: Optional[int] = None
    total_quizzes: int = Field(ge=0)
    ai_generated: int = Field(ge=0)
    total_questions: int = Field(ge=0)
    total_attempts: int = Field(ge=0)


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
    sort_by: QuizSortField | str,
    sort_order: SortOrder | str,
    *,
    alias: str = "q",
) -> str:
    raw_col = sort_by.value if isinstance(sort_by, QuizSortField) else str(sort_by)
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
    filters: QuizFilterParams,
    *,
    search: Optional[str] = None,
    alias: str = "q",
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if filters.subject_id is not None:
        clauses.append(f"{alias}.subject_id = %s")
        params.append(filters.subject_id)
    if filters.topic_id is not None:
        clauses.append(f"{alias}.topic_id = %s")
        params.append(filters.topic_id)
    if filters.material_id is not None:
        clauses.append(f"{alias}.material_id = %s")
        params.append(filters.material_id)
    if filters.generated_by_ai is not None:
        clauses.append(f"{alias}.generated_by_ai = %s")
        params.append(1 if filters.generated_by_ai else 0)

    if search is not None:
        pattern = _escape_like_pattern(search)
        clauses.append(
            f"({alias}.title LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}' "
            f"OR {alias}.description LIKE %s ESCAPE '{_LIKE_ESCAPE_CHAR}')"
        )
        params.extend([pattern, pattern])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where_sql, params


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(segment) for segment in err.get("loc", ()))
        msg = str(err.get("msg", "Invalid value."))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "Invalid query parameters."


def _get_quiz_filters(
    subject_id: Optional[int] = Query(default=None, gt=0, description="Filter by subject ID."),
    topic_id: Optional[int] = Query(default=None, gt=0, description="Filter by topic ID."),
    material_id: Optional[int] = Query(default=None, gt=0, description="Filter by material ID."),
    generated_by_ai: Optional[bool] = Query(default=None, description="Filter by AI origin."),
    search: Optional[str] = Query(default=None, max_length=180, description="Search title or description."),
    sort_by: QuizSortField = Query(default=QuizSortField.CREATED_AT, description="Sort column."),
    sort_order: SortOrder = Query(default=SortOrder.DESC, description="Sort direction."),
    page: int = Query(default=1, ge=1, le=MAX_PAGINATION_PAGE, description="1-based page number."),
    page_size: int = Query(
        default=DEFAULT_PAGINATION_SIZE,
        ge=1,
        le=MAX_PAGINATION_SIZE,
        description="Number of quizzes per page (1-100).",
    ),
) -> QuizFilterParams:
    try:
        return QuizFilterParams(
            subject_id=subject_id,
            topic_id=topic_id,
            material_id=material_id,
            generated_by_ai=generated_by_ai,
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


def _map_quiz_row(row: dict[str, Any]) -> QuizResponse:
    return QuizResponse(
        id=int(row["id"]),
        subject_id=int(row["subject_id"]),
        topic_id=int(row["topic_id"]) if row["topic_id"] is not None else None,
        material_id=int(row["material_id"]) if row["material_id"] is not None else None,
        title=str(row["title"]),
        description=row["description"],
        generated_by_ai=bool(row.get("generated_by_ai", False)),
        time_limit_seconds=(
            int(row["time_limit_seconds"])
            if row.get("time_limit_seconds") is not None
            else None
        ),
        question_count=int(row.get("question_count") or 0),
        created_at=row.get("created_at"),
    )


def _validate_quiz_references(
    cursor: Any,
    *,
    subject_id: int,
    topic_id: Optional[int],
    material_id: Optional[int],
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

    if material_id is not None:
        cursor.execute(
            "SELECT id, subject_id FROM study_materials WHERE id = %s",
            (material_id,),
        )
        mat_row = cursor.fetchone()
        if mat_row is None:
            raise HTTPException(status_code=404, detail="Referenced study material does not exist.")
        if int(mat_row["subject_id"]) != subject_id:
            raise HTTPException(
                status_code=422,
                detail="Referenced study material does not belong to the specified subject.",
            )


def _translate_db_error(
    err: mysql_errors.Error,
    *,
    operation: str,
    duplicate_detail: str = "A quiz conflict occurred.",
    fk_child_detail: str = "Referenced subject, topic, or material does not exist.",
    fk_parent_detail: str = "Cannot delete quiz because dependent records exist.",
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
        detail="Unexpected database error while processing the quiz request.",
    )


@router.get(
    "",
    response_model=PaginatedResponse[QuizResponse],
    summary="List quizzes",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def list_quizzes(
    filters: Annotated[QuizFilterParams, Depends(_get_quiz_filters)],
) -> PaginatedResponse[QuizResponse]:
    cleaned_search = _normalize_search_term(filters.search)
    where_sql, params = _build_query_clauses(filters, search=cleaned_search, alias="q")
    order_by_sql = _resolve_order_by(filters.sort_by, filters.sort_order, alias="q")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            count_sql = f"SELECT COUNT(*) AS total FROM quizzes q {where_sql}"
            cursor.execute(count_sql, tuple(params)) if params else cursor.execute(count_sql)
            count_row = cursor.fetchone()
            total = int(count_row["total"]) if count_row else 0

            if total == 0 or filters.offset >= total:
                return PaginatedResponse[QuizResponse].build(
                    items=[],
                    total=total,
                    page=filters.page,
                    page_size=filters.page_size,
                )

            data_sql = f"""
                SELECT {_QUIZ_SELECT_COLUMNS}
                FROM quizzes q
                LEFT JOIN quiz_questions qq ON qq.quiz_id = q.id
                {where_sql}
                GROUP BY q.id
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
            """
            cursor.execute(data_sql, (*params, filters.limit, filters.offset))
            rows = cursor.fetchall()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="list_quizzes") from err

    return PaginatedResponse[QuizResponse].build(
        items=[_map_quiz_row(row) for row in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get(
    "/summary",
    response_model=QuizSummaryResponse,
    summary="Summarize quizzes",
    responses=_COMMON_DB_ERROR_RESPONSES,
)
def get_quizzes_summary(
    subject_id: Optional[int] = Query(default=None, gt=0, description="Optional subject ID scope."),
    topic_id: Optional[int] = Query(default=None, gt=0, description="Optional topic ID scope."),
) -> QuizSummaryResponse:
    base_filters = QuizFilterParams(subject_id=subject_id, topic_id=topic_id)
    where_sql, params = _build_query_clauses(base_filters, alias="q")

    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            sql = f"""
                SELECT
                    COUNT(DISTINCT q.id) AS total_quizzes,
                    COALESCE(SUM(CASE WHEN q.generated_by_ai THEN 1 ELSE 0 END), 0) AS ai_generated,
                    COUNT(qq.id) AS total_questions,
                    COUNT(DISTINCT qa.id) AS total_attempts
                FROM quizzes q
                LEFT JOIN quiz_questions qq ON qq.quiz_id = q.id
                LEFT JOIN quiz_attempts qa ON qa.quiz_id = q.id
                {where_sql}
            """
            cursor.execute(sql, tuple(params))
            row = cursor.fetchone() or {}
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_quizzes_summary") from err

    return QuizSummaryResponse(
        subject_id=subject_id,
        topic_id=topic_id,
        total_quizzes=int(row.get("total_quizzes") or 0),
        ai_generated=int(row.get("ai_generated") or 0),
        total_questions=int(row.get("total_questions") or 0),
        total_attempts=int(row.get("total_attempts") or 0),
    )


@router.get(
    "/{quiz_id}",
    response_model=QuizResponse,
    summary="Get a quiz by ID",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def get_quiz(quiz_id: QuizIdPath) -> QuizResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                f"""
                SELECT {_QUIZ_SELECT_COLUMNS}
                FROM quizzes q
                LEFT JOIN quiz_questions qq ON qq.quiz_id = q.id
                WHERE q.id = %s
                GROUP BY q.id
                """,
                (quiz_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="get_quiz") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Quiz not found.")
    return _map_quiz_row(row)


@router.post(
    "",
    response_model=QuizResponse,
    status_code=201,
    summary="Create a quiz with optional questions",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def create_quiz(data: QuizCreate, response: Response) -> QuizResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            _validate_quiz_references(
                cursor,
                subject_id=data.subject_id,
                topic_id=data.topic_id,
                material_id=data.material_id,
            )

            cursor.execute(
                """
                INSERT INTO quizzes (
                    subject_id, topic_id, material_id, title, description,
                    generated_by_ai, time_limit_seconds
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    data.subject_id,
                    data.topic_id,
                    data.material_id,
                    data.title,
                    data.description,
                    1 if data.generated_by_ai else 0,
                    data.time_limit_seconds,
                ),
            )
            quiz_id = int(cursor.lastrowid)

            for idx, q in enumerate(data.questions, start=1):
                cursor.execute(
                    """
                    INSERT INTO quiz_questions (
                        quiz_id, question_type, prompt, explanation, points, position
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        quiz_id,
                        q.question_type.value,
                        q.prompt,
                        q.explanation,
                        q.points,
                        idx,
                    ),
                )
                question_id = int(cursor.lastrowid)
                for opt in q.options:
                    cursor.execute(
                        """
                        INSERT INTO quiz_options (question_id, option_text, is_correct)
                        VALUES (%s, %s, %s)
                        """,
                        (question_id, opt.text, 1 if opt.is_correct else 0),
                    )

            cursor.execute(
                f"""
                SELECT {_QUIZ_SELECT_COLUMNS}
                FROM quizzes q
                LEFT JOIN quiz_questions qq ON qq.quiz_id = q.id
                WHERE q.id = %s
                GROUP BY q.id
                """,
                (quiz_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="create_quiz") from err

    if row is None:
        raise HTTPException(status_code=500, detail="Quiz created but could not be reloaded.")

    created = _map_quiz_row(row)
    response.headers["Location"] = f"/api/quizzes/{created.id}"
    return created


@router.put(
    "/{quiz_id}",
    response_model=QuizResponse,
    summary="Replace quiz metadata",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def update_quiz(quiz_id: QuizIdPath, data: QuizUpdate) -> QuizResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute("SELECT id FROM quizzes WHERE id = %s FOR UPDATE", (quiz_id,))
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Quiz not found.")

            _validate_quiz_references(
                cursor,
                subject_id=data.subject_id,
                topic_id=data.topic_id,
                material_id=data.material_id,
            )

            cursor.execute(
                """
                UPDATE quizzes
                SET subject_id = %s, topic_id = %s, material_id = %s, title = %s,
                    description = %s, generated_by_ai = %s, time_limit_seconds = %s
                WHERE id = %s
                """,
                (
                    data.subject_id,
                    data.topic_id,
                    data.material_id,
                    data.title,
                    data.description,
                    1 if data.generated_by_ai else 0,
                    data.time_limit_seconds,
                    quiz_id,
                ),
            )

            cursor.execute(
                f"""
                SELECT {_QUIZ_SELECT_COLUMNS}
                FROM quizzes q
                LEFT JOIN quiz_questions qq ON qq.quiz_id = q.id
                WHERE q.id = %s
                GROUP BY q.id
                """,
                (quiz_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="update_quiz") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Quiz not found.")
    return _map_quiz_row(row)


@router.patch(
    "/{quiz_id}",
    response_model=QuizResponse,
    summary="Partially update quiz metadata",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def patch_quiz(quiz_id: QuizIdPath, data: QuizPatch) -> QuizResponse:
    updates = data.to_update_dict()
    safe_fields = [field for field in updates if field in _PATCHABLE_COLUMNS]
    if not safe_fields:
        raise HTTPException(status_code=422, detail="No updatable fields provided.")

    if "generated_by_ai" in updates:
        updates["generated_by_ai"] = 1 if updates["generated_by_ai"] else 0

    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                SELECT id, subject_id, topic_id, material_id
                FROM quizzes
                WHERE id = %s
                FOR UPDATE
                """,
                (quiz_id,),
            )
            existing = cursor.fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Quiz not found.")

            effective_subject_id = int(updates.get("subject_id", existing["subject_id"]))
            effective_topic_id = (
                updates["topic_id"] if "topic_id" in updates else existing["topic_id"]
            )
            effective_material_id = (
                updates["material_id"] if "material_id" in updates else existing["material_id"]
            )

            if any(k in updates for k in ("subject_id", "topic_id", "material_id")):
                _validate_quiz_references(
                    cursor,
                    subject_id=effective_subject_id,
                    topic_id=effective_topic_id,
                    material_id=effective_material_id,
                )

            set_clause = ", ".join(f"{field} = %s" for field in safe_fields)
            update_params = tuple(updates[field] for field in safe_fields) + (quiz_id,)
            cursor.execute(f"UPDATE quizzes SET {set_clause} WHERE id = %s", update_params)

            cursor.execute(
                f"""
                SELECT {_QUIZ_SELECT_COLUMNS}
                FROM quizzes q
                LEFT JOIN quiz_questions qq ON qq.quiz_id = q.id
                WHERE q.id = %s
                GROUP BY q.id
                """,
                (quiz_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="patch_quiz") from err

    if row is None:
        raise HTTPException(status_code=404, detail="Quiz not found.")
    return _map_quiz_row(row)


@router.post(
    "/{quiz_id}/attempts",
    response_model=QuizAttemptResponse,
    status_code=201,
    summary="Submit and grade a quiz attempt",
    responses={**_NOT_FOUND_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def submit_quiz_attempt(
    quiz_id: QuizIdPath,
    data: QuizAttemptCreate,
    response: Response,
) -> QuizAttemptResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute("SELECT id FROM quizzes WHERE id = %s", (quiz_id,))
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Quiz not found.")

            cursor.execute(
                """
                SELECT id, question_type, points
                FROM quiz_questions
                WHERE quiz_id = %s
                """,
                (quiz_id,),
            )
            questions = {int(r["id"]): r for r in cursor.fetchall()}
            if not questions:
                raise HTTPException(status_code=422, detail="Quiz has no questions to grade.")

            cursor.execute(
                """
                SELECT qo.id, qo.question_id, qo.is_correct
                FROM quiz_options qo
                INNER JOIN quiz_questions qq ON qq.id = qo.question_id
                WHERE qq.quiz_id = %s
                """,
                (quiz_id,),
            )
            correct_options: dict[int, set[int]] = {}
            for opt in cursor.fetchall():
                if bool(opt["is_correct"]):
                    correct_options.setdefault(int(opt["question_id"]), set()).add(int(opt["id"]))

            max_score = sum(float(q["points"]) for q in questions.values())
            score = 0.0
            correct_answers = 0

            for ans in data.answers:
                q = questions.get(ans.question_id)
                if q is None:
                    continue
                q_type = str(q["question_type"])
                pts = float(q["points"])
                if q_type in (
                    QuestionType.MULTIPLE_CHOICE.value,
                    QuestionType.TRUE_FALSE.value,
                ):
                    if ans.selected_option_id in correct_options.get(ans.question_id, set()):
                        score += pts
                        correct_answers += 1

            cursor.execute(
                """
                INSERT INTO quiz_attempts (
                    quiz_id, score, max_score, correct_answers, total_questions
                )
                VALUES (%s, %s, %s, %s, %s)
                """,
                (quiz_id, score, max_score, correct_answers, len(questions)),
            )
            attempt_id = int(cursor.lastrowid)

            cursor.execute(
                """
                SELECT id, quiz_id, score, max_score, correct_answers, total_questions, completed_at
                FROM quiz_attempts
                WHERE id = %s
                """,
                (attempt_id,),
            )
            row = cursor.fetchone()
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="submit_quiz_attempt") from err

    if row is None:
        raise HTTPException(status_code=500, detail="Attempt saved but could not be reloaded.")

    response.headers["Location"] = f"/api/quizzes/{quiz_id}/attempts/{attempt_id}"
    return QuizAttemptResponse(
        id=int(row["id"]),
        quiz_id=int(row["quiz_id"]),
        score=float(row["score"]),
        max_score=float(row["max_score"]),
        correct_answers=int(row["correct_answers"]),
        total_questions=int(row["total_questions"]),
        completed_at=row.get("completed_at"),
    )


@router.delete(
    "/{quiz_id}",
    response_model=DeleteResponse,
    summary="Delete a quiz",
    responses={**_NOT_FOUND_RESPONSE, **_CONFLICT_RESPONSE, **_COMMON_DB_ERROR_RESPONSES},
)
def delete_quiz(quiz_id: QuizIdPath) -> DeleteResponse:
    try:
        result = execute_write("DELETE FROM quizzes WHERE id = %s", (quiz_id,))
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="delete_quiz") from err

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Quiz not found.")

    return DeleteResponse(
        message="Quiz deleted successfully.",
        deleted_id=quiz_id,
        resource="quiz",
    )


if __name__ == "__main__":
    assert _escape_like_pattern("50%_q!z") == "%50!%!_q!!z%"
    assert _normalize_search_term("   ") is None
    assert _normalize_search_term("  tema   2 ") == "tema 2"

    assert _resolve_order_by(QuizSortField.ID, SortOrder.DESC) == "q.id DESC"
    assert (
        _resolve_order_by(QuizSortField.TOPIC_ID, SortOrder.ASC)
        == "q.topic_id IS NULL, q.topic_id ASC, q.id ASC"
    )

    empty_where, empty_params = _build_query_clauses(QuizFilterParams())
    assert empty_where == ""
    assert empty_params == []

    where_sql, params = _build_query_clauses(
        QuizFilterParams(subject_id=1, generated_by_ai=True),
        search="100%_test",
    )
    assert "ESCAPE '!'" in where_sql
    assert params == [1, 1, "%100!%!_test%", "%100!%!_test%"]

    get_paths = [
        route.path for route in router.routes if "GET" in getattr(route, "methods", set())
    ]
    assert get_paths.index("/api/quizzes/summary") < get_paths.index("/api/quizzes/{quiz_id}")

    print("All quizzes router self-tests passed.")
