# RootLens — HTTP API (UNVERIFIED layer — `integrations/fastapi_app.py`)

OpenAPI/Swagger is auto-generated at `/docs` once the stack runs. Auth: `Authorization: Bearer <JWT>` from `POST /api/v1/auth/login`.

| Method & path | Role | Purpose | Codes |
|---|---|---|---|
| `GET /healthz` · `GET /readyz` · `GET /metrics` | none | liveness · readiness (DB+Redis) · Prometheus | 200/503 |
| `POST /api/v1/auth/login` | none (10/min/IP) | exchange credentials for a JWT | 200 · 401 · 429 |
| `POST /api/v1/events` | OPERATOR+ | ingest an event → `created｜correlated｜context｜duplicate` | 202 · 401 · 403 · 422 |
| `POST /api/v1/incidents` | OPERATOR+ | open an incident manually (no correlation) | 201 · 422 |
| `GET /api/v1/incidents[?active=true]` | any | list incidents | 200 |
| `GET /api/v1/incidents/{id}` | any | incident + investigations (evidence, hypotheses) + plans + approvals | 200 · 404 |
| `GET /api/v1/incidents/{id}/timeline` | any | chronological timeline | 200 · 404 |
| `GET /api/v1/incidents/{id}/report[?format=md]` | any | incident report (JSON / Markdown) | 200 · 404 |
| `POST /api/v1/incidents/{id}/approve` | OPERATOR+ | `{approval_id, approve, comment}`; worker resumes the workflow | 200 · 403 · 404 · 409 |
| `POST /api/v1/incidents/{id}/resolve` | OPERATOR+ | manual resolve | 200 · 403 · 409 |
| `POST /api/v1/simulations/{scenario}/trigger` | OPERATOR+ | queue a scenario for the worker's simulator | 202 · 404 |
| `GET /api/v1/stream[?incident_id=]` | any | Server-Sent Events: state changes + timeline entries | 200 |

Example event:
```json
{"source":"payment-api","event_type":"http_5xx_spike","severity":"high","timestamp":"2026-01-15T10:03:20+00:00",
 "metadata":{"error_rate":0.38,"normal_rate":0.01}}
```
Errors are `{"code","message","retryable","details"}` with 401/403/404/409/422/429/503 mappings. Endpoint tests exist in
`tests/adapters/test_optional_integrations.py::TestApi` and **skip** without fastapi/httpx.
