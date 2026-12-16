"""Shared data contracts for inspection jobs, pipeline stages, and exports."""
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Ref = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
PageNumber = Annotated[int, Field(ge=1)]
Coordinate = Annotated[float, Field(ge=0, le=1)]
JobStatus = Literal["queued", "processing", "needs_review", "completed", "failed"]
FieldKind = Literal["decimal", "identifier", "status", "text"]
ExportFormat = Literal["xlsx", "google_sheets"]


class Stage(str, Enum):
    CLASSIFY = "classify"
    EXTRACT_TEXT = "extract_text"
    PREPROCESS = "preprocess"
    OCR = "ocr"
    MAP_FIELDS = "map_fields"
    VERIFY_VISION = "verify_vision"
    DECIDE = "decide"
    FALLBACK = "fallback"
    REVIEW = "review"
    VALIDATE_RULES = "validate_rules"
    EXPORT = "export"


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class TemplateSelection(Contract):
    template_id: Ref
    revision: Ref
    workbook_ref: Ref | None = None
    profile_ref: Ref | None = None


class BoundingBox(Contract):
    """Normalized box on the original displayed page, with top-left origin."""

    x0: Coordinate
    y0: Coordinate
    x1: Coordinate
    y1: Coordinate

    @model_validator(mode="after")
    def check_area(self):
        if self.x1 <= self.x0 or self.y1 <= self.y0:
            raise ValueError("Bounding box must have positive width and height")
        return self


RoutingEvidence = Literal[
    "visible_text", "hidden_text", "unusable_text", "embedded_image", "vector_marks",
    "raster_image", "no_usable_evidence",
]


class PageRegion(Contract):
    evidence: list[RoutingEvidence] = Field(default_factory=list)
    region_id: Ref
    route: Literal["native_text", "ocr"]
    box: BoundingBox


class PagePlan(Contract):
    # Earlier job snapshots lack geometry. Newly classified pages always record it.
    width: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    height: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    unit: Literal["pt", "px"] | None = None
    page_number: PageNumber
    kind: Literal["native_text", "raster", "outlined", "mixed", "unknown"]
    regions: list[PageRegion] = Field(default_factory=list)


class ImageCrop(Contract):
    kind: Literal["ocr_region", "native_fallback", "template_cell"]
    source_box: BoundingBox
    processed_box: BoundingBox | None = None
    original_ref: Ref
    processed_ref: Ref | None = None
    region_id: Ref | None = None
    field_id: Ref | None = None


class PageImages(Contract):
    original_ref: Ref
    processed_ref: Ref | None = None
    alignment: Literal["aligned", "unreliable", "not_attempted"]
    transform_ref: Ref | None = None
    alignment_reason: str | None = None
    crops: list[ImageCrop] = Field(default_factory=list)
    unresolved_fields: dict[Ref, str] = Field(default_factory=dict)


class Evidence(Contract):
    page_number: PageNumber
    box: BoundingBox
    crop_ref: Ref | None = None
    region_id: Ref | None = None


class NativeExtraction(Contract):
    pages_processed: list[PageNumber]
    ocr_fallbacks: list[Evidence] = Field(default_factory=list)


class Candidate(Contract):
    raw_text: str
    source: Literal["native_text", "ocr"]
    confidence: Annotated[float, Field(ge=0, le=1)] | None = None
    evidence: Evidence
    kind: Literal["token", "field_value", "table_cell"] | None = None
    label: str | None = None
    token_ids: list[Ref] = Field(default_factory=list)
    label_token_ids: list[Ref] = Field(default_factory=list)
    table_id: Ref | None = None
    row_index: Annotated[int, Field(ge=0)] | None = None
    column_index: Annotated[int, Field(ge=0)] | None = None


class MappedField(Contract):
    field_kind: FieldKind
    item_id: Ref | None = None
    drawing_number: Ref | None = None
    sample_index: Annotated[int, Field(ge=1)] | None = None
    required: bool
    worksheet: Ref | None = None
    cell: Ref | None = None
    candidate_id: Ref | None = None
    evidence: Evidence | None = None
    mapping_status: Literal["mapped", "ambiguous", "missing"]
    reason: str | None = None

    @model_validator(mode="after")
    def check_destination(self):
        if self.mapping_status == "mapped" and (self.worksheet is None or self.cell is None):
            raise ValueError("Mapped fields require a worksheet and destination cell")
        return self


class VisionReading(Contract):
    provider: Ref
    model: Ref
    state: Literal["read", "blank", "unclear"]
    raw_text: str | None = None
    crop_ref: Ref

    @model_validator(mode="after")
    def check_reading(self):
        if self.state == "read":
            if self.raw_text is None or not self.raw_text.strip():
                raise ValueError("A successful reading requires text")
        elif self.raw_text is not None:
            raise ValueError("Blank and unclear readings must use null text")
        return self


class Verification(Contract):
    status: Literal["verified", "verified_blank", "needs_review"]
    value: str | None = None
    reason: Ref

    @model_validator(mode="after")
    def check_value(self):
        if self.status == "verified":
            if self.value is None or not self.value.strip():
                raise ValueError("A verified reading requires a value")
        elif self.value is not None:
            raise ValueError("Non-verified readings must use null value")
        return self


class ReviewDecision(Contract):
    status: Literal["confirmed", "corrected", "confirmed_blank", "unresolved"]
    value: str | None = None
    reviewer_id: Ref
    decided_at: datetime
    reason: Ref

    @model_validator(mode="after")
    def check_value(self):
        if self.decided_at.utcoffset() is None:
            raise ValueError("Review timestamp requires a timezone")
        if self.status in {"confirmed", "corrected"}:
            if self.value is None or not self.value.strip():
                raise ValueError("A confirmed or corrected reading requires a value")
        elif self.value is not None:
            raise ValueError("Blank and unresolved decisions must use null value")
        return self


class RuleResult(Contract):
    status: Literal["in_tolerance", "out_of_tolerance", "incomplete", "not_applicable"]
    unit: str | None = None
    lower_limit: Decimal | None = None
    upper_limit: Decimal | None = None
    reason: Ref

    @model_validator(mode="after")
    def check_limits(self):
        if self.lower_limit is not None and self.upper_limit is not None and self.lower_limit > self.upper_limit:
            raise ValueError("Lower limit must not exceed upper limit")
        return self


class ExportArtifact(Contract):
    format: ExportFormat
    report_ref: Ref
    audit_ref: Ref
    is_partial: bool = False


class StageIssue(Contract):
    stage: Stage
    code: Ref
    message: Ref
    field_id: Ref | None = None
    retryable: bool = False


class WorkflowContext(Contract):
    """Versioned job data passed explicitly between workflow stages."""

    schema_version: Literal[1] = 1
    revision: Annotated[int, Field(ge=0)] = 0
    job_id: UUID
    status: JobStatus = "queued"
    active_stage: Stage | None = None
    part_number: Ref | None = None
    source_ref: Ref
    template: TemplateSelection
    requested_exports: list[ExportFormat] = Field(default_factory=lambda: ["xlsx"])

    pages: dict[PageNumber, PagePlan] = Field(default_factory=dict)
    images: dict[PageNumber, PageImages] = Field(default_factory=dict)
    raw_ocr_refs: dict[PageNumber, list[Ref]] = Field(default_factory=dict)
    native_extraction: NativeExtraction | None = None
    candidates: dict[Ref, Candidate] = Field(default_factory=dict)
    fields: dict[Ref, MappedField] = Field(default_factory=dict)
    vision_readings: dict[Ref, VisionReading] = Field(default_factory=dict)
    verification: dict[Ref, Verification] = Field(default_factory=dict)
    fallback_readings: dict[Ref, VisionReading] = Field(default_factory=dict)
    review_decisions: dict[Ref, ReviewDecision] = Field(default_factory=dict)
    rule_results: dict[Ref, RuleResult] = Field(default_factory=dict)
    exports: dict[ExportFormat, ExportArtifact] = Field(default_factory=dict)
    issues: list[StageIssue] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_links(self):
        for key, page in self.pages.items():
            if key != page.page_number:
                raise ValueError(f"Page key {key} differs from its page number")
        for field_id, field in self.fields.items():
            if field.candidate_id is not None and field.candidate_id not in self.candidates:
                raise ValueError(f"Field {field_id} points to an unknown candidate")
        for records in (
            self.vision_readings, self.verification, self.fallback_readings,
            self.review_decisions, self.rule_results,
        ):
            if records.keys() - self.fields.keys():
                raise ValueError("Field results must refer to IDs in fields")
        if any(key != artifact.format for key, artifact in self.exports.items()):
            raise ValueError("Export keys must match their artifact formats")
        return self
