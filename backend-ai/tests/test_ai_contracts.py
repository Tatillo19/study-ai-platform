"""Unit & contract tests for AI models, cascading LLM service, and prediction math."""

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from app.main import app
from app.models.ai import ExamPredictionResponse, RiskLevel
from app.routers.ai import _compute_exam_prediction
from app.services.llm import LLMService, _extract_json_object


def test_openapi_includes_ai_routes():
    paths = app.openapi()["paths"]
    assert "/api/ai/summarize" in paths
    assert "/api/ai/generate-quiz" in paths
    assert "/api/ai/predict-exam" in paths


def test_exam_prediction_rejects_bool_minutes():
    with pytest.raises(ValidationError):
        ExamPredictionResponse(
            exam_id=1,
            subject_id=2,
            predicted_score=60.0,
            confidence=0.7,
            risk_level=RiskLevel.MEDIUM,
            completed_topics_ratio=0.5,
            avg_quiz_percentage=60.0,
            total_study_minutes=False,  # type: ignore[arg-type]
        )


def test_compute_exam_prediction_bounds():
    pred = _compute_exam_prediction(
        exam_id=10,
        subject_id=3,
        total_topics=8,
        completed_topics=8,
        avg_quiz_pct=95.0,
        total_study_minutes=400,
        include_recommendations=True,
    )
    assert 0.0 <= pred.predicted_score <= 100.0
    assert pred.risk_level == RiskLevel.LOW
    assert pred.risk_label == "LOW"


def test_extract_json_from_markdown_fence():
    raw = '```json\n{"summary_text": "Resumen claro y conciso.", "key_points": ["Punto 1"]}\n```'
    parsed = _extract_json_object(raw)
    assert parsed["key_points"] == ["Punto 1"]


def test_llm_service_fallback_when_no_keys():
    svc = LLMService(gemini_api_key="", compat_api_key="")
    out = svc.summarize_material(
        title="Sistemas Operativos",
        notes="Planificación de CPU y paginación.",
        existing_summary=None,
        max_words=12,
        language="es",
        focus="paginación",
    )
    assert out.used_fallback is True
    assert "paginación" in out.summary_text


def test_summarize_404_when_db_unreachable(monkeypatch):
    def _boom(*args, **kwargs):
        from mysql.connector import errors as mysql_errors
        raise mysql_errors.InterfaceError("DB down in unit test")

    monkeypatch.setattr("app.routers.ai.db_transaction", _boom)
    client = TestClient(app)
    resp = client.post("/api/ai/summarize", json={"material_id": 999999})
    assert resp.status_code in (500, 503)

def test_read_summary_cache_parses_json_string(monkeypatch):
    import json
    from contextlib import contextmanager
    from app.routers import ai as ai_router

    class _FakeCursor:
        def execute(self, *args, **kwargs):
            pass
        def fetchone(self):
            return {
                "model_name": "gemini-2.5-flash",
                "summary_text": "Resumen cacheado.",
                "key_points_json": json.dumps(["Punto A", "Punto B"]),
            }

    @contextmanager
    def _fake_cursor(*args, **kwargs):
        yield _FakeCursor()

    monkeypatch.setattr(ai_router, "db_cursor", _fake_cursor)
    cached = ai_router._read_summary_cache(1, "hash123")
    assert cached is not None
    assert cached["model_name"] == "gemini-2.5-flash"
    assert cached["key_points"] == ["Punto A", "Punto B"]


def test_write_summary_cache_swallows_db_error(monkeypatch):
    from mysql.connector import errors as mysql_errors
    from app.routers import ai as ai_router

    def _boom(*args, **kwargs):
        raise mysql_errors.InterfaceError("cache write failed")

    monkeypatch.setattr(ai_router, "db_transaction", _boom)
    ai_router._write_summary_cache(
        material_id=1,
        content_hash="hash123",
        model_name="gemini-2.5-flash",
        summary_text="Resumen",
        key_points=["P1"],
    )


def test_summarize_uses_cache_without_calling_llm(monkeypatch):
    from contextlib import contextmanager
    from app.routers import ai as ai_router

    class _FakeCursor:
        def __init__(self):
            self.calls = 0
        def execute(self, *args, **kwargs):
            self.calls += 1
        def fetchone(self):
            if self.calls == 1:
                return {
                    "id": 7,
                    "title": "Bases de Datos",
                    "notes": "Índices B+ y transacciones ACID.",
                    "summary_text": None,
                }
            return None

    @contextmanager
    def _fake_tx(*args, **kwargs):
        yield (None, _FakeCursor())

    def _should_not_run(*args, **kwargs):
        raise AssertionError("llm_service.summarize_material should not be called on cache hit")

    monkeypatch.setattr(ai_router, "db_transaction", _fake_tx)
    monkeypatch.setattr(
        ai_router,
        "_read_summary_cache",
        lambda mid, h: {
            "model_name": "gemini-2.5-flash",
            "summary_text": "Desde caché.",
            "key_points": ["Hit"],
        },
    )
    monkeypatch.setattr(ai_router.llm_service, "summarize_material", _should_not_run)

    client = TestClient(app)
    resp = client.post("/api/ai/summarize", json={"material_id": 7, "save_to_material": False})
    assert resp.status_code == 200
    body = resp.json()
    assert body["summary_text"] == "Desde caché."
    assert body["model_name"] == "gemini-2.5-flash"
