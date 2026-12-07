# AGENTS.md

> Repository instructions for AI coding agents working on TerraAgent.
> Keep this file short enough to read quickly. Product and technical design
> live in `docs/ARCHITECTURE.md` — do not duplicate that document here.

## Agent 主线任务

- TerraAgent is a standalone runtime defined by
  [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md); the architecture document is the
  acceptance criteria.
- Product behavior, paths, tools, ingress, and what to enable or disable in terraagent: **only**
  as specified in ARCHITECTURE — not restated in this file.
- [`CLAUDE.md`](CLAUDE.md): where to change code in terraagent; ARCHITECTURE: what behavior to
  implement.

### 改代码前：先建立宏观视角

动手改代码之前，**先通读** [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)，
形成整体图景后再改；不要只看局部段落就改代码。

ARCHITECTURE **按模块组织**（如 TerraAgentLoop、Sub-agent、Tool Hub、Skills、Provider、Security、部署拓扑等），
描述单一 TerraAgent 运行时的职责与边界——**不是**按「新增 / 修改 / 删除」或变更类型分类。
通读时按文档目录进入与你任务相关的模块即可；不要在 AGENTS 里找章节索引，细节只在 ARCHITECTURE 正文。

改 `terraagent/` 或其它仓库内组件前，在 ARCHITECTURE 里找到**对应模块**读清边界与取舍，再用
[`CLAUDE.md`](CLAUDE.md) 定位 terraagent 源码位置。

### 改代码后：验证与迭代

- 改完后做**最小可行验证**（见 **Testing & Validation**）：lint、相关 pytest、必要时 import/语法检查。
- 验证失败时**继续修到通过**，或明确说明阻塞原因（缺依赖、环境不可复现等），不要留已知错误收尾。
- 本地开发环境**通常不是**生产/服务器环境：宿主机路径（如 `/data2/public/TerraAgent/`）、
  `sandbox-runner`、MCP 容器、MinIO 等可能不存在或路径不同。**不要**因本地缺这些而判定实现错误；
  验证重点放在**逻辑正确性、与 ARCHITECTURE 对应模块的行为一致、语法与静态检查**上。路径/部署类问题
  对照 ARCHITECTURE 部署相关模块即可，除非用户明确要求做端到端联调。

## Source of Truth

- Product and technical design: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
- The historical [`docs/ARCHITECTURE.phase1.md`](docs/ARCHITECTURE.phase1.md) filename redirects
  readers to the standalone architecture.
- Code map: [`CLAUDE.md`](CLAUDE.md) (navigation, not the TerraAgent roadmap).
- **Do not copy or summarize ARCHITECTURE into AGENTS.md** (section indexes, module tables,
  directory trees, field mappings, compose examples, tool policies, etc.).
- Before changing TerraAgent, read the **relevant module(s)** in ARCHITECTURE — not
  a separate add/modify/delete checklist.
- If ARCHITECTURE is unclear or a design change is needed: mark TBD, ask the user, and
  **update ARCHITECTURE before coding** (do not invent details).

## Project Snapshot

- Project name: TerraAgent.
- The standalone **design** is defined in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
- The repository is the TerraAgent implementation; there is no alternate product runtime.
- Inspect the tree (`rg`, file reads) before assuming a documented behavior is already coded.

In terraagent: **where** to edit → `CLAUDE.md`. **What** to build → ARCHITECTURE (by module).

## Inherited Code Map

TerraAgent paths (for navigation only; behavior rules are in ARCHITECTURE):

- Agent turn orchestration: `terraagent/agent/loop.py`.
- LLM/tool execution loop: `terraagent/agent/runner.py`.
- Sub-agent lifecycle: `terraagent/agent/subagent.py` and `terraagent/agent/tools/spawn.py`.
- Tool protocol and registry: `terraagent/agent/tools/base.py`,
  `terraagent/agent/tools/registry.py`, `terraagent/agent/tools/loader.py`.
- MCP integration: `terraagent/agent/tools/mcp.py`.
- Model-facing web, MCP, messaging, subagent, critic, and goal tools: `terraagent/agent/tools/`.
- Sandbox-backed file, shell, Python, and profile operations: `terraagent/sandbox/`, `terraagent/profile/`.
- Skills loader: `terraagent/skills/`.
- Providers: `terraagent/providers/`.
- Config schema and loader: `terraagent/config/schema.py`, `terraagent/config/loader.py`.
- Session and context management: `terraagent/session/` and `terraagent/agent/context.py`.
- Security helpers: `terraagent/security/` and tool-level validators.
- Web UI: `webui/`.
- Tests mirror the package layout under `tests/`.

Behavior rules and per-module decisions live in ARCHITECTURE only — not here.

## TerraAgent Runtime Rules

Product and technical constraints: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
Before coding, read the relevant ARCHITECTURE module(s) in full.

## Setup

- **Python environment:** use [uv](https://docs.astral.sh/uv/) only — do not use Conda for TerraAgent.
- **Python version:** 3.12 (see `.python-version`; `uv` installs it if missing).
- **Dependencies:** declared in [`pyproject.toml`](pyproject.toml); **locked in [`uv.lock`](uv.lock)** (committed).
  All machines must install from the lock — do not hand-edit `uv.lock`.
- **First-time / after pull** (when `pyproject.toml` or `uv.lock` changed):

  ```bash
  uv sync --frozen --extra dev
  ```

  Use `--all-extras` only when you need optional channel extras (same as CI full matrix).

- **PyPI mirror (China):** index is configured in `pyproject.toml` under `[tool.uv]`; do not bypass with ad-hoc `pip install` into the project venv.
- Run tools via `uv run …` (e.g. `uv run pytest`, `uv run ruff`) so the locked env is used.
- WebUI uses npm with the committed `package-lock.json` under `webui/`.
- After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock` with the same change.

## Commands

- Install / refresh env: `uv sync --frozen --extra dev` (or `--all-extras` for CI parity).
- Python tests: `uv run pytest` (prefer targeted runs, e.g.
  `uv run pytest tests/agent/test_runner_core.py -v`).
- Lint: `uv run ruff check terraagent/`
- WebUI commands:
  - `cd webui && npm run dev`
  - `cd webui && npm run build`
  - `cd webui && npm test`
- Gateway command: `terraagent gateway`.
- TerraAgent deployment topology and compose layout: see ARCHITECTURE（实现落地前以文档为准，
  勿假定本地路径即生产环境）.
- Before claiming any additional command is canonical, inspect `README.md`,
  `pyproject.toml`, `docker-compose.yml`, docs, and current scripts.

## Code Style

- Communicate with the user in Simplified Chinese.
- Write Python comments in English.
- Prefer clear names, small functions, and focused patches.
- Follow existing TerraAgent patterns before introducing new abstractions.
- Async code should fit the existing `asyncio` style.
- Python line length is 100 characters; Ruff selects `E`, `F`, `I`, `N`, `W` and ignores
  `E501`.
- Avoid narrative comments that merely restate code.
- Do not run broad formatters across untouched files. Format only files you changed.
- Keep remote-sensing domain claims factual and evidence-backed; mark uncertainty and
  data limitations explicitly.

## Testing & Validation

- Run the smallest relevant check after code changes when a reliable command exists
  (`uv run ruff check`, targeted `uv run pytest`, etc.).
- If a check fails, fix and re-run until it passes or you hit a documented blocker; do not
  stop with known lint/test/import errors from your own edits.
- **Dev vs server:** local machines often lack production mounts, Docker stacks, and MCP
  services. Do not fail validation because `/data2/public/TerraAgent/...` or compose services
  are missing — focus on logic, imports, syntax, and behavior covered by unit/targeted tests.
- For docs-only changes, validate with `rg`, file reads, and/or `git diff`; do not invent
  tests.
- If a change touches shared agent behavior, add or update focused tests under `tests/`
  when the project has matching coverage.
- If no reliable validation command exists, say so in the final response and mention what
  was checked instead.

## Project Structure

- `docs/` -- Project documentation and architecture notes.
- `terraagent/` -- Standalone TerraAgent runtime.
- `tests/` -- Existing Python test suite.
- `webui/` -- TerraAgent React/TypeScript WebUI.
- `data/` -- Local datasets or placeholders; keep large data out of git.
- `output/` -- Generated artifacts; keep generated outputs out of git unless requested.
- `ref/` -- Local reference material if present; treat as read-only.
- Sibling MCP server workspace may exist at `E:\AI\GRSAgent\MCPs`; inspect it only when
  relevant and do not modify it unless the user explicitly asks.

## Tooling Conventions

- Use modern Docker CLI: `docker compose` (no hyphen).
- Python deps and venv: **uv** + committed `uv.lock` (`uv sync --frozen`).
- Prefer `rg` / `rg --files` for searching.
- Use structured parsers or project tooling for structured files when available.
- Do not read or modify `.env` files.
- Do not put real provider keys, LiteLLM keys, MCP credentials, or MinIO credentials in
  docs or committed config.

## Boundaries

- Never read or modify `.env` files.
- Treat `ref/` as read-only.
- Do not modify sibling or external workspaces, including `E:\AI\GRSAgent\MCPs`, unless
  explicitly requested.
- Do not create new files or directories unless the task requires it or the user asks.
- Do not make destructive git or filesystem changes unless the user explicitly asks.
- Keep large data, generated outputs, model artifacts, and local experiments out of git
  unless explicitly requested.

## Git Workflow

- Do not work directly on `main` for project changes.
- Current intended flow: create `dev` from `main`, create topic branches such as `docs`
  from `dev`, then merge topic branches into `dev`, and later merge `dev` into `main`.
- Do not commit, push, or open a merge request unless the user explicitly asks.
- Stage only files relevant to the requested change.
- Never revert user changes unless the user explicitly asks.
- If the branch or remote state is unclear, inspect it before acting and report the exact
  state.

## Documentation Guidelines

- Architecture changes belong in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
  first, or in the same change as implementation guidance.
- **Do not mirror ARCHITECTURE into AGENTS.md** when ARCHITECTURE changes — update AGENTS only
  for setup, commands, git workflow, and test strategy.
- Keep documents factual; mark unknowns as TBD.
- Preserve required upstream attribution only in provenance and migration material.

## Maintenance

- Update this file for setup, commands, git workflow, and test strategy — not for
  product rules (those stay in ARCHITECTURE).
- If `CLAUDE.md` changes upstream, borrow only what still fits TerraAgent.
