"""Pydantic schemas for Dataset resources, Profiler output, Health Engine, and Recommendation Engine."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.schemas.recommendation import LatestBenchmarkSummary


class DatasetResponse(BaseModel):
    """Schema representing an uploaded/registered Dataset."""

    id: uuid.UUID
    name: str
    description: str | None = None
    original_filename: str | None = None
    file_size_bytes: int | None = None
    row_count: int | None = None
    column_count: int | None = None
    status: str
    version: str = "v1"
    content_hash: str | None = None
    file_format: str = "csv"
    organisation_id: uuid.UUID
    user_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class DatasetListResponse(BaseModel):
    """Paginated list of datasets belonging to organisation/user."""

    total: int = Field(..., description="Total count of matching datasets")
    skip: int = Field(0, description="Offset index of returned page")
    limit: int = Field(50, description="Maximum items requested per page")
    datasets: list[DatasetResponse] = Field(default_factory=list, description="Page of dataset items")

    model_config = {"from_attributes": True}


class DatasetUploadResponse(BaseModel):
    """Structured response returned by POST /api/v1/datasets/upload."""

    dataset_id: uuid.UUID
    filename: str
    size_bytes: int
    uploaded_at: datetime
    status: str = "uploaded"
    version: str = "v1"
    content_hash: str | None = None
    file_format: str = "csv"
    row_count: int | None = None
    column_count: int | None = None
    columns: list[str] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class NumericStatistics(BaseModel):
    """Statistical summary for numeric columns."""

    mean: float | None = None
    median: float | None = None
    std: float | None = None
    min: float | None = None
    max: float | None = None
    variance: float | None = None


class CategoricalStatistics(BaseModel):
    """Statistical summary for categorical, boolean, text, or identifier columns."""

    cardinality: int = 0
    most_frequent_value: str | None = None
    frequency_count: int | None = None
    sample_values: list[str] = Field(default_factory=list)


class ColumnProfile(BaseModel):
    """Detailed profile for an individual dataset column."""

    name: str
    type: str  # numeric | categorical | boolean | datetime | text | identifier
    detailed_type: str | None = None  # continuous_numeric | discrete_integer | high_cardinality_categorical | low_cardinality_categorical | datetime | text | identifier | boolean | constant
    nullable: bool
    missing: int
    missing_percentage: float
    unique: int
    duplicate_count: int
    statistics: dict[str, Any] = Field(default_factory=dict)


class DataLeakageFinding(BaseModel):
    """Details of a potential target leakage anomaly."""

    feature: str
    target: str
    correlation: float
    severity: str = "critical"  # "critical" (>= 0.98) | "high" (>= 0.90)
    recommendation: str


class MulticollinearityFinding(BaseModel):
    """Details of two strongly collinear features."""

    feature_a: str
    feature_b: str
    correlation: float
    recommendation: str


class DataGovernanceReport(BaseModel):
    """Enterprise governance, leakage detection, and imputation strategy report."""

    has_leakage: bool = False
    leaked_features: list[DataLeakageFinding] = Field(default_factory=list)
    multicollinear_pairs: list[MulticollinearityFinding] = Field(default_factory=list)
    constant_columns: list[str] = Field(default_factory=list)
    identifier_columns: list[str] = Field(default_factory=list)
    imputation_strategies: dict[str, str] = Field(default_factory=dict)


class DatasetProfileResponse(BaseModel):
    """Structured profile response returned by GET /api/v1/datasets/{dataset_id}/profile."""

    dataset_id: str
    filename: str
    row_count: int
    column_count: int
    file_format: str = "csv"
    engine: str = "duckdb"
    version: str = "v1"
    content_hash: str | None = None
    memory_usage_bytes: int
    duplicate_rows: int
    duplicate_columns: int
    empty_columns: int
    total_missing_values: int
    columns: list[ColumnProfile] = Field(default_factory=list)
    governance: DataGovernanceReport = Field(default_factory=DataGovernanceReport)

    model_config = {"from_attributes": True}


class HealthIssue(BaseModel):
    """Individual dataset quality issue item with severity level."""

    severity: str  # "info" | "warning" | "high" | "critical"
    message: str
    column_name: str | None = None


class DatasetHealthResponse(BaseModel):
    """Structured health report response returned by GET /api/v1/datasets/{dataset_id}/health."""

    dataset_id: str
    filename: str
    health_score: int
    grade: str  # "Excellent" | "Good" | "Fair" | "Poor" | "Critical"
    summary: str
    warnings: list[str] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)
    issues: list[HealthIssue] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class TargetSuggestion(BaseModel):
    """Candidate target column suggestion with confidence and reasoning."""

    column_name: str
    confidence: str  # "High" | "Medium" | "Low"
    suggested_task: str  # "Classification" | "Regression"
    reasoning: str


class FeatureRecommendation(BaseModel):
    """Specific action recommendation for an individual dataset feature."""

    column_name: str
    recommended_action: str  # "keep" | "drop" | "encode" | "scale" | "impute"
    reasoning: str


class DatasetRecommendationResponse(BaseModel):
    """Structured response returned by GET /api/v1/datasets/{dataset_id}/recommendations."""

    dataset_id: str
    filename: str
    overall_readiness: str  # "Ready for Training" | "Needs Cleaning" | "Critical Remediation Required"
    readiness_reasoning: str
    recommended_problem_type: str  # "Classification" | "Regression" | "Clustering" | "Anomaly Detection" | "Time Series"
    problem_type_confidence: float
    problem_type_reasoning: str
    recommended_models: list[str] = Field(default_factory=list)
    recommended_preprocessing: list[str] = Field(default_factory=list)
    target_suggestions: list[TargetSuggestion] = Field(default_factory=list)
    feature_recommendations: list[FeatureRecommendation] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    latest_benchmark: LatestBenchmarkSummary | None = Field(default=None, description="Latest completed evidence-based recommendation benchmark summary if available")

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Version 2 ingestion schemas
# ---------------------------------------------------------------------------


class DatasetUploadV2Response(BaseModel):
    """Response returned immediately by POST /api/v1/datasets/upload/v2."""

    job_id: str
    dataset_id: str
    status: str
    filename: str
    size_bytes: int
    version_id: str | None = None
    message: str
    poll_url: str

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Version 4: Validation Report Schemas
# ---------------------------------------------------------------------------


class ValidationIssueSchema(BaseModel):
    """Serialised representation of a single ``ValidationIssue`` finding."""

    severity: str
    category: str
    message: str
    column_name: str | None = None
    detail: str | None = None


class DatasetValidationReport(BaseModel):
    """API-serialisable summary of a V4 data quality validation pass."""

    passed: bool
    validation_score: float = Field(
        ...,
        ge=0.0,
        le=100.0,
        description="Informational quality score 0–100. Never blocks ingestion.",
    )
    warnings: int = 0
    errors: int = 0
    ml_task_type: str = "unknown"
    ml_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    ml_reasoning: str = ""
    issues: list[ValidationIssueSchema] = Field(default_factory=list)
    row_count: int = 0
    column_count: int = 0
    duplicate_row_count: int = 0
    missing_cell_pct: float = 0.0

    model_config = {"from_attributes": True}


class DatasetPreviewResponse(BaseModel):
    """Schema representing sample rows retrieved from dataset via DuckDB streaming."""

    dataset_id: str
    filename: str
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    preview_count: int = 0

    model_config = {"from_attributes": True}
