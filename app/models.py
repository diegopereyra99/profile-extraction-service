from __future__ import annotations

import uuid
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


class ExtractionMode(str, Enum):
    SINGLE = "single"
    PER_FILE = "per_file"
    GROUPED = "grouped"


class DocumentRef(BaseModel):
    uri: str = Field(..., description="gs:// or https(s) URI to the document")
    display_name: Optional[str] = Field(
        default=None, description="Human-friendly label used for logging only"
    )

    @field_validator("uri")
    def validate_uri(cls, v: str) -> str:
        if not (
            v.startswith("gs://")
            or v.startswith("https://")
            or v.startswith("http://")
        ):
            raise ValueError("uri must start with gs://, https://, or http://")
        return v


class DocumentGroup(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    files: List[DocumentRef]
    metadata: Optional[Dict[str, Any]] = None

    @field_validator("files")
    def validate_files(cls, v: List[DocumentRef]) -> List[DocumentRef]:
        if not v:
            raise ValueError("group must include at least one file")
        return v


class RepairConfig(BaseModel):
    enabled: bool = True
    max_attempts: int = Field(default=1, ge=1, le=2)


class ModelParameters(BaseModel):
    temperature: Optional[float] = Field(default=None)
    top_p: Optional[float] = Field(default=None)
    max_output_tokens: Optional[int] = Field(default=None)

    @field_validator("temperature")
    def validate_temperature(cls, v: Optional[float]) -> Optional[float]:
        if v is None:
            return v
        if v < 0.0 or v > 1.0:
            raise ValueError("temperature must be between 0.0 and 1.0")
        return v

    @field_validator("top_p")
    def validate_top_p(cls, v: Optional[float]) -> Optional[float]:
        if v is None:
            return v
        if v < 0.0 or v > 1.0:
            raise ValueError("top_p must be between 0.0 and 1.0")
        return v

    @field_validator("max_output_tokens")
    def validate_max_output_tokens(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return v
        if v <= 0:
            raise ValueError("max_output_tokens must be positive")
        return v


class ExtractionRequest(BaseModel):
    profile_path: str = Field(..., description="Relative profile path, e.g. invoices/extract/v1")
    mode: ExtractionMode = Field(default=ExtractionMode.PER_FILE)
    files: Optional[List[DocumentRef]] = Field(
        default=None, description="Files for single or per_file modes"
    )
    groups: Optional[List[DocumentGroup]] = Field(
        default=None, description="Explicit groups for grouped mode"
    )
    workers: Optional[int] = Field(
        default=None,
        description="Client-requested worker cap; server enforces upper bound",
    )
    request_id: Optional[str] = Field(default=None, description="Client-supplied request id")
    model: Optional[str] = Field(default=None, description="Override the default model")
    parameters: ModelParameters = Field(default_factory=ModelParameters)
    repair: RepairConfig = Field(default_factory=RepairConfig)

    @model_validator(mode="after")
    def validate_inputs(self) -> ExtractionRequest:
        mode: ExtractionMode = self.mode
        files = self.files
        groups = self.groups

        if mode in {ExtractionMode.SINGLE, ExtractionMode.PER_FILE} and not files:
            raise ValueError("files are required for single or per_file mode")
        if mode == ExtractionMode.GROUPED and not groups:
            raise ValueError("groups are required for grouped mode")
        return self


class ExtractionError(BaseModel):
    code: str
    message: str
    details: Optional[Dict[str, Any]] = None


class ExtractionItemResult(BaseModel):
    item_id: str
    status: str
    validation_passed: bool
    output: Optional[Any] = None
    errors: List[ExtractionError] = Field(default_factory=list)
    profile_version: Optional[str] = None


class ExtractionResponse(BaseModel):
    profile_path: str
    profile_version: Optional[str]
    request_id: Optional[str]
    requested_profile_path: Optional[str] = None
    items: List[ExtractionItemResult]
    warnings: List[str] = Field(default_factory=list)


class ProfileFileInfo(BaseModel):
    name: str
    size: int
    generation: Optional[int]
    updated: Optional[str]


class ProfileMetadata(BaseModel):
    path: str  # resolved path including version
    version: str
    files: List[ProfileFileInfo]
    requested_path: Optional[str] = None
    available_versions: Optional[List[str]] = None


class ProfileListResponse(BaseModel):
    profiles: List[str]
    versions: Optional[Dict[str, List[str]]] = None
