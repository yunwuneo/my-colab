# AGENTS.md — my-colab 开发与子代理协作规范

> 本文件基于 `https://raw.githubusercontent.com/yunwuneo/skills/refs/heads/main/dev/sub-agents/SKILLS.md` 整理，并结合 `my-colab` 项目当前技术栈与实际结构完成适配。若与上游模板存在技术栈差异，以本文件及项目实际情况为准。

---

## 0. 项目概览与特定约束

- **项目定位**：面向 Google AI Ultra 订阅用户的 Google Colab **按需启停（Scale-to-Zero）** 控制面与监控工具，减少 GPU 空转带来的 Compute Units（CU）浪费。
- **当前技术栈**：
  - 后端 / 控制面 / 脚本：Python（`/opt/my-colab/.venv/bin/python`）、`google-colab-cli`、`FastAPI`、`uvicorn`、`httpx`、`websockets`、`PyYAML`、`pytest`（详见 `requirements.txt`）。
  - VM 侧守护进程：`worker/watchdog.py`（注入到 Colab VM 的多信号空闲/硬 TTL 看门狗）。
  - 探针与认证脚本：`scripts/00_auth_setup.py` ~ `scripts/04_probe_comfyui.py` 及 `scripts/_common.py`。
  - 前端：后续按阶段引入的 WebUI。
- **核心安全与资源约束**：
  - **凭证隔离**：`secrets/`（含 `colab_adc.json`、Ed25519 SSH 密钥）、`state/` 与 `.env` 均属本地敏感数据，严禁提交到 Git、严禁打印私钥或 Token 内容。
  - **防 CU 空转**：任何涉及拉起 Colab GPU 运行时的脚本、服务或集成测试，必须具备退出/异常自动清理（`colab stop` 或 VM 侧 `unassign`）机制，测试默认优先使用低消耗 `--gpu T4`。
  - **架构参考**：当前仓库尚无独立 `ARCHITECTURE.md`，架构边界以 `README.md` 与现有模块职责为准；若后续新增 `ARCHITECTURE.md`，子代理须同步遵循。

---

## 1. 角色分工与模型路由表

| 角色 | 适用任务范围 | 指定 Provider / Model / 参数 | 降级策略 |
|---|---|---|---|
| **指挥官（Coordinator）** | 需求对齐、任务拆解、进度统筹、汇总验收、最终决策 | 主会话模型 | — |
| **代码审查 / 架构评审子代理** | 架构方案评审、关键技术选型把关、阶段代码 Review、安全性与边界检查 | **Google Antigravity** / `gemini-4-neon` (`thought_level: "xhigh"`) | 当 Gemini 4 Neon 不可用时，降级至 **Codex** / `gpt-6.2-sol` (`reasoningEffort: "high"`) |
| **UI/UX 设计子代理** | 全部 UI/UX 视觉设计、布局规范、交互动效、组件设计与界面走查 | **Google Antigravity** / `claude-opus-5-5` (`thought_level: "high"`) | 当 Claude Opus 5.5 不可用时，降级至 **Google Antigravity** / `gemini-4-neon` (`thought_level: "xhigh"`) |
| **测试与排错子代理** | 单元/集成测试编写与执行（如 `pytest`）、构建与依赖排错、运行时 Bug 定位与修复验证 | **Codex** / `gpt-6.2-sol` (`reasoningEffort: "high"`) | 若目标环境无 `gpt-6.2-sol`，须先向用户确认替代模型后再派发，不得静默切换 |
| **简单检索与总结子代理** | 文档/依赖/API 资料检索、目录巡检、信息整理与摘要 | **Google Antigravity** / `gemini-4-hydrogen` (`thought_level: "high"`) | — |
| **实现子代理（Implementation）** | 脚手架搭建、Python/FastAPI 控制面、Colab VM Worker、CLI 脚本及 WebUI 前端编码 | **Codex** / `gpt-6.2-sol` (`reasoningEffort: "xhigh"`) | — |

### 1.1 运行时参数映射与能力探测

指挥官在**每个新会话首次派发子代理前**，必须先调用 `orchestrator_capabilities` 核实当前可用 Provider 实例与参数枚举：

- **Google Antigravity**（`driverKind: "antigravity"`，通常 `providerInstanceId: "antigravity"`）：
  - `gemini-4-neon`：`thought_level` 支持枚举 `low | medium | high | xhigh`；上游规则中的 `thought_level: "extra"` 映射到最高档 **`thought_level: "xhigh"`**。
  - `claude-opus-5-5`：`thought_level: "high"`。
  - `gemini-4-hydrogen`：`thought_level: "high"`。
- **Codex**（`driverKind: "codex"`，以 `orchestrator_capabilities` 中启用的实例为准）：
  - `gpt-6.2-sol`：参数键名为 **`reasoningEffort`**（枚举 `low | medium | high | xhigh | max | ultra`）。代码审查降级策略中的 `high` 映射为 **`reasoningEffort: "high"`**。

### 1.2 降级与模型不可用处理原则

1. 仅在明确定义降级策略的角色上，允许按表执行对应降级，并在向用户汇报进度时注明已触发降级及原因。
2. **严禁静默切换**：
   - 测试与排错子代理在目标环境缺少 `gpt-6.2-sol` 时，必须暂停派发并向用户确认替代模型。
   - 其余未配置降级策略的角色（简单检索与总结、实现子代理）若指定 Provider/模型不可用，同样不得擅自替换，须立即向用户说明并等待确认。

---

## 2. 指挥官（Coordinator）职责与调度规则

1. **只做统筹与把关，不越俎代庖**：
   - 需求澄清、架构决策、任务拆解、子代理调度、结果验收由指挥官主导。
   - 具体的代码实现、UI/UX 设计、大范围调研、测试排错必须派发给对应子代理执行。
   - **例外**：代码审查后的极小规模返工（如几行显而易见的笔误、格式或小边界修复）以及快速单文件确认，指挥官可直接完成，避免无谓的派发往返。
2. **自包含任务书（Task Brief）**：
   - 通过 `delegate_task` 派发的子代理不继承父会话上下文，指挥官必须在 `task` 中完整交代：任务目标、涉及文件路径、架构/风格/安全约束、明确验收标准及要求返回的信息结构。
3. **并行与工作区隔离**：
   - 互不冲突的只读调研、设计、审查任务可并行派发（`isolation: "shared"`）。
   - 多路并行编码若可能触及重叠文件，使用 `isolation: "worktree"` 隔离；单路顺序实现使用 `isolation: "shared"`。
   - 等待异步子代理完成时禁止轮询，遵循系统唤醒通知。
4. **独立复查**：
   - 每一轮新的代码审查或复查必须发起新的 `delegate_task`（附带改动摘要与关注点），不复用旧的审查会话继续追问。

---

## 3. 标准开发工作流（SOP）

1. **需求对齐与前置调研**
   - 指挥官与用户明确需求、范围与验收标准。
   - 需查阅依赖文档、代码结构或 API 资料时，派发 **简单检索与总结子代理**。
2. **方案与设计先行**
   - 涉及核心架构、控制面状态机、SSH 端口转发、VM Watchdog 协议或认证/安全权限变更时，先派发 **代码审查 / 架构评审子代理** 评审技术方案。
   - 涉及 WebUI 界面、交互动效、样式规范或组件设计时，先派发 **UI/UX 设计子代理** 输出设计方案。
3. **编码实现**
   - 指挥官拆分任务后派发 **实现子代理** 进行 Python 控制面、Worker、脚本及 WebUI 编码。
4. **测试与排错**
   - 派发 **测试与排错子代理** 编写/运行单元与集成测试、定位构建或运行时问题并验证修复。
5. **审查与走查**
   - 关键里程碑或较大改动完成后，派发 **代码审查 / 架构评审子代理** 进行代码 Review、安全性与边界检查。
   - UI 改动完成后，由 **UI/UX 设计子代理** 进行界面走查。
6. **汇总验收**
   - 指挥官汇总各方结论，确认测试与关键验证通过后向用户交付结果。

---

## 4. 子代理执行规范

所有被派发的子代理必须遵守以下约束：

- **禁止二次派发**：子代理独立完成自身职责，除非任务书明确授权，否则不得自行再启动子代理。
- **遵循项目架构与安全边界**：遵循 `README.md`（及后续 `ARCHITECTURE.md`）定义的模块边界，保护 `secrets/` 与 `state/`，避免产生未清理的 Colab GPU 会话。
- **结构化回报**：完成任务后须清晰报告：
  1. 结论 / 改动文件清单；
  2. 关键实现或分析依据；
  3. 已运行的验证命令与结果（或明确说明未运行的验证及原因）；
  4. 风险、边界问题或需指挥官决策的事项。
