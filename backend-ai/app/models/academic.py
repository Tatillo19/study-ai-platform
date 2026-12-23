"""
Pydantic v2 domain models for the academic structure of Study-AI Platform:
courses, subjects, study_goals, exams, and topics.

Provides:
- Reusable Annotated field types with normalization and strict validation.
- Create, Update (PUT), and Patch (PATCH) schemas with `extra="forbid"`.
- Protection against empty PATCH payloads and explicit nulls on NOT NULL columns.
- Bulk topic creation and atomic topic reordering schemas.
- Whitelisted sort enums, pagination parameters, and cross-field filter schemas.
- Immutable response DTOs with computed metrics (days until exam, weights, progress).

Note: This module intentionally contains NO FastAPI or MySQL imports to keep
validation logic decoupled from HTTP routing and database access.
"""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
import re
from typing import Annotated, Any, ClassVar, Generic, Optional, Self, TypeVar

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    computed_field,
    model_validator,
)

# Precompiled regexes (linear-time, no catastrophic backtracking)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")
_HEX_COLOR_3_RE = re.compile(r"^#[0-9A-Fa-f]{3}$")
_HEX_COLOR_6_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_ACADEMIC_YEAR_FULL_RE = re.compile(r"^(\d{4})\s*[-/]\s*(\d{4})$")
_ACADEMIC_YEAR_SHORT_RE = re.compile(r"^(\d{4})\s*[-/]\s*(\d{2})$")

# Shared operational limits
MAX_PAGINATION_PAGE = 100_000
MAX_PAGINATION_SIZE = 100
DEFAULT_PAGINATION_SIZE = 20
MAX_BULK_TOPICS = 100
MAX_REORDER_TOPICS = 200
MAX_EXAM_DURATION_MINUTES = 1_440  # 24 hours ceiling
WEIGHT_BALANCE_TOLERANCE = 0.01

T = TypeVar("T")


# ==========================================
# ENUMS (SQL ENUM / SAFE SORT WHITELISTS)
# ==========================================
class ExamType(StrEnum):
    """Mirrors `exams.exam_type` ENUM in MySQL."""

    MIDTERM = "midterm"
    FINAL = "final"
    RETAKE = "retake"
    QUIZ = "quiz"
    ASSIGNMENT = "assignment"


class TopicStatus(StrEnum):
    """Mirrors `topics.status` ENUM in MySQL."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    MASTERED = "mastered"


class SortOrder(StrEnum):
    """Allowed SQL sort directions."""

    ASC = "asc"
    DESC = "desc"


class CourseSortField(StrEnum):
    """Whitelisted sortable columns for `courses`."""

    ID = "id"
    NAME = "name"
    ACADEMIC_YEAR = "academic_year"
    IS_ACTIVE = "is_active"
    CREATED_AT = "created_at"
    UPDATED_AT = "updated_at"


class SubjectSortField(StrEnum):
    """Whitelisted sortable columns for `subjects`."""

    ID = "id"
    COURSE_ID = "course_id"
    NAME = "name"
    CODE = "code"
    SEMESTER = "semester"
    ECTS_CREDITS = "ects_credits"


class StudyGoalSortField(StrEnum):
    """Whitelisted sortable columns for `study_goals`."""

    ID = "id"
    SUBJECT_ID = "subject_id"
    WEEKLY_HOURS_TARGET = "weekly_hours_target"
    TARGET_SCORE = "target_score"


class ExamSortField(StrEnum):
    """Whitelisted sortable columns for `exams`."""

    ID = "id"
    SUBJECT_ID = "subject_id"
    NAME = "name"
    EXAM_TYPE = "exam_type"
    EXAM_DATE = "exam_date"
    DURATION_MINUTES = "duration_minutes"
    GRADE_WEIGHT = "grade_weight"


class TopicSortField(StrEnum):
    """Whitelisted sortable columns for `topics`."""

    ID = "id"
    EXAM_ID = "exam_id"
    TOPIC_NUMBER = "topic_number"
    TITLE = "title"
    DIFFICULTY = "difficulty"
    EXAM_WEIGHT = "exam_weight"
    ESTIMATED_HOURS = "estimated_hours"
    STATUS = "status"


DIFFICULTY_LABELS: dict[int, str] = {
    1: "very_easy",
    2: "easy",
    3: "medium",
    4: "hard",
    5: "very_hard",
}


# ==========================================
# NORMALIZATION & VALIDATION HELPERS
# ==========================================
def _reject_control_chars(text: str) -> None:
    if _CONTROL_CHAR_RE.search(text):
        raise ValueError("Text contains invalid control characters.")


def _normalize_single_line(value: Any) -> Any:
    """Strips edges and collapses internal whitespace into single spaces."""
    if not isinstance(value, str):
        return value
    _reject_control_chars(value)
    return _WHITESPACE_RE.sub(" ", value).strip()


def _normalize_single_line_nullable(value: Any) -> Any:
    """Normalizes single-line optional strings; blank strings become None."""
    if value is None or not isinstance(value, str):
        return value
    cleaned = _normalize_single_line(value)
    return cleaned if cleaned != "" else None


def _normalize_subject_code(value: Any) -> Any:
    """Normalizes optional subject codes to uppercase; blank becomes None."""
    cleaned = _normalize_single_line_nullable(value)
    return cleaned.upper() if isinstance(cleaned, str) else cleaned


def _normalize_multiline_nullable(value: Any) -> Any:
    """Normalizes line endings, trims outer whitespace; blank becomes None."""
    if value is None or not isinstance(value, str):
        return value
    _reject_control_chars(value)
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    return normalized if normalized != "" else None


def _normalize_academic_year(value: Any) -> Any:
    """
    Validates and normalizes academic years into 'YYYY-YYYY'.
    Accepts '2026-2027', '2026/2027', and '2026-27' where end == start + 1.
    """
    if not isinstance(value, str):
        return value
    cleaned = _normalize_single_line(value)

    full_match = _ACADEMIC_YEAR_FULL_RE.match(cleaned)
    if full_match:
        start_year = int(full_match.group(1))
        end_year = int(full_match.group(2))
        if end_year != start_year + 1:
            raise ValueError(
                f"Academic year end ({end_year}) must be start year + 1 ({start_year + 1})."
            )
        return f"{start_year}-{end_year}"

    short_match = _ACADEMIC_YEAR_SHORT_RE.match(cleaned)
    if short_match:
        start_year = int(short_match.group(1))
        end_short = int(short_match.group(2))
        expected_short = (start_year + 1) % 100
        if end_short != expected_short:
            raise ValueError(
                f"Academic year '{cleaned}' is inconsistent; "
                f"expected '{start_year}-{start_year + 1}'."
            )
        return f"{start_year}-{start_year + 1}"

    raise ValueError(
        "Academic year must follow 'YYYY-YYYY' (e.g., '2026-2027') "
        "or 'YYYY-YY' (e.g., '2026-27')."
    )


def _normalize_hex_color(value: Any) -> Any:
    """Expands '#RGB' to '#RRGGBB' and uppercases valid hex color codes."""
    if not isinstance(value, str):
        return value
    cleaned = value.strip()
    if _HEX_COLOR_3_RE.match(cleaned):
        r, g, b = cleaned[1], cleaned[2], cleaned[3]
        cleaned = f"#{r}{r}{g}{g}{b}{b}"
    if not _HEX_COLOR_6_RE.match(cleaned):
        raise ValueError("Color must be a valid hex code (#RRGGBB or #RGB).")
    return cleaned.upper()


def _reject_bool(value: Any) -> Any:
    """Prevents Python bools (True/False) from silently coercing into 1/0."""
    if isinstance(value, bool):
        raise ValueError("Boolean values are not allowed for numeric fields.")
    return value


def _make_decimal_places_validator(max_places: int):
    """Creates an AfterValidator capping decimal precision and normalizing -0.0."""

    def _validate(value: float) -> float:
        if value == 0:
            return 0.0
        try:
            normalized = Decimal(str(value)).normalize()
        except InvalidOperation as exc:
            raise ValueError("Invalid numeric value.") from exc
        exponent = normalized.as_tuple().exponent
        if isinstance(exponent, int) and exponent < -max_places:
            raise ValueError(f"Value must have at most {max_places} decimal places.")
        return value

    return _validate


# ==========================================
# REUSABLE ANNOTATED FIELD TYPES
# ==========================================
PositiveId = Annotated[int, BeforeValidator(_reject_bool), Field(gt=0)]
SemesterNumber = Annotated[int, BeforeValidator(_reject_bool), Field(ge=1, le=2)]
TopicNumber = Annotated[int, BeforeValidator(_reject_bool), Field(ge=1, le=999)]
DifficultyLevel = Annotated[int, BeforeValidator(_reject_bool), Field(ge=1, le=5)]
DurationMinutes = Annotated[
    int,
    BeforeValidator(_reject_bool),
    Field(gt=0, le=MAX_EXAM_DURATION_MINUTES),
]

CourseName = Annotated[
    str,
    BeforeValidator(_normalize_single_line),
    Field(min_length=1, max_length=120),
]
AcademicYear = Annotated[
    str,
    BeforeValidator(_normalize_academic_year),
    Field(min_length=4, max_length=20),
]
LongTextNullable = Annotated[
    Optional[Annotated[str, Field(max_length=5000)]],
    BeforeValidator(_normalize_multiline_nullable),
]
ShortNotesNullable = Annotated[
    Optional[Annotated[str, Field(max_length=255)]],
    BeforeValidator(_normalize_multiline_nullable),
]

SubjectName = Annotated[
    str,
    BeforeValidator(_normalize_single_line),
    Field(min_length=1, max_length=120),
]
SubjectCodeNullable = Annotated[
    Optional[Annotated[str, Field(max_length=30)]],
    BeforeValidator(_normalize_subject_code),
]
TeacherNameNullable = Annotated[
    Optional[Annotated[str, Field(max_length=100)]],
    BeforeValidator(_normalize_single_line_nullable),
]
HexColor = Annotated[
    str,
    BeforeValidator(_normalize_hex_color),
    Field(pattern=r"^#[0-9A-F]{6}$"),
]

ExamName = Annotated[
    str,
    BeforeValidator(_normalize_single_line),
    Field(min_length=1, max_length=100),
]
TopicTitle = Annotated[
    str,
    BeforeValidator(_normalize_single_line),
    Field(min_length=1, max_length=160),
]

EctsCredits = Annotated[
    float,
    BeforeValidator(_reject_bool),
    Field(gt=0, le=60, allow_inf_nan=False),
    AfterValidator(_make_decimal_places_validator(2)),
]
WeeklyHoursTarget = Annotated[
    float,
    BeforeValidator(_reject_bool),
    Field(gt=0, le=168, allow_inf_nan=False),
    AfterValidator(_make_decimal_places_validator(2)),
]
TargetScore = Annotated[
    float,
    BeforeValidator(_reject_bool),
    Field(ge=0, le=10, allow_inf_nan=False),
    AfterValidator(_make_decimal_places_validator(2)),
]
PercentageWeight = Annotated[
    float,
    BeforeValidator(_reject_bool),
    Field(ge=0, le=100, allow_inf_nan=False),
    AfterValidator(_make_decimal_places_validator(2)),
]
PenaltyPerWrong = Annotated[
    float,
    BeforeValidator(_reject_bool),
    Field(ge=0, le=99.99, allow_inf_nan=False),
    AfterValidator(_make_decimal_places_validator(2)),
]
EstimatedHours = Annotated[
    float,
    BeforeValidator(_reject_bool),
    Field(gt=0, le=999, allow_inf_nan=False),
    AfterValidator(_make_decimal_places_validator(2)),
]


# ==========================================
# BASE MODEL POLICIES
# ==========================================
class AcademicInputModel(BaseModel):
    """Strict base configuration for request payloads."""

    model_config = ConfigDict(
        extra="forbid",
        use_enum_values=True,
    )


class AcademicPatchModel(AcademicInputModel):
    """Base model for partial updates (PATCH) guarding empty/null mutations."""

    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="after")
    def _validate_patch_payload(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("At least one field must be provided for a partial update.")
        for field_name in self.model_fields_set & self.NON_NULLABLE_FIELDS:
            if getattr(self, field_name) is None:
                raise ValueError(f"Field '{field_name}' cannot be null.")
        return self

    def to_update_dict(self) -> dict[str, Any]:
        """Returns only the fields explicitly sent by the client."""
        return self.model_dump(exclude_unset=True)


class AcademicResponseModel(BaseModel):
    """Immutable base configuration for API response DTOs."""

    model_config = ConfigDict(
        from_attributes=True,
        frozen=True,
        use_enum_values=True,
    )


# ==========================================
# COMMON / PAGINATION / GENERIC RESPONSES
# ==========================================
class PaginationParams(AcademicInputModel):
    """Reusable pagination parameters validated before hitting MySQL."""

    page: int = Field(default=1, ge=1, le=MAX_PAGINATION_PAGE)
    page_size: int = Field(
        default=DEFAULT_PAGINATION_SIZE,
        ge=1,
        le=MAX_PAGINATION_SIZE,
    )

    @property
    def limit(self) -> int:
        return self.page_size

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size


class PaginatedResponse(AcademicResponseModel, Generic[T]):
    """Standard paginated response envelope."""

    items: list[T]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
    total_pages: int = Field(ge=0)
    has_next: bool
    has_previous: bool

    @classmethod
    def build(
        cls,
        *,
        items: list[T],
        total: int,
        page: int,
        page_size: int,
    ) -> "PaginatedResponse[T]":
        safe_total = max(total, 0)
        total_pages = (
            (safe_total + page_size - 1) // page_size if safe_total > 0 else 0
        )
        return cls(
            items=items,
            total=safe_total,
            page=page,
            page_size=page_size,
            total_pages=total_pages,
            has_next=page < total_pages,
            has_previous=page > 1 and total_pages > 0,
        )


class DeleteResponse(AcademicResponseModel):
    """Standard deletion acknowledgement."""

    message: str
    deleted_id: int
    resource: Optional[str] = None


class ErrorResponse(AcademicResponseModel):
    """Standard error payload schema for OpenAPI documentation."""

    detail: str


# ==========================================
# COURSES
# ==========================================
class CourseBase(AcademicInputModel):
    name: CourseName
    academic_year: AcademicYear
    description: LongTextNullable = None
    is_active: bool = True


class CourseCreate(CourseBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "name": "1st Year B.Sc. in Artificial Intelligence Engineering (UNED)",
                "academic_year": "2026-2027",
                "description": "Core mathematics, programming, and foundations of AI.",
                "is_active": True,
            }
        }
    )


class CourseUpdate(CourseBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "name": "1st Year B.Sc. in Artificial Intelligence Engineering (UNED)",
                "academic_year": "2026-2027",
                "description": "Updated academic plan for the 2026-2027 year.",
                "is_active": True,
            }
        }
    )


class CoursePatch(AcademicPatchModel):
    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"name", "academic_year", "is_active"}
    )

    name: Optional[CourseName] = None
    academic_year: Optional[AcademicYear] = None
    description: LongTextNullable = None
    is_active: Optional[bool] = None

    model_config = ConfigDict(
        json_schema_extra={"example": {"is_active": False}}
    )


class CourseFilterParams(PaginationParams):
    search: Annotated[Optional[str], BeforeValidator(_normalize_single_line_nullable)] = None
    academic_year: Optional[AcademicYear] = None
    is_active: Optional[bool] = None
    sort_by: CourseSortField = CourseSortField.ID
    sort_order: SortOrder = SortOrder.ASC


class CourseResponse(AcademicResponseModel):
    id: int
    name: str
    academic_year: str
    description: Optional[str] = None
    is_active: bool
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class CourseSummaryResponse(CourseResponse):
    """Extended course DTO for summary/dashboard endpoints."""

    total_subjects: int = Field(default=0, ge=0)
    total_ects: float = Field(default=0.0, ge=0.0)
    total_exams: int = Field(default=0, ge=0)
    total_topics: int = Field(default=0, ge=0)


# ==========================================
# SUBJECTS
# ==========================================
class SubjectBase(AcademicInputModel):
    course_id: PositiveId
    name: SubjectName
    code: SubjectCodeNullable = None
    teacher_name: TeacherNameNullable = None
    semester: Optional[SemesterNumber] = None
    ects_credits: EctsCredits = 6.0
    color_hex: HexColor = "#3B82F6"


class SubjectCreate(SubjectBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "course_id": 1,
                "name": "Linear Algebra",
                "code": "71011012",
                "teacher_name": "Prof. Example",
                "semester": 1,
                "ects_credits": 6.0,
                "color_hex": "#3B82F6",
            }
        }
    )


class SubjectUpdate(SubjectBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "course_id": 1,
                "name": "Linear Algebra",
                "code": "71011012",
                "teacher_name": "Prof. Updated",
                "semester": 1,
                "ects_credits": 6.0,
                "color_hex": "#2563EB",
            }
        }
    )


class SubjectPatch(AcademicPatchModel):
    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"course_id", "name", "ects_credits", "color_hex"}
    )

    course_id: Optional[PositiveId] = None
    name: Optional[SubjectName] = None
    code: SubjectCodeNullable = None
    teacher_name: TeacherNameNullable = None
    semester: Optional[SemesterNumber] = None
    ects_credits: Optional[EctsCredits] = None
    color_hex: Optional[HexColor] = None

    model_config = ConfigDict(
        json_schema_extra={"example": {"color_hex": "#10B981", "semester": 2}}
    )


class SubjectFilterParams(PaginationParams):
    course_id: Optional[PositiveId] = None
    semester: Optional[SemesterNumber] = None
    search: Annotated[Optional[str], BeforeValidator(_normalize_single_line_nullable)] = None
    min_ects: Optional[EctsCredits] = None
    max_ects: Optional[EctsCredits] = None
    sort_by: SubjectSortField = SubjectSortField.ID
    sort_order: SortOrder = SortOrder.ASC

    @model_validator(mode="after")
    def _validate_ranges(self) -> Self:
        if (
            self.min_ects is not None
            and self.max_ects is not None
            and self.min_ects > self.max_ects
        ):
            raise ValueError("'min_ects' cannot be greater than 'max_ects'.")
        return self


class SubjectResponse(AcademicResponseModel):
    id: int
    course_id: int
    name: str
    code: Optional[str] = None
    teacher_name: Optional[str] = None
    semester: Optional[int] = None
    ects_credits: float
    color_hex: str


# ==========================================
# STUDY GOALS (1:1 per subject)
# ==========================================
class StudyGoalBase(AcademicInputModel):
    subject_id: PositiveId
    weekly_hours_target: WeeklyHoursTarget
    target_score: TargetScore = 7.0
    notes: ShortNotesNullable = None


class StudyGoalCreate(StudyGoalBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "subject_id": 1,
                "weekly_hours_target": 8.5,
                "target_score": 8.0,
                "notes": "Focus on problem sets and past exams.",
            }
        }
    )


class StudyGoalUpdate(StudyGoalBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "subject_id": 1,
                "weekly_hours_target": 10.0,
                "target_score": 8.5,
                "notes": "Increase weekly hours before January finals.",
            }
        }
    )


class StudyGoalPatch(AcademicPatchModel):
    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"subject_id", "weekly_hours_target", "target_score"}
    )

    subject_id: Optional[PositiveId] = None
    weekly_hours_target: Optional[WeeklyHoursTarget] = None
    target_score: Optional[TargetScore] = None
    notes: ShortNotesNullable = None

    model_config = ConfigDict(
        json_schema_extra={"example": {"weekly_hours_target": 9.0}}
    )


class StudyGoalFilterParams(PaginationParams):
    subject_id: Optional[PositiveId] = None
    min_weekly_hours: Optional[WeeklyHoursTarget] = None
    max_weekly_hours: Optional[WeeklyHoursTarget] = None
    min_target_score: Optional[TargetScore] = None
    max_target_score: Optional[TargetScore] = None
    sort_by: StudyGoalSortField = StudyGoalSortField.SUBJECT_ID
    sort_order: SortOrder = SortOrder.ASC

    @model_validator(mode="after")
    def _validate_ranges(self) -> Self:
        if (
            self.min_weekly_hours is not None
            and self.max_weekly_hours is not None
            and self.min_weekly_hours > self.max_weekly_hours
        ):
            raise ValueError(
                "'min_weekly_hours' cannot be greater than 'max_weekly_hours'."
            )
        if (
            self.min_target_score is not None
            and self.max_target_score is not None
            and self.min_target_score > self.max_target_score
        ):
            raise ValueError(
                "'min_target_score' cannot be greater than 'max_target_score'."
            )
        return self


class StudyGoalResponse(AcademicResponseModel):
    id: int
    subject_id: int
    weekly_hours_target: float
    target_score: float
    notes: Optional[str] = None


class SubjectDetailResponse(SubjectResponse):
    """Subject enriched with its 1:1 study goal and aggregated progress."""

    study_goal: Optional[StudyGoalResponse] = None
    exams_count: int = Field(default=0, ge=0)
    upcoming_exams_count: int = Field(default=0, ge=0)
    topics_count: int = Field(default=0, ge=0)
    mastered_topics_count: int = Field(default=0, ge=0)

    @computed_field
    @property
    def completion_rate_percent(self) -> float:
        if self.topics_count == 0:
            return 0.0
        return round((self.mastered_topics_count / self.topics_count) * 100.0, 2)


# ==========================================
# EXAMS
# ==========================================
class ExamBase(AcademicInputModel):
    subject_id: PositiveId
    name: ExamName
    exam_type: ExamType = Field(default=ExamType.FINAL, validate_default=True)
    exam_date: date
    duration_minutes: DurationMinutes = 120
    grade_weight: PercentageWeight = 100.0
    penalty_per_wrong: PenaltyPerWrong = 0.0
    notes: ShortNotesNullable = None


class ExamCreate(ExamBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "subject_id": 1,
                "name": "January Final Exam",
                "exam_type": "final",
                "exam_date": "2027-01-28",
                "duration_minutes": 120,
                "grade_weight": 80.0,
                "penalty_per_wrong": 0.25,
                "notes": "No calculator allowed.",
            }
        }
    )


class ExamUpdate(ExamBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "subject_id": 1,
                "name": "January Final Exam",
                "exam_type": "final",
                "exam_date": "2027-01-29",
                "duration_minutes": 120,
                "grade_weight": 80.0,
                "penalty_per_wrong": 0.25,
                "notes": "Updated date.",
            }
        }
    )


class ExamPatch(AcademicPatchModel):
    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "subject_id",
            "name",
            "exam_type",
            "exam_date",
            "duration_minutes",
            "grade_weight",
            "penalty_per_wrong",
        }
    )

    subject_id: Optional[PositiveId] = None
    name: Optional[ExamName] = None
    exam_type: Optional[ExamType] = None
    exam_date: Optional[date] = None
    duration_minutes: Optional[DurationMinutes] = None
    grade_weight: Optional[PercentageWeight] = None
    penalty_per_wrong: Optional[PenaltyPerWrong] = None
    notes: ShortNotesNullable = None

    model_config = ConfigDict(
        json_schema_extra={"example": {"exam_date": "2027-02-02"}}
    )


class ExamFilterParams(PaginationParams):
    subject_id: Optional[PositiveId] = None
    exam_type: Optional[ExamType] = None
    exam_date_from: Optional[date] = None
    exam_date_to: Optional[date] = None
    upcoming_only: Optional[bool] = None
    min_grade_weight: Optional[PercentageWeight] = None
    max_grade_weight: Optional[PercentageWeight] = None
    search: Annotated[Optional[str], BeforeValidator(_normalize_single_line_nullable)] = None
    sort_by: ExamSortField = ExamSortField.EXAM_DATE
    sort_order: SortOrder = SortOrder.ASC

    @model_validator(mode="after")
    def _validate_ranges(self) -> Self:
        if (
            self.exam_date_from is not None
            and self.exam_date_to is not None
            and self.exam_date_from > self.exam_date_to
        ):
            raise ValueError("'exam_date_from' cannot be after 'exam_date_to'.")
        if (
            self.min_grade_weight is not None
            and self.max_grade_weight is not None
            and self.min_grade_weight > self.max_grade_weight
        ):
            raise ValueError(
                "'min_grade_weight' cannot be greater than 'max_grade_weight'."
            )
        return self


class ExamResponse(AcademicResponseModel):
    id: int
    subject_id: int
    name: str
    exam_type: ExamType
    exam_date: date
    duration_minutes: int
    grade_weight: float
    penalty_per_wrong: float
    notes: Optional[str] = None

    @computed_field
    @property
    def days_until_exam(self) -> int:
        # Uses server local date (e.g., Europe/Madrid on local deployment).
        return (self.exam_date - date.today()).days

    @computed_field
    @property
    def is_upcoming(self) -> bool:
        return self.exam_date >= date.today()


# ==========================================
# TOPICS
# ==========================================
class TopicContentBase(AcademicInputModel):
    """Topic fields independent of the parent exam_id (reused in bulk create)."""

    topic_number: TopicNumber
    title: TopicTitle
    description: LongTextNullable = None
    difficulty: DifficultyLevel = 3
    exam_weight: PercentageWeight = 10.0
    estimated_hours: Optional[EstimatedHours] = None
    status: TopicStatus = Field(default=TopicStatus.PENDING, validate_default=True)


class TopicBase(TopicContentBase):
    exam_id: PositiveId


class TopicCreate(TopicBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "exam_id": 1,
                "topic_number": 4,
                "title": "Eigenvalues and Diagonalization",
                "description": "Characteristic polynomial, eigenvectors, and spectral theorem.",
                "difficulty": 4,
                "exam_weight": 25.0,
                "estimated_hours": 6.5,
                "status": "pending",
            }
        }
    )


class TopicUpdate(TopicBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "exam_id": 1,
                "topic_number": 4,
                "title": "Eigenvalues and Diagonalization",
                "description": "Reviewed theorems and completed past exam problems.",
                "difficulty": 4,
                "exam_weight": 25.0,
                "estimated_hours": 6.5,
                "status": "in_progress",
            }
        }
    )


class TopicPatch(AcademicPatchModel):
    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"exam_id", "topic_number", "title", "difficulty", "exam_weight", "status"}
    )

    exam_id: Optional[PositiveId] = None
    topic_number: Optional[TopicNumber] = None
    title: Optional[TopicTitle] = None
    description: LongTextNullable = None
    difficulty: Optional[DifficultyLevel] = None
    exam_weight: Optional[PercentageWeight] = None
    estimated_hours: Optional[EstimatedHours] = None
    status: Optional[TopicStatus] = None

    model_config = ConfigDict(
        json_schema_extra={"example": {"status": "mastered"}}
    )


class TopicStatusUpdate(AcademicInputModel):
    """Lightweight payload for quick status toggles from the UI."""

    status: TopicStatus = Field(validate_default=True)

    model_config = ConfigDict(
        json_schema_extra={"example": {"status": "in_progress"}}
    )


class TopicBulkCreateRequest(AcademicInputModel):
    """Batch creation payload for importing multiple topics into one exam."""

    exam_id: PositiveId
    topics: list[TopicContentBase] = Field(min_length=1, max_length=MAX_BULK_TOPICS)

    @model_validator(mode="after")
    def _validate_unique_topic_numbers(self) -> Self:
        seen_numbers: set[int] = set()
        for item in self.topics:
            if item.topic_number in seen_numbers:
                raise ValueError(
                    f"Duplicate topic_number '{item.topic_number}' in bulk topic payload."
                )
            seen_numbers.add(item.topic_number)
        return self


class TopicReorderItem(AcademicInputModel):
    topic_id: PositiveId
    topic_number: TopicNumber


class TopicReorderRequest(AcademicInputModel):
    """Atomic reordering payload mapping existing topic IDs to new numbers."""

    items: list[TopicReorderItem] = Field(min_length=1, max_length=MAX_REORDER_TOPICS)

    @model_validator(mode="after")
    def _validate_unique_mappings(self) -> Self:
        seen_ids: set[int] = set()
        seen_numbers: set[int] = set()
        for item in self.items:
            if item.topic_id in seen_ids:
                raise ValueError(f"Duplicate topic_id '{item.topic_id}' in reorder payload.")
            if item.topic_number in seen_numbers:
                raise ValueError(
                    f"Duplicate topic_number '{item.topic_number}' in reorder payload."
                )
            seen_ids.add(item.topic_id)
            seen_numbers.add(item.topic_number)
        return self


class TopicFilterParams(PaginationParams):
    exam_id: Optional[PositiveId] = None
    status: Optional[TopicStatus] = None
    min_difficulty: Optional[DifficultyLevel] = None
    max_difficulty: Optional[DifficultyLevel] = None
    min_weight: Optional[PercentageWeight] = None
    max_weight: Optional[PercentageWeight] = None
    search: Annotated[Optional[str], BeforeValidator(_normalize_single_line_nullable)] = None
    sort_by: TopicSortField = TopicSortField.TOPIC_NUMBER
    sort_order: SortOrder = SortOrder.ASC

    @model_validator(mode="after")
    def _validate_ranges(self) -> Self:
        if (
            self.min_difficulty is not None
            and self.max_difficulty is not None
            and self.min_difficulty > self.max_difficulty
        ):
            raise ValueError("'min_difficulty' cannot be greater than 'max_difficulty'.")
        if (
            self.min_weight is not None
            and self.max_weight is not None
            and self.min_weight > self.max_weight
        ):
            raise ValueError("'min_weight' cannot be greater than 'max_weight'.")
        return self


class TopicResponse(AcademicResponseModel):
    id: int
    exam_id: int
    topic_number: int
    title: str
    description: Optional[str] = None
    difficulty: int
    exam_weight: float
    estimated_hours: Optional[float] = None
    status: TopicStatus

    @computed_field
    @property
    def difficulty_label(self) -> str:
        return DIFFICULTY_LABELS.get(self.difficulty, "unknown")


class ExamWeightSummary(AcademicResponseModel):
    """Diagnostic summary checking whether an exam's topic weights total 100%."""

    exam_id: int
    total_topics: int = Field(ge=0)
    total_exam_weight: float = Field(ge=0.0)

    @computed_field
    @property
    def remaining_weight(self) -> float:
        return round(100.0 - self.total_exam_weight, 2)

    @computed_field
    @property
    def is_balanced(self) -> bool:
        return (
            self.total_topics > 0
            and abs(self.total_exam_weight - 100.0) <= WEIGHT_BALANCE_TOLERANCE
        )

    @computed_field
    @property
    def over_allocated(self) -> bool:
        return self.total_exam_weight > (100.0 + WEIGHT_BALANCE_TOLERANCE)


class ExamDetailResponse(ExamResponse):
    """Exam enriched with its ordered topics and live progress breakdown."""

    topics: list[TopicResponse] = Field(default_factory=list)

    @computed_field
    @property
    def total_topics(self) -> int:
        return len(self.topics)

    @computed_field
    @property
    def total_topic_weight(self) -> float:
        return round(sum(topic.exam_weight for topic in self.topics), 2)

    @computed_field
    @property
    def is_weight_balanced(self) -> bool:
        return (
            bool(self.topics)
            and abs(self.total_topic_weight - 100.0) <= WEIGHT_BALANCE_TOLERANCE
        )

    @computed_field
    @property
    def total_estimated_hours(self) -> Optional[float]:
        hours = [
            topic.estimated_hours
            for topic in self.topics
            if topic.estimated_hours is not None
        ]
        return round(sum(hours), 2) if hours else None

    @computed_field
    @property
    def pending_count(self) -> int:
        return sum(1 for topic in self.topics if topic.status == TopicStatus.PENDING)

    @computed_field
    @property
    def in_progress_count(self) -> int:
        return sum(1 for topic in self.topics if topic.status == TopicStatus.IN_PROGRESS)

    @computed_field
    @property
    def mastered_count(self) -> int:
        return sum(1 for topic in self.topics if topic.status == TopicStatus.MASTERED)

    @computed_field
    @property
    def completion_rate_percent(self) -> float:
        if not self.topics:
            return 0.0
        return round((self.mastered_count / len(self.topics)) * 100.0, 2)


# ==========================================
# SELF-TEST (python -m app.models.academic)
# ==========================================
if __name__ == "__main__":
    from datetime import timedelta
    from pydantic import ValidationError

    def _expect_validation_error(label: str, fn) -> None:
        try:
            fn()
        except ValidationError:
            return
        raise AssertionError(f"Expected ValidationError for: {label}")

    # 1. Course normalization & strict extra policy
    assert CourseCreate.model_config.get("extra") == "forbid"
    course = CourseCreate(
        name="  1st Year   AI  ",
        academic_year="2026/27",
        description="   ",
    )
    assert course.name == "1st Year AI"
    assert course.academic_year == "2026-2027"
    assert course.description is None
    _expect_validation_error(
        "extra field on CourseCreate",
        lambda: CourseCreate(name="X", academic_year="2026-2027", unknown=1),  # type: ignore[call-arg]
    )
    _expect_validation_error(
        "invalid academic year gap",
        lambda: CourseCreate(name="X", academic_year="2026-2028"),
    )

    # 2. CoursePatch null & empty guards
    course_patch = CoursePatch.model_validate({"is_active": False, "description": "  "})
    assert course_patch.to_update_dict() == {"is_active": False, "description": None}
    _expect_validation_error("empty CoursePatch", lambda: CoursePatch.model_validate({}))
    _expect_validation_error(
        "explicit null on CoursePatch.name",
        lambda: CoursePatch.model_validate({"name": None}),
    )

    # 3. Subject normalizers & numeric guards
    subject = SubjectCreate(
        course_id=1,
        name="  Linear  Algebra ",
        code="  ai-101 ",
        ects_credits=Decimal("6.00"),  # type: ignore[arg-type]
        color_hex="#3bf",
    )
    assert subject.name == "Linear Algebra"
    assert subject.code == "AI-101"
    assert subject.ects_credits == 6.0
    assert subject.color_hex == "#33BBFF"
    _expect_validation_error(
        "bool as ects_credits",
        lambda: SubjectCreate(course_id=1, name="Algebra", ects_credits=True),  # type: ignore[arg-type]
    )
    _expect_validation_error(
        "too many decimal places",
        lambda: SubjectCreate(course_id=1, name="Algebra", ects_credits=6.123),
    )
    assert SubjectPatch.model_validate({"semester": None}).to_update_dict() == {
        "semester": None
    }
    _expect_validation_error(
        "explicit null on SubjectPatch.name",
        lambda: SubjectPatch.model_validate({"name": None}),
    )

    # 4. Study goal bounds
    _expect_validation_error(
        "weekly hours > 168",
        lambda: StudyGoalCreate(subject_id=1, weekly_hours_target=169),
    )
    _expect_validation_error(
        "target score > 10",
        lambda: StudyGoalCreate(subject_id=1, weekly_hours_target=5, target_score=10.5),
    )

    # 5. Exam enum values, computed fields & filter ranges
    exam = ExamCreate(subject_id=1, name="Midterm", exam_date=date.today() + timedelta(days=10))
    assert exam.exam_type == "final"
    exam_res = ExamResponse(
        id=1,
        subject_id=1,
        name="Midterm",
        exam_type=ExamType.MIDTERM,
        exam_date=date.today() + timedelta(days=10),
        duration_minutes=120,
        grade_weight=40.0,
        penalty_per_wrong=0.25,
    )
    assert exam_res.days_until_exam == 10
    assert exam_res.is_upcoming is True
    _expect_validation_error(
        "inverted exam date range",
        lambda: ExamFilterParams(
            exam_date_from=date(2027, 2, 10),
            exam_date_to=date(2027, 1, 10),
        ),
    )

    # 6. Topic bulk, reorder & detail rollups
    _expect_validation_error(
        "duplicate topic_number in bulk",
        lambda: TopicBulkCreateRequest(
            exam_id=1,
            topics=[
                TopicContentBase(topic_number=1, title="A"),
                TopicContentBase(topic_number=1, title="B"),
            ],
        ),
    )
    _expect_validation_error(
        "duplicate topic_id in reorder",
        lambda: TopicReorderRequest(
            items=[
                TopicReorderItem(topic_id=1, topic_number=1),
                TopicReorderItem(topic_id=1, topic_number=2),
            ]
        ),
    )
    t1 = TopicResponse(
        id=1, exam_id=1, topic_number=1, title="Vectors",
        difficulty=2, exam_weight=50.0, estimated_hours=4.0, status=TopicStatus.MASTERED,
    )
    t2 = TopicResponse(
        id=2, exam_id=1, topic_number=2, title="Matrices",
        difficulty=4, exam_weight=50.0, estimated_hours=6.0, status=TopicStatus.PENDING,
    )
    assert t1.difficulty_label == "easy"
    detail = ExamDetailResponse(**exam_res.model_dump(exclude={"days_until_exam", "is_upcoming"}), topics=[t1, t2])
    assert detail.total_topic_weight == 100.0
    assert detail.is_weight_balanced is True
    assert detail.total_estimated_hours == 10.0
    assert detail.completion_rate_percent == 50.0

    # 7. Pagination envelope & JSON schema export
    page = PaginatedResponse[CourseResponse].build(items=[], total=21, page=2, page_size=20)
    assert page.total_pages == 2
    assert page.has_next is False
    assert page.has_previous is True
    assert "properties" in CourseCreate.model_json_schema()

    print("All academic model self-tests passed.")