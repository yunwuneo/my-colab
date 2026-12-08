# my-colab

面向 Google AI Ultra 订阅用户的 Google Colab **按需启停（Scale-to-Zero）** 控制面与监控工具，减少 GPU 空转带来的 Compute Units（CU）浪费。

## Phase 1 WebUI

控制台位于 `/_colab/`，可选择 GPU 和预设、查看启动进度与实时遥测、处理孤儿实例，并在运行时停止后浏览已同步到本机的出图。根路径 `/` 在 ComfyUI 就绪时提供其原生界面，等待期间显示引导页并在连接就绪后自动刷新。

### 本地启动

在 `/opt/my-colab` 安装依赖，生成 Web 登录密码的 scrypt 哈希，再配置 `.env`。

```bash
cd /opt/my-colab
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
umask 077
test -e .env || cp .env.example .env
.venv/bin/python -m app.cli hash-password
```

将命令输出原样填入 `.env` 的 `WEB_AUTH_PASSWORD_HASH`。通过 shell 加载 `.env` 时，用单引号包住整个哈希，保留其中的 `$`。`WEB_AUTH_USERNAME` 默认为 `admin`，网页登录使用配置的密码。

首次使用 Colab 时，可先运行下方的 Phase 0 授权脚本，也可在网页登录后打开「系统」，完成 Colab OAuth 并初始化 SSH 密钥。需要访问受限模型时，在 `.env` 配置对应的 `HF_TOKEN` 或 `CIVITAI_TOKEN`。

```bash
.venv/bin/python -m app.cli check-config
.venv/bin/uvicorn app.main:create_app --factory --workers 1 --host 127.0.0.1 --port 8088 --no-proxy-headers --no-access-log
```

打开 `http://127.0.0.1:8088/_colab/`。进程使用一个 worker 管理运行时状态。首次启动 GPU 前，可在系统页核对凭证与 SSH 密钥，并确认控制台中没有待处理的孤儿实例。

### systemd 部署

模板使用专用的 `my-colab` 服务账号。首次部署时以 root 执行下列命令，授予该账号对项目和运行数据的访问权限。

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin my-colab && chown -R my-colab:my-colab /opt/my-colab
```

若使用已有服务账号，请对应修改模板中的 `User` 和 `Group`。该账号需要读取 `.env` 和 `secrets/`，并可写入 `state/` 与 `outputs/`。模板的 HTTP(S) 代理指向本机 `127.0.0.1:7890`。按实际环境调整大小写代理变量，并在 `NO_PROXY` 和 `no_proxy` 中保留回环地址。

```bash
sudo install -m 0644 deploy/my-colab.service /etc/systemd/system/my-colab.service
sudoedit /etc/systemd/system/my-colab.service
sudo systemctl daemon-reload
sudo systemctl enable --now my-colab
sudo systemctl status my-colab
curl -fsS http://127.0.0.1:8088/_colab/healthz
```

应用在启动时校验配置。配置错误会以退出码 `2` 结束进程，systemd 会等待人工修正。可通过 `journalctl -u my-colab -f` 查看服务日志。修改 `.env` 后重新校验并重启服务。

### frpc 远程访问

复制 `deploy/frpc-my-colab.toml.example` 为私有 frpc 配置，填写 frps 地址、端口、认证令牌和专用域名。保留 `localIP = "127.0.0.1"` 与 `localPort = 8088`。将域名解析到公网入口，在入口终止 HTTPS，再将请求转发至 frps 的 HTTP vhost。frpc 连接按模板启用 TLS。

1. 在服务端 `.env` 设置 `PUBLIC_ORIGIN=https://colab.example.net`，替换为浏览器实际访问的源。HTTPS 部署可设置 `COOKIE_SECURE=true`。
2. 在公网入口保留原始 `Host` 并允许 WebSocket Upgrade，关闭 SSE 响应缓冲，读超时至少设为 `60s`。上传上限与 `PROXY_MAX_UPLOAD_MB` 保持一致，默认是 `512` MiB。
3. 重新启动 my-colab，执行 `frpc -c /path/to/frpc-my-colab.toml` 或将该配置交给现有 frpc 服务。远程控制台位于 `https://colab.example.net/_colab/`，ComfyUI 位于同源的 `/`。

## Phase 0 尖峰验证（Spike）

Phase 0 使用最小自清理脚本验证核心假设（所有脚本在退出或 `Ctrl+C` 时都会自动调用 `colab stop`，除非显式传入 `--keep`）。

### 1. 首次无头 Google OAuth 认证

本机无桌面 Keyring（`SecretService` 会报 `InitError`），因此使用 `scripts/00_auth_setup.py` 完成远程复制粘贴 OAuth 授权，并将凭证以 `0600` 权限保存到 `secrets/colab_adc.json`（已被 `.gitignore` 忽略），配合 `colab --auth=adc` 持久运行，无需安装 `gcloud`。同时会自动生成专用 Ed25519 SSH 密钥 `secrets/id_ed25519`（Colab 拒绝 RSA 密钥）。

```bash
# 交互式（推荐直接在终端执行）
/opt/my-colab/.venv/bin/python scripts/00_auth_setup.py

# 或两步式（便于远程终端）
/opt/my-colab/.venv/bin/python scripts/00_auth_setup.py --start
/opt/my-colab/.venv/bin/python scripts/00_auth_setup.py --finish

# 查看账号信息、CU 余额与活跃会话
/opt/my-colab/.venv/bin/python scripts/00_auth_setup.py --status
```

### 2. 验证 Colab 生命周期、CU 费率、HF 下载速度与原生 SSH 端口转发

默认使用 `--gpu T4`（低消耗），确认通畅后再测 `A100` / `G4` / `H100`：

```bash
/opt/my-colab/.venv/bin/python scripts/01_probe_runtime.py --gpu T4
/opt/my-colab/.venv/bin/python scripts/01_probe_runtime.py --gpu A100
```

> 原生 SSH 端口转发（基于 `colab ssh --proxy-mode`）可用于把 Colab 内的 **ComfyUI（8188）** 或任意 Web 服务直接安全映射到本机 `127.0.0.1`，无需 ngrok / Cloudflare Tunnel。

### 3. 验证 ComfyUI 极速冷启动 + 原生 SSH 转发 + `/ws`（生图 MVP 主线）

复用 Colab 预装 PyTorch/CUDA，避免重复安装几 GB 依赖；通过 `colab ssh --proxy-mode` 映射 `8188` 到本机并校验 `/system_stats`、`/queue`、`/ws`：

```bash
/opt/my-colab/.venv/bin/python scripts/04_probe_comfyui.py --gpu T4 --local-port 8188 --hold-seconds 60
# A100 / G4 / H100 实测（可选 --download-url 测大模型拉取速度）
/opt/my-colab/.venv/bin/python scripts/04_probe_comfyui.py --gpu A100
```

### 4. 验证 VM 内置空闲自毁 Watchdog

```bash
# 先 dry-run 验证 DOWNLOADING 暂停 + GPU 计算复位 + 空闲触发
/opt/my-colab/.venv/bin/python scripts/03_probe_watchdog.py --gpu T4 --idle-seconds 20

# 再验证 detached 进程能否真正调用 google.colab.runtime.unassign() 自我销毁
/opt/my-colab/.venv/bin/python scripts/03_probe_watchdog.py --gpu T4 --idle-seconds 20 --real-unassign
```

### 5. （可选）验证 LM Studio 无头守护进程（`llmster`）+ LM Link（仅限 LLM/VLM）

```bash
# 如需预认证 key，先 cp .env.example .env 并填写 LMS_KEY_ID / LMS_PUBLIC_KEY / LMS_PRIVATE_KEY
/opt/my-colab/.venv/bin/python scripts/02_probe_lmlink.py --gpu T4 --interactive-pair --hold-seconds 60
```

## 目录结构

- `app/`：FastAPI 控制面、生命周期管理、ComfyUI 代理与出图同步
- `app/static/`：零构建的登录页、启动引导页与暗房遥测控制台
- `config/presets.yaml`：内置工作负载预设
- `deploy/`：systemd 与 frpc 部署模板
- `scripts/00_auth_setup.py`：无头 OAuth2 授权与 Ed25519 密钥初始化
- `scripts/01_probe_runtime.py`：GPU 分配耗时、CU 实时费率、HF 带宽、SSH 端口转发验证
- `scripts/02_probe_lmlink.py`：（可选）`llmster` + `lms link` 连通性与下线清理验证
- `scripts/03_probe_watchdog.py`：内置空闲看门狗验证
- `scripts/04_probe_comfyui.py`：ComfyUI 冷启动耗时、原生 SSH 转发、HTTP + WebSocket `/ws` 验证
- `worker/watchdog.py`：注入到 Colab VM 的多信号空闲/硬 TTL 守护进程（支持 GPU 利用率、功耗增量、网速、ComfyUI `/queue`、日志 mtime、keepalive 续命与阶段暂停）
