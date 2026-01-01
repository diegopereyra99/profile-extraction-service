from __future__ import annotations

import os
from functools import lru_cache
from typing import Optional

from dotenv import load_dotenv
from pydantic import Field, validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Runtime configuration for the service."""

    project_id: Optional[str] = Field(default=None, alias="GOOGLE_CLOUD_PROJECT")
    location: str = Field(default="us-central1", alias="VERTEX_LOCATION")
    profiles_bucket: str = Field(..., alias="PROFILES_BUCKET")
    profiles_prefix: str = Field(default="profiles/", alias="PROFILES_PREFIX")
    default_model: str = Field(default="gemini-2.5-flash")
    max_workers: int = Field(default=8, alias="MAX_WORKERS")
    default_workers: int = Field(default=4, alias="DEFAULT_WORKERS")
    max_files_per_request: int = Field(default=20)
    max_groups_per_request: int = Field(default=20)
    max_file_bytes: int = Field(default=10 * 1024 * 1024)  # 10MB per file
    request_timeout_seconds: int = Field(default=120)
    cache_ttl_seconds: int = Field(default=600)
    enable_repair_pass: bool = Field(default=True)
    log_level: str = Field(default="INFO")

    class Config:
        case_sensitive = False
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"

    @validator("profiles_prefix", pre=True)
    def normalize_prefix(cls, v: str) -> str:
        if not v:
            return ""
        normalized = v.strip("/")
        return f"{normalized}/" if normalized else ""

    @validator("max_workers")
    def validate_max_workers(cls, v: int) -> int:
        return max(1, v)

    @validator("default_workers")
    def validate_default_workers(cls, v: int, values) -> int:
        max_workers = values.get("max_workers", 1)
        if v > max_workers:
            return max_workers
        return max(1, v)


SERVICE_VERSION = "0.1.0"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_dotenv()
    return Settings()
