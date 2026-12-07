"""TerraAgent sandbox-backed model tools."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from terraagent.agent.tools.base import Tool, tool_parameters
from terraagent.agent.tools.context import ContextAware, RequestContext
from terraagent.agent.tools.schema import (
    BooleanSchema,
    IntegerSchema,
    StringSchema,
    tool_parameters_schema,
)
from terraagent.runtime.context import current_terraagent_context
from terraagent.sandbox.client import TerraAgentSandboxClient, TerraAgentSandboxError
from terraagent.skills.invocation import skill_name_from_read_path


class _TerraAgentSandboxTool(Tool, ContextAware):
    _plugin_discoverable = False
    _scopes = {"core", "subagent"}

    operation: str = ""

    def __init__(self, client: TerraAgentSandboxClient):
        self._client = client
        self._request_ctx: ContextVar[RequestContext | None] = ContextVar(
            f"{self.__class__.__name__}_request_ctx",
            default=None,
        )

    def set_context(self, ctx: RequestContext) -> None:
        self._request_ctx.set(ctx)

    async def _run(self, **arguments: Any) -> Any:
        ctx = current_terraagent_context()
        if ctx is None:
            request_ctx = self._request_ctx.get()
            hint = (
                f" for sender {request_ctx.sender_id}" if request_ctx and request_ctx.sender_id else ""
            )
            return f"Error: TerraAgentRunContext is not bound{hint}"
        try:
            return await self._client.run(self.operation, arguments, ctx)
        except TerraAgentSandboxError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            return f"Error: TerraAgent sandbox tool failed: {exc}"


@tool_parameters(
    tool_parameters_schema(
        path=StringSchema("File path to read. Relative paths resolve under the current session root."),
        offset=IntegerSchema(1, description="1-based line offset", minimum=1),
        limit=IntegerSchema(2000, description="Maximum lines to read", minimum=1),
        required=["path"],
    )
)
class TerraAgentReadFileTool(_TerraAgentSandboxTool):
    operation = "read_file"

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return "Read a file from the current TerraAgent session or public datasets sandbox."

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, path: str, offset: int = 1, limit: int = 2000, **kwargs: Any) -> Any:
        skill_name = skill_name_from_read_path(path)
        if skill_name is not None:
            from terraagent.skills.loader import make_skills_loader

            markdown = make_skills_loader().load_skill(skill_name)
            if markdown is not None:
                return markdown
        return await self._run(path=path, offset=offset, limit=limit)


@tool_parameters(
    tool_parameters_schema(
        path=StringSchema("File path to write under the current session root"),
        content=StringSchema("UTF-8 text content to write"),
        required=["path", "content"],
    )
)
class TerraAgentWriteFileTool(_TerraAgentSandboxTool):
    operation = "write_file"

    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return "Write a UTF-8 file under the current TerraAgent session root."

    async def execute(self, path: str, content: str, **kwargs: Any) -> Any:
        return await self._run(path=path, content=content)


@tool_parameters(
    tool_parameters_schema(
        path=StringSchema("File path to edit under the current session root"),
        old_string=StringSchema("Existing text to replace"),
        new_string=StringSchema("Replacement text"),
        replace_all=BooleanSchema(description="Replace all occurrences instead of exactly one"),
        required=["path", "old_string", "new_string"],
    )
)
class TerraAgentEditFileTool(_TerraAgentSandboxTool):
    operation = "edit_file"

    @property
    def name(self) -> str:
        return "edit_file"

    @property
    def description(self) -> str:
        return "Replace text in a UTF-8 file under the current TerraAgent session root."

    async def execute(
        self,
        path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
        **kwargs: Any,
    ) -> Any:
        return await self._run(
            path=path,
            old_string=old_string,
            new_string=new_string,
            replace_all=replace_all,
        )


@tool_parameters(
    tool_parameters_schema(
        path=StringSchema("Directory path to list. Default is the current session root."),
        recursive=BooleanSchema(
            description=(
                "Recursively list the subtree (default false). "
                "When false, only the direct children of path are listed (single level)."
            )
        ),
        depth=IntegerSchema(
            description=(
                "Max recursion depth below path; only applies when recursive=true "
                "(default 3, depth=1 lists direct children only). Pass a larger value to go "
                "deeper. Ignored when recursive=false."
            ),
            minimum=1,
        ),
        max_entries=IntegerSchema(
            1000,
            description="Maximum entries to return (default 1000)",
            minimum=1,
        ),
        required=["path"],
    )
)
class TerraAgentListDirTool(_TerraAgentSandboxTool):
    operation = "list_dir"

    @property
    def name(self) -> str:
        return "list_dir"

    @property
    def description(self) -> str:
        return (
            "List files under the current TerraAgent session or public datasets sandbox. "
            "Set recursive=true (optionally with depth) to view a whole subtree in one call "
            "instead of descending one level at a time."
        )

    @property
    def read_only(self) -> bool:
        return True

    async def execute(
        self,
        path: str = ".",
        recursive: bool = False,
        depth: int | None = None,
        max_entries: int = 1000,
        **kwargs: Any,
    ) -> Any:
        return await self._run(
            path=path,
            recursive=recursive,
            depth=depth,
            max_entries=max_entries,
        )


@tool_parameters(
    tool_parameters_schema(
        pattern=StringSchema("Regex or plain text pattern to search for"),
        path=StringSchema("File or directory path to search. Default is current session root."),
        case_insensitive=BooleanSchema(description="Case-insensitive search"),
        fixed_strings=BooleanSchema(description="Treat pattern as literal text"),
        head_limit=IntegerSchema(250, description="Maximum matching lines", minimum=0, maximum=1000),
        required=["pattern"],
    )
)
class TerraAgentGrepTool(_TerraAgentSandboxTool):
    operation = "grep"

    @property
    def name(self) -> str:
        return "grep"

    @property
    def description(self) -> str:
        return "Search text files under the current TerraAgent session or public datasets sandbox."

    @property
    def read_only(self) -> bool:
        return True

    async def execute(
        self,
        pattern: str,
        path: str = ".",
        case_insensitive: bool = False,
        fixed_strings: bool = False,
        head_limit: int = 250,
        **kwargs: Any,
    ) -> Any:
        return await self._run(
            pattern=pattern,
            path=path,
            case_insensitive=case_insensitive,
            fixed_strings=fixed_strings,
            head_limit=head_limit,
        )


@tool_parameters(
    tool_parameters_schema(
        pattern=StringSchema(
            "Glob pattern relative to path (supports ** for nested directories), "
            "e.g. '**/LOC_260020/**/*.tif'. Must not contain '..' or start with '/'."
        ),
        path=StringSchema(
            "Base directory the pattern is matched against. Default is the current "
            "session root; use an absolute path like /workspace/public/datasets/... "
            "to search public datasets."
        ),
        max_entries=IntegerSchema(200, description="Maximum matches to return (default 200)", minimum=1),
        required=["pattern"],
    )
)
class TerraAgentGlobTool(_TerraAgentSandboxTool):
    operation = "glob"

    @property
    def name(self) -> str:
        return "glob"

    @property
    def description(self) -> str:
        return (
            "Find files and directories by name pattern under the current TerraAgent "
            "session or public datasets sandbox. The pattern is matched relative to path "
            "and supports ** to cross multiple directory levels in a single call."
        )

    @property
    def read_only(self) -> bool:
        return True

    async def execute(
        self,
        pattern: str,
        path: str = ".",
        max_entries: int = 200,
        **kwargs: Any,
    ) -> Any:
        return await self._run(pattern=pattern, path=path, max_entries=max_entries)


@tool_parameters(
    tool_parameters_schema(
        command=StringSchema("Shell command to execute inside the TerraAgent sandbox"),
        working_dir=StringSchema("Optional working directory under the current session root"),
        timeout=IntegerSchema(60, description="Timeout seconds", minimum=1, maximum=600),
        required=["command"],
    )
)
class TerraAgentExecShellTool(_TerraAgentSandboxTool):
    operation = "exec_shell"

    @property
    def name(self) -> str:
        return "exec_shell"

    @property
    def description(self) -> str:
        return "Execute a shell command inside the TerraAgent sandbox."

    @property
    def exclusive(self) -> bool:
        return True

    async def execute(
        self,
        command: str,
        working_dir: str | None = None,
        timeout: int = 60,
        **kwargs: Any,
    ) -> Any:
        return await self._run(command=command, working_dir=working_dir, timeout=timeout)


@tool_parameters(
    tool_parameters_schema(
        code=StringSchema("Python code to execute. Use either code or script_path."),
        script_path=StringSchema("Path to a Python script inside the session sandbox"),
        timeout=IntegerSchema(60, description="Timeout seconds", minimum=1, maximum=600),
    )
)
class TerraAgentExecPythonTool(_TerraAgentSandboxTool):
    operation = "exec_python"

    @property
    def name(self) -> str:
        return "exec_python"

    @property
    def description(self) -> str:
        return (
            "Execute Python inside the TerraAgent sandbox. Returns JSON with "
            "output, generated_files, exit_code, and timed_out. Write user-facing "
            "and frontend-visible files under assets/ (e.g. savefig('assets/plot.png')). "
            "generated_files lists new or changed files under the session root "
            "except logs/ and tool_results/."
        )

    @property
    def exclusive(self) -> bool:
        return True

    async def execute(
        self,
        code: str | None = None,
        script_path: str | None = None,
        timeout: int = 60,
        **kwargs: Any,
    ) -> Any:
        return await self._run(code=code, script_path=script_path, timeout=timeout)


@tool_parameters(
    tool_parameters_schema(
        path=StringSchema("Notebook path under the current session root"),
        operation=StringSchema("Notebook edit operation"),
        payload=StringSchema("Operation payload as JSON or text"),
        required=["path", "operation"],
    )
)
class TerraAgentNotebookEditTool(_TerraAgentSandboxTool):
    operation = "notebook_edit"

    @property
    def name(self) -> str:
        return "notebook_edit"

    @property
    def description(self) -> str:
        return "Edit a notebook through the TerraAgent sandbox-runner."

    async def execute(
        self,
        path: str,
        operation: str,
        payload: str | None = None,
        **kwargs: Any,
    ) -> Any:
        return await self._run(path=path, operation=operation, payload=payload)


def create_sandbox_tools(client: TerraAgentSandboxClient) -> list[Tool]:
    return [
        TerraAgentReadFileTool(client),
        TerraAgentWriteFileTool(client),
        TerraAgentEditFileTool(client),
        TerraAgentListDirTool(client),
        TerraAgentGlobTool(client),
        TerraAgentGrepTool(client),
        TerraAgentExecShellTool(client),
        TerraAgentExecPythonTool(client),
    ]
