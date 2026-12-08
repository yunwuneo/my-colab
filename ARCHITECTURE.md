# my-colab Architecture Specification (Phase 1: ComfyUI WebUI MVP)

This document defines the canonical architecture, module boundaries, state machine, VM protocol, security controls, and HTTP/SSE API contract for `my-colab` Phase 1. All implementation, test, and review work MUST follow this specification.

---

## 1. High-Level Design & Phase 0 Hard Constraints

- **Goal**: Single-process (`uvicorn --workers 1`) FastAPI control plane + reverse proxy (`127.0.0.1:8088`) enabling scale-to-zero GPU workloads on Google Colab (Phase 1: ComfyUI; Phase 2-ready via `WorkloadDriver`).
- **Upstream / Environment Constraints (verified in Phase 0)**:
  1. `HIGH_MEM_SUPPORTED = frozenset({"CPU", "T4", "A100"})`. `google-colab-cli==0.8.1` misses `G4` and `H100` in its internal guard; passing `--high-mem` for `L4`, `G4`, or `H100` fails with HTTP `400`. The control plane MUST strip `high_mem` for unsupported GPUs.
  2. `client.assign()` has blocking retries (`COLAB_CLI_ASSIGN_RETRIES=3`). Always set `COLAB_CLI_ASSIGN_RETRIES=0` and run single-attempt assignment inside a killable worker subprocess (`app/services/_assign_worker.py`) so cancellation is instant.
  3. `colab ssh --proxy-mode -s NAME` auto-creates a **new billed runtime** if `NAME` is absent from `state/colab_sessions.json`. `TunnelManager` MUST verify the session exists in `state/colab_sessions.json` before spawning SSH.
  4. Colab enforces concurrent SSH limits (`HTTP 429 already-active-session`). Use a **single SSH connection with dual `-L` port forwards** (ComfyUI `8188` + `vm_agent` `8189`), and retry with `--force` on 429.
  5. `colab_cli.auth._get_adc_credentials()` calls `sys.exit(1)` on invalid credentials and `CcuInfo` drops `eligibleGpus`. Construct `AuthorizedSession` directly via `Credentials.from_authorized_user_file` and parse `eligibleGpus` explicitly.
  6. Local `.venv` specifics:
     - `httpx`: ALWAYS pass `trust_env=False` for loopback (`127.0.0.1`) tunnel requests so `mihomo` proxy (`127.0.0.1:7890`) never intercepts local traffic.
     - `websockets` (v16+): ALWAYS pass `proxy=None`, `max_size=32 * 1024 * 1024`, and `additional_headers=...`.
     - `worker/*.py`: MUST remain **Python 3.10+ stdlib-only** (Colab VMs run Python 3.11–3.13 while host runs 3.14).
  7. `worker/watchdog.py` MUST be launched via `colab exec` (inheriting Jupyter kernel environment so `google.colab.runtime.unassign()` works), NOT via SSH login shell.

---

## 2. Directory Layout & Module Boundaries

```text
/opt/my-colab/
├── ARCHITECTURE.md
├── AGENTS.md
├── README.md
├── requirements.txt
├── .env.example
├── .gitignore
├── config/
│   └── presets.yaml                  # Built-in read-only ComfyUI presets (Pydantic validated)
├── deploy/
│   ├── my-colab.service              # systemd unit (--workers 1, mihomo proxy + NO_PROXY, UMask=0077)
│   └── frpc-my-colab.toml.example    # frpc template + TLS/WS/SSE/upload notes
├── app/
│   ├── __init__.py
│   ├── main.py                       # FastAPI lifespan, ASGI auth middleware, route wiring
│   ├── cli.py                        # `python -m app.cli hash-password` / `check-config`
│   ├── core/
│   │   ├── config.py                 # Env loading, paths, fail-closed checks, constants
│   │   ├── logging.py                # Structured logging + global secret redaction formatter
│   │   ├── security.py               # scrypt hash, HMAC cookies, CSRF/Origin, URL/SSRF/path validation
│   │   └── events.py                 # In-process SSE EventBus (bounded per-subscriber queues)
│   ├── db/
│   │   ├── database.py               # SQLite WAL connection (0600), schema migrations
│   │   └── repositories.py           # CRUD for sessions, artifacts, auth_sessions, cu_snapshots, audit_events, kv_state
│   ├── middleware/
│   │   └── auth_asgi.py              # Pure ASGI default-deny auth + CSRF/Origin + security headers (HTTP + WS)
│   ├── models/
│   │   ├── schemas.py                # REST / SSE Pydantic v2 schemas
│   │   └── presets.py                # Preset Pydantic v2 schemas (extra="forbid") + allowlists
│   ├── drivers/
│   │   ├── base.py                   # WorkloadDriver ABC (Phase 2 LM Link ready)
│   │   ├── registry.py               # Driver registry
│   │   └── comfyui.py                # ComfyUIDriver implementation
│   ├── services/
│   │   ├── colab_adapter.py          # Colab Tunnel API wrapper (ADC hot reload, ccu-info, assignments, unassign, upload, short exec)
│   │   ├── _assign_worker.py         # Short-lived killable subprocess for single assign attempt
│   │   ├── colab_oauth.py            # 2-step headless PKCE OAuth renewal (10m TTL, atomic 0600, redirect URL parser)
│   │   ├── preset_service.py         # Loads built-in presets.yaml + custom state/custom_presets.yaml
│   │   ├── tunnel_manager.py         # Single SSH dual -L forwarder, health monitor, 429 --force reconnect
│   │   ├── vm_agent_client.py        # Loopback HTTP client (trust_env=False) for worker/vm_agent.py
│   │   ├── session_manager.py        # Lifecycle state machine, single-flight lock, GPU fallback, cancel rollback, orphan adoption
│   │   ├── watchdog_ctrl.py          # Control-plane idle/TTL watchdog + periodic CU & status polling
│   │   ├── output_syncer.py          # ComfyUI /ws + /history artifact sync, pure-Python PNG/JPEG/WEBP metadata parser, pre-stop flush
│   │   ├── proxy_service.py          # Streaming HTTP + bidirectional WS reverse proxy + active-traffic filter
│   │   └── rate_limiter.py           # Per-IP + global login rate limiter with bounded LRU memory
│   ├── api/
│   │   ├── routes_auth.py
│   │   ├── routes_control.py
│   │   ├── routes_orphans.py
│   │   ├── routes_presets.py
│   │   ├── routes_outputs.py
│   │   ├── routes_oauth.py
│   │   └── routes_proxy.py           # Catch-all reverse proxy (registered LAST)
│   └── static/                       # Zero-build native HTML5 + CSS3 + ES Modules mounted at /_colab/
│       ├── index.html
│       ├── login.html
│       ├── gate.html                 # Darkroom cold-start/idle splash served on `/` when not READY
│       ├── assets/icons.svg
│       ├── css/{tokens,base,layout,components,views}.css
│       └── js/{main,store,api,sse}.js + utils/ + components/
├── worker/                           # Python 3.10+ stdlib-only scripts uploaded to /content/.my_colab/
│   ├── watchdog.py                   # Backward-compatible enhanced multi-signal watchdog
│   ├── vm_agent.py                   # 127.0.0.1:8189 sidecar HTTP server (X-Agent-Token auth)
│   └── bootstrap_comfyui.py          # Detached ComfyUI + custom_nodes + models installer & launcher
├── scripts/                          # Existing Phase 0 probe scripts (preserved)
├── tests/                            # Offline pytest suite (0 CU cost)
├── secrets/                          # [gitignored, 0700] colab_adc.json, id_ed25519(.pub), .oauth_pending.json
├── state/                            # [gitignored, 0700] my_colab.db, colab_sessions.json, session_secret.key, active_agent.json, custom_presets.yaml
└── outputs/                          # [gitignored] YYYY-MM-DD/<session_name>/<uuid>_<filename> + <uuid>.meta.json
```

---

## 3. Lifecycle State Machine & Concurrency

- **Primary `LifecycleState`**:
  `IDLE` → `ALLOCATING` → `BOOTSTRAPPING` → `DOWNLOADING` → `STARTING` → `READY` ↔ `BUSY` → `STOPPING` → `IDLE` | `ERROR`.
- **Orthogonal state**:
  - `tunnel_state`: `DISCONNECTED | CONNECTING | CONNECTED | RECONNECTING` (SSH reconnect MUST NOT drop session to `IDLE`).
  - `run_id`: Unique UUID per start/adopt; stale background tasks check `run_id` before mutating state.
  - `auth_state`: `OK | MISSING | EXPIRED | UNKNOWN`.
  - `orphans`: List of detected unmanaged Colab assignments (`recoverable_managed` vs `external_unknown`), surfaced as a top banner without corrupting `LifecycleState`.
- **Single-flight lock**: `lifecycle_lock = asyncio.Lock()` guards ONLY in-memory state transitions and task spawning (microseconds; never held across network I/O or subprocess waits). Concurrent `POST /start` returns `409 Conflict`.
- **Cancellation & ghost-assign protection**:
  - Before `ALLOCATING`, snapshot `pre_assign_endpoints` via `list_assignments()`.
  - Cancel kills `_assign_worker.py` immediately and runs post-assign reconciliation (diff against `pre_assign_endpoints`, `unassign()` any newly appeared endpoint, recheck after 2s & 8s).
- **GPU Fallback**:
  - Strip `high_mem` unless `gpu in {"CPU", "T4", "A100"}`.
  - `502/503/504` or `ReadTimeout`: reconcile `list_assignments()` first (adopt if actually allocated), else up to `per_gpu_retries=1` cancelable retry (5s), then fall back to next GPU.
  - `400`: skip GPU immediately to next candidate.
  - `412` (`TooManyAssignmentsError`): abort immediately and trigger orphan scan.
  - `401/403` / `RefreshError`: abort and set `auth_state = EXPIRED`.
- **Restart Policy**: Default `STOP_COLAB_ON_SERVICE_SHUTDOWN=false` and `AUTO_ADOPT_ON_RESTART=true` (re-adopts `kv_state.active_endpoint` cleanly on restart).

---

## 4. VM Communication & Detached Bootstrap Protocol

1. After `assign`, upload `watchdog.py`, `vm_agent.py`, `bootstrap_comfyui.py` to `/content/.my_colab/` and a 32-byte random hex `agent_token` to `/tmp/my_colab_agent.token` (`0600`); save `(endpoint, agent_token)` to `state/active_agent.json` (`0600`).
2. Run **one short `colab exec`** (`timeout=25s`) that writes `/tmp/my_colab_phase=BOOTSTRAPPING`, spawns detached `watchdog.py` (`--idle-seconds = ctrl_idle + 90`, `--max-lifetime-seconds = ctrl_ttl`, `--paused-phase-max-seconds = 1800`, `--comfyui-queue-url http://127.0.0.1:8188/queue`), spawns detached `vm_agent.py --host 127.0.0.1 --port 8189 --token-file /tmp/my_colab_agent.token` (which unlinks the token file immediately after reading it into memory), writes `/tmp/my_colab_meta.json` (`created_by="my-colab"`), and returns PIDs JSON.
3. `TunnelManager` verifies session exists in `state/colab_sessions.json` and opens single SSH `-N -T` with `-L 127.0.0.1:<local_comfy>:127.0.0.1:8188 -L 127.0.0.1:<local_agent>:127.0.0.1:8189`.
4. Control plane submits `POST http://127.0.0.1:<local_agent>/jobs/bootstrap` with manifest + temporary tokens (`HF_TOKEN`/`CIVITAI_TOKEN`).
   - `vm_agent.py` validates `X-Agent-Token` (`hmac.compare_digest`), rejects requests with `Origin` header (`403`), caps body at 1 MiB, and enforces runner/hook allowlists.
   - `vm_agent.py` passes manifest + tokens to `bootstrap_comfyui.py` via **anonymous `stdin` pipe** (never disk, never argv, never ComfyUI env).
   - `bootstrap_comfyui.py` validates URLs/hosts (`urlparse(url).hostname` exact/suffix match; blocks private/link-local/metadata IPs), passes auth headers to `curl --config -` via stdin (NO `--location-trusted`), filters `torch/torchvision/torchaudio` from ComfyUI & custom_nodes requirements, downloads to `.part` with atomic `os.replace`, and updates `/tmp/my_colab_phase` + `/tmp/my_colab_bootstrap_status.json`.
   - `vm_agent.py` redacts dynamic secrets & Bearer tokens in `/logs`.
5. `worker/watchdog.py` enhancements (100% backward-compatible with `scripts/03_probe_watchdog.py`):
   - Add `"STARTING"` to `PAUSED_PHASES`.
   - Add `--paused-phase-max-seconds` (default `0` disabled; Phase 1 passes `1800`).
   - Retry `runtime.unassign()` up to 5 times (15s interval) instead of exiting on first failure.
   - Truncate `/tmp/my_colab_watchdog.log` when exceeding 5 MiB.

---

## 5. Reverse Proxy & ComfyUI Integration

- **No HTML rewriting / no iframe**: Native ComfyUI is served directly at `/` in a named tab (`target="my_colab_comfyui"`).
- **Non-READY `/` handling**:
  - Browser HTML navigation (`GET` + `Accept: text/html`) renders `app/static/gate.html` (Darkroom status/progress splash with SSE auto-reload when READY).
  - Non-HTML/API requests return `503` JSON `{"error": "runtime_not_ready", "state": ..., "tunnel_state": ...}` + `Retry-After: 5`.
- **HTTP Streaming**: `httpx.AsyncClient(trust_env=False, follow_redirects=False)`, `content=request.stream()`, upload cap `PROXY_MAX_UPLOAD_MB` (default `512`, returns `413`), `StreamingResponse(resp.aiter_raw(), background=BackgroundTask(resp.aclose))`, strip hop-by-hop headers & **strip `my_colab_session` from `Cookie`**, rewrite `Host`/`Origin`/`Referer` and loopback `Location`.
- **WebSocket**: Pure ASGI auth + `Origin` check before `accept()`; `websockets.asyncio.client.connect(..., proxy=None, max_size=32*1024*1024, additional_headers=...)`; bidirectional text + binary frames.
- **Idle Activity Filter**: Ignore `/queue`, `/system_stats`, `/prompt` GET, `/internal/logs/raw`, WS ping/pong, and internal `OutputSyncer` requests. Count `POST/PUT/DELETE`, user WS client frames, non-empty ComfyUI queue, manual keepalive, and VM GPU utilization/power. Throttle VM `/keepalive` forwarding to once per 30s.

---

## 6. Security Controls (Internet-Exposed via `frpc`)

- **Fail-closed startup**: Refuse startup (exit code 2) if `WEB_AUTH_PASSWORD_HASH` is unset. Generate `state/session_secret.key` (`0600`) automatically if `SESSION_SECRET` is unset.
- **Password hash**: `hashlib.scrypt` (`n=16384, r=8, p=1`), format `scrypt$16384$8$1$<salt_b64>$<hash_b64>`, constant-time comparison via `hmac.compare_digest`. Generate via `python -m app.cli hash-password`.
- **Session Cookie**: `my_colab_session` = `v1.<sid>.<exp>.<hmac>`, `sha256(sid)` stored in SQLite `auth_sessions` for immediate revocation on logout or password change. `HttpOnly`, `SameSite=Lax`, `Path=/`, `COOKIE_SECURE=auto|true|false`.
- **Pure ASGI default-deny middleware** (NOT `BaseHTTPMiddleware`): Allows ONLY `GET /_colab/healthz`, `GET /_colab/login`, `POST /_colab/api/auth/login`, `GET /_colab/css/tokens.css`, `GET /_colab/css/base.css`, `GET /_colab/css/components.css`, `GET /_colab/css/views.css`, `GET /_colab/js/login.js`, `GET /_colab/assets/icons.svg`, `GET /_colab/favicon.ico`. Rejects unauthenticated HTTP (HTML→302 `/_colab/login?next=...` with open-redirect guard; API→401) and WS handshakes (401/403 before accept).
- **Rate Limiting**: Per-IP `5/15m` + global `20/15m`, only trusting `X-Forwarded-For` from `TRUSTED_PROXIES` (`127.0.0.1,::1`), bounded LRU map.
- **CSRF & CSWSH**: Mutating HTTP requests & WS handshakes MUST pass same-origin `Origin`/`Referer`/`Sec-Fetch-Site` check; mutating `/_colab/api/*` (except login) additionally require `X-Requested-With: my-colab`.
- **Allowlists & SSRF**: Strict Pydantic `extra="forbid"` for presets, HTTPS-only allowlisted download domains (`huggingface.co`, `hf.co`, `civitai.com`, `github.com`, `raw.githubusercontent.com`, `objects.githubusercontent.com`, `release-assets.githubusercontent.com`), private/metadata IP blocking, `/content/ComfyUI/models/<subdir>` containment, GitHub custom_nodes URL validation, safe `extra_comfy_args` allowlist, UUID artifact lookup, inline serving restricted to raster images/video (`png/jpg/jpeg/webp/gif/mp4/webm`; `.svg`/`.html` forced `attachment` + `nosniff`).

---

## 7. Data Storage & Output Sync

- **SQLite (`state/my_colab.db`, `0600`, `WAL`)**: Tables `kv_state`, `auth_sessions`, `sessions`, `artifacts` (with `UNIQUE(session_id, prompt_id, node_id, remote_subfolder, remote_filename)`), `cu_snapshots`, `audit_events`.
- **Output Sync**: Background WS listener on `ws://127.0.0.1:<local_comfy>/ws?clientId=my-colab-syncer` (`proxy=None`) + 15s `/history` reconciliation. Downloads `type=="output"` files (`images/gifs/videos/audio`) with concurrency 2 to `.part` → atomic rename into `outputs/YYYY-MM-DD/<session_name>/<uuid>_<safe_name>`. Parses image dimensions + PNG `tEXt`/`iTXt` ComfyUI `prompt`/`workflow` chunks in pure Python (no Pillow) and writes `<uuid>.meta.json`. Pre-stop `flush(timeout=30s)` drains queue before `unassign()` (always proceeds to `unassign()` on timeout).

---

## 8. Unified Control Plane API Contract

| Endpoint | Method | Auth | Purpose |
|---|---|---|---|
| `/_colab/healthz` | `GET` | Public | Minimal `{"status": "ok"}` |
| `/_colab/login` | `GET` | Public | Login page |
| `/_colab/api/auth/login` | `POST` | Public | Login (`{password, username?}`), sets cookie |
| `/_colab/api/auth/logout` | `POST` | Auth | Revokes session & clears cookie |
| `/_colab/api/auth/me` | `GET` | Auth | Current auth info |
| `/_colab/api/status` | `GET` | Auth | Full snapshot (`server_ts`, `state`, `tunnel_state`, `auth_state`, `session`, `watchdog`, `job`, `ccu`, `orphans`, `disk`, `system`, `billing_warning`, `uncleaned_endpoint`) |
| `/_colab/api/events` | `GET` | Auth | SSE stream (`snapshot`, `state_changed`, `log_chunk`, `download_progress`, `metrics`, `artifact_created`, `orphan_alert`, `error`, `ping`) |
| `/_colab/api/session/start` | `POST` | Auth | Start session with preset & overrides (`409` if busy/active) |
| `/_colab/api/session/cancel` | `POST` | Auth | Cancel provisioning/bootstrapping/downloading & clean up |
| `/_colab/api/session/stop` | `POST` | Auth | Graceful stop (`{force?, flush_outputs?}`) |
| `/_colab/api/session/keepalive` | `POST` | Auth | Touch keepalive / extend idle (`{extend_seconds?}`) |
| `/_colab/api/session/reconnect` | `POST` | Auth | Trigger SSH tunnel reconnect (`{force?}`) |
| `/_colab/api/logs` | `GET` | Auth | Incremental log fetch (`stream=bootstrap\|comfyui\|watchdog\|control`, `offset`, `limit`) |
| `/_colab/api/ccu/refresh` | `POST` | Auth | Force refresh CU balance & eligible GPUs |
| `/_colab/api/orphans` | `GET` | Auth | List/refresh orphans (`?refresh=1`) |
| `/_colab/api/orphans/{endpoint}/probe` | `POST` | Auth | Explicit read-only `/tmp/my_colab_meta.json` check |
| `/_colab/api/orphans/{endpoint}/adopt` | `POST` | Auth | Adopt recoverable `my-colab` runtime |
| `/_colab/api/orphans/{endpoint}/destroy` | `POST` | Auth | Force `unassign` endpoint |
| `/_colab/api/presets` | `GET/POST` | Auth | List all presets / create custom preset |
| `/_colab/api/presets/{preset_id}` | `PUT/DELETE` | Auth | Update / delete custom preset (built-ins read-only) |
| `/_colab/api/outputs` | `GET` | Auth | Paginated/filtered offline gallery |
| `/_colab/api/outputs/sync` | `POST` | Auth | Trigger immediate `/history` sync |
| `/_colab/api/outputs/{id}` | `GET/DELETE` | Auth | Artifact metadata detail / delete artifact + file |
| `/_colab/api/outputs/{id}/file` | `GET` | Auth | Serve artifact (`ETag`, `Cache-Control`, `?download=1`) |
| `/_colab/api/outputs/batch-delete` | `POST` | Auth | Batch delete artifacts (`{ids: [...]}`) |
| `/_colab/api/colab-auth/status` | `GET` | Auth | Colab ADC & whoami status |
| `/_colab/api/colab-auth/start` | `POST` | Auth | Start 2-step PKCE OAuth (`flow_id`, `auth_url`, `expires_in`) |
| `/_colab/api/colab-auth/finish` | `POST` | Auth | Exchange auth code or pasted redirect URL, verify refresh, atomic `0600` save |
| `/_colab/api/system/ssh-key/ensure` | `POST` | Auth | Ensure Ed25519 keypair & return SHA256 fingerprint |
| `/{path:path}` | `ANY / WS` | Auth | Reverse proxy to ComfyUI (or `gate.html` / `503` when not READY) |
