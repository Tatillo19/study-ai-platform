import json
"""
REST API router for AI study features: material summaries,
quiz generation, and exam readiness / risk predictions.
"""

from datetime import datetime, timezone
import logging
import os
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Response
from mysql.connector import errors as mysql_errors

from app.database import (
    MYSQL_ERR_CANNOT_CONNECT,
    db_cursor,
    db_transaction,
    describe_database_error,
    is_mysql_error_code,
)
from app.models.academic import ErrorResponse
from app.services.llm import llm_service
from app.models.ai import (
    ExamPredictionRequest,
    ExamPredictionResponse,
    GeneratedOption,
    GeneratedQuestion,
    QuizGenerateRequest,
    QuizGenerateResponse,
    RiskLevel,
    SummaryRequest,
    SummaryResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ai", tags=["AI"])

_COMMON_AI_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Referenced resource not found."},
    422: {"model": ErrorResponse, "description": "Validation or domain error."},
    500: {"model": ErrorResponse, "description": "Unexpected error."},
    503: {"model": ErrorResponse, "description": "Database or AI service unavailable."},
}


def _translate_db_error(err: mysql_errors.Error, *, operation: str) -> HTTPException:
    if isinstance(err, mysql_errors.PoolError) or is_mysql_error_code(
        err, MYSQL_ERR_CANNOT_CONNECT
    ):
        logger.warning("Database unavailable during %s: %s", operation, err)
        return HTTPException(
            status_code=503,
            detail=describe_database_error(err),
            headers={"Retry-After": "1"},
        )
    logger.exception("Unhandled MySQL error during %s.", operation)
    return HTTPException(
        status_code=500,
        detail="Unexpected database error while processing AI request.",
    )


def _compute_exam_prediction(
    *,
    exam_id: int,
    subject_id: int,
    total_topics: int,
    completed_topics: int,
    avg_quiz_pct: Optional[float],
    total_study_minutes: int,
    include_recommendations: bool,
) -> ExamPredictionResponse:
    topics_ratio = (
        round(completed_topics / total_topics, 4) if total_topics > 0 else 0.0
    )
    quiz_pct = round(float(avg_quiz_pct), 2) if avg_quiz_pct is not None else 50.0
    study_factor = min(100.0, (total_study_minutes / 300.0) * 100.0)

    predicted_score = round(
        min(
            100.0,
            max(
                0.0,
                0.45 * (topics_ratio * 100.0)
                + 0.40 * quiz_pct
                + 0.15 * study_factor,
            ),
        ),
        2,
    )

    signals = (
        (1 if total_topics > 0 else 0)
        + (1 if avg_quiz_pct is not None else 0)
        + (1 if total_study_minutes > 0 else 0)
    )
    confidence = round(0.35 + 0.2 * signals, 2)

    if predicted_score >= 70.0 and topics_ratio >= 0.6:
        risk_level = RiskLevel.LOW
    elif predicted_score >= 50.0:
        risk_level = RiskLevel.MEDIUM
    else:
        risk_level = RiskLevel.HIGH

    recommendations: list[str] = []
    if include_recommendations:
        if topics_ratio < 0.7:
            recommendations.append(
                "Prioriza completar los temas pendientes del examen antes de repasar."
            )
        if avg_quiz_pct is None or quiz_pct < 70.0:
            recommendations.append(
                "Haz tests de autoevaluación para subir tu porcentaje medio por encima del 70%."
            )
        if total_study_minutes < 180:
            recommendations.append(
                "Añade sesiones cortas de repaso activo (Pomodoro o Feynman) hasta superar las 3 horas."
            )
        if not recommendations:
            recommendations.append(
                "Mantén el ritmo actual y realiza un simulacro cronometrado."
            )

    rationale = (
        f"Temas completados: {completed_topics}/{total_topics} ({topics_ratio * 100:.1f}%), "
        f"media de tests: {quiz_pct:.1f}%, estudio acumulado: {total_study_minutes} min."
    )

    return ExamPredictionResponse(
        exam_id=exam_id,
        subject_id=subject_id,
        predicted_score=predicted_score,
        confidence=confidence,
        risk_level=risk_level,
        completed_topics_ratio=topics_ratio,
        avg_quiz_percentage=quiz_pct,
        total_study_minutes=max(0, int(total_study_minutes)),
        rationale=rationale,
        recommendations=recommendations,
    )


def _build_fallback_summary(
    *,
    title: str,
    notes: Optional[str],
    summary_text: Optional[str],
    max_words: int,
    focus: Optional[str],
) -> tuple[str, list[str]]:
    base = (summary_text or notes or title).strip()
    words = base.split()
    trimmed = " ".join(words[:max_words]) if words else title
    if focus:
        trimmed = f"{trimmed} (Enfoque: {focus.strip()})."
    key_points = [
        f"Material revisado: {title}",
        "Resumen generado en modo local/fallback (sin proveedor LLM externo configurado).",
    ]
    return trimmed, key_points



def _read_summary_cache(material_id: int, content_hash: str) -> Optional[dict[str, Any]]:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute(
                """
                SELECT model_name, summary_text, key_points_json
                FROM ai_summary_cache
                WHERE material_id = %s AND content_hash = %s
                LIMIT 1
                """,
                (material_id, content_hash),
            )
            row = cursor.fetchone()
            if not row:
                return None
            raw_pts = row.get("key_points_json")
            if isinstance(raw_pts, str):
                key_points = json.loads(raw_pts)
            elif isinstance(raw_pts, list):
                key_points = raw_pts
            else:
                key_points = []
            return {
                "model_name": str(row["model_name"]),
                "summary_text": str(row["summary_text"]),
                "key_points": [str(x) for x in key_points],
            }
    except mysql_errors.Error as exc:
        logger.debug("AI summary cache read skipped: %s", exc)
        return None


def _write_summary_cache(
    *,
    material_id: int,
    content_hash: str,
    model_name: str,
    summary_text: str,
    key_points: list[str],
) -> None:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                INSERT INTO ai_summary_cache (
                    material_id, content_hash, model_name, summary_text, key_points_json
                )
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    model_name = VALUES(model_name),
                    summary_text = VALUES(summary_text),
                    key_points_json = VALUES(key_points_json)
                """,
                (
                    material_id,
                    content_hash,
                    model_name,
                    summary_text,
                    json.dumps(key_points, ensure_ascii=False),
                ),
            )
    except mysql_errors.Error as exc:
        logger.debug("AI summary cache write skipped: %s", exc)


@router.post(
    "/summarize",
    response_model=SummaryResponse,
    summary="Summarize a study material",
    responses=_COMMON_AI_RESPONSES,
)
def summarize_material(data: SummaryRequest) -> SummaryResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute(
                """
                SELECT id, title, extracted_text, summary_simple
                FROM study_materials
                WHERE id = %s
                """,
                (data.material_id,),
            )
            material = cursor.fetchone()
            if material is None:
                raise HTTPException(status_code=404, detail="Study material not found.")

            source_text = (material.get("summary_simple") or material.get("extracted_text") or str(material["title"])).strip()
            content_hash = llm_service.compute_hash(
                str(material["title"]),
                source_text,
                data.language,
                data.focus or "",
                str(data.max_words),
            )
            cached = _read_summary_cache(data.material_id, content_hash)
            if cached is not None:
                model_name = cached["model_name"]
                summary_text = cached["summary_text"]
                key_points = cached["key_points"]
            else:
                result = llm_service.summarize_material(
                    title=str(material["title"]),
                    notes=material.get("extracted_text"),
                    existing_summary=material.get("summary_simple"),
                    max_words=data.max_words,
                    language=data.language,
                    focus=data.focus,
                )
                model_name = result.model_name
                summary_text = result.summary_text
                key_points = result.key_points
                if not result.used_fallback:
                    _write_summary_cache(
                        material_id=data.material_id,
                        content_hash=content_hash,
                        model_name=model_name,
                        summary_text=summary_text,
                        key_points=key_points,
                    )

            saved = False
            if data.save_to_material:
                cursor.execute(
                    """
                    UPDATE study_materials
                    SET summary_simple = %s
                    WHERE id = %s
                    """,
                    (summary_text, data.material_id),
                )
                saved = True
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="summarize_material") from err

    return SummaryResponse(
        material_id=data.material_id,
        model_name=model_name,
        summary_text=summary_text,
        key_points=key_points,
        saved_to_material=saved,
        generated_at=datetime.now(timezone.utc),
    )


@router.post(
    "/generate-quiz",
    response_model=QuizGenerateResponse,
    status_code=201,
    summary="Generate and persist an AI quiz",
    responses=_COMMON_AI_RESPONSES,
)
def generate_quiz(data: QuizGenerateRequest, response: Response) -> QuizGenerateResponse:
    try:
        with db_transaction(dictionary=True, buffered=True) as (_, cursor):
            cursor.execute("SELECT id, name FROM subjects WHERE id = %s", (data.subject_id,))
            subject = cursor.fetchone()
            if subject is None:
                raise HTTPException(status_code=404, detail="Referenced subject does not exist.")

            if data.topic_id is not None:
                cursor.execute(
                    """
                    SELECT t.id, t.title, e.subject_id
                    FROM topics t
                    INNER JOIN exams e ON e.id = t.exam_id
                    WHERE t.id = %s
                    """,
                    (data.topic_id,),
                )
                topic = cursor.fetchone()
                if topic is None:
                    raise HTTPException(status_code=404, detail="Referenced topic does not exist.")
                if int(topic["subject_id"]) != data.subject_id:
                    raise HTTPException(
                        status_code=422,
                        detail="Referenced topic does not belong to the specified subject.",
                    )

            if data.material_id is not None:
                cursor.execute(
                    "SELECT id, title, subject_id FROM study_materials WHERE id = %s",
                    (data.material_id,),
                )
                material = cursor.fetchone()
                if material is None:
                    raise HTTPException(
                        status_code=404, detail="Referenced study material does not exist."
                    )
                if int(material["subject_id"]) != data.subject_id:
                    raise HTTPException(
                        status_code=422,
                        detail="Referenced study material does not belong to the specified subject.",
                    )

            title = data.title or f"Test IA - {subject['name']} ({data.difficulty})"
            model_name = os.getenv("AI_QUIZ_MODEL", "local-template-fallback")

            questions: list[GeneratedQuestion] = []
            for idx in range(1, data.num_questions + 1):
                questions.append(
                    GeneratedQuestion(
                        prompt=f"Pregunta {idx} ({data.difficulty}) sobre {subject['name']}",
                        explanation="Generada en modo local/fallback.",
                        points=1,
                        options=[
                            GeneratedOption(text="Opción correcta", is_correct=True),
                            GeneratedOption(text="Distractor A", is_correct=False),
                            GeneratedOption(text="Distractor B", is_correct=False),
                        ],
                    )
                )

            cursor.execute(
                """
                INSERT INTO quizzes (
                    subject_id, topic_id, material_id, title, description, generated_by_ai
                )
                VALUES (%s, %s, %s, %s, %s, 1)
                """,
                (
                    data.subject_id,
                    data.topic_id,
                    data.material_id,
                    title,
                    f"Generado con {model_name}",
                ),
            )
            quiz_id = int(cursor.lastrowid)

            for pos, q in enumerate(questions, start=1):
                cursor.execute(
                    """
                    INSERT INTO quiz_questions (
                        quiz_id, question_type, prompt, explanation, points, position
                    )
                    VALUES (%s, 'multiple_choice', %s, %s, %s, %s)
                    """,
                    (quiz_id, q.prompt, q.explanation, q.points, pos),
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
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="generate_quiz") from err

    response.headers["Location"] = f"/api/quizzes/{quiz_id}"
    return QuizGenerateResponse(
        quiz_id=quiz_id,
        subject_id=data.subject_id,
        title=title,
        model_name=model_name,
        questions=questions,
    )


@router.post(
    "/predict-exam",
    response_model=ExamPredictionResponse,
    summary="Predict exam score and risk level",
    responses=_COMMON_AI_RESPONSES,
)
def predict_exam(data: ExamPredictionRequest) -> ExamPredictionResponse:
    try:
        with db_cursor(dictionary=True, buffered=True, commit=False) as cursor:
            cursor.execute("SELECT id, subject_id FROM exams WHERE id = %s", (data.exam_id,))
            exam = cursor.fetchone()
            if exam is None:
                raise HTTPException(status_code=404, detail="Exam not found.")

            subject_id = int(exam["subject_id"])

            cursor.execute(
                """
                SELECT
                    COUNT(*) AS total_topics,
                    COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS completed_topics
                FROM topics
                WHERE exam_id = %s
                """,
                (data.exam_id,),
            )
            topic_row = cursor.fetchone() or {}

            cursor.execute(
                """
                SELECT
                    AVG(
                        CASE
                            WHEN qa.max_score > 0 THEN (qa.score / qa.max_score) * 100.0
                            ELSE NULL
                        END
                    ) AS avg_quiz_pct
                FROM quiz_attempts qa
                INNER JOIN quizzes q ON q.id = qa.quiz_id
                WHERE q.subject_id = %s
                """,
                (subject_id,),
            )
            quiz_row = cursor.fetchone() or {}

            cursor.execute(
                """
                SELECT COALESCE(SUM(duration_minutes), 0) AS total_minutes
                FROM study_sessions
                WHERE subject_id = %s
                """,
                (subject_id,),
            )
            session_row = cursor.fetchone() or {}
    except mysql_errors.Error as err:
        raise _translate_db_error(err, operation="predict_exam") from err

    avg_raw = quiz_row.get("avg_quiz_pct")
    return _compute_exam_prediction(
        exam_id=data.exam_id,
        subject_id=subject_id,
        total_topics=int(topic_row.get("total_topics") or 0),
        completed_topics=int(topic_row.get("completed_topics") or 0),
        avg_quiz_pct=float(avg_raw) if avg_raw is not None else None,
        total_study_minutes=int(session_row.get("total_minutes") or 0),
        include_recommendations=data.include_recommendations,
    )


if __name__ == "__main__":
    low_risk = _compute_exam_prediction(
        exam_id=1,
        subject_id=2,
        total_topics=10,
        completed_topics=9,
        avg_quiz_pct=88.0,
        total_study_minutes=360,
        include_recommendations=True,
    )
    assert low_risk.risk_level == RiskLevel.LOW
    assert low_risk.predicted_score >= 70.0

    high_risk = _compute_exam_prediction(
        exam_id=1,
        subject_id=2,
        total_topics=10,
        completed_topics=1,
        avg_quiz_pct=30.0,
        total_study_minutes=15,
        include_recommendations=True,
    )
    assert high_risk.risk_level == RiskLevel.HIGH
    assert len(high_risk.recommendations) >= 2

    txt, pts = _build_fallback_summary(
        title="Algebra Lineal",
        notes="Espacios vectoriales y bases.",
        summary_text=None,
        max_words=20,
        focus="bases",
    )
    assert "Espacios vectoriales" in txt
    assert len(pts) == 2

    print("All AI router self-tests passed.")
