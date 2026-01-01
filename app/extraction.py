from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import httpx
import jsonschema
import vertexai
from google.api_core.exceptions import NotFound
from google.cloud import storage
from vertexai.generative_models import GenerationConfig, GenerativeModel, Part

from .config import Settings
from .models import (
    DocumentGroup,
    DocumentRef,
    ExtractionError,
    ExtractionItemResult,
    ExtractionMode,
    ExtractionRequest,
    ExtractionResponse,
    ModelParameters,
)
from .profiles import ProfileData, _get_storage_client

logger = logging.getLogger("profile-extraction-service")


@dataclass
class DocumentPayload:
    uri: str
    content: Optional[str]
    size: int
    mime_type: Optional[str] = None
    display_name: Optional[str] = None


@dataclass
class ExtractionItem:
    item_id: str
    documents: List[DocumentRef]
    group_metadata: Optional[Dict[str, Any]] = None


_vertex_initialized = False


def _init_vertex_if_needed(settings: Settings) -> None:
    global _vertex_initialized
    if _vertex_initialized:
        return
    vertexai.init(project=settings.project_id, location=settings.location)
    _vertex_initialized = True


def _count_total_files(request: ExtractionRequest) -> int:
    if request.mode in {ExtractionMode.SINGLE, ExtractionMode.PER_FILE}:
        return len(request.files or [])
    return sum(len(group.files) for group in request.groups or [])


async def _fetch_gcs_document(doc: DocumentRef, settings: Settings) -> DocumentPayload:
    client: storage.Client = _get_storage_client()
    bucket_name, blob_path = doc.uri.replace("gs://", "").split("/", 1)
    bucket = client.bucket(bucket_name)
    blob = bucket.blob(blob_path)
    try:
        data = blob.download_as_bytes()
    except NotFound as exc:
        raise FileNotFoundError(f"Document not found: {doc.uri}") from exc

    if blob.size and blob.size > settings.max_file_bytes:
        raise ValueError(f"Document {doc.uri} exceeds max size of {settings.max_file_bytes} bytes")

    if len(data) > settings.max_file_bytes:
        raise ValueError(f"Document {doc.uri} exceeds max size of {settings.max_file_bytes} bytes")

    mime_type, _ = mimetypes.guess_type(doc.uri)
    if mime_type and mime_type.startswith("text/"):
        content = data.decode("utf-8", errors="replace")
    elif mime_type in {"application/pdf", "application/octet-stream", None}:
        content = None
        if mime_type is None:
            mime_type = "application/pdf"
    else:
        content = None

    return DocumentPayload(
        uri=doc.uri,
        content=content,
        size=len(data),
        mime_type=mime_type,
        display_name=doc.display_name,
    )


async def _fetch_http_document(doc: DocumentRef, settings: Settings) -> DocumentPayload:
    async with httpx.AsyncClient(follow_redirects=True, timeout=settings.request_timeout_seconds) as client:
        response = await client.get(doc.uri)
        response.raise_for_status()
        data = response.content
    if len(data) > settings.max_file_bytes:
        raise ValueError(f"Document {doc.uri} exceeds max size of {settings.max_file_bytes} bytes")
    mime_type = response.headers.get("content-type")
    if mime_type:
        mime_type = mime_type.split(";")[0].strip()
    if not mime_type:
        mime_type, _ = mimetypes.guess_type(doc.uri)

    if mime_type and mime_type.startswith("text/"):
        content = data.decode("utf-8", errors="replace")
    elif mime_type == "application/pdf":
        content = None
    else:
        # default to treat as binary attachment
        content = None
        if mime_type is None:
            mime_type = "application/octet-stream"

    return DocumentPayload(
        uri=doc.uri,
        content=content,
        size=len(data),
        mime_type=mime_type,
        display_name=doc.display_name,
    )


async def fetch_document(doc: DocumentRef, settings: Settings) -> DocumentPayload:
    if doc.uri.startswith("gs://"):
        return await _fetch_gcs_document(doc, settings)
    return await _fetch_http_document(doc, settings)


def _extract_json_from_text(text: str) -> Any:
    # remove fences
    fenced_match = re.search(r"```(?:json)?(.*?)```", text, flags=re.DOTALL)
    candidate = fenced_match.group(1).strip() if fenced_match else text.strip()
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # try to find first json object
        obj_match = re.search(r"(\{.*\})", candidate, flags=re.DOTALL)
        if obj_match:
            return json.loads(obj_match.group(1))
        raise


def _parse_response_to_json(response: Any) -> Any:
    text = getattr(response, "text", None)
    if text:
        return _extract_json_from_text(text)
    try:
        candidates = getattr(response, "candidates", None) or []
        if candidates:
            parts = getattr(candidates[0], "content", None)
            if parts and getattr(parts, "parts", None):
                for part in parts.parts:
                    if hasattr(part, "text") and part.text:
                        return _extract_json_from_text(part.text)
    except Exception:
        pass
    raise ValueError("Model response did not include text content")


def _build_content_parts(documents: List[DocumentPayload]) -> List[Any]:
    parts: List[Any] = []
    for idx, doc in enumerate(documents, start=1):
        label = doc.display_name or doc.uri
        if doc.content is not None:
            parts.append(Part.from_text(f"Document {idx}: {label}\n{doc.content}\n"))
        else:
            mime_type = doc.mime_type or "application/octet-stream"
            parts.append(Part.from_uri(doc.uri, mime_type=mime_type))
    return parts


def _validate_against_schema(payload: Any, schema: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    try:
        jsonschema.validate(instance=payload, schema=schema)
        return True, None
    except jsonschema.ValidationError as exc:
        return False, str(exc)


def _build_prompt(profile: ProfileData) -> str:
    return profile.prompt.strip()


def _merge_generation_params(
    request_params: ModelParameters, profile: ProfileData
) -> Dict[str, Any]:
    profile_gen: Dict[str, Any] = {}
    if isinstance(profile.config, dict):
        profile_gen = profile.config.get("generation_config", {}) or {}

    def pick(key: str) -> Optional[Any]:
        req_val = getattr(request_params, key)
        if req_val is not None:
            return req_val
        return profile_gen.get(key)

    merged: Dict[str, Any] = {}
    for key in ("temperature", "top_p", "max_output_tokens"):
        val = pick(key)
        if val is not None:
            merged[key] = val
    return merged


def _normalize_schema_for_vertex(node: Any) -> Any:
    """Coerce JSON schema to a shape the Vertex SDK accepts (string types)."""
    if isinstance(node, dict):
        t = node.get("type")
        if isinstance(t, list):
            # pick first string type, prefer non-null
            chosen: Optional[str] = None
            for candidate in t:
                if isinstance(candidate, str):
                    chosen = candidate
                    if candidate.lower() != "null":
                        break
            if chosen is None and t:
                chosen = str(t[0])
            node["type"] = chosen

        # normalize required to list of strings
        if "required" in node and not isinstance(node.get("required"), list):
            node.pop("required", None)

        for key, val in list(node.items()):
            if key in {"properties", "definitions"} and isinstance(val, dict):
                for sub_k, sub_v in val.items():
                    val[sub_k] = _normalize_schema_for_vertex(sub_v)
            elif key == "items":
                node[key] = _normalize_schema_for_vertex(val)
            elif key in {"allOf", "anyOf", "oneOf"} and isinstance(val, list):
                node[key] = [_normalize_schema_for_vertex(sub) for sub in val]
        return node
    if isinstance(node, list):
        return [_normalize_schema_for_vertex(x) for x in node]
    return node


def _build_generation_config(profile: ProfileData, merged_params: Dict[str, Any]) -> GenerationConfig:
    schema_normalized = _normalize_schema_for_vertex(json.loads(json.dumps(profile.schema)))
    cfg: Dict[str, Any] = {
        "response_mime_type": "application/json",
        "response_schema": schema_normalized,
    }
    cfg.update(merged_params)
    return GenerationConfig(**cfg)


async def _run_model_call(
    profile: ProfileData,
    documents: List[DocumentPayload],
    settings: Settings,
    generation_params: Dict[str, Any],
    model_name: Optional[str],
) -> Any:
    _init_vertex_if_needed(settings)
    prompt_text = _build_prompt(profile)
    doc_parts = _build_content_parts(documents)
    model = GenerativeModel(
        model_name=model_name or settings.default_model,
    )
    generation_config = _build_generation_config(profile, generation_params)

    loop = asyncio.get_event_loop()
    try:
        response = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda: model.generate_content(
                    (
                        [profile.system_instruction] if profile.system_instruction else []
                    )
                    + ([prompt_text] if prompt_text else [])
                    + doc_parts,
                    generation_config=generation_config,
                ),
            ),
            timeout=settings.request_timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        raise TimeoutError("Model call timed out") from exc
    return _parse_response_to_json(response)


async def _attempt_repair(
    invalid_payload: Any,
    validation_error: str,
    profile: ProfileData,
    documents: List[DocumentPayload],
    settings: Settings,
    generation_params: Dict[str, Any],
    model_name: Optional[str],
) -> Any:
    repair_prompt = (
        "You will be given JSON that failed validation against the target schema. "
        "Return a corrected JSON that satisfies the schema. "
        "Do not change field semantics and do not include any explanation.\n\n"
        f"Validation error:\n{validation_error}\n\nOriginal JSON:\n{json.dumps(invalid_payload, indent=2)}\n\n"
        f"Target schema:\n{json.dumps(profile.schema, indent=2)}"
    )
    _init_vertex_if_needed(settings)
    model = GenerativeModel(
        model_name=model_name or settings.default_model,
    )
    generation_config = _build_generation_config(profile, generation_params)
    loop = asyncio.get_event_loop()
    try:
        response = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda: model.generate_content(
                    (
                        [profile.system_instruction] if profile.system_instruction else []
                    )
                    + [repair_prompt],
                    generation_config=generation_config,
                ),
            ),
            timeout=settings.request_timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        raise TimeoutError("Repair model call timed out") from exc
    return _parse_response_to_json(response)


async def _process_item(
    item: ExtractionItem,
    profile: ProfileData,
    settings: Settings,
    semaphore: asyncio.Semaphore,
    generation_params: Dict[str, Any],
    model_name: Optional[str],
    repair_config: Dict[str, Any],
) -> ExtractionItemResult:
    async with semaphore:
        logger.info("Processing item %s with %d docs", item.item_id, len(item.documents))
        try:
            document_payloads = await asyncio.gather(
                *[fetch_document(doc, settings) for doc in item.documents]
            )
        except Exception as exc:  # broad to return per-item error
            return ExtractionItemResult(
                item_id=item.item_id,
                status="failed",
                validation_passed=False,
                errors=[
                    ExtractionError(
                        code="document_fetch_error",
                        message=str(exc),
                    )
                ],
            )

        try:
            parsed = await _run_model_call(
                profile, document_payloads, settings, generation_params, model_name
            )
            valid, validation_error = _validate_against_schema(parsed, profile.schema)
            if valid:
                return ExtractionItemResult(
                    item_id=item.item_id,
                    status="succeeded",
                    validation_passed=True,
                    output=parsed,
                    profile_version=profile.version,
                )

            if repair_config.get("enabled") and repair_config.get("max_attempts", 0) > 0:
                attempts = repair_config.get("max_attempts", 1)
                last_parsed = parsed
                for _attempt in range(attempts):
                    repaired = await _attempt_repair(
                        last_parsed,
                        validation_error or "unknown validation error",
                        profile,
                        document_payloads,
                        settings,
                        generation_params,
                        model_name,
                    )
                    is_valid, validation_error = _validate_against_schema(
                        repaired, profile.schema
                    )
                    last_parsed = repaired
                    if is_valid:
                        return ExtractionItemResult(
                            item_id=item.item_id,
                            status="succeeded_with_repair",
                            validation_passed=True,
                            output=repaired,
                            profile_version=profile.version,
                        )
                return ExtractionItemResult(
                    item_id=item.item_id,
                    status="failed_validation",
                    validation_passed=False,
                    output=last_parsed,
                    errors=[
                        ExtractionError(
                            code="schema_validation_failed",
                            message=validation_error or "Failed validation after repair attempts",
                        )
                    ],
                    profile_version=profile.version,
                )

            return ExtractionItemResult(
                item_id=item.item_id,
                status="failed_validation",
                validation_passed=False,
                output=parsed,
                errors=[
                    ExtractionError(
                        code="schema_validation_failed",
                        message=validation_error or "Output did not match schema",
                    )
                ],
                profile_version=profile.version,
            )
        except Exception as exc:  # broad catch to localize failures
            logger.exception("Model call failed for item %s", item.item_id)
            return ExtractionItemResult(
                item_id=item.item_id,
                status="failed",
                validation_passed=False,
                errors=[
                    ExtractionError(
                        code="model_error",
                        message=str(exc),
                    )
                ],
            )


def _build_extraction_items(request: ExtractionRequest) -> List[ExtractionItem]:
    items: List[ExtractionItem] = []
    if request.mode == ExtractionMode.SINGLE:
        items.append(ExtractionItem(item_id="item-1", documents=request.files or []))
    elif request.mode == ExtractionMode.PER_FILE:
        for idx, doc in enumerate(request.files or [], start=1):
            items.append(ExtractionItem(item_id=f"item-{idx}", documents=[doc]))
    else:  # grouped
        for group in request.groups or []:
            items.append(
                ExtractionItem(
                    item_id=group.id,
                    documents=group.files,
                    group_metadata=group.metadata,
                )
            )
    return items


async def execute_extraction(request: ExtractionRequest, profile: ProfileData, settings: Settings) -> ExtractionResponse:
    total_files = _count_total_files(request)
    if total_files > settings.max_files_per_request:
        raise ValueError(
            f"Too many files: {total_files}, max allowed is {settings.max_files_per_request}"
        )
    if request.mode == ExtractionMode.GROUPED and len(request.groups or []) > settings.max_groups_per_request:
        raise ValueError(
            f"Too many groups: {len(request.groups or [])}, max allowed is {settings.max_groups_per_request}"
        )

    items = _build_extraction_items(request)
    requested_workers = request.workers or settings.default_workers
    workers = max(1, min(requested_workers, settings.max_workers, len(items)))
    semaphore = asyncio.Semaphore(workers)

    repair_config = {
        "enabled": settings.enable_repair_pass and request.repair.enabled,
        "max_attempts": request.repair.max_attempts,
    }

    generation_params = _merge_generation_params(request.parameters, profile)

    logger.info(
        "Executing extraction with %d items, workers=%d, profile=%s",
        len(items),
        workers,
        profile.path,
    )

    results = await asyncio.gather(
        *[
            _process_item(
                item=item,
                profile=profile,
                settings=settings,
                semaphore=semaphore,
                generation_params=generation_params,
                model_name=request.model,
                repair_config=repair_config,
            )
            for item in items
        ]
    )

    warnings: List[str] = []
    return ExtractionResponse(
        profile_path=profile.path,
        profile_version=profile.version,
        request_id=request.request_id,
        requested_profile_path=request.profile_path,
        items=results,
        warnings=warnings,
    )
