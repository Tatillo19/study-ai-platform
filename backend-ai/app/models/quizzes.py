"""
Pydantic v2 domain models for quizzes (`quizzes`), questions (`quiz_questions`),
and attempts (`quiz_attempts`).
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, ClassVar, Optional, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    computed_field,
    model_validator,
)

from app.models.academic import (
    AcademicInputModel,
    AcademicPatchModel,
    AcademicResponseModel,
    LongTextNullable,
    PaginationParams,
    PositiveId,
    ShortNotesNullable,
    SortOrder,
    _normalize_single_line,
    _reject_bool,
)


class QuestionType(StrEnum):
    MULTIPLE_CHOICE = "multiple_choice"
    TRUE_FALSE = "true_false"
    SHORT_ANSWER = "short_answer"


class QuizSortField(StrEnum):
    ID = "id"
    SUBJECT_ID = "subject_id"
    TOPIC_ID = "topic_id"
    TITLE = "title"
    CREATED_AT = "created_at"


QuizTitle = Annotated[
    str,
    BeforeValidator(_normalize_single_line),
    Field(min_length=1, max_length=180),
]
QuestionPrompt = Annotated[
    str,
    BeforeValidator(_normalize_single_line),
    Field(min_length=3, max_length=1000),
]
OptionText = Annotated[
    str,
    BeforeValidator(_normalize_single_line),
    Field(min_length=1, max_length=500),
]
NonNegInt = Annotated[int, BeforeValidator(_reject_bool), Field(ge=0)]


class QuizOptionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: OptionText
    is_correct: bool = False


class QuizQuestionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question_type: QuestionType = Field(
        default=QuestionType.MULTIPLE_CHOICE, validate_default=True
    )
    prompt: QuestionPrompt
    explanation: LongTextNullable = None
    points: Annotated[int, BeforeValidator(_reject_bool), Field(ge=1, le=100)] = 1
    options: list[QuizOptionInput] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def _validate_options(self) -> Self:
        if self.question_type in (QuestionType.MULTIPLE_CHOICE, QuestionType.TRUE_FALSE):
            if len(self.options) < 2:
                raise ValueError("At least 2 options are required for choice questions.")
            correct_count = sum(1 for opt in self.options if opt.is_correct)
            if correct_count < 1:
                raise ValueError("At least 1 option must be marked as correct.")
        return self


class QuizBase(AcademicInputModel):
    subject_id: PositiveId
    topic_id: Optional[PositiveId] = None
    material_id: Optional[PositiveId] = None
    title: QuizTitle
    description: ShortNotesNullable = None
    generated_by_ai: bool = False
    time_limit_seconds: Optional[
        Annotated[int, BeforeValidator(_reject_bool), Field(ge=10, le=14400)]
    ] = None


class QuizCreate(QuizBase):
    questions: list[QuizQuestionInput] = Field(default_factory=list, max_length=100)


class QuizUpdate(QuizBase):
    pass


class QuizPatch(AcademicPatchModel):
    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"subject_id", "title", "generated_by_ai"}
    )

    subject_id: Optional[PositiveId] = None
    topic_id: Optional[PositiveId] = None
    material_id: Optional[PositiveId] = None
    title: Optional[QuizTitle] = None
    description: ShortNotesNullable = None
    generated_by_ai: Optional[bool] = None
    time_limit_seconds: Optional[
        Annotated[int, BeforeValidator(_reject_bool), Field(ge=10, le=14400)]
    ] = None


class QuizFilterParams(PaginationParams):
    subject_id: Optional[PositiveId] = None
    topic_id: Optional[PositiveId] = None
    material_id: Optional[PositiveId] = None
    generated_by_ai: Optional[bool] = None
    search: Optional[str] = Field(default=None, max_length=180)
    sort_by: QuizSortField = QuizSortField.CREATED_AT
    sort_order: SortOrder = SortOrder.DESC


class QuizResponse(AcademicResponseModel):
    id: int
    subject_id: int
    topic_id: Optional[int] = None
    material_id: Optional[int] = None
    title: str
    description: Optional[str] = None
    generated_by_ai: bool = False
    time_limit_seconds: Optional[int] = None
    question_count: int = Field(default=0, ge=0)
    created_at: Optional[datetime] = None


class QuizAnswerSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: PositiveId
    selected_option_id: Optional[PositiveId] = None
    answer_text: LongTextNullable = None


class QuizAttemptCreate(AcademicInputModel):
    answers: list[QuizAnswerSubmit] = Field(min_length=1, max_length=200)


class QuizAttemptResponse(AcademicResponseModel):
    id: int
    quiz_id: int
    score: float = Field(ge=0)
    max_score: float = Field(ge=0)
    correct_answers: NonNegInt = 0
    total_questions: NonNegInt = 0
    completed_at: Optional[datetime] = None

    @computed_field
    @property
    def percentage(self) -> float:
        if self.max_score <= 0:
            return 0.0
        return round((self.score / self.max_score) * 100, 2)


if __name__ == "__main__":
    from pydantic import ValidationError

    q = QuizCreate(
        subject_id=1,
        title="  Test   Tema 1  ",
        generated_by_ai=True,
        questions=[
            QuizQuestionInput(
                prompt="¿Cuál es la dimensión de R3?",
                options=[
                    QuizOptionInput(text="3", is_correct=True),
                    QuizOptionInput(text="2", is_correct=False),
                ],
            )
        ],
    )
    assert q.title == "Test Tema 1"
    assert len(q.questions) == 1

    try:
        QuizQuestionInput(
            prompt="Pregunta sin aciertos",
            options=[
                QuizOptionInput(text="A", is_correct=False),
                QuizOptionInput(text="B", is_correct=False),
            ],
        )
    except ValidationError:
        pass
    else:
        raise AssertionError("Expected ValidationError when no option is correct")

    attempt = QuizAttemptResponse(
        id=1,
        quiz_id=1,
        score=8.5,
        max_score=10.0,
        correct_answers=8,
        total_questions=10,
    )
    assert attempt.percentage == 85.0

    print("All quizzes model self-tests passed.")
