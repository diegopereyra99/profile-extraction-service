# Profile-Based Extraction Service

Stateless HTTP service that executes structured extractions using **Vertex AI (Gemini)** and external, versioned profiles stored in **Google Cloud Storage**. Deployable to **Cloud Run**, relies on IAM via Application Default Credentials—no embedded secrets.

## Features
- `/v1/profiles` for discovery and `/v1/profiles/{path}` for metadata (sizes, generations, version hash)
- `/v1/extract` for synchronous extraction with modes `single`, `per_file`, and `grouped`
- Profile-driven prompts, system instructions, schemas, and optional config
- Bounded worker pool, per-request limits, schema validation with optional repair pass
- Profile caching per instance; request/response structured for auditability
- Version resolution: if a request omits the version segment (e.g., `invoices/extract`), the service selects the latest available version (natural sort, so `v2` > `v1`).
- Binary-friendly model calls: text files are inlined; PDFs/other binaries are attached via `Part.from_uri` and responses are forced to JSON with `response_schema` + `response_mime_type=application/json`.

## Prerequisites
- Python 3.11+
- Google Cloud project with Vertex AI and Cloud Run APIs enabled
- Profiles stored in a GCS bucket (readable by the service account)
- IAM authentication (ADC). For local dev use `gcloud auth application-default login`.

## Configuration
Set via environment variables:

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `PROFILES_BUCKET` | ✅ | — | GCS bucket containing profiles |
| `PROFILES_PREFIX` | | `profiles/` | Prefix inside the bucket |
| `GOOGLE_CLOUD_PROJECT` | | auto | Project used for Vertex AI |
| `VERTEX_LOCATION` | | `us-central1` | Vertex AI region |
| `DEFAULT_MODEL` | | `gemini-2.5-flash` | Model name for inference |
| `MAX_WORKERS` | | `8` | Server-side worker ceiling |
| `DEFAULT_WORKERS` | | `4` | Default workers per request (capped by max) |
| `MAX_FILES_PER_REQUEST` | | `20` | Guardrail limit |
| `MAX_GROUPS_PER_REQUEST` | | `20` | Guardrail limit |
| `MAX_FILE_BYTES` | | `10485760` | Per-file size guardrail (10MB) |
| `REQUEST_TIMEOUT_SECONDS` | | `120` | Per-model-call timeout |

Additional knobs live in `app/config.py`.

## Profile Layout
Each profile directory must include:
```
<prefix>/<profile_path>/
  prompt.txt
  system_instruction.txt
  schema.json
  [config.yaml] (optional)
```
`profile_path` is the client-facing identifier (e.g., `invoices/extract/v1`). Version hashes are derived from GCS blob generations.
`config.yaml` may define `generation_config` defaults (e.g., `temperature`, `top_p`, `max_output_tokens`). Request payload `parameters` override any profile defaults; if neither is set, Vertex AI model defaults apply.
If a client omits the version (e.g., `invoices/extract`), the service lists available versions under that path and picks the highest (natural sort: `v10` > `v2` > `v1`).

## Local Development
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export PROFILES_BUCKET=your-profiles-bucket
export PROFILES_PREFIX=profiles/
export VERTEX_LOCATION=us-central1
# GOOGLE_CLOUD_PROJECT picked from ADC if unset

uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

Example request (per-file mode):
```bash
curl -X POST http://localhost:8080/v1/extract \
  -H "Content-Type: application/json" \
  -d '{
    "profile_path": "invoices/extract/v1",
    "mode": "per_file",
    "files": [{"uri": "gs://your-bucket/path/to/doc.txt"}],
    "workers": 2
  }'
```

## Deployment to Cloud Run (IAM)
Build and deploy without handling secrets; Cloud Run uses the service account IAM role for GCS + Vertex AI access.

```bash
PROJECT_ID=$(gcloud config get-value project)
REGION=us-central1
SERVICE=profile-extraction-service
IMAGE=gcr.io/${PROJECT_ID}/${SERVICE}

gcloud builds submit --tag ${IMAGE}

gcloud run deploy ${SERVICE} \
  --image ${IMAGE} \
  --region ${REGION} \
  --platform managed \
  --no-allow-unauthenticated \
  --set-env-vars PROFILES_BUCKET=your-profiles-bucket,PROFILES_PREFIX=profiles/,VERTEX_LOCATION=${REGION},MAX_WORKERS=8,DEFAULT_WORKERS=4 \
  --memory 1Gi --cpu 2 --max-instances 10
```

Call the service using an identity token (IAM):
```bash
URL=$(gcloud run services describe ${SERVICE} --region ${REGION} --format='value(status.url)')
TOKEN=$(gcloud auth print-identity-token)

curl -H "Authorization: Bearer ${TOKEN}" "${URL}/v1/profiles"
```

## API Overview
- `GET /healthz` – basic health check
- `GET /v1/profiles` – list available profile base paths (without versions). Add `?include_versions=true` to also return available versions per base. Add `?prefix=folder/` to filter by a folder.
- `GET /v1/profiles/{profile_path}` – profile metadata (version hash, file sizes, generations); if `profile_path` lacks a version, the latest is resolved automatically and the response includes `available_versions`.
- `POST /v1/extract` – execute extraction  
  Body fields:
  - `profile_path` (string)
  - `mode`: `single` | `per_file` | `grouped`
  - `files`: list of `{uri, display_name?}` for `single`/`per_file`
  - `groups`: list of `{id?, files: [...]}` for `grouped`
  - `workers?`, `model?`, `parameters` (`temperature`, `top_p`, `max_output_tokens`), `repair` (`enabled`, `max_attempts`)
  - Response includes `profile_path` (resolved, with version) and `requested_profile_path` (what the client sent).

Responses include per-item status and validation errors when applicable. Outputs are validated against the profile schema, which is also enforced via Vertex `response_schema`/`response_mime_type=application/json`.

## Notes on Security and IAM
- No credential files or API keys are used. The service relies on Application Default Credentials (service account on Cloud Run) for GCS + Vertex AI.
- Grant the runtime service account roles: `roles/storage.objectViewer` on the profiles bucket and `roles/aiplatform.user` (or narrower Vertex invocation role).
- Keep the service private (`--no-allow-unauthenticated`) and use IAM or IAP/OIDC for callers.

## Observability
- Structured logs emitted via `logging`; surfaced automatically in Cloud Logging on Cloud Run.
- Per-item statuses allow clients to handle partial failures.
