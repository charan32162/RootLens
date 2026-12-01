# Stage 5 — Security Review

**Status:** static review plus what the load runs exercised at runtime.
**Evidence class:** code reading (static) and observed runtime behaviour in the disposable load stack
(auth, RBAC, rate limiting, audit chain). No penetration testing, no dependency CVE scan, no
third-party review.

## 1. Controls present (and where they are verified)

| Control | Implementation | Evidence |
|---|---|---|
| Password storage | PBKDF2-HMAC-SHA256, 310 000 iterations, 16-byte random salt, `hmac.compare_digest` | static: `src/rootlens/security/auth.py` |
| Token format | HS256 JWT built and verified with `hmac.compare_digest`; secret must be ≥32 chars | static: `JwtCodec`; load stack issues and verifies tokens continuously |
| Token expiry | `exp` checked against the injected clock | **runtime**: a token was rejected with 401 after the simulated-clock TTL elapsed (see §4) |
| Credential endpoint throttling | 10 login attempts per minute per client host | static: `login()` → `limiter_for("login", 10)` |
| Per-principal throttling | 120 requests/minute per authenticated principal | static: `principal()` |
| Authorisation | Role check (`OPERATOR`) on mutating routes; read routes accept any authenticated principal | static: `require_role(...)` call sites |
| Secret handling | Secrets come from the environment only; production refuses a missing JWT secret; Redis TLS required unless explicitly waived | static: `config.py` |
| SQL | SQLAlchemy Core/ORM with bound parameters everywhere; no string-built SQL in request paths | static review of `sqlalchemy_repository.py` |
| Audit integrity | Hash-chained audit log, verified end-to-end by reading the chain in every run | **runtime**: `audit.verified = true` for all eight load runs |
| Container hardening (K8s) | API/worker run as uid 10001, read-only root filesystem, all capabilities dropped | static: `infra/kubernetes/rootlens.yaml`; image runs `USER 10001` |
| Queue correctness under crash | Fenced lock token + claim/visibility semantics | **runtime**: Stage 5 failure injections (see `STAGE5_FAILURE_INJECTION.md`) |

## 2. Findings

### S1 — `/metrics` is unauthenticated and per-process (medium)
`GET /metrics` has no `Depends(principal)`. Anyone who can reach the API can read counters
(incident/queue/agent counts). It is also rendered from the process's own registry, so behind
multiple replicas each scrape returns one replica's numbers mixed with others.
*Recommendation:* bind `/metrics` to the cluster network only (NetworkPolicy or a separate port), or
add a scrape token; centralise metrics before relying on them for autoscaling.

### S2 — The 20× simulated clock silently shortens every security window (high where `SIM_SPEED>1`)
Token lifetime is 3600 clock seconds. Under `ROOTLENS_SIM_SPEED=20` that is **180 real seconds** —
measured in Stage 5: the load runner's incident polling began receiving 401 after ~3 minutes and had
to re-authenticate (`artifacts/stage5/scenario-c-*.json`, `status: complete` after the fix). The same
compression applies to approval and verification deadlines, so an operator may find an approval
expired while the UI still shows it.
*Recommendation:* never run a real deployment with `SIM_SPEED>1` (also flagged in
`STAGE5_KUBERNETES_VALIDATION.md` F3); if accelerated time is ever needed outside tests, scale the
TTLs with the speed factor explicitly rather than relying on the raw value.

### S3 — JWT has no `iss`/`aud`, no revocation, no rotation story (medium)
Any token signed with the shared secret is valid until `exp`. There is no deny-list, no key id, and
rotation requires restarting every component with a new secret (invalidating all sessions).
*Recommendation:* add `iss`/`aud` claims, a `kid` header with two active keys for rotation, and a
short-lived access token plus refresh token if sessions must survive rotations.

### S4 — Unbounded incident list endpoint (medium)
`GET /api/v1/incidents` returns every incident as a full object with no pagination or limit. An
authenticated caller can force the API to serialise the entire table (Stage 5 measured the API at
~50% CPU serving this endpoint at 960 incidents, and the harness itself became a load generator by
polling it). This is both a performance and an availability issue.
*Recommendation:* add `limit`/`cursor` with a hard maximum and a lightweight projection; keep
`active=true` for polling.

### S5 — No request-body size limit (low)
Validation bounds metadata keys (25) and string lengths (500), but the HTTP layer accepts an
arbitrarily large body before validation runs.
*Recommendation:* cap body size at the proxy/served layer (nginx `client_max_body_size` or server
middleware).

### S6 — Dependency scanning is not executed locally and is masked in CI (medium)
`bandit`, `pip-audit` and `gitleaks` are not installed in this environment (verified: `No module named
bandit`, `No module named pip_audit`, `gitleaks` not found), and CI runs them with `|| true`, so a
finding would not fail the build. Optional dependencies (FastAPI, SQLAlchemy, psycopg, redis,
uvicorn, langgraph, OpenTelemetry) are installed by floating version constraints.
*Recommendation:* run `pip-audit`/`bandit` without `|| true` (after triage), pin and hash-lock
dependencies, and pin the `gitleaks` action by commit SHA.

### S7 — Test-only credentials are literals in committed compose files (low, by design)
`docker-compose.loadtest.yml` and `docker-compose.integration.yml` contain literal passwords
(`stage5-load-only-*`, `stage2-test-only-*`). They are scoped to loopback-only disposable stacks and
are never used by the development or production configuration. This review re-confirms the guard
refuses any target other than those tuple values, so a misconfiguration cannot silently point the
harness at the development stack.
*Recommendation:* keep as-is; never reuse these strings anywhere else.

### S8 — Errors are generic at the edge, detailed in the body (informational)
`/readyz` returns `dependencies unavailable` without naming the failing dependency (good); validation
errors return field-level detail (appropriate for an authenticated API). No stack traces were
observed in API logs during the failure injections.

## 3. What the failure injections exercised (security-relevant)

- Authentication continued to work while PostgreSQL and Redis were paused/restarted; the API
  returned 401/503 rather than leaking internal errors (see the failure report).
- Rate limiting did not interfere with legitimate load (0 × 429 across 1 200+ ingested incidents).
- No duplicate remediation action was executed under worker crash/takeover (audit chain verified),
  which is the integrity property that matters most for an automated remediation system.

## 4. Not reviewed / not tested

- No penetration test, fuzzing, or threat-model workshop.
- No TLS termination review (Ingress has no TLS block — see F7 in the Kubernetes report).
- No review of the LLM provider path beyond confirming the mock provider is used in every Stage 5
  run; prompt-injection and data-egress risks of a real provider were **not** assessed.
- No secrets scan of the working tree (no `gitleaks`); `.env` was not read by this review.
- Dependency CVEs were **not** scanned.
