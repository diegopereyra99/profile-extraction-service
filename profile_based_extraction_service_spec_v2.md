# Profile-Based Extraction Service
Cloud Run · Google Cloud Storage · Vertex AI (Gemini)

Version: 1.0 (Draft)
Status: Architectural Specification

---

## 1. Introduction

This document specifies a **Profile-Based Extraction Service** intended to run as a stateless API on **Google Cloud Run**.  
The service performs structured data extraction over documents using **Vertex AI (Gemini)**, where all extraction logic is defined by **external, versioned profiles stored in Google Cloud Storage (GCS)**.

The specification is domain-agnostic and suitable for reuse across multiple organizations and use cases.

---

## 2. Goals and Non-Goals

### 2.1 Goals

- Stateless HTTP service deployable on Cloud Run
- Extraction behavior fully defined by external profiles (no hardcoded business logic)
- Support for batch extraction with **internal parallelization**
- Strong schema validation guarantees
- Clear upgrade path toward asynchronous and large-scale workloads

### 2.2 Non-Goals (Initial Version)

- UI for authoring or managing profiles
- Cross-profile orchestration in a single request
- Streaming partial results
- Domain-specific assumptions (finance, logistics, etc.)

---

## 3. Core Concepts

### 3.1 Profile

A **profile** is a versioned, immutable bundle of files that defines:
- Model instructions (prompt + system instruction)
- Output schema
- Optional configuration and documentation

Profiles are treated strictly as **data**, not code.

### 3.2 Profile Path

Clients reference profiles using a **relative path**, for example:

```
expenses/receipts/v1
```

The service resolves this path against a configured GCS bucket and prefix.

### 3.3 Extraction Item

An **extraction item** is the smallest independently executable unit that produces one structured output.

---

## 4. High-Level Architecture

### 4.1 Components

- **Cloud Run Service**
  - Stateless HTTP API
  - Profile resolution and caching
  - Extraction orchestration
  - Parallel execution and validation

- **Profiles Bucket (GCS)**
  - Stores versioned profile directories

- **Input Storage (GCS or Signed URLs)**
  - Source documents to be processed

- **Vertex AI**
  - Large Language Model inference backend

### 4.2 Request Flow

1. Client submits an extraction request with a profile path.
2. Service loads the profile from GCS (cached when possible).
3. Request is decomposed into extraction items.
4. Items are executed in parallel with bounded concurrency.
5. Outputs are validated against the profile schema.
6. Results and metadata are returned to the client.

---

## 5. Profile Storage Specification

### 5.1 Required Files

Each profile directory **MUST** contain:

- `prompt.txt`
- `system_instruction.txt`
- `schema.json`

### 5.2 Optional Files

Profiles **MAY** include:

- `config.yaml`
- `README.md`
- `examples/`

### 5.3 Example Layout

```
gs://profiles-bucket/profiles/
  invoices/
    extract/
      v1/
        prompt.txt
        system_instruction.txt
        schema.json
        config.yaml
        README.md
```

Versioning semantics are defined by the directory name.

---

## 6. API Overview

Base path: `/v1`

### 6.1 Profile Discovery

**GET** `/v1/profiles`

Returns available profile paths.

### 6.2 Profile Metadata

**GET** `/v1/profiles/{profile_path}`

Returns resolved profile files, sizes, and versions (GCS generation or hash).

### 6.3 Extraction Endpoint

**POST** `/v1/extract`

The core synchronous extraction endpoint.

---

## 7. Extraction Modes

The service supports multiple execution modes:

### 7.1 Single

All input files are used as a single context to produce **one** output.

### 7.2 Per-File

Each input file produces **one** independent extraction output.

### 7.3 Grouped

Files are grouped explicitly by the client, and each group produces **one** output.

---

## 8. Internal Parallelization Model

### 8.1 Rationale

Extraction items are independent. Sequential execution introduces unnecessary latency, especially when processing large batches of documents.

The service therefore parallelizes execution **within a single request**, subject to safety limits.

### 8.2 Concurrency Strategy

- Each request is decomposed into extraction items.
- Items are executed concurrently using bounded parallelism.
- A server-side maximum concurrency limit is always enforced.

Concurrency applies to:
- Input file loading
- LLM inference calls
- Schema validation

### 8.3 Configuration

Clients may request a desired parallelism level, but the service enforces an upper bound to prevent resource exhaustion.

### 8.4 Cost Considerations

Parallel execution affects **latency and throughput**, not per-token pricing.  
However, it may:
- Increase instantaneous quota usage
- Trigger provider rate limits sooner

Guardrails are therefore mandatory.

---

## 9. Guardrails and Limits

The service SHOULD enforce:

- Maximum files per request
- Maximum groups per request
- Maximum file size and total payload size
- Maximum effective parallelism
- Strict request timeouts

Partial success MUST be supported unless explicitly disabled.

---

## 10. Validation and Output Guarantees

### 10.1 Schema Validation

All outputs MUST be validated against the profile's `schema.json`.

Validation failures are reported per extraction item.

### 10.2 Optional Repair Pass

An optional repair pass may attempt to coerce invalid outputs into schema-compliant form, with a strictly limited retry budget.

---

## 11. Caching and Consistency

### 11.1 Profile Caching

Profiles SHOULD be cached in memory per Cloud Run instance, keyed by:
- Profile path
- File version identifiers

### 11.2 Version Hash

A stable version hash SHOULD be returned with each response to support auditability and reproducibility.

---

## 12. Future Extensions

### 12.1 Asynchronous Jobs

For large workloads, the service can evolve toward:
- Job creation endpoint
- Queue-based fan-out (Pub/Sub or Cloud Tasks)
- Persistent job state and result storage

### 12.2 Multi-Profile Workflows

Future versions may allow:
- Per-item profile selection
- Classification-driven profile routing

### 12.3 MCP Server Integration

The service can be exposed as an MCP-compatible server, mapping API operations to tools such as:
- `list_profiles`
- `get_profile`
- `extract`
- `create_job`

---

## 13. Security Considerations

- Principle of least privilege for service accounts
- Read-only access to profile storage
- Controlled access to input documents
- Authentication via Cloud Run IAM or OIDC

---

## 14. Observability

The service SHOULD provide:

- Structured logs with request and item identifiers
- Latency and error metrics
- Token usage reporting when available

---

## 15. Conclusion

This architecture separates **extraction logic from execution**, enabling:
- Safe iteration through profile versioning
- Scalable and parallel processing
- Clear evolution paths toward more advanced orchestration

---
End of specification.
