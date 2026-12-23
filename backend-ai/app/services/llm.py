"""
High-resilience, zero-base-cost LLM router for Study AI Platform.

Implements:
- Provider cascade (Gemini REST API -> OpenAI-compatible free endpoint e.g. Groq/OpenRouter -> local fallback)
- Strict Pydantic v2 schema validation + JSON repair for fenced responses
- Retry-After aware backoff & per-call latency metrics
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib import error as url_error
from urllib import request as url_request

from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

_DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
_DEFAULT_OPENAI_COMPAT_URL = "https://api.groq.com/openai/v1/chat/completions"
_DEFAULT_OPENAI_COMPAT_MODEL = "llama-3.3-70b-versatile"


class _LLMSummaryPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    summary_text: str = Field(min_length=10, max_length=8000)
    key_points: list[str] = Field(default_factory=list, max_length=12)


class _LLMOptionPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=500)
    is_correct: bool = False


class _LLMQuestionPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    prompt: str = Field(min_length=3, max_length=1000)
    explanation: Optional[str] = Field(default=None, max_length=2000)
    points: int = Field(default=1, ge=1, le=100)
    options: list[_LLMOptionPayload] = Field(min_length=2, max_length=6)


class _LLMQuizPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    questions: list[_LLMQuestionPayload] = Field(min_length=1, max_length=30)


@dataclass(frozen=True)
class SummaryResult:
    model_name: str
    summary_text: str
    key_points: list[str]
    used_fallback: bool = False
    latency_ms: int = 0
    content_hash: str = ""


@dataclass(frozen=True)
class QuizGenerationResult:
    model_name: str
    questions: list[dict[str, Any]]
    used_fallback: bool = False
    latency_ms: int = 0


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    return json.loads(cleaned)


class LLMService:
    """Cascading LLM adapter designed for free tiers and deterministic recovery."""

    def __init__(
        self,
        *,
        gemini_api_key: Optional[str] = None,
        gemini_model: Optional[str] = None,
        compat_api_key: Optional[str] = None,
        compat_base_url: Optional[str] = None,
        compat_model: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> None:
        self.gemini_api_key = (
            gemini_api_key if gemini_api_key is not None else os.getenv("GEMINI_API_KEY", "")
        ).strip()
        if self.gemini_api_key == "TU_API_KEY_AQUI":
            self.gemini_api_key = ""
        self.gemini_model = (
            gemini_model or os.getenv("GEMINI_MODEL", _DEFAULT_GEMINI_MODEL)
        ).strip()

        self.compat_api_key = (
            compat_api_key
            if compat_api_key is not None
            else os.getenv("LLM_COMPAT_API_KEY", "")
        ).strip()
        self.compat_base_url = (
            compat_base_url
            or os.getenv("LLM_COMPAT_URL", _DEFAULT_OPENAI_COMPAT_URL)
        ).strip()
        self.compat_model = (
            compat_model
            or os.getenv("LLM_COMPAT_MODEL", _DEFAULT_OPENAI_COMPAT_MODEL)
        ).strip()

        self.timeout_seconds = float(
            timeout_seconds
            if timeout_seconds is not None
            else os.getenv("LLM_TIMEOUT_SECONDS", "25")
        )
        self.max_retries = int(
            max_retries
            if max_retries is not None
            else os.getenv("LLM_MAX_RETRIES", "2")
        )

    @property
    def is_remote_enabled(self) -> bool:
        return bool(self.gemini_api_key or self.compat_api_key)

    @staticmethod
    def compute_hash(*parts: str) -> str:
        h = hashlib.sha256()
        for p in parts:
            h.update(p.encode("utf-8"))
            h.update(b"\x00")
        return h.hexdigest()

    def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            req = url_request.Request(url, data=body, headers=headers, method="POST")
            try:
                with url_request.urlopen(req, timeout=self.timeout_seconds) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except url_error.HTTPError as exc:
                last_exc = exc
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                sleep_s = (
                    float(retry_after)
                    if retry_after and retry_after.isdigit()
                    else 0.6 * (2**attempt)
                )
                logger.warning(
                    "HTTP %s from %s (attempt %s/%s)",
                    exc.code,
                    url.split("?")[0],
                    attempt + 1,
                    self.max_retries + 1,
                )
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(min(sleep_s, 8.0))
                else:
                    break
            except (url_error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_exc = exc
                logger.warning(
                    "Transport error calling %s (attempt %s/%s): %s",
                    url.split("?")[0],
                    attempt + 1,
                    self.max_retries + 1,
                    exc,
                )
                if attempt < self.max_retries:
                    time.sleep(0.6 * (2**attempt))
        raise RuntimeError(f"LLM endpoint failed: {last_exc}")

    def _call_gemini(self, prompt: str) -> tuple[str, dict[str, Any]]:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.gemini_model}:generateContent?key={self.gemini_api_key}"
        )
        data = self._post_json(
            url,
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "responseMimeType": "application/json",
                },
            },
            {"Content-Type": "application/json"},
        )
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        return self.gemini_model, _extract_json_object(text)

    def _call_openai_compat(self, prompt: str) -> tuple[str, dict[str, Any]]:
        data = self._post_json(
            self.compat_base_url,
            {
                "model": self.compat_model,
                "temperature": 0.2,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": "Responde únicamente con JSON válido."},
                    {"role": "user", "content": prompt},
                ],
            },
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.compat_api_key}",
            },
        )
        text = data["choices"][0]["message"]["content"]
        return self.compat_model, _extract_json_object(text)

    def _invoke_cascade(self, prompt: str) -> Optional[tuple[str, dict[str, Any]]]:
        providers = []
        if self.gemini_api_key:
            providers.append(("gemini", self._call_gemini))
        if self.compat_api_key:
            providers.append(("compat", self._call_openai_compat))

        for name, fn in providers:
            try:
                return fn(prompt)
            except (RuntimeError, KeyError, IndexError, json.JSONDecodeError) as exc:
                logger.warning("Provider '%s' failed in cascade: %s", name, exc)
        return None

    def summarize_material(
        self,
        *,
        title: str,
        notes: Optional[str],
        existing_summary: Optional[str],
        max_words: int,
        language: str,
        focus: Optional[str],
    ) -> SummaryResult:
        t0 = time.perf_counter()
        source_text = (existing_summary or notes or title).strip()
        content_hash = self.compute_hash(title, source_text, language, focus or "", str(max_words))

        prompt = (
            f"Resume el material en idioma '{language}' (máx. {max_words} palabras). "
            f"{'Enfoque: ' + focus.strip() + '. ' if focus else ''}"
            'Devuelve JSON estricto: {"summary_text": "...", "key_points": ["..."]}.\n\n'
            f"Título: {title}\nContenido:\n{source_text[:6000]}"
        )
        invoked = self._invoke_cascade(prompt)
        if invoked is not None:
            model_name, raw_json = invoked
            try:
                parsed = _LLMSummaryPayload.model_validate(raw_json)
                latency_ms = int((time.perf_counter() - t0) * 1000)
                return SummaryResult(
                    model_name=model_name,
                    summary_text=parsed.summary_text,
                    key_points=parsed.key_points or [f"Material revisado: {title}"],
                    used_fallback=False,
                    latency_ms=latency_ms,
                    content_hash=content_hash,
                )
            except ValidationError as exc:
                logger.warning("Summary schema validation failed: %s", exc)

        words = source_text.split()
        trimmed = " ".join(words[:max_words]) if words else title
        if focus:
            trimmed = f"{trimmed} (Enfoque: {focus.strip()})."
        latency_ms = int((time.perf_counter() - t0) * 1000)
        return SummaryResult(
            model_name="local-extractive-fallback",
            summary_text=trimmed,
            key_points=[
                f"Material revisado: {title}",
                "Modo fallback local activo (sin proveedor remoto disponible).",
            ],
            used_fallback=True,
            latency_ms=latency_ms,
            content_hash=content_hash,
        )

    def generate_quiz_questions(
        self,
        *,
        subject_name: str,
        topic_title: Optional[str],
        material_title: Optional[str],
        material_text: Optional[str],
        num_questions: int,
        difficulty: str,
        language: str,
    ) -> QuizGenerationResult:
        t0 = time.perf_counter()
        context_label = topic_title or material_title or subject_name

        prompt = (
            f"Genera {num_questions} preguntas de opción múltiple en '{language}', "
            f"dificultad '{difficulty}', sobre '{context_label}' (asignatura: {subject_name}). "
            "Cada pregunta: 3-4 opciones, exactamente 1 con is_correct=true. "
            'JSON estricto: {"questions":[{"prompt":"...","explanation":"...","points":1,'
            '"options":[{"text":"...","is_correct":true},{"text":"...","is_correct":false}]}]}\n\n'
            f"Contexto:\n{(material_text or context_label).strip()[:4000]}"
        )
        invoked = self._invoke_cascade(prompt)
        if invoked is not None:
            model_name, raw_json = invoked
            try:
                parsed = _LLMQuizPayload.model_validate(raw_json)
                latency_ms = int((time.perf_counter() - t0) * 1000)
                return QuizGenerationResult(
                    model_name=model_name,
                    questions=[q.model_dump() for q in parsed.questions[:num_questions]],
                    used_fallback=False,
                    latency_ms=latency_ms,
                )
            except ValidationError as exc:
                logger.warning("Quiz schema validation failed: %s", exc)

        latency_ms = int((time.perf_counter() - t0) * 1000)
        return QuizGenerationResult(
            model_name="local-template-fallback",
            questions=[
                {
                    "prompt": f"Pregunta {idx} ({difficulty}) sobre {context_label}",
                    "explanation": "Generada en modo fallback local.",
                    "points": 1,
                    "options": [
                        {"text": "Opción correcta", "is_correct": True},
                        {"text": "Distractor A", "is_correct": False},
                        {"text": "Distractor B", "is_correct": False},
                    ],
                }
                for idx in range(1, num_questions + 1)
            ],
            used_fallback=True,
            latency_ms=latency_ms,
        )


llm_service = LLMService()


if __name__ == "__main__":
    svc = LLMService(gemini_api_key="", compat_api_key="")
    assert not svc.is_remote_enabled
    res = svc.summarize_material(
        title="Redes",
        notes="TCP garantiza entrega ordenada.",
        existing_summary=None,
        max_words=10,
        language="es",
        focus=None,
    )
    assert res.used_fallback is True and len(res.content_hash) == 64
    print("Cascading LLM service self-tests passed.")
