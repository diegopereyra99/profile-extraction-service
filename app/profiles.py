from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import yaml
from google.api_core.exceptions import NotFound
from google.cloud import storage
import re

from .config import Settings
from .models import ProfileFileInfo, ProfileMetadata


@dataclass
class ProfileData:
    path: str
    prompt: str
    system_instruction: str
    schema: Dict[str, Any]
    config: Dict[str, Any]
    version: str
    files: List[ProfileFileInfo]
    available_versions: Optional[List[str]] = None


class ProfileCacheEntry:
    def __init__(self, profile: ProfileData, fetched_at: float):
        self.profile = profile
        self.fetched_at = fetched_at


PROFILE_CACHE: Dict[str, ProfileCacheEntry] = {}
_storage_client: Optional[storage.Client] = None


def _get_storage_client() -> storage.Client:
    global _storage_client
    if _storage_client is None:
        _storage_client = storage.Client()
    return _storage_client


def _normalize_profile_path(profile_path: str) -> str:
    normalized = profile_path.strip().strip("/")
    if not normalized:
        raise ValueError("profile_path is required")
    return normalized


def _version_sort_key(version: str) -> Tuple[int, int | str]:
    match = re.match(r"v(\d+)$", version)
    if match:
        return (0, int(match.group(1)))
    return (1, version)


def list_profiles(settings: Settings, prefix_filter: Optional[str] = None) -> List[str]:
    bases, _ = list_profiles_with_versions(settings, prefix_filter=prefix_filter)
    return bases


def list_profiles_with_versions(
    settings: Settings, prefix_filter: Optional[str] = None
) -> Tuple[List[str], Dict[str, List[str]]]:
    client = _get_storage_client()
    bucket = client.bucket(settings.profiles_bucket)
    filter_prefix = ""
    if prefix_filter:
        filter_prefix = _normalize_profile_path(prefix_filter).strip("/")
        filter_prefix = f"{filter_prefix}/" if filter_prefix else ""
    prefix = f"{settings.profiles_prefix}{filter_prefix}"

    bases: set[str] = set()
    versions_map: Dict[str, set[str]] = {}
    for blob in client.list_blobs(bucket_or_name=bucket, prefix=prefix):
        if blob.name.endswith("schema.json"):
            path_without_prefix = blob.name[len(prefix) :].rstrip("/")
            profile_dir = path_without_prefix[: -len("schema.json")].rstrip("/")
            if not profile_dir:
                continue
            parts = profile_dir.split("/")
            if len(parts) < 2:
                continue
            base = "/".join(parts[:-1])
            version = parts[-1]
            bases.add(base)
            versions_map.setdefault(base, set()).add(version)
    versions_sorted: Dict[str, List[str]] = {
        base: sorted(list(vs), key=_version_sort_key) for base, vs in versions_map.items()
    }
    return sorted(bases), versions_sorted


def list_profile_versions(base_path: str, settings: Settings) -> List[str]:
    client = _get_storage_client()
    bucket = client.bucket(settings.profiles_bucket)
    normalized_base = _normalize_profile_path(base_path).rstrip("/")
    prefix = f"{settings.profiles_prefix}{normalized_base}/"
    versions: set[str] = set()
    for blob in client.list_blobs(bucket_or_name=bucket, prefix=prefix):
        if not blob.name.endswith("schema.json"):
            continue
        suffix = blob.name[len(prefix) :]
        parts = suffix.split("/", 1)
        if parts and parts[0]:
            versions.add(parts[0])
    return sorted(list(versions), key=_version_sort_key)


def _download_blob_text(bucket: storage.Bucket, path: str) -> tuple[str, storage.Blob]:
    blob = bucket.blob(path)
    try:
        content = blob.download_as_text(encoding="utf-8")
    except NotFound as exc:
        raise FileNotFoundError(f"Missing required profile file at {path}") from exc
    return content, blob


def _download_blob_json(bucket: storage.Bucket, path: str) -> tuple[Dict[str, Any], storage.Blob]:
    text, blob = _download_blob_text(bucket, path)
    try:
        return json.loads(text), blob
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}") from exc


def _download_optional_yaml(bucket: storage.Bucket, path: str) -> Optional[Dict[str, Any]]:
    blob = bucket.blob(path)
    if not blob.exists():
        return None
    text = blob.download_as_text(encoding="utf-8")
    try:
        return yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return None


def _build_version_hash(blobs: List[storage.Blob]) -> str:
    parts = [f"{blob.name}:{blob.generation or blob.metageneration or 0}" for blob in blobs]
    hash_input = "|".join(parts).encode("utf-8")
    return hashlib.sha256(hash_input).hexdigest()[:16]


def resolve_profile_path(
    profile_path: str, settings: Settings, collect_versions: bool = False
) -> Tuple[str, Optional[List[str]]]:
    normalized_path = _normalize_profile_path(profile_path)
    client = _get_storage_client()
    bucket = client.bucket(settings.profiles_bucket)
    base_path = f"{settings.profiles_prefix}{normalized_path}/"
    prompt_blob = bucket.blob(f"{base_path}prompt.txt")
    system_blob = bucket.blob(f"{base_path}system_instruction.txt")
    schema_blob = bucket.blob(f"{base_path}schema.json")

    def maybe_collect_versions() -> Optional[List[str]]:
        if not collect_versions:
            return None
        parts = normalized_path.split("/")
        if len(parts) >= 2:
            base = "/".join(parts[:-1])
        else:
            base = normalized_path
        return list_profile_versions(base, settings)

    if prompt_blob.exists() and system_blob.exists() and schema_blob.exists():
        return normalized_path, maybe_collect_versions()

    versions = list_profile_versions(normalized_path, settings)
    if not versions:
        raise FileNotFoundError(f"No versions found for profile path '{normalized_path}'")
    latest = versions[-1]
    resolved = f"{normalized_path}/{latest}"
    return resolved, versions


def load_profile(
    profile_path: str, settings: Settings, bypass_cache: bool = False, collect_versions: bool = False
) -> ProfileData:
    resolved_path, available_versions = resolve_profile_path(
        profile_path, settings, collect_versions=collect_versions
    )
    cache_key = resolved_path
    now = time.time()
    cached = PROFILE_CACHE.get(cache_key)
    if cached and not bypass_cache:
        if now - cached.fetched_at < settings.cache_ttl_seconds:
            return cached.profile

    client = _get_storage_client()
    bucket = client.bucket(settings.profiles_bucket)
    base_path = f"{settings.profiles_prefix}{resolved_path}/"

    prompt, prompt_blob = _download_blob_text(bucket, f"{base_path}prompt.txt")
    system_instruction, system_blob = _download_blob_text(
        bucket, f"{base_path}system_instruction.txt"
    )
    schema, schema_blob = _download_blob_json(bucket, f"{base_path}schema.json")
    config = _download_optional_yaml(bucket, f"{base_path}config.yaml") or {}

    files = [
        ProfileFileInfo(
            name="prompt.txt",
            size=prompt_blob.size or 0,
            generation=prompt_blob.generation,
            updated=prompt_blob.updated.isoformat() if prompt_blob.updated else None,
        ),
        ProfileFileInfo(
            name="system_instruction.txt",
            size=system_blob.size or 0,
            generation=system_blob.generation,
            updated=system_blob.updated.isoformat() if system_blob.updated else None,
        ),
        ProfileFileInfo(
            name="schema.json",
            size=schema_blob.size or 0,
            generation=schema_blob.generation,
            updated=schema_blob.updated.isoformat() if schema_blob.updated else None,
        ),
    ]

    config_blob = bucket.blob(f"{base_path}config.yaml")
    if config_blob.exists():
        files.append(
            ProfileFileInfo(
                name="config.yaml",
                size=config_blob.size or 0,
                generation=config_blob.generation,
                updated=config_blob.updated.isoformat() if config_blob.updated else None,
            )
        )

    version = _build_version_hash([prompt_blob, system_blob, schema_blob])

    profile = ProfileData(
        path=resolved_path,
        prompt=prompt,
        system_instruction=system_instruction,
        schema=schema,
        config=config,
        version=version,
        files=files,
        available_versions=available_versions,
    )

    PROFILE_CACHE[cache_key] = ProfileCacheEntry(profile=profile, fetched_at=now)
    return profile


def get_profile_metadata(profile_path: str, settings: Settings) -> ProfileMetadata:
    profile = load_profile(profile_path, settings, bypass_cache=True, collect_versions=True)
    return ProfileMetadata(
        path=profile.path,
        version=profile.version,
        files=profile.files,
        requested_path=_normalize_profile_path(profile_path),
        available_versions=profile.available_versions,
    )
