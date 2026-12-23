"""
Pydantic v2 domain models for study materials (`study_materials`) and AI summaries/notes.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, ClassVar, Optional, Self

from pydantic import (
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


class MaterialType(StrEnum):
    PDF = "pdf"
    SLIDES = "slides"
    NOTES = "notes"
    LINK = "link"
    VIDEO = "video"
    CODE = "code"
    OTHER = "other"


class StudyMaterialSortField(StrEnum):
    ID = "id"
    SUBJECT_ID = "subject_id"
    TOPIC_ID = "topic_id"
    TITLE = "title"
    MATERIAL_TYPE = "material_type"
    FILE_SIZE_BYTES = "file_size_bytes"
    CREATED_AT = "created_at"


MaterialTitle = Annotated[
    str,
    BeforeValidator(_normalize_single_line),
    Field(min_length=1, max_length=180),
]
MaterialUrlNullable = Annotated[
    Optional[Annotated[str, Field(max_length=500)]],
    BeforeValidator(
        lambda v: None
        if v is None
        else (_normalize_single_line(v) or None)
    ),
]
FileSizeBytesNullable = Annotated[
    Optional[Annotated[int, BeforeValidator(_reject_bool), Field(ge=0, le=5_000_000_000)]],
    BeforeValidator(lambda v: None if v is None else v),
]


class StudyMaterialBase(AcademicInputModel):
    subject_id: PositiveId
    topic_id: Optional[PositiveId] = None
    title: MaterialTitle
    material_type: MaterialType = Field(default=MaterialType.NOTES, validate_default=True)
    source_url: MaterialUrlNullable = None
    file_size_bytes: FileSizeBytesNullable = None
    summary_text: LongTextNullable = None
    notes: ShortNotesNullable = None

    @model_validator(mode="after")
    def _validate_source_for_type(self) -> Self:
        if self.material_type == MaterialType.LINK and not self.source_url:
            raise ValueError("'source_url' is required when 'material_type' is 'link'.")
        return self


class StudyMaterialCreate(StudyMaterialBase):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "subject_id": 1,
                "topic_id": 1,
                "title": "Tema 1 - Espacios vectoriales (apuntes)",
                "material_type": "notes",
                "summary_text": "Definición de base, dimensión y cambio de base.",
            }
        }
    )


class StudyMaterialUpdate(StudyMaterialBase):
    pass


class StudyMaterialPatch(AcademicPatchModel):
    NON_NULLABLE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"subject_id", "title", "material_type"}
    )

    subject_id: Optional[PositiveId] = None
    topic_id: Optional[PositiveId] = None
    title: Optional[MaterialTitle] = None
    material_type: Optional[MaterialType] = None
    source_url: MaterialUrlNullable = None
    file_size_bytes: FileSizeBytesNullable = None
    summary_text: LongTextNullable = None
    notes: ShortNotesNullable = None


class StudyMaterialFilterParams(PaginationParams):
    subject_id: Optional[PositiveId] = None
    topic_id: Optional[PositiveId] = None
    material_type: Optional[MaterialType] = None
    has_summary: Optional[bool] = None
    min_size_bytes: Optional[int] = Field(default=None, ge=0)
    max_size_bytes: Optional[int] = Field(default=None, ge=0)
    search: Optional[str] = Field(default=None, max_length=180)
    sort_by: StudyMaterialSortField = StudyMaterialSortField.CREATED_AT
    sort_order: SortOrder = SortOrder.DESC

    @model_validator(mode="after")
    def _validate_size_range(self) -> Self:
        if (
            self.min_size_bytes is not None
            and self.max_size_bytes is not None
            and self.min_size_bytes > self.max_size_bytes
        ):
            raise ValueError("'min_size_bytes' cannot be greater than 'max_size_bytes'.")
        return self


class StudyMaterialResponse(AcademicResponseModel):
    id: int
    subject_id: int
    topic_id: Optional[int] = None
    title: str
    material_type: MaterialType
    source_url: Optional[str] = None
    file_size_bytes: Optional[int] = None
    summary_text: Optional[str] = None
    notes: Optional[str] = None
    created_at: Optional[datetime] = None

    @computed_field
    @property
    def has_summary(self) -> bool:
        return bool(self.summary_text and self.summary_text.strip())

    @computed_field
    @property
    def file_size_mb(self) -> Optional[float]:
        if self.file_size_bytes is None:
            return None
        return round(self.file_size_bytes / (1024 * 1024), 2)


if __name__ == "__main__":
    from pydantic import ValidationError

    m = StudyMaterialCreate(
        subject_id=1,
        title="  Apuntes   Álgebra  ",
        material_type=MaterialType.NOTES,
        summary_text="  Resumen corto  ",
    )
    assert m.title == "Apuntes Álgebra"
    assert m.summary_text == "Resumen corto"

    try:
        StudyMaterialCreate(subject_id=1, title="Enlace roto", material_type=MaterialType.LINK)
    except ValidationError:
        pass
    else:
        raise AssertionError("Expected ValidationError for link without source_url")

    resp = StudyMaterialResponse(
        id=1,
        subject_id=1,
        title="PDF",
        material_type=MaterialType.PDF,
        file_size_bytes=2 * 1024 * 1024,
        summary_text="Listo",
    )
    assert resp.has_summary is True
    assert resp.file_size_mb == 2.0

    print("All materials model self-tests passed.")
