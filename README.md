# TerraAgent 

<p align="center">
  <a href="./README.html">
    <img src="./docs/TerraAgent.gif" alt="TerraAgent — 面向地球观测与遥感分析的智能 Agent" width="100%">
  </a>
</p>

<p align="center">
  ✨ <a href="./README.html">交互式项目介绍（HTML Deck）</a>
  · <a href="./docs/ARCHITECTURE.md">系统架构</a>
  · HTML 源码
</p>

**TerraAgent** 是面向地球观测与遥感分析的智能 Agent：用户用自然语言描述任务，系统编排遥感工具、代码执行与工作区操作，完成从数据获取、处理建模到结果解读的端到端分析。

本仓库提供单一 TerraAgent 运行时；产品定义、工具策略与安全边界以本仓库架构文档为准。上游开源项目的来源与许可归属见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

## 产品定位

TerraAgent 面向**多用户 Agent as a Service（AaaS，Agent 即服务）** 场景，为遥感与地球观测业务提供统一的对话式分析入口（本仓库交付 Agent 运行时，不含用户注册/账户 DB 等上游产品后端）：

- 用自然语言描述分析需求，由 Agent 动态选择工具与执行顺序，降低 GDAL、时序分析、模型推理等能力的使用门槛。
- 将领域能力以 **MCP Server** 形式外置部署，Agent 作为 Client 按需调用，便于扩展与运维。
- 在隔离沙箱中执行 Python / Shell 与用户工作区读写，结合分层安全策略保护数据与密钥。

更完整的产品与技术说明见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

## Agent 能做什么

主 Agent 通过统一的 `TerraAgentRunner` 接收请求，在单一会话内完成「理解任务 → 选工具 → 执行 → 汇总」循环，典型能力包括：

| 能力 | 说明 |
|------|------|
| **遥感 MCP 工具** | 连接独立部署的 MCP 服务（通用工具、数据获取、遥感模型、分析等），由模型按任务动态选择调用。详见架构文档 [Agent、工具与 MCP](docs/ARCHITECTURE.md#7-agent-tools-and-mcp)。 |
| **沙箱执行** | 在短生命周期容器内运行 `exec_python`、`exec_shell`，并受沙箱包装的文件系统工具约束；用户数据与公共数据集按策略挂载。见 [Runner 边界](docs/ARCHITECTURE.md#3-runner-boundaries)。 |
| **工作区与 Skills** | 读写会话工作区、按预算渐进加载领域 Skills，支撑可复用的遥感分析套路。见 [Agent、工具与 MCP](docs/ARCHITECTURE.md#7-agent-tools-and-mcp)。 |
| **并行子任务** | 对可拆分的子问题通过 `spawn` 创建 sub-agent 并行处理，结果回传主 Agent 继续编排。见 [Agent、工具与 MCP](docs/ARCHITECTURE.md#7-agent-tools-and-mcp)。 |
| **质量审查** | 复杂或高风险结论可调用 `critic_check`，由独立审查调用对草稿提出修改意见后再交付用户。见 [Agent、工具与 MCP](docs/ARCHITECTURE.md#7-agent-tools-and-mcp)。 |
| **人机协同（HITL）** | 关键信息缺失或需要确认时，Agent 可中断当前轮次向用户提问，收到回答后继续执行。 |
| **会话附件** | WebUI 上传写入会话 `data/`：照片（PNG/JPG 等）供模型直接视觉理解；GeoTIFF、Shapefile 及 PDF/CSV 等按 **VISION / TEXT_INLINE / FILE_PATH** 三模式消费（遥感栅格/矢量经沙箱 `exec_python` 读取，不把整文件塞进 prompt）。见 [Gateway 与外部接口](docs/ARCHITECTURE.md#8-gateway-and-external-interfaces)。 |
| **Web 接入** | 通过 WebSocket 与浏览器 WebUI（`webui/`）对话；面向生产的前端与 API 形态见架构文档中的接入与部署说明。 |

整体数据流（前端 → API → TerraAgentRunner → 工具集 / 子 Agent / 沙箱 / MCP）见架构文档中的总体架构图：

[`docs/ARCHITECTURE.md` — Package and runtime shape](docs/ARCHITECTURE.md#2-package-and-runtime-shape)

## 设计要点

- **单一 Agent 循环**：主 Agent 与子 Agent 共用同一套运行器，避免多套编排框架并存。
- **模型驱动编排**：不预设固定任务模板；是否并行 spawn、是否调用审查工具，由模型根据任务与上下文动态决定。
- **安全分层**：输入清洗、工具合法性、执行权限与敏感信息脱敏等多层兜底。见架构文档 [Runner 边界](docs/ARCHITECTURE.md#3-runner-boundaries)。

## 仓库结构（简）

| 路径 | 说明 |
|------|------|
| [`terraagent/`](terraagent/) | TerraAgent 运行时实现（循环、Provider、通道、工具等） |
| [`webui/`](webui/) | 浏览器前端（开发期经 gateway 联调） |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 产品与系统架构（验收与设计细节） |
| [`AGENTS.md`](AGENTS.md) | 面向 AI 协作者与本仓库的开发约定 |

## 本地开发

- **Python**：3.12，依赖管理使用 [uv](https://docs.astral.sh/uv/)。首次或依赖变更后：

  ```bash
  uv sync --frozen --extra dev
  ```

- **检查**：`uv run ruff check terraagent/`；按需运行 `uv run pytest tests/...`。
- **Gateway**：`uv run terraagent gateway`（本地联调 WebUI 与 WebSocket）。
- **WebUI 开发**：`cd webui && bun run dev`（需本地 gateway，详见 [`AGENTS.md`](AGENTS.md)）。
- **Docker Compose（可选）**：仓库根目录 [`docker-compose.yml`](docker-compose.yml) 提供 `terra-agent` + `sandbox-runner` 运行栈；服务边界、端口与 `{DATA_ROOT}` 挂载见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) 与 compose 文件内注释。
- **默认端口边界**：Compose 将 `gateway-proxy` 的 `8765` 发布到宿主机所有网卡（默认全网卡绑定），便于从局域网或远程开发机访问。TerraAgent 的 WS 与上传入口采用 `sender_id`-only 模型，需置于上游 BFF、可信内网或防火墙之后；不要直接发布到公网或不可信网络。

生产环境完整拓扑（LiteLLM、MinIO、MCP 等）以 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) 为准；本地机器通常不具备完整生产挂载，以逻辑与单元测试验证为主。
