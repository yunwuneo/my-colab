<div align="center">
  <h1>my-colab</h1>
  <p>面向 Google AI Ultra 订阅用户的 Google Colab <strong>按需启停（Scale-to-Zero）控制面与暗房遥测控制台</strong>，将云端 GPU 封装为随用随启、空闲自动释放的本地服务，显著减少 Compute Units（CU）空转浪费。</p>
  <p>FastAPI · Uvicorn · 原生 SSH 端口转发 · 多信号 VM 看门狗 · 零构建暗房 WebUI</p>
  <p>
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/FastAPI-0.115%2B-009688?style=flat-square" alt="FastAPI 0.115+" />
    <img src="https://img.shields.io/badge/google--colab--cli-0.8.1-F9AB00?style=flat-square" alt="google-colab-cli 0.8.1" />
    <img src="https://img.shields.io/badge/Scale--to--Zero-ComfyUI-2EA043?style=flat-square" alt="Scale-to-Zero · ComfyUI" />
  </p>
  <p><a href="#核心特性">核心特性</a> · <a href="#界面预览">界面预览</a> · <a href="#快速开始">快速开始</a> · <a href="#内置预设与配置">内置预设与配置</a> · <a href="#架构与已知边界">架构与已知边界</a> · <a href="#部署与运维">部署与运维</a></p>
  <img src="./docs/screenshots/hero-dashboard.png" alt="my-colab 暗房遥测控制台运行态" width="100%" />
</div>

## 核心特性

<table>
  <tr>
    <td width="33.3%" valign="top"><strong>按需启停 &amp; 防 CU 空转</strong><br />单飞状态机配合宿主机和 VM 双层看门狗，按 GPU 利用率、功耗增量、网络吞吐、ComfyUI 队列、日志和 keepalive 判定活动，支持阶段暂停、空闲与硬 TTL 释放、孤儿实例对账与销毁。</td>
    <td width="33.3%" valign="top"><strong>零隧道依赖的原生 SSH 反代</strong><br />通过 <code>colab ssh --proxy-mode</code> 在一条 SSH 连接上转发 ComfyUI 与 VM Agent 端口，同源直通 ComfyUI HTTP 和 WebSocket <code>/ws</code>，无需 ngrok 或 Cloudflare Tunnel。</td>
    <td width="33.3%" valign="top"><strong>实时暗房遥测与多流日志</strong><br />通过 SSE 推送 GPU 显存与功耗、CU 余额与实时费率、空闲倒计时，以及初始化、ComfyUI、看门狗和控制面 4 路增量日志。</td>
  </tr>
  <tr>
    <td width="33.3%" valign="top"><strong>离线画廊 &amp; 元数据解析</strong><br />自动同步 ComfyUI 出图到本地磁盘，以纯 Python 解析 PNG 中的 <code>prompt</code> 和 <code>workflow</code>，停机后仍可用 0 CU 检索出图和导出工作流。</td>
    <td width="33.3%" valign="top"><strong>无头 OAuth &amp; 纵深安全边界</strong><br />支持两步 PKCE Google OAuth 授权与续期、Ed25519 SSH 密钥管理，内置 scrypt 鉴权、默认拒绝的 ASGI 中间件、登录限流及 CSRF 和 SSRF 防护。</td>
    <td width="33.3%" valign="top"><strong>开箱预设 &amp; GPU 自动降级</strong><br />内置 4 套 ComfyUI、SDXL 和 FLUX 预设并支持自定义预设，按候选队列分配 GPU 并在分配失败时按规则降级，同时处理 <code>High-RAM</code> 约束。</td>
  </tr>
</table>

## 界面预览

<table>
  <tr>
    <td width="50%" valign="top" align="center">
      <img src="./docs/screenshots/launch-pad.png" alt="启动台的预设与 GPU 候选队列" width="100%" /><br />
      <strong>启动台（Launch Pad）</strong><br />
      <sub>选择预设、编排 GPU 降级队列并配置空闲停止与硬 TTL</sub>
    </td>
    <td width="50%" valign="top" align="center">
      <img src="./docs/screenshots/boot-pipeline.png" alt="冷启动进度、模型下载与日志终端" width="100%" /><br />
      <strong>冷启动管线与多流日志</strong><br />
      <sub>查看 5 步启动进度、模型拉取速度与 4 路实时终端日志</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top" align="center">
      <img src="./docs/screenshots/offline-gallery.png" alt="离线画廊中的搜索栏与已同步出图" width="100%" /><br />
      <strong>离线画廊（0 CU）</strong><br />
      <sub>停机后零消耗浏览已同步出图、检索 Prompt 并导出工作流</sub>
    </td>
    <td width="50%" valign="top" align="center">
      <img src="./docs/screenshots/system-settings.png" alt="系统页的 OAuth、SSH 密钥、代理及磁盘状态" width="100%" /><br />
      <strong>系统与凭证管理</strong><br />
      <sub>管理 Colab OAuth 与 Ed25519 SSH 密钥，查看代理和宿主机磁盘状态</sub>
    </td>
  </tr>
</table>

## 快速开始

宿主机需要 Python 3.12 或更新版本和 OpenSSH 客户端（VM 侧看门狗脚本仅依赖 Python 3.10+ 标准库）。

```bash
cd /opt/my-colab
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
umask 077
test -e .env || cp .env.example .env
.venv/bin/python -m app.cli hash-password
```

将生成的 scrypt 哈希填入 `.env` 的 `WEB_AUTH_PASSWORD_HASH`。通过 shell 加载 `.env` 时，用单引号包住整个哈希，保留其中的 `$`。默认用户名为 `admin`，登录时使用生成哈希前输入的密码。

```bash
.venv/bin/python -m app.cli check-config
.venv/bin/uvicorn app.main:create_app --factory --workers 1 --host 127.0.0.1 --port 8088 --no-proxy-headers --no-access-log
```

- **控制台**位于 `http://127.0.0.1:8088/_colab/`。
- **原生 ComfyUI** 位于同源的 `/`。运行时未就绪时显示引导页，就绪后自动刷新。

> [!NOTE]
> 首次使用 Colab，可运行 Phase 0 的 `.venv/bin/python scripts/00_auth_setup.py`，也可在网页登录后进入「系统」页，完成两步 OAuth 并初始化 Ed25519 SSH 密钥。启动 GPU 前可在控制台检查待处理的孤儿实例。访问受限模型时，在 `.env` 配置对应的 `HF_TOKEN` 或 `CIVITAI_TOKEN`。

## 内置预设与配置

### 内置预设

| 预设 ID | 名称 | GPU 候选顺序 | High-RAM | 内容 |
| --- | --- | --- | --- | --- |
| `pure-comfyui` | ComfyUI | T4, L4, A100, G4, H100 | 否 | 纯净 ComfyUI 环境，适合自备模型与工作流 |
| `sdxl-base` | SDXL Base 1.0 | T4, L4, A100, G4, H100 | 否 | 预置 `sd_xl_base_1.0.safetensors`（约 6.46 GiB） |
| `flux1-schnell-fp8` | FLUX.1 Schnell FP8 | L4, G4, A100, H100 | 否 | 预置 `flux1-schnell-fp8.safetensors`（约 16.05 GiB），适合 4 步工作流 |
| `flux1-dev-gguf` | FLUX.1 Dev GGUF | L4, T4, G4, A100, H100 | 是（仅 T4/A100 生效） | 含 `ComfyUI-GGUF`、Q4_K_S 模型、CLIP-L、T5 FP8 和受限 VAE（需 `HF_TOKEN`） |

内置预设定义在 [config/presets.yaml](./config/presets.yaml)，可在控制台的「预设」页管理自定义预设。

### 核心环境变量

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `WEB_AUTH_PASSWORD_HASH` | 未设置，必填 | Web 登录密码的 scrypt 哈希 |
| `WEB_AUTH_USERNAME` | `admin` | Web 登录用户名 |
| `IDLE_SECONDS` | `600` | 宿主机空闲停止阈值，单位为秒 |
| `VM_IDLE_BUFFER_SECONDS` | `90` | VM 空闲阈值在宿主机阈值上增加的秒数 |
| `HARD_TTL_SECONDS` | `10800` | 运行时硬时限，单位为秒 |
| `AUTO_ADOPT_ON_RESTART` | `true` | 服务重启时自动接管已记录的活动运行时 |
| `STOP_COLAB_ON_SERVICE_SHUTDOWN` | `false` | 服务退出时是否停止受管运行时 |
| `PUBLIC_ORIGIN` | 未设置 | 浏览器公开访问源，例如 `https://colab.example.net` |
| `COOKIE_SECURE` | `auto` | 按访问源是否为 HTTPS 设置 Secure Cookie，可显式设为 `true` 或 `false` |
| `PROXY_MAX_UPLOAD_MB` | `512` | 反代单次请求体上限，单位为 MiB |
| `OUTPUT_MIN_FREE_MB` | `512` | 同步出图时的最小磁盘可用空间，单位为 MiB |
| `OUTPUT_MAX_FILE_MB` | `2048` | 单个出图文件的同步上限，单位为 MiB |
| `HF_TOKEN` / `CIVITAI_TOKEN` | 未设置 | Hugging Face / Civitai 受限模型或认证下载所需的令牌 |

## 架构与已知边界

- **单进程、单 Worker、单活跃会话。** 必须以 `--workers 1` 运行。控制面同一时刻管理一个 Colab 运行时，并发启动请求返回 `409 Conflict`。
- **回环监听。** 应用默认绑定 `127.0.0.1:8088`，TLS 由公网入口终止。公网访问可配合 `frpc`，并将 `PUBLIC_ORIGIN` 设为浏览器访问的 HTTPS 源。
- **Phase 1 工作负载。** WebUI 控制面内置 ComfyUI 驱动。LM Studio / LM Link 仅用于 Phase 0 探针。
- **High-RAM 约束。** Colab 的高内存规格限于 `CPU`、`T4` 和 `A100`。调度至 `L4`、`G4` 或 `H100` 时，控制面会自动剥离 `high_mem`。

状态机、VM 协议和 API 详见 [ARCHITECTURE.md](./ARCHITECTURE.md)。

## 部署与运维

<details>
<summary><strong>systemd 生产服务部署</strong></summary>

首次部署时，以 root 创建专用账号 `my-colab`，并授予该账号对项目和运行数据的访问权限。

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin my-colab
chown -R my-colab:my-colab /opt/my-colab
```

使用现有服务账号时，对应修改模板中的 `User` 和 `Group`。服务账号需要读取 `.env` 和 `secrets/`，并能写入 `state/` 与 `outputs/`。模板将大小写 HTTP(S) 代理变量指向 `127.0.0.1:7890`。按宿主机网络调整这些变量，并在 `NO_PROXY` 和 `no_proxy` 中保留 `127.0.0.1,localhost,::1`。

在项目目录安装并启动服务。

```bash
sudo install -m 0644 deploy/my-colab.service /etc/systemd/system/my-colab.service
sudoedit /etc/systemd/system/my-colab.service
sudo systemctl daemon-reload
sudo systemctl enable --now my-colab
sudo systemctl status my-colab
curl -fsS http://127.0.0.1:8088/_colab/healthz
```

配置校验失败时，应用以退出码 `2` 结束，systemd 等待人工修正。使用 `sudo journalctl -u my-colab -f` 查看日志。修改 `.env` 后，以服务账号重新运行 `check-config`，通过后执行 `sudo systemctl restart my-colab`。

</details>

<details>
<summary><strong>frpc 远程 HTTPS 访问配置</strong></summary>

1. 将 [deploy/frpc-my-colab.toml.example](./deploy/frpc-my-colab.toml.example) 复制为私有配置，填写 frps 地址、端口、认证令牌和专用域名。保留 `localIP = "127.0.0.1"`、`localPort = 8088` 及 frpc 到 frps 的 TLS。
2. 将域名解析到公网入口，在入口终止 HTTPS，再将请求转发至 frps 的 HTTP vhost。在 `.env` 中设置 `PUBLIC_ORIGIN=https://colab.example.net`（替换为浏览器实际访问的源）和 `COOKIE_SECURE=true`。
3. 公网入口需保留原始 `Host`、传递 WebSocket Upgrade 请求头、关闭 SSE 响应缓冲，并将读超时设为至少 `60s`。上传上限应与 `PROXY_MAX_UPLOAD_MB` 一致，默认 `512 MiB`。
4. 重启 my-colab，再启动 frpc 或将配置交给现有 frpc 服务。

```bash
frpc -c ./frpc-my-colab.toml
```

远程控制台位于 `https://colab.example.net/_colab/`，ComfyUI 位于同源的 `/`。

</details>

<details>
<summary><strong>Phase 0 尖峰验证脚本（Spike Probes）</strong></summary>

运行时探针默认使用低消耗的 `--gpu T4`，并在退出、异常或收到 `Ctrl+C` 时调用 `colab stop` 清理新建会话。支持 `--keep` 的探针可显式保留会话，使用 `--reuse` 接入的已有会话由原操作者管理。

**`00_auth_setup.py`** 完成无头 Google OAuth，将 ADC 凭证以 `0600` 权限保存到 `secrets/colab_adc.json`，供 `colab --auth=adc` 使用，并初始化专用 Ed25519 SSH 密钥。无桌面 Keyring 的主机也可使用此流程，无需安装 `gcloud`。

```bash
# 交互式授权
.venv/bin/python scripts/00_auth_setup.py

# 两步式授权，适合远程终端
.venv/bin/python scripts/00_auth_setup.py --start
.venv/bin/python scripts/00_auth_setup.py --finish

# 查看账号信息、CU 余额与活跃会话
.venv/bin/python scripts/00_auth_setup.py --status
```

**`01_probe_runtime.py`** 验证 GPU 分配耗时、运行时生命周期、CU 费率、Hugging Face 下载速度与原生 SSH 端口转发。通过 T4 验证后，可按需测试 `A100`、`G4` 或 `H100`。

```bash
.venv/bin/python scripts/01_probe_runtime.py --gpu T4
.venv/bin/python scripts/01_probe_runtime.py --gpu A100
```

**`02_probe_lmlink.py`** 可选验证 LM Studio 无头守护进程 `llmster` 的 LM Link 连通性及退出时的下线清理，适用于 LLM/VLM。预认证可在 `.env` 中配置 `LMS_KEY_ID`、`LMS_PUBLIC_KEY` 和 `LMS_PRIVATE_KEY`，也可用浏览器交互配对。

```bash
.venv/bin/python scripts/02_probe_lmlink.py --gpu T4 --interactive-pair --hold-seconds 60
```

**`03_probe_watchdog.py`** 默认以 dry-run 验证 `DOWNLOADING` 阶段暂停、GPU 活动复位和空闲触发。`--real-unassign` 验证后台看门狗调用 `google.colab.runtime.unassign()` 释放实例。

```bash
.venv/bin/python scripts/03_probe_watchdog.py --gpu T4 --idle-seconds 20
.venv/bin/python scripts/03_probe_watchdog.py --gpu T4 --idle-seconds 20 --real-unassign
```

**`04_probe_comfyui.py`** 复用 Colab 预装的 PyTorch/CUDA 验证 ComfyUI 冷启动，以原生 SSH 将远端 `8188` 映射到本机回环地址，并检查 `/system_stats`、`/queue` 和 WebSocket `/ws`。可附加 `--download-url` 测量模型拉取速度。

```bash
.venv/bin/python scripts/04_probe_comfyui.py --gpu T4 --local-port 8188 --hold-seconds 60
.venv/bin/python scripts/04_probe_comfyui.py --gpu A100
```

</details>

<details>
<summary><strong>项目目录结构</strong></summary>

- `app/` · FastAPI 控制面、生命周期管理、ComfyUI 代理与出图同步
- `app/static/` · 零构建的登录页、启动引导页与暗房遥测控制台
- `config/presets.yaml` · 内置工作负载预设
- `deploy/` · systemd 服务与 frpc 配置模板
- `scripts/` · Phase 0 无头授权脚本与运行时探针
- `worker/watchdog.py` · 注入到 Colab VM 的多信号空闲与硬 TTL 看门狗
- `ARCHITECTURE.md` · Phase 1 状态机、VM 协议、安全边界与 API 契约

</details>
