# my-colab Architecture Specification (Phase 2: Image and Text Runtimes)

This document defines the architecture, module boundaries, state machine, VM protocol, security controls, and HTTP/SSE API contract for `my-colab`. All implementation, test, and review work MUST follow this specification.

---

## 1. High-Level Design & Phase 0 Hard Constraints

- A single-process (`uvicorn --workers 1`) FastAPI control plane on `127.0.0.1:8088` manages two scale-to-zero Colab workloads. The `image` slot serves ComfyUI through the reverse proxy. The `text` slot serves persistent chat through the authenticated chat API.
- **Upstream / Environment Constraints (verified in Phase 0)**:
  1. `HIGH_MEM_SUPPORTED = frozenset({"CPU", "T4", "A100"})`. `google-colab-cli==0.8.1` misses `G4` and `H100` in its internal guard; passing `--high-mem` for `L4`, `G4`, or `H100` fails with HTTP `400`. The control plane MUST strip `high_mem` for unsupported GPUs.
  2. `client.assign()` has blocking retries (`COLAB_CLI_ASSIGN_RETRIES=3`). Always set `COLAB_CLI_ASSIGN_RETRIES=0` and run single-attempt assignment inside a killable worker subprocess (`app/services/_assign_worker.py`) so cancellation is instant.
  3. `colab ssh --proxy-mode -s NAME` auto-creates a **new billed runtime** if `NAME` is absent from `state/colab_sessions.json`. `TunnelManager` MUST verify the session exists in `state/colab_sessions.json` before spawning SSH.
  4. Colab enforces concurrent SSH limits (`HTTP 429 already-active-session`). Use one SSH connection per runtime with dual `-L` forwards for the workload and `vm_agent` (`8189`). Retry with `--force` on 429.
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
│   └── presets.yaml                  # Built-in read-only ComfyUI and llama.cpp presets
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
│   │   └── repositories.py           # Runtime, gallery, authentication and chat persistence
│   ├── middleware/
│   │   └── auth_asgi.py              # Pure ASGI default-deny auth + CSRF/Origin + security headers (HTTP + WS)
│   ├── models/
│   │   ├── schemas.py                # REST / SSE Pydantic v2 schemas
│   │   └── presets.py                # Preset Pydantic v2 schemas (extra="forbid") + allowlists
│   ├── drivers/
│   │   ├── base.py                   # WorkloadDriver ABC
│   │   ├── registry.py               # Driver registry and slot defaults
│   │   ├── comfyui.py                # ComfyUIDriver implementation
│   │   └── llama_cpp.py              # LlamaCppDriver manifest and service endpoints
│   ├── services/
│   │   ├── colab_adapter.py          # Colab Tunnel API wrapper (ADC hot reload, ccu-info, assignments, unassign, upload, short exec)
│   │   ├── _assign_worker.py         # Short-lived killable subprocess for single assign attempt
│   │   ├── colab_oauth.py            # 2-step headless PKCE OAuth renewal (10m TTL, atomic 0600, redirect URL parser)
│   │   ├── preset_service.py         # Loads built-in presets.yaml + custom state/custom_presets.yaml
│   │   ├── tunnel_manager.py         # Single SSH dual -L forwarder, health monitor, 429 --force reconnect
│   │   ├── vm_agent_client.py        # Loopback HTTP client (trust_env=False) for worker/vm_agent.py
│   │   ├── session_manager.py        # RuntimeCoordinator and per-slot lifecycle
│   │   ├── chat_service.py           # Chat history, upstream stream, cancellation and export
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
│   │   ├── routes_chat.py            # Protected conversation and POST SSE endpoints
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
│   ├── bootstrap_comfyui.py          # Detached ComfyUI + custom_nodes + models installer & launcher
│   └── bootstrap_llama.py            # Pinned llama-server release and GGUF installer & launcher
├── scripts/                          # Existing Phase 0 probe scripts (preserved)
├── tests/                            # Offline pytest suite (0 CU cost)
├── secrets/                          # [gitignored, 0700] colab_adc.json, id_ed25519(.pub), .oauth_pending.json
├── state/                            # [gitignored, 0700] SQLite, Colab state, per-slot agent state, custom presets
└── outputs/                          # [gitignored] YYYY-MM-DD/<session_name>/<uuid>_<filename> + <uuid>.meta.json
```

---

## 3. Lifecycle State Machine & Concurrency

- `RuntimeCoordinator` owns shared Colab account state, orphan tracking and allocation serialization. The `image` and `text` `SlotManager` instances each own a session, lifecycle lock, run ID, SSH tunnel and watchdog state. Both workloads can be active together when Colab allows the allocations. Assignment and reconciliation share one allocation owner so a cancelled assignment from one slot cannot be mistaken for the other slot's work.
- The `image` slot uses `ComfyUIDriver` and defaults to `pure-comfyui`. The `text` slot uses `LlamaCppDriver` and defaults to `qwen3-8b-abliterated`. SQLite stores slot ownership on each session and in runtime state keys. Legacy control status fields continue to describe the image slot.
- **Primary `LifecycleState`**:
  `IDLE` → `ALLOCATING` → `BOOTSTRAPPING` → `DOWNLOADING` → `STARTING` → `READY` ↔ `BUSY` → `STOPPING` → `IDLE` | `ERROR`.
- **Orthogonal state**:
  - `tunnel_state`: `DISCONNECTED | CONNECTING | CONNECTED | RECONNECTING` (SSH reconnect MUST NOT drop session to `IDLE`).
  - `run_id`: Unique UUID per start/adopt; stale background tasks check `run_id` before mutating state.
  - `auth_state`: `OK | MISSING | EXPIRED | UNKNOWN`.
  - `orphans`: List of detected unmanaged Colab assignments (`recoverable_managed` vs `external_unknown`), surfaced as a top banner without corrupting `LifecycleState`.
- A slot's `lifecycle_lock = asyncio.Lock()` serializes state transitions and task spawning. Concurrent starts targeting the same active slot return `409 Conflict`.
- **Cancellation & ghost-assign protection**:
  - After entering `ALLOCATING` and acquiring the shared allocation owner—and before issuing Colab `assign`—snapshot `pre_assign_endpoints` via `list_assignments()` and persist `assign_baseline` and `assign_baseline_slot`.
  - Cancel kills `_assign_worker.py` immediately and runs post-assign reconciliation (rechecks at 0s, 2s & 8s using read-only `GET /tun/m/assign?nbh=...` lookups for pending `notebook_hash` values alongside `list_assignments()`). Only endpoints positively attributed to a pending `notebook_hash` (or local `StateStore` entry) are auto-`unassign()`ed; unattributed newly appeared endpoints (such as concurrent Colab web runtimes) are never blindly destroyed and remain surfaced in `orphans` (`external_unknown`) with `billing_warning=true` and `assign_baseline` retained until verified clear.
- **GPU Fallback**:
  - Strip `high_mem` unless `gpu in {"CPU", "T4", "A100"}`.
  - `502/503/504` or `ReadTimeout`: check local `StateStore` and read-only `GET /tun/m/assign?nbh=...` first (adopt only if positively bound to the current `notebook_hash`); if `list_assignments()` reveals any unattributed new endpoint, abort retries with `ambiguous_assignment` and trigger `scan_orphans()` rather than adopting an external runtime. Otherwise perform up to `per_gpu_retries=1` cancelable retry (5s) using the same `notebook_hash`, then fall back to next GPU.
  - `400`: skip GPU immediately to next candidate.
  - `412` (`TooManyAssignmentsError`): abort immediately and trigger orphan scan.
  - `401/403` / `RefreshError`: abort and set `auth_state = EXPIRED`.
- **Restart Policy**: Default `STOP_COLAB_ON_SERVICE_SHUTDOWN=false` and `AUTO_ADOPT_ON_RESTART=true` (re-adopts per-slot `kv_state` keys `slot:<slot>:active_endpoint` cleanly on restart, idempotently migrating legacy bare `active_endpoint`, `vm_armed_endpoint`, `uncleaned_endpoint` keys and `state/active_agent.json` to per-slot keys while maintaining the legacy `uncleaned_endpoint` compatibility mirror for `image`).

---

## 4. VM Communication & Detached Bootstrap Protocol

1. After `assign`, upload the watchdog, agent, and both bootstrap runners to `/content/.my_colab/` and a 32-byte random hex `agent_token` to `/tmp/my_colab_agent.token` (`0600`). Save `(endpoint, agent_token)` to `state/active_agent_{slot}.json` (`0600`).
2. Run one short `colab exec` that writes `/tmp/my_colab_phase=BOOTSTRAPPING`, launches detached `watchdog.py` and `vm_agent.py`, writes `/tmp/my_colab_meta.json` with the `slot` and `driver`, and returns their PIDs. The watchdog receives the control idle interval plus the configured buffer, the hard TTL, and a 1,800s paused-phase cap. Its workload signal is `--comfyui-queue-url http://127.0.0.1:8188/queue` or `--llama-slots-url http://127.0.0.1:8190/slots`. The agent listens on loopback `8189` and unlinks the token file after reading it.
3. Each `TunnelManager` verifies the runtime exists in `state/colab_sessions.json` and opens one SSH `-N -T` forwarding the driver's port (`8188` or `8190`) and the agent port (`8189`) to separate local loopback ports.
4. Control plane submits `POST http://127.0.0.1:<local_agent>/jobs/bootstrap` with manifest + temporary tokens (`HF_TOKEN`/`CIVITAI_TOKEN`).
   - `vm_agent.py` validates `X-Agent-Token` (`hmac.compare_digest`), rejects requests with `Origin` header (`403`), caps body at 1 MiB, and enforces runner/hook allowlists.
   - `vm_agent.py` passes the manifest and tokens to the selected bootstrap runner through an anonymous `stdin` pipe.
   - `bootstrap_comfyui.py` validates URLs/hosts (`urlparse(url).hostname` exact/suffix match; blocks private/link-local/metadata IPs), passes auth headers to `curl --config -` via stdin (NO `--location-trusted`), filters `torch/torchvision/torchaudio` from ComfyUI & custom_nodes requirements, downloads to `.part` with atomic `os.replace`, and updates `/tmp/my_colab_phase` + `/tmp/my_colab_bootstrap_status.json`.
   - `bootstrap_llama.py` checks pinned release sizes and SHA-256 hashes, validates and installs GGUF models, and starts `llama-server` on `127.0.0.1:8190`. Its alias is the runtime preset ID. It enables `/slots` and `/metrics`, disables the upstream web UI, and waits for `/health`. It records errors at `-lv 1` in `/tmp/llama_server.log` and adds a redacted summary of up to 200 characters when the process exits during startup. Built-in text presets use one upstream slot. Qwen presets split reasoning with `--reasoning-format deepseek`.
   - `vm_agent.py` redacts dynamic secrets and Bearer tokens in `/logs`. The control plane logs the slot, step, and error when the bootstrap job fails or is cancelled.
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

- SQLite uses `state/my_colab.db` with `0600` permissions and WAL mode. Schema v2 adds `sessions.slot`, `chat_conversations`, and `chat_messages` to the original runtime, auth, gallery and audit tables. Each message has a unique `(conversation_id, seq)`. Deleting a conversation cascades to its messages. An assistant message can reference the runtime session that generated it, including its preset, model alias and GPU.
- Conversation message counts, total tokens and latest message times are maintained in the same transactions as message writes. History edits and regenerations truncate the affected branch and create the streaming reply in one transaction. On startup, remaining `streaming` rows retain their checkpointed text and become `stopped` with `finish_reason=interrupted`, `error_code=server_restarted` and a completion timestamp. Startup recomputes the affected conversation totals.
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
| `/_colab/api/status` | `GET` | Auth | Full snapshot with `slots.image`, `slots.text`, `uncleaned_endpoints`, account data and legacy image fields |
| `/_colab/api/events` | `GET` | Auth | SSE stream (`snapshot`, `state_changed`, `log_chunk`, `download_progress`, `model_downloads`, `metrics`, `artifact_created`, `orphan_alert`, `error`, `ping`) |
| `/_colab/api/session/start` | `POST` | Auth | Start session with preset & overrides (`409` if busy/active) |
| `/_colab/api/session/cancel` | `POST` | Auth | Cancel provisioning/bootstrapping/downloading & clean up |
| `/_colab/api/session/stop` | `POST` | Auth | Graceful stop (`{force?, flush_outputs?}`) |
| `/_colab/api/session/keepalive` | `POST` | Auth | Touch keepalive / extend idle (`{extend_seconds?}`) |
| `/_colab/api/session/reconnect` | `POST` | Auth | Trigger SSH tunnel reconnect (`{force?}`) |
| `/_colab/api/slots/{slot}/{start,cancel,stop,keepalive,reconnect}` | `POST` | Auth | Target the `image` or `text` runtime explicitly |
| `/_colab/api/session/downloads` | `GET` | Auth | List the running ComfyUI VM's download queue and free space. Older agents return `200` with `supported: false`. |
| `/_colab/api/session/downloads` | `POST` | Auth | Queue an allowlisted HTTPS URL with `{url, path, overwrite?, sha256?, size_bytes?}`. Returns `202` with the new item and current queue. |
| `/_colab/api/session/downloads/{download_id}/cancel` | `POST` | Auth | Cancel a download UUID. Returns `200` after cancellation or `202` when cancellation is in progress. |
| `/_colab/api/logs` | `GET` | Auth | Incremental log fetch (`stream=bootstrap\|comfyui\|llama\|watchdog\|control`, `offset`, `limit`, optional `slot`) |
| `/_colab/api/ccu/refresh` | `POST` | Auth | Force refresh CU balance & eligible GPUs |
| `/_colab/api/orphans` | `GET` | Auth | List/refresh orphans (`?refresh=1`) |
| `/_colab/api/orphans/{endpoint}/probe` | `POST` | Auth | Explicit read-only `/tmp/my_colab_meta.json` check |
| `/_colab/api/orphans/{endpoint}/adopt?slot=` | `POST` | Auth | Adopt recoverable `my-colab` runtime (optional `slot=image\|text`) |
| `/_colab/api/orphans/{endpoint}/destroy` | `POST` | Auth | Force `unassign` endpoint |
| `/_colab/api/presets?driver=&slot=` | `GET` | Auth | List presets with optional `driver` (`comfyui\|llama_cpp`) and `slot` (`image\|text`) filters |
| `/_colab/api/presets` | `POST` | Auth | Create custom preset |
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

The `model_downloads` SSE event carries `{run_id, supported, items, vm_disk}` when the image slot's queue, agent capability, or VM disk totals change. The public queue omits credentials and includes a display URL with its query and fragment removed. The status snapshot exposes permitted destinations and source domains through `system.model_subdirs` and `system.download_domains`, along with token availability booleans in `system.tokens_configured`.

The loopback VM agent implements `GET /downloads`, `POST /downloads`, `POST /downloads/{id}/cancel` and `POST /downloads/cancel-all`. It runs one transfer at a time, keeps up to 16 queued tasks in FIFO order and retains 20 terminal records. The control plane requests cancellation before releasing the runtime. Advancing transfers and the first 300 seconds of verification count as activity for idle shutdown. The hard lifetime and workload lifecycle keep their existing rules.

## 9. Text Chat API

All paths below are relative to `/_colab/api/chat`. They use the existing session cookie and same-origin checks. Writes require `X-Requested-With: my-colab` and have a 1 MiB request body limit (`413`). Conversation history, settings, deletion and export are available while the text runtime is offline.

| Path | Method | Result |
|---|---|---|
| `/status` | `GET` | `{state, tunnel_state, service_ready, preset_id, gpu, active_generation}`. Service readiness requires `READY` or `BUSY` and a connected service forward. |
| `/conversations` | `GET` | `{items, total, limit, offset}`. `q` searches title, content and reasoning (up to 200 characters). `archived=0\|1\|all` defaults to `0`. `limit=50` accepts 1–200 and `offset=0` accepts nonnegative values. Items are pinned-first, then most recently updated, with up to 160 characters of `last_message_preview`. |
| `/conversations` | `POST` | `201` with the conversation. Optional `title`, `preset_id`, `system_prompt`, `sampling` and `enable_thinking`. Defaults to an unlocked `新对话`. A supplied title locks it. |
| `/conversations/{conv_id}` | `GET` | `{conversation, messages, has_more, active_generation}`. Return the latest `limit` messages (default 500) in ascending `seq` order. An exclusive `before_seq` fetches older messages. `active_generation` is `null` for other conversations. |
| `/conversations/{conv_id}` | `PATCH` | Updated conversation. Accepts the creation fields plus `title_locked`, `pinned` and `archived`. Setting a title locks it unless `title_locked` is supplied. `system_prompt: ""` or `null` clears the saved prompt. `sampling: null` clears sampling overrides. |
| `/conversations/{conv_id}` | `DELETE` | `{ok: true, id}` after cascading deletion. |
| `/conversations/batch-delete` | `POST` | `{deleted, missing, busy}` arrays of IDs for `{ids: [...]}` (1–200). Busy conversations are retained. |
| `/conversations/{conv_id}/messages` | `POST` | Append a user message and start streaming an assistant reply. |
| `/conversations/{conv_id}/messages/{msg_id}/regenerate` | `POST` | Replace the target assistant message at its original `seq`, remove successors and stream the replacement. The request body is optional. |
| `/conversations/{conv_id}/messages/{msg_id}/edit` | `POST` | Edit the target user message, remove successors and stream a fresh assistant reply. |
| `/conversations/{conv_id}/messages/{msg_id}` | `DELETE` | `{ok: true, id}`. With `truncate_after=1`, also delete all later messages in the same transaction. |
| `/conversations/{conv_id}/stop` | `POST` | `{stopped, message_id}`. `stopped` indicates a new cancellation request. On an idle conversation, `message_id` is `null`. |
| `/conversations/{conv_id}/export` | `GET` | Attachment with `format=md\|json` (default `md`), `include_reasoning=0\|1` (default `0`), `nosniff` and `no-store`. JSON includes `schema_version: 1`, `exported_at`, `conversation` and `messages`. Markdown includes runtime metadata, system prompt, roles and token statistics. |

Conversation and message objects expose parsed `sampling`. Missing conversation overrides appear as `{}` and a user message has `sampling: null`. Persisted timestamps are Unix seconds. Message rows include `status`, `finish_reason`, `error_code`, `content`, `reasoning_content`, nullable usage and timings, and runtime identifiers. JSON export omits `reasoning_content` by default. Attachment names are sanitized ASCII and fall back to `conversation` when the title contains no usable ASCII characters.

### 9.1 Generation requests and preflight

- Send and edit require `content` containing at least one non-whitespace character and at most 200,000 Unicode characters. The original whitespace is preserved. An unlocked title is set from the first user turn, with whitespace collapsed and a 40-character prefix plus `…` when needed. Editing the unlocked first turn recalculates that title.
- Generation accepts `system_prompt_override`, `system_prompt`, `preset_id`, `sampling` and `enable_thinking`. The prompt override takes precedence over the request and conversation prompt. An empty override suppresses the system message. A specified request or saved text preset supplies sampling defaults. The running preset supplies defaults when neither selects an existing preset. The running preset is always the upstream model alias. Sampling and thinking values are applied in preset, conversation, request order, skipping null values.
- `sampling` accepts `temperature`, `top_p`, `top_k`, `min_p`, `repeat_penalty`, `presence_penalty`, `frequency_penalty`, `max_tokens` and `stop`.
- Context uses ascending history with only `role` and `content`, skipping empty failed assistant rows. The upstream request uses `stream: true`, `stream_options.include_usage: true` and `cache_prompt: true`. Thinking goes through `chat_template_kwargs.enable_thinking` when specified.
- Missing conversations or messages return `404`. Invalid content or target role returns `422`. The single active generation occupies the text slot until persistence finishes. Concurrent generation attempts and deletion of a conversation or its messages during generation return `409` with `{detail: "generation_in_progress", conversation_id, message_id}`. An offline runtime returns `503` with `{error: "text_runtime_not_ready"}` and `Retry-After: 5`. Preflight runs before edits or regenerations can change history.

### 9.2 Streaming events and lifecycle

Read the POST response as SSE with `fetch`. It uses `Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-store` and `X-Accel-Buffering: no`.

| Event | `data` |
|---|---|
| `meta` | `{conversation_id, message_id, user_message_id, seq, preset_id, model_alias, gpu, started_at, title}`. Status and detail use the same active generation fields without `title`. |
| `reasoning` | `{message_id, text}` from upstream `delta.reasoning_content`. |
| `delta` | `{message_id, text}` from upstream `delta.content`, including any literal `<think>` text. |
| `done` | `{conversation_id, message_id, status, finish_reason, error_code, message}`. `message` is the complete persisted assistant row. |
| `error` | Same fields as `done`, with `status: "error"` and an `error_code`. `message` contains the saved partial reply or `null` if persistence itself failed. |
| `ping` | `{server_ts}` at a 15-second interval while streaming. |

`ChatService` streams from `http://127.0.0.1:<text_service_port>/v1/chat/completions` using a separate HTTP client. The producer uses a bounded queue, checkpoints new text every 2s and refreshes keepalive at 30s intervals. The control-plane watchdog uses the chat activity flag and the VM watchdog polls `/slots`. A reply retains at most 512,000 characters across content and reasoning. Exceeding the cap closes the upstream and persists `stopped` with `finish_reason=length_limit`. The terminal `message` is the authoritative reply, including text received shortly before the connection closed or the cap was reached.

Upstream `[DONE]` persists `completed`. Explicit stop closes the upstream and saves `stopped` with `finish_reason=cancelled`. `ChatStreamResponse` always watches ASGI `receive()` for `http.disconnect` concurrently under both ASGI 2.3 and 2.4 so silent upstream streams cancel immediately without waiting for the 15s `ping`; disconnect waits up to 2s for the same independent persistence task, using `client_disconnected` as the finish reason. Final SQLite writes retry up to 3 times (`0.05s`, `0.15s`, `0.35s`) on `sqlite3.OperationalError`; if persistence still fails, subsequent `send`, `edit`, `regenerate`, or `delete` calls on that conversation (when no producer is active) automatically recover any residual `streaming` rows to `stopped` (`finish_reason=interrupted`, `error_code=persistence_failed`) and recompute aggregates. Runtime cleanup and control-plane shutdown use `runtime_stopped` and `server_shutdown`, with a 3s wait bound. The control plane proceeds with runtime teardown when that wait expires. Upstream failures save partial text and use `context_length_exceeded`, `model_loading_or_busy`, `generation_timeout`, `upstream_disconnected` or `generation_failed`. Prompts, reasoning and model output are kept out of control logs and audit details.
