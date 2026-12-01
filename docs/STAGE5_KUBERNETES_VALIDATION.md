# Stage 5 — Kubernetes Validation

**Status:** static review complete, **no cluster validation performed**.
**Manifest reviewed:** `infra/kubernetes/rootlens.yaml` (all objects), `infra/docker/Dockerfile`.
**Evidence class:** static reading + tool availability checks only. Nothing in this document was
applied to a cluster, and no claim here is a runtime result unless it says so.

## 1. Method and limits

| Check | Result |
|---|---|
| `kubectl` binary present | yes |
| `kubectl config current-context` | no context configured |
| Reachable API server (any context) | none |
| `kind` / `minikube` / `k3d` installed | no |
| Manifests applied, pods scheduled, probes exercised | **not tested** |
| `kubectl apply --dry-run=client` | not run (no cluster credentials; client dry-run only validates syntax) |

The manifest is explicitly marked `UNVERIFIED` in its own header and describes PostgreSQL/Redis as
dev conveniences. It is a starting point, and this audit treats it as one.

## 2. What the manifest declares

- Namespace `rootlens`; ConfigMap `rootlens-config`; Secret `rootlens-secrets` (template values only).
- `Deployment/rootlens-api` — 2 replicas, non-root (uid 10001), read-only root filesystem, all
  capabilities dropped, CPU/memory limits, startup/liveness/readiness probes, `envFrom` config+secret.
- `Deployment/rootlens-worker` — 1 replica, same container hardening, **no probes**, no PDB.
- `Service/rootlens-api` (80 → 8000), `Ingress` (nginx, `proxy-buffering: off` for SSE).
- `HorizontalPodAutoscaler` on the API only (2–6, CPU 70%), `PodDisruptionBudget` minAvailable 1 (API only).
- `StatefulSet/postgres` (1 replica, 5Gi PVC), `Deployment/redis` (1 replica, AOF, no PVC).
- Services for both datastores.

## 3. Findings

Severity is impact-if-applied-as-is. Nothing below is a regression introduced by Stage 5; these are
pre-existing gaps found while auditing.

### F1 — Worker has no readiness, liveness or startup probe (high)
`Deployment/rootlens-worker` defines no probes at all. A worker whose event loop is alive but whose
queue consumer is wedged (for example a Redis connection in a half-open state) is never restarted;
Kubernetes only restarts a process that exits. The Stage 5 crash/takeover experiments rely on the
process exiting, which the code does correctly, but a *hang* is invisible to the platform.
**Fix:** add an exec/liveness probe that proves the consumer loop advanced (for example a heartbeat
key/last-tick file or a small HTTP endpoint), not merely that the process exists.

### F2 — No schema gate before the worker starts (high)
The load Compose stack deliberately makes `worker-load` depend on `api-load: service_healthy`
because the worker *propagates* `UndefinedTable` instead of retrying it (verified in Stage 5: without
the gate the worker crash-loops until the schema exists). Kubernetes has no `depends_on`; the worker
starts immediately and will `CrashLoopBackOff` on a fresh database until the API has created the
schema. This is survivable but noisy, and it interacts with `restartPolicy` backoff limits.
**Fix:** run migrations as a `Job`/`initContainer` and gate the worker on its completion, or make the
worker retry schema errors with bounded backoff. The current Compose answer is documented in
`infra/docker/docker-compose.loadtest.yml`.

### F3 — `ROOTLENS_SIM_SPEED: "20"` in the "production" ConfigMap compresses every TTL (high)
The manifest sets `ROOTLENS_ENVIRONMENT=production` together with `ROOTLENS_SIM_SPEED=20`. Every
time-derived control runs on the accelerated clock. **Measured in Stage 5:** under speed 20 a
3600-second JWT expires after ~180 real seconds, and the load runner had to re-authenticate
mid-run (`artifacts/stage5/scenario-c-20251130T051143Z.json`, status `complete` after the fix).
Approval and verification windows are compressed by the same factor, so approvals can expire before
an operator acts.
**Fix:** use `ROOTLENS_SIM_SPEED=1` (real time) in any manifest intended for a real deployment, and
keep the accelerated clock out of the production ConfigMap.

### F4 — Datastores run unhardened and unmanaged (high for production use)
`StatefulSet/postgres` and `Deployment/redis` have no `securityContext` (both run as root), no CPU or
memory requests/limits, and PostgreSQL has no liveness probe. Redis has `--appendonly yes` but **no
PVC**, so its AOF lives in the container filesystem and both the queue and the outbox cache are lost
when the pod is rescheduled. The manifest header already says these are dev conveniences; the risk
is that the file is copy-paste ready for someone who does not read the header.
**Fix:** managed PostgreSQL/Redis (or operators) for anything real; if kept in-cluster, add
`fsGroup`/`runAsUser`, resource bounds, a Redis PVC or a documented "queue is rebuildable, database is
not" statement, and a liveness probe for PostgreSQL.

### F5 — Secret template is committed with placeholder values (medium)
`Secret/rootlens-secrets` ships `CHANGE_ME` values for the database URL, JWT secret and passwords.
Placeholders cannot leak, but the object is applied as-is by anyone running `kubectl apply -f`, which
would create a cluster with a guessable JWT secret. There is no `ExternalSecret`/SOPS reference and no
guard that refuses a placeholder at startup.
**Fix:** delete the Secret from the manifest, create it out-of-band, and (optionally) add a startup
check that rejects `CHANGE_ME` and secrets shorter than 32 characters outside test environments.
`config.py` already refuses a missing JWT secret in production; it does not refuse a weak one.

### F6 — No NetworkPolicy; datastores are reachable namespace-wide (medium)
Any pod in `rootlens` (or any namespace, absent a default-deny) can reach PostgreSQL and Redis
directly, bypassing the API's authorization and audit path.
**Fix:** default-deny ingress in the namespace, allow `api`/`worker` → `postgres`/`redis` only.

### F7 — Ingress has no TLS and no explicit timeouts (medium)
`Ingress/rootlens` sets only `proxy-buffering: off` for SSE. No `tls:` block, no
`proxy-read-timeout`/`proxy-send-timeout`, so long-lived event streams rely on nginx defaults.
**Fix:** cert-manager or a managed certificate plus explicit stream timeouts.

### F8 — Worker has no PodDisruptionBudget and is not autoscaled (medium)
Only the API has a PDB and an HPA. A node drain can take the single worker down with no disruption
budget, and there is no scale-out policy for processing capacity. The single-replica choice is
documented as intentional while the simulator is in-process, which is a correctness constraint, not
a resilience one.
**Fix:** when the simulator is extracted, give the worker a PDB and an HPA driven by queue depth
(Redis stream lag) rather than CPU.

### F9 — Image is referenced by mutable tag (low)
Both Deployments use `rootlens:0.1.0` with no registry and no digest, which assumes a local image
and makes rollbacks ambiguous.
**Fix:** push to a registry and pin `@sha256:` digests; let CI own the tag.

### F10 — No `strategy`/`minReadySeconds`/graceful-shutdown tuning (low)
API Deployment uses default rolling update parameters; no `terminationGracePeriodSeconds` is set for
either workload. In-flight requests during a rollout rely on uvicorn's default shutdown behaviour.
**Fix:** set `minReadySeconds`, `maxUnavailable: 0`, and a grace period longer than the longest
request the API is expected to serve.

### F11 — Namespace has no Pod Security Admission labels (low)
The namespace is plain `v1/Namespace`. The API/worker containers already satisfy the restricted
profile; PostgreSQL/Redis do not (F4). Adding `pod-security.kubernetes.io/enforce: baseline` would
make the gap explicit and block regressions.
**Fix:** label the namespace `baseline` now, `restricted` once F4 is resolved.

### F12 — `readOnlyRootFilesystem` on the worker is unverified against its file writes (low, unverified)
The worker container sets `readOnlyRootFilesystem: true`. Stage 5 exercised the same image under
Compose (writable root) only. No code path was found that writes to the container filesystem
(reports and timelines are persisted in PostgreSQL), but this was **not tested under a read-only
root**, so treat it as an unverified assumption rather than a validated setting.
**Fix:** run the crash/handover scenario with `--read-only` plus a `/tmp` `emptyDir` and confirm.

## 4. What would be needed for a real validation

1. A disposable cluster (`kind` is sufficient) with `metrics-server` for the HPA.
2. Apply the manifest with a real Secret and `SIM_SPEED=1`.
3. Exercise: readiness gating on a cold database (F2), pod kill/eviction under load (F1, F8),
   read-only root filesystem (F12), NetworkPolicy enforcement (F6).
4. Record results the way Stage 5 records Compose results: raw JSON artifacts, not prose.

Until then, the only Kubernetes statement this project may make is: *the manifest is a reviewed
starting point that has never been applied*.
