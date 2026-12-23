"""
Pydantic v2 domain models for the study & productivity module of Study-AI Platform:
study_techniques, study_sessions, and study_tasks.

Provides:
- Strict Annotated field types reusing normalization helpers from `app.models.academic`.
- Create, Update (PUT), and Patch (PATCH) schemas with `extra="forbid"`.
- Cross-field validation (e.g., `ended_at > started_at`, consistent `duration_minutes`,
  `focus_score` bounds, due date/priority ranges).
- Lightweight UI action DTOs (`StudyTaskStatusUpdate`, `StudySessionCompleteRequest`).
- Whitelisted sort enums and filter parameter schemas with inverted-range guards.
- Immutable response DTOs with computed metrics (effective duration, overdue flag).

Note: This module intentionally contains NO FastAPI or MySQL imports to keep
validation logic decoupled from HTTP routing and database access.
"""

from datetime import date, datetime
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

# ==========================================
# ENUMS (SQL ENUM / SAFE SORT WHITELISTS)
# ==========================================
class TaskPriority(StrEnum):
    """Mirrors `study_tasks.priority` ENUM in MySQL."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class TaskStatus(StrEnum):
    """Mirrors `study_tasks.status` ENUM in MySQL."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class StudyTechniqueSortField(StrEnum):
    """Whitelisted sortable columns for `study_techniques`."""

    ID = "id"
    NAME = "name"
    IS_ACTIVE = "is_active"


class StudySessionSortField(StrEnum):
    """Whitelisted sortable columns for `study_sessions`."""

    ID = "id"
    SUBJECT_ID = "subject_id"
    TOPIC_ID = "topic_id"
    TECHNIQUE_ID = "technique_id"
    STARTED_AT = "started_at"
    DURATION_MINUTES = "duration_minutes"
    FOCUS_SCORE = "focus_score"


class StudyTaskSortField(StrEnum):
    """Whitelisted sortable columns for `study_tasks`."""

    ID = "id"
    SUBJECT_ID = "subject_id"
    TOPIC_ID = "topic_id"
    TITLE = "title"
    PRIORITY = "priority"
    STATUS = "status"
    DUE_DATE = "due_date"
    ESTIMATED_MINUTES = "estimated_minutes"


# ==========================================
# REUSABLE ANNOTATED FIELD TYPES
# ==========================================
TechniqueName = Annotated[
    str,
    BeforeValidator(_normalize_single_line),
    Field(min_length=1, max_length=100),
]
TaskTitle = Annotated[
    str,
    BeforeValidator(_normalize_single_line),
    Field(min_length=1, max_length=160),
]
SessionMinutes = Annotated[
    int,
    BeforeValidator(_reject_bool),
    Field(gt=0, le=1_440),  # Up to 24 hours per single session
]
TaskMinutes = Annotated[
    int,
    BeforeValidator(_reject_bool),
    Field(gt=0, le=10_080),  # Up to 1 week ceiling for an estimated task
]
FocusScore = Annotated[
    int,
    BeforeValidator(_reject_bool),
    Field(ge=1, le=5),
]


# ==========================================
# STUDY TECHNIQUES
# ==========================================
class StudyTechniqueBase(AcademicInputModel):
    name: TechniqueName
    description: LongTextNullable = None
    is_active: bool = True


class StudyTechniqueCreate(StudyTechniqueBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "name": "Pomodoro (25/5)",
                "description": "25 minutes of deep focus followed by a 5-minute break.",
                "is_active": True,
            }
        }
    )


class StudyTechniqueUpdate(StudyTechniqueBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "name": "Pomodoro (50/10)",
                "description": "Extended 50-minute focus blocks with 10-minute breaks.",
                "is_active": True,
            }
        }
    )


class StudyTechniquePatch(AcademicPatchModel):
    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset({"name", "is_active"})

    name: Optional[TechniqueName] = None
    description: LongTextNullable = None
    is_active: Optional[bool] = None

    model_config = ConfigDict(
        json_schema_extra={"example": {"is_active": False}}
    )


class StudyTechniqueFilterParams(PaginationParams):
    search: Optional[str] = Field(default=None, max_length=100)
    is_active: Optional[bool] = None
    sort_by: StudyTechniqueSortField = StudyTechniqueSortField.NAME
    sort_order: SortOrder = SortOrder.ASC


class StudyTechniqueResponse(AcademicResponseModel):
    id: int
    name: str
    description: Optional[str] = None
    is_active: bool


# ==========================================
# STUDY SESSIONS
# ==========================================
class StudySessionBase(AcademicInputModel):
    subject_id: PositiveId
    topic_id: Optional[PositiveId] = None
    technique_id: Optional[PositiveId] = None
    started_at: datetime
    ended_at: Optional[datetime] = None
    duration_minutes: Optional[SessionMinutes] = None
    focus_score: Optional[FocusScore] = None
    notes: ShortNotesNullable = None

    @model_validator(mode="after")
    def _validate_time_window(self) -> Self:
        if self.ended_at is not None and self.ended_at <= self.started_at:
            raise ValueError("'ended_at' must be later than 'started_at'.")
        if self.ended_at is not None and self.duration_minutes is None:
            delta_minutes = int((self.ended_at - self.started_at).total_seconds() // 60)
            if delta_minutes <= 0:
                raise ValueError(
                    "Session duration derived from 'started_at' and 'ended_at' must be at least 1 minute."
                )
            if delta_minutes > 1_440:
                raise ValueError(
                    "Session duration cannot exceed 1440 minutes (24 hours)."
                )
        return self


class StudySessionCreate(StudySessionBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "subject_id": 1,
                "topic_id": 1,
                "technique_id": 1,
                "started_at": "2026-12-17T09:00:00",
                "ended_at": "2026-12-17T10:30:00",
                "duration_minutes": 90,
                "focus_score": 4,
                "notes": "Completed vector spaces exercises.",
            }
        }
    )


class StudySessionUpdate(StudySessionBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "subject_id": 1,
                "topic_id": 1,
                "technique_id": 1,
                "started_at": "2026-12-17T09:00:00",
                "ended_at": "2026-12-17T11:00:00",
                "duration_minutes": 120,
                "focus_score": 5,
                "notes": "Extended review session.",
            }
        }
    )


class StudySessionPatch(AcademicPatchModel):
    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"subject_id", "started_at"}
    )

    subject_id: Optional[PositiveId] = None
    topic_id: Optional[PositiveId] = None
    technique_id: Optional[PositiveId] = None
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    duration_minutes: Optional[SessionMinutes] = None
    focus_score: Optional[FocusScore] = None
    notes: ShortNotesNullable = None

    @model_validator(mode="after")
    def _validate_partial_window(self) -> Self:
        if (
            self.started_at is not None
            and self.ended_at is not None
            and self.ended_at <= self.started_at
        ):
            raise ValueError("'ended_at' must be later than 'started_at'.")
        return self


class StudySessionCompleteRequest(AcademicInputModel):
    """Lightweight payload to close an active study session."""

    ended_at: datetime
    focus_score: Optional[FocusScore] = None
    notes: ShortNotesNullable = None


class StudySessionFilterParams(PaginationParams):
    subject_id: Optional[PositiveId] = None
    topic_id: Optional[PositiveId] = None
    technique_id: Optional[PositiveId] = None
    started_from: Optional[datetime] = None
    started_to: Optional[datetime] = None
    min_focus_score: Optional[FocusScore] = None
    max_focus_score: Optional[FocusScore] = None
    sort_by: StudySessionSortField = StudySessionSortField.STARTED_AT
    sort_order: SortOrder = SortOrder.DESC

    @model_validator(mode="after")
    def _validate_ranges(self) -> Self:
        if (
            self.started_from is not None
            and self.started_to is not None
            and self.started_from > self.started_to
        ):
            raise ValueError("'started_from' cannot be after 'started_to'.")
        if (
            self.min_focus_score is not None
            and self.max_focus_score is not None
            and self.min_focus_score > self.max_focus_score
        ):
            raise ValueError("'min_focus_score' cannot be greater than 'max_focus_score'.")
        return self


class StudySessionResponse(AcademicResponseModel):
    id: int
    subject_id: int
    topic_id: Optional[int] = None
    technique_id: Optional[int] = None
    started_at: datetime
    ended_at: Optional[datetime] = None
    duration_minutes: Optional[int] = None
    focus_score: Optional[int] = None
    notes: Optional[str] = None

    @computed_field
    @property
    def is_active(self) -> bool:
        return self.ended_at is None

    @computed_field
    @property
    def effective_duration_minutes(self) -> Optional[int]:
        if self.duration_minutes is not None:
            return self.duration_minutes
        if self.ended_at is not None and self.ended_at > self.started_at:
            return max(int((self.ended_at - self.started_at).total_seconds() // 60), 1)
        return None


# ==========================================
# STUDY TASKS
# ==========================================
class StudyTaskBase(AcademicInputModel):
    subject_id: PositiveId
    topic_id: Optional[PositiveId] = None
    title: TaskTitle
    description: LongTextNullable = None
    priority: TaskPriority = Field(default=TaskPriority.MEDIUM, validate_default=True)
    status: TaskStatus = Field(default=TaskStatus.PENDING, validate_default=True)
    due_date: Optional[date] = None
    estimated_minutes: Optional[TaskMinutes] = None


class StudyTaskCreate(StudyTaskBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "subject_id": 1,
                "topic_id": 1,
                "title": "Solve 10 matrix determinant problems",
                "description": "From chapter 2 problem set.",
                "priority": "high",
                "status": "pending",
                "due_date": "2026-12-22",
                "estimated_minutes": 60,
            }
        }
    )


class StudyTaskUpdate(StudyTaskBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "subject_id": 1,
                "topic_id": 1,
                "title": "Solve 10 matrix determinant problems",
                "description": "Completed 8 out of 10.",
                "priority": "high",
                "status": "in_progress",
                "due_date": "2026-12-22",
                "estimated_minutes": 75,
            }
        }
    )


class StudyTaskPatch(AcademicPatchModel):
    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"subject_id", "title", "priority", "status"}
    )

    subject_id: Optional[PositiveId] = None
    topic_id: Optional[PositiveId] = None
    title: Optional[TaskTitle] = None
    description: LongTextNullable = None
    priority: Optional[TaskPriority] = None
    status: Optional[TaskStatus] = None
    due_date: Optional[date] = None
    estimated_minutes: Optional[TaskMinutes] = None

    model_config = ConfigDict(
        json_schema_extra={"example": {"status": "completed"}}
    )


class StudyTaskStatusUpdate(AcademicInputModel):
    """Lightweight payload for quick task status toggles from the UI."""

    status: TaskStatus = Field(validate_default=True)


class StudyTaskFilterParams(PaginationParams):
    subject_id: Optional[PositiveId] = None
    topic_id: Optional[PositiveId] = None
    priority: Optional[TaskPriority] = None
    status: Optional[TaskStatus] = None
    due_from: Optional[date] = None
    due_to: Optional[date] = None
    overdue_only: Optional[bool] = None
    search: Optional[str] = Field(default=None, max_length=160)
    sort_by: StudyTaskSortField = StudyTaskSortField.DUE_DATE
    sort_order: SortOrder = SortOrder.ASC

    @model_validator(mode="after")
    def _validate_ranges(self) -> Self:
        if (
            self.due_from is not None
            and self.due_to is not None
            and self.due_from > self.due_to
        ):
            raise ValueError("'due_from' cannot be after 'due_to'.")
        return self


class StudyTaskResponse(AcademicResponseModel):
    id: int
    subject_id: int
    topic_id: Optional[int] = None
    title: str
    description: Optional[str] = None
    priority: TaskPriority
    status: TaskStatus
    due_date: Optional[date] = None
    estimated_minutes: Optional[int] = None

    @computed_field
    @property
    def is_overdue(self) -> bool:
        if self.due_date is None:
            return False
        if self.status in {TaskStatus.COMPLETED, TaskStatus.CANCELLED}:
            return False
        return self.due_date < date.today()


# ==========================================
# SELF-TEST (python -m app.models.study)
# ==========================================
if __name__ == "__main__":
    from datetime import timedelta
    from pydantic import ValidationError

    def _expect_error(label: str, fn) -> None:
        try:
            fn()
        except ValidationError:
            return
        raise AssertionError(f"Expected ValidationError for: {label}")

    # 1. Techniques
    tech = StudyTechniqueCreate(name="  Active   Recall  ", description="   ")
    assert tech.name == "Active Recall"
    assert tech.description is None
    _expect_error("empty StudyTechniquePatch", lambda: StudyTechniquePatch.model_validate({}))
    _expect_error(
        "null name on StudyTechniquePatch",
        lambda: StudyTechniquePatch.model_validate({"name": None}),
    )

    # 2. Sessions
    now = datetime(2026, 12, 17, 10, 0, 0)
    session = StudySessionCreate(
        subject_id=1,
        started_at=now,
        ended_at=now + timedelta(minutes=90),
    )
    assert session.ended_at is not None
    _expect_error(
        "ended_at before started_at",
        lambda: StudySessionCreate(
            subject_id=1,
            started_at=now,
            ended_at=now - timedelta(minutes=5),
        ),
    )
    _expect_error(
        "focus_score out of bounds",
        lambda: StudySessionCreate(subject_id=1, started_at=now, focus_score=6),
    )
    s_resp = StudySessionResponse(
        id=1,
        subject_id=1,
        started_at=now,
        ended_at=now + timedelta(minutes=45),
    )
    assert s_resp.is_active is False
    assert s_resp.effective_duration_minutes == 45

    # 3. Tasks
    task = StudyTaskCreate(subject_id=1, title="  Read   chapter 1 ")
    assert task.title == "Read chapter 1"
    assert task.priority == "medium"
    assert task.status == "pending"
    t_resp = StudyTaskResponse(
        id=1,
        subject_id=1,
        title="Overdue task",
        priority=TaskPriority.HIGH,
        status=TaskStatus.PENDING,
        due_date=date.today() - timedelta(days=1),
    )
    assert t_resp.is_overdue is True
    t_done = StudyTaskResponse(
        id=2,
        subject_id=1,
        title="Done task",
        priority=TaskPriority.HIGH,
        status=TaskStatus.COMPLETED,
        due_date=date.today() - timedelta(days=1),
    )
    assert t_done.is_overdue is False
    _expect_error(
        "inverted due date range",
        lambda: StudyTaskFilterParams(
            due_from=date(2027, 1, 10),
            due_to=date(2027, 1, 1),
        ),
    )

    print("All study model self-tests passed.")