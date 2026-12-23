"""
Pydantic v2 domain models for AI study features: material summaries,
quiz generation requests, and exam readiness / risk predictions.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Optional

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

from app.models.academic import (
    AcademicInputModel,
    AcademicResponseModel,
    LongTextNullable,
    PositiveId,
    ShortNotesNullable,
    _normalize_single_line,
    _reject_bool,
)


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class SummaryRequest(AcademicInputModel):
    material_id: PositiveId
    max_words: Annotated[int, Field(ge=30, le=1200)] = 220
    language: Annotated[str, Field(min_length=2, max_length=16)] = "es"
    focus: ShortNotesNullable = None
    save_to_material: bool = True


class SummaryResponse(AcademicResponseModel):
    material_id: int
    model_name: str
    summary_text: str
    key_points: list[str] = Field(default_factory=list)
    saved_to_material: bool = False
    generated_at: Optional[datetime] = None


class QuizGenerateRequest(AcademicInputModel):
    subject_id: PositiveId
    topic_id: Optional[PositiveId] = None
    material_id: Optional[PositiveId] = None
    title: Optional[Annotated[str, Field(min_length=1, max_length=180)]] = None
    num_questions: Annotated[int, Field(ge=1, le=30)] = 5
    difficulty: Annotated[str, Field(min_length=3, max_length=24)] = "medium"
    language: Annotated[str, Field(min_length=2, max_length=16)] = "es"


class GeneratedOption(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=500)
    is_correct: bool = False


class GeneratedQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    prompt: str = Field(min_length=3, max_length=1000)
    explanation: LongTextNullable = None
    points: Annotated[int, Field(ge=1, le=100)] = 1
    options: list[GeneratedOption] = Field(min_length=2, max_length=6)


class QuizGenerateResponse(AcademicResponseModel):
    quiz_id: Optional[int] = None
    subject_id: int
    title: str
    model_name: str
    questions: list[GeneratedQuestion] = Field(default_factory=list)


class ExamPredictionRequest(AcademicInputModel):
    exam_id: PositiveId
    include_recommendations: bool = True


class ExamPredictionResponse(AcademicResponseModel):
    exam_id: int
    subject_id: int
    predicted_score: float = Field(ge=0.0, le=100.0)
    confidence: float = Field(ge=0.0, le=1.0)
    risk_level: RiskLevel
    completed_topics_ratio: float = Field(ge=0.0, le=1.0)
    avg_quiz_percentage: float = Field(ge=0.0, le=100.0)
    total_study_minutes: Annotated[int, Field(ge=0)] = 0
    rationale: Optional[str] = None
    recommendations: list[str] = Field(default_factory=list)

    @field_validator("total_study_minutes", mode="before")
    @classmethod
    def _validate_total_study_minutes(cls, value: Any) -> Any:
        return _reject_bool(value)

    @computed_field
    @property
    def risk_label(self) -> str:
        raw = (
            self.risk_level.value
            if isinstance(self.risk_level, RiskLevel)
            else str(self.risk_level)
        )
        return _normalize_single_line(raw.upper())


if __name__ == "__main__":
    from pydantic import ValidationError

    req = SummaryRequest(material_id=1, max_words=150)
    assert req.language == "es"
    assert req.save_to_material is True

    pred = ExamPredictionResponse(
        exam_id=1,
        subject_id=2,
        predicted_score=72.5,
        confidence=0.82,
        risk_level=RiskLevel.LOW,
        completed_topics_ratio=0.75,
        avg_quiz_percentage=78.0,
        total_study_minutes=240,
    )
    assert pred.risk_label == "LOW"

    try:
        ExamPredictionResponse(
            exam_id=1,
            subject_id=2,
            predicted_score=50.0,
            confidence=0.5,
            risk_level=RiskLevel.MEDIUM,
            completed_topics_ratio=0.5,
            avg_quiz_percentage=50.0,
            total_study_minutes=True,  # type: ignore[arg-type]
        )
    except ValidationError:
        pass
    else:
        raise AssertionError("Expected bool rejection for total_study_minutes")

    print("All AI model self-tests passed.")
