from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Path, Query
from fastapi.middleware.cors import CORSMiddleware

from .config import SERVICE_VERSION, get_settings
from .extraction import execute_extraction
from .models import ExtractionRequest, ExtractionResponse, ProfileListResponse
from .profiles import (
    get_profile_metadata,
    list_profiles,
    list_profiles_with_versions,
    load_profile,
)

settings = get_settings()

logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
logger = logging.getLogger("profile-extraction-service")

app = FastAPI(
    title="Profile-Based Extraction Service",
    version=SERVICE_VERSION,
    openapi_url="/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/healthz")
def health() -> dict[str, Any]:
    return {"status": "ok", "version": SERVICE_VERSION}


@app.get("/v1/profiles", response_model=ProfileListResponse)
def get_profiles(
    include_versions: bool = Query(default=False),
    prefix: str | None = Query(default=None, description="Optional folder/prefix filter"),
) -> ProfileListResponse:
    try:
        if include_versions:
            profiles, versions = list_profiles_with_versions(settings, prefix_filter=prefix)
            return ProfileListResponse(profiles=profiles, versions=versions)
        profiles_only = list_profiles(settings, prefix_filter=prefix)
        return ProfileListResponse(profiles=profiles_only)
    except Exception as exc:
        logger.exception("Failed to list profiles")
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/v1/profiles/{profile_path:path}")
def get_profile(profile_path: str = Path(..., description="Relative profile path")):
    try:
        metadata = get_profile_metadata(profile_path, settings)
        return metadata
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Profile not found")
    except Exception as exc:
        logger.exception("Failed to load profile metadata")
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/v1/extract", response_model=ExtractionResponse)
async def extract(request: ExtractionRequest):
    try:
        profile = load_profile(request.profile_path, settings)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Profile not found")
    except Exception as exc:
        logger.exception("Failed to load profile")
        raise HTTPException(status_code=500, detail=str(exc))

    try:
        result = await execute_extraction(request, profile, settings)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("Extraction failed")
        raise HTTPException(status_code=500, detail=str(exc))
