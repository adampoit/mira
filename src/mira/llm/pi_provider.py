# pyright: standard

"""Pi coding-agent adapter for Mira's existing LLM provider boundary."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import json
import logging
import os
import re
import signal
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import ClassVar, TypeAlias, cast
from weakref import WeakKeyDictionary

from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from mira.exceptions import ConfigError, LLMError, NonRetriableLLMError
from mira.llm.base import RepositoryProvider, SnapshotRepositoryProvider
from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL, SUBMIT_WALKTHROUGH_TOOL
from mira.models import PRInfo

logger = logging.getLogger(__name__)

JsonValue: TypeAlias = str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]
PiTraceSink: TypeAlias = Callable[[str, str, Mapping[str, object]], None]

_MAX_TRACE_VALUE_CHARS = 20_000
_MAX_ATTEMPTS = 2
_RETRY_WAIT = wait_exponential(multiplier=1, min=1, max=5)
# A submission is one protocol line and can exceed asyncio's 64 KiB default.
_MAX_PROTOCOL_LINE_BYTES = 16 * 1024 * 1024
_RETRIABLE_CLIENT_STATUSES = {408, 409, 425, 429}


def _is_retriable(exc: BaseException) -> bool:
    return isinstance(exc, LLMError) and not isinstance(exc, NonRetriableLLMError)


def _worker_error(message: JsonObject) -> LLMError:
    """Translate the worker's error message into Mira's error catalog."""
    error = str(message.get("error") or "unknown error")
    code = message.get("code")
    if code == "no_submission":
        return LLMError("pi_no_submission", error=error)
    if code == "model_not_found":
        return NonRetriableLLMError("pi_model_not_found", error=error)
    if code == "provider_error":
        # Pi formats these as "403: ..." or "OpenAI API error (401): ...".
        match = re.search(r"(?:^|\()([45]\d{2})\)?:", error)
        status = int(match.group(1)) if match else None
        permanent = status is not None and status < 500 and status not in _RETRIABLE_CLIENT_STATUSES
        error_type = NonRetriableLLMError if permanent else LLMError
        return error_type(
            "pi_provider_error",
            error=error,
            status=f"HTTP {status}" if status else "no HTTP status",
        )
    return LLMError("pi_worker_failed", error=error)


async def _terminate_process_tree(process: asyncio.subprocess.Process) -> None:
    """Kill the worker and anything it started, even if the worker already exited."""
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
    elif process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    if process.returncode is None:
        _ = await process.wait()


def _trace_text(value: object) -> str:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            text = str(value)
    if len(text) <= _MAX_TRACE_VALUE_CHARS:
        return text
    return f"{text[:_MAX_TRACE_VALUE_CHARS].rstrip()}… [truncated]"


def _trace_value(value: object) -> object:
    if isinstance(value, str) and len(value) <= _MAX_TRACE_VALUE_CHARS:
        return value
    if isinstance(value, str):
        return f"{value[:_MAX_TRACE_VALUE_CHARS].rstrip()}… [truncated]"
    try:
        encoded = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)
    if len(encoded) <= _MAX_TRACE_VALUE_CHARS:
        return value
    return f"{encoded[:_MAX_TRACE_VALUE_CHARS].rstrip()}… [truncated]"


def _parse_json_object(payload: bytes) -> JsonObject:
    decoded = cast(object, json.loads(payload))
    if not isinstance(decoded, dict):
        raise TypeError("Expected a JSON object")
    return cast(JsonObject, decoded)


def _string_parameter(params: JsonObject, name: str, default: str | None = None) -> str:
    value = params.get(name, default)
    if not isinstance(value, str):
        raise ValueError(f"Repository tool parameter {name!r} must be a string")
    return value


def _integer_parameter(params: JsonObject, name: str, default: int) -> int:
    value = params.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"Repository tool parameter {name!r} must be an integer")
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"Repository tool parameter {name!r} must be an integer") from exc


def _usage_count(value: JsonValue | None) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0
    try:
        return int(value)
    except ValueError:
        return 0


def worker_command(configured: str | None = None) -> str:
    return configured or os.environ.get("MIRA_PI_WORKER", "mira-pi-worker")


def worker_environment() -> dict[str, str]:
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "PI_OFFLINE": "1",
        "PI_SKIP_VERSION_CHECK": "1",
        "PI_TELEMETRY": "0",
    }
    if api_key := os.environ.get("OPENCODE_API_KEY"):
        environment["OPENCODE_API_KEY"] = api_key
    return environment


_MAX_GREP_FILES = 15
_MAX_GREP_MATCHES = 30
_MAX_GREP_LINE_CHARS = 240
_MAX_TOOL_OUTPUT_CHARS = 50_000
_SKIP_GREP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
    "vendor",
}
_SKIP_GREP_EXTENSIONS = (
    ".eot",
    ".gif",
    ".gz",
    ".ico",
    ".jpeg",
    ".jpg",
    ".lock",
    ".map",
    ".pdf",
    ".png",
    ".svg",
    ".tar",
    ".ttf",
    ".woff",
    ".woff2",
    ".zip",
)
_SKIP_GREP_FILES = {"package-lock.json", "pipfile.lock", "yarn.lock"}
_SNAPSHOT_CACHE: WeakKeyDictionary[object, dict[tuple[str, str, str], dict[str, str] | None]] = (
    WeakKeyDictionary()
)
_SNAPSHOT_LOCKS: WeakKeyDictionary[object, asyncio.Lock] = WeakKeyDictionary()


def _grep_candidate(path: str) -> bool:
    parts = path.lower().split("/")
    return (
        not any(part in _SKIP_GREP_DIRS for part in parts[:-1])
        and parts[-1] not in _SKIP_GREP_FILES
        and not parts[-1].endswith(_SKIP_GREP_EXTENSIONS)
    )


_SUBMIT_TEXT_TOOL: JsonObject = {
    "type": "function",
    "function": {
        "name": "submit_text_response",
        "description": "Submit the requested free-form response.",
        "parameters": {
            "type": "object",
            "properties": {"content": {"type": "string"}},
            "required": ["content"],
            "additionalProperties": False,
        },
    },
}

_SUBMIT_JSON_TOOL: JsonObject = {
    "type": "function",
    "function": {
        "name": "submit_json_response",
        "description": "Submit the JSON object requested by the task instructions.",
        # Some models submit {} when the schema declares no properties.
        "parameters": {
            "type": "object",
            "properties": {
                "json": {
                    "type": "string",
                    "description": "The complete JSON object, serialized as a string.",
                }
            },
            "required": ["json"],
            "additionalProperties": False,
        },
    },
}

REPOSITORY_TOOLS: list[JsonObject] = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a repository file at the pull request head.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search repository file contents for a regex pattern.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path_glob": {"type": "string"},
                    "ignore_case": {"type": "boolean"},
                    "path_only": {"type": "boolean"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find",
            "description": "Find repository paths matching a glob.",
            "parameters": {
                "type": "object",
                "properties": {"pattern": {"type": "string"}},
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ls",
            "description": "List files and directories below a repository path.",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    },
]


class PiLLMProvider:
    """Execute each existing Mira LLM call as an isolated Pi agent session."""

    supports_json_mode: ClassVar[bool] = True
    supports_tool_calling: ClassVar[bool] = True
    supports_temperature: ClassVar[bool] = False
    owns_agentic_loop = True

    def __init__(
        self,
        model: str,
        thinking_level: str,
        *,
        command: str | None = None,
        timeout_seconds: float | None = None,
        session_dir: str | None = None,
    ) -> None:
        self.model = model
        self.thinking_level = thinking_level
        self.command = command
        self.timeout_seconds = timeout_seconds
        self.session_dir = session_dir
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self._repository_provider: RepositoryProvider | None = None
        self._pr_info: PRInfo | None = None
        self._repo_tree: list[str] = []
        self._file_cache: dict[str, str] = {}
        self._trace_sink: PiTraceSink | None = None

    def set_trace_sink(self, sink: PiTraceSink | None) -> None:
        """Attach a best-effort sink for the worker's live agent events."""
        self._trace_sink = sink

    def _trace(
        self,
        event_type: str,
        detail: str = "",
        data: Mapping[str, object] | None = None,
    ) -> None:
        sink = self._trace_sink
        if sink is None:
            return
        try:
            sink(event_type, detail, dict(data or {}))
        except Exception as exc:
            # Observability must never change the review result.
            logger.debug("Pi trace sink failed: %s", exc)

    async def bind_repository(self, provider: RepositoryProvider, pr_info: PRInfo) -> None:
        """Give Pi read-only access to the PR head through Mira's provider API."""
        self._repository_provider = provider
        self._pr_info = pr_info
        self._repo_tree = await provider.get_repo_tree(pr_info, pr_info.head_sha)
        self._file_cache.clear()

    async def complete(
        self,
        messages: list[dict[str, str]],
        json_mode: bool = True,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        del temperature, max_tokens
        result = await self._run(
            messages,
            _SUBMIT_JSON_TOOL if json_mode else _SUBMIT_TEXT_TOOL,
        )
        field = "json" if json_mode else "content"
        try:
            payload = json.loads(result)
        except json.JSONDecodeError as exc:
            raise LLMError("pi_protocol_error", error="malformed text submission") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get(field), str):
            raise LLMError("pi_protocol_error", error="invalid text submission")
        return cast(str, payload[field])

    async def complete_with_tools(
        self,
        messages: list[dict[str, str]],
        tools: list[dict],
        temperature: float | None = None,
        force_tool: str | None = None,
        max_tokens: int | None = None,
    ) -> str:
        del temperature, max_tokens
        if force_tool is not None:
            tools = [
                tool for tool in tools if (tool.get("function") or {}).get("name") == force_tool
            ]
        return await self._run(messages, self._result_tool(tools))

    async def complete_agentic(
        self,
        messages: list,
        tools: list[dict],
        temperature: float | None = None,
    ) -> dict:
        del temperature
        result_tool = self._result_tool(tools)
        result = await self._run(messages, result_tool)
        function = cast(dict, result_tool["function"])
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "pi-result",
                    "type": "function",
                    "function": {
                        "name": function["name"],
                        "arguments": result,
                    },
                }
            ],
        }

    async def review(self, messages: list[dict[str, str]], temperature: float | None = None) -> str:
        return await self.complete_with_tools(messages, [SUBMIT_REVIEW_TOOL], temperature)

    async def walkthrough(self, messages: list[dict[str, str]]) -> str:
        return await self.complete_with_tools(messages, [SUBMIT_WALKTHROUGH_TOOL])

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    @property
    def usage(self) -> dict[str, int]:
        return {
            "input_tokens": self.total_prompt_tokens,
            "output_tokens": self.total_completion_tokens,
            "total_tokens": self.total_prompt_tokens + self.total_completion_tokens,
        }

    @staticmethod
    def _result_tool(tools: list[dict]) -> dict:
        result_tools = [
            tool
            for tool in tools
            if isinstance(tool.get("function"), dict)
            and str(tool["function"].get("name", "")).startswith("submit_")
        ]
        if len(result_tools) != 1:
            raise ValueError("Pi requires exactly one result submission tool")
        return result_tools[0]

    async def _run(self, messages: list, result_tool: dict) -> str:
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(_MAX_ATTEMPTS),
            wait=_RETRY_WAIT,
            retry=retry_if_exception(_is_retriable),
            reraise=True,
        ):
            with attempt:
                return await self._run_once(
                    messages,
                    result_tool,
                    can_retry=attempt.retry_state.attempt_number < _MAX_ATTEMPTS,
                )
        raise AssertionError("unreachable")

    async def _run_once(self, messages: list, result_tool: dict, *, can_retry: bool) -> str:
        worker = worker_command(self.command)
        timeout = self.timeout_seconds
        if timeout is None:
            try:
                timeout = float(os.environ.get("MIRA_PI_TIMEOUT_SECONDS", "900"))
            except ValueError as exc:
                raise ConfigError("MIRA_PI_TIMEOUT_SECONDS must be a number") from exc
            if timeout <= 0:
                raise ConfigError("MIRA_PI_TIMEOUT_SECONDS must be greater than zero")

        function = result_tool.get("function")
        if not isinstance(function, dict) or not isinstance(function.get("name"), str):
            raise ValueError("Pi result tool must have a function name")
        result_tool_name = function["name"]
        run_id = os.urandom(6).hex()
        started_at = time.monotonic()
        trace_base: dict[str, object] = {
            "run_id": run_id,
            "model": self.model,
            "thinking_level": self.thinking_level,
            "result_tool": result_tool_name,
        }
        self._trace(
            "agent_start",
            f"Pi worker started for {result_tool_name}.",
            trace_base,
        )
        with tempfile.TemporaryDirectory(prefix="mira-pi-") as workdir:
            session_root = Path(
                self.session_dir
                or os.environ.get("MIRA_PI_SESSION_DIR", str(Path(workdir) / "sessions"))
            )
            session_dir = session_root / f"{result_tool_name}-{os.urandom(6).hex()}"
            agent_dir = Path(workdir) / "agent"
            session_dir.mkdir(parents=True, exist_ok=True)
            agent_dir.mkdir()
            try:
                process = await asyncio.create_subprocess_exec(
                    worker,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=worker_environment(),
                    limit=_MAX_PROTOCOL_LINE_BYTES,
                    start_new_session=os.name == "posix",
                )
            except OSError as exc:
                failure = NonRetriableLLMError("pi_start_failed", command=worker, error=exc)
                self._trace("error", str(failure), trace_base)
                raise failure from exc

            stdin = process.stdin
            stdout = process.stdout
            stderr = process.stderr
            assert stdin and stdout and stderr
            stderr_chunks: list[bytes] = []

            async def consume_stderr() -> None:
                while chunk := await stderr.read(4096):
                    stderr_chunks.append(chunk)
                    while sum(map(len, stderr_chunks)) > 16_384:
                        _ = stderr_chunks.pop(0)

            stderr_task = asyncio.create_task(consume_stderr())
            request = {
                "type": "start",
                "messages": messages,
                "tools": [
                    result_tool,
                    *(REPOSITORY_TOOLS if self._pr_info is not None else []),
                ],
                "result_tool": result_tool_name,
                "cwd": workdir,
                "agent_dir": str(agent_dir),
                "session_dir": str(session_dir),
                "model": self.model,
                "thinking_level": self.thinking_level,
            }

            async def consume() -> JsonValue:
                while line := await stdout.readline():
                    try:
                        message = _parse_json_object(line)
                    except (json.JSONDecodeError, TypeError) as exc:
                        excerpt = line.decode(errors="replace").strip()[:300]
                        raise LLMError(
                            "pi_protocol_error", error=f"malformed protocol JSON: {excerpt!r}"
                        ) from exc
                    kind = message.get("type")
                    if kind == "tool_request":
                        await self._answer_repository_tool(process, message)
                    elif kind == "done":
                        usage_value = message.get("usage")
                        usage = (
                            cast(JsonObject, usage_value) if isinstance(usage_value, dict) else {}
                        )
                        self.total_prompt_tokens += _usage_count(
                            usage.get("input", usage.get("input_tokens"))
                        )
                        self.total_completion_tokens += _usage_count(
                            usage.get("output", usage.get("output_tokens"))
                        )
                        if "result" not in message:
                            raise LLMError("pi_protocol_error", error="completed without a result")
                        result = message["result"]
                        duration_ms = round((time.monotonic() - started_at) * 1000)
                        trace_data = {
                            **trace_base,
                            "result": _trace_value(result),
                            "usage": usage,
                            "duration_ms": duration_ms,
                        }
                        self._trace("result", _trace_text(result), trace_data)
                        self._trace(
                            "agent_end",
                            "Pi worker completed.",
                            {**trace_base, "usage": usage, "duration_ms": duration_ms},
                        )
                        return result
                    elif kind == "error":
                        raise _worker_error(message)
                    elif kind == "thinking_delta":
                        delta = message.get("delta")
                        if isinstance(delta, str) and delta:
                            self._trace(
                                "thinking_delta",
                                delta,
                                {
                                    **trace_base,
                                    "channel": "thinking",
                                    "characters": len(delta),
                                },
                            )
                    elif kind == "text_delta":
                        delta = message.get("delta")
                        if isinstance(delta, str) and delta:
                            self._trace(
                                "text_delta",
                                delta,
                                {
                                    **trace_base,
                                    "channel": "text",
                                    "characters": len(delta),
                                },
                            )
                    elif kind == "stream_boundary":
                        channel = message.get("channel")
                        boundary = message.get("boundary")
                        self._trace(
                            "stream_boundary",
                            "",
                            {
                                **trace_base,
                                "channel": channel,
                                "boundary": boundary,
                            },
                        )
                    elif kind == "tool_start":
                        tool = message.get("tool")
                        args = message.get("args")
                        tool_name = tool if isinstance(tool, str) else "unknown"
                        self._trace(
                            "tool_start",
                            f"{tool_name}({_trace_text(args)})",
                            {
                                **trace_base,
                                "tool": tool_name,
                                "tool_call_id": _trace_value(message.get("id")),
                                "args": _trace_value(args),
                            },
                        )
                    elif kind == "tool_end":
                        tool = message.get("tool")
                        result = message.get("result")
                        tool_name = tool if isinstance(tool, str) else "unknown"
                        is_error = message.get("is_error") is True
                        self._trace(
                            "tool_end",
                            _trace_text(result),
                            {
                                **trace_base,
                                "tool": tool_name,
                                "tool_call_id": _trace_value(message.get("id")),
                                "result": _trace_value(result),
                                "is_error": is_error,
                            },
                        )
                    else:
                        raise LLMError(
                            "pi_protocol_error", error=f"unknown protocol message: {kind!r}"
                        )
                _ = await asyncio.wait({stderr_task}, timeout=1)
                stderr_text = b"".join(stderr_chunks).decode(errors="replace").strip()
                detail = f": {stderr_text}" if stderr_text else ""
                raise LLMError("pi_worker_exited", detail=detail)

            async def exchange() -> JsonValue:
                # If the worker exits early, its output explains why better than a pipe error.
                with contextlib.suppress(ConnectionError):
                    stdin.write((json.dumps(request) + "\n").encode())
                    await stdin.drain()
                return await consume()

            try:
                try:
                    result = await asyncio.wait_for(exchange(), timeout=timeout)
                except TimeoutError as exc:
                    raise LLMError("pi_timeout", seconds=timeout) from exc
                if not isinstance(result, str):
                    raise LLMError("pi_protocol_error", error="non-string submission")
                # The result is complete, so a worker that hangs on exit is not a failure.
                with contextlib.suppress(TimeoutError):
                    _ = await asyncio.wait_for(process.wait(), timeout=10)
                return result
            except asyncio.CancelledError:
                self._trace("error", "Pi worker cancelled.", {**trace_base, "cancelled": True})
                raise
            except Exception as exc:
                self._trace(
                    "retry" if can_retry and _is_retriable(exc) else "error",
                    str(exc) or type(exc).__name__,
                    trace_base,
                )
                raise
            finally:
                await _terminate_process_tree(process)
                _ = stderr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stderr_task

    async def _answer_repository_tool(
        self, process: asyncio.subprocess.Process, message: JsonObject
    ) -> None:
        stdin = process.stdin
        if stdin is None or self._repository_provider is None or self._pr_info is None:
            raise RuntimeError("Pi repository tools are not bound")

        method_value = message.get("method")
        method = method_value if isinstance(method_value, str) else ""
        params_value = message.get("params")
        params = cast(JsonObject, params_value) if isinstance(params_value, dict) else {}
        try:
            result = await self._execute_repository_tool(method, params)
            response: JsonObject = {
                "type": "tool_response",
                "id": message.get("id"),
                "result": result,
            }
        except Exception as exc:
            response = {
                "type": "tool_response",
                "id": message.get("id"),
                "error": str(exc),
            }
        with contextlib.suppress(ConnectionError):
            stdin.write((json.dumps(response) + "\n").encode())
            await stdin.drain()

    async def _execute_repository_tool(self, method: str, params: JsonObject) -> str:
        if method == "read":
            path = _string_parameter(params, "path")
            content = await self._read_file(path)
            lines = content.splitlines()
            offset = max(1, _integer_parameter(params, "offset", 1))
            limit = min(500, max(1, _integer_parameter(params, "limit", 200)))
            result = "\n".join(
                f"{number}: {line}"
                for number, line in enumerate(lines[offset - 1 : offset - 1 + limit], offset)
            )
        elif method == "find":
            pattern = _string_parameter(params, "pattern")
            result = "\n".join(path for path in self._repo_tree if fnmatch.fnmatch(path, pattern))
        elif method == "ls":
            prefix = _string_parameter(params, "path", "").strip("/")
            prefix = f"{prefix}/" if prefix else ""
            result = "\n".join(
                sorted(
                    {
                        path[len(prefix) :].split("/", 1)[0]
                        for path in self._repo_tree
                        if path.startswith(prefix)
                    }
                )
            )
        elif method == "grep":
            result = await self._grep(params)
        else:
            raise ValueError(f"Unsupported repository tool: {method}")

        if len(result) > _MAX_TOOL_OUTPUT_CHARS:
            return result[:_MAX_TOOL_OUTPUT_CHARS] + "\n... [tool output truncated]"
        return result

    async def _read_file(self, path: str) -> str:
        if self._repository_provider is None or self._pr_info is None:
            raise RuntimeError("Pi repository tools are not bound")
        if self._repo_tree and path not in self._repo_tree:
            raise ValueError(f"File not found at PR head: {path}")
        if path not in self._file_cache:
            self._file_cache[path] = await self._repository_provider.get_file_content(
                self._pr_info, path, self._pr_info.head_sha
            )
        return self._file_cache[path]

    async def _repository_snapshot(self) -> dict[str, str] | None:
        provider = self._repository_provider
        pr_info = self._pr_info
        if (
            provider is None
            or pr_info is None
            or not isinstance(provider, SnapshotRepositoryProvider)
        ):
            return None
        key = (pr_info.owner, pr_info.repo, pr_info.head_sha)
        try:
            cache = _SNAPSHOT_CACHE.setdefault(provider, {})
            lock = _SNAPSHOT_LOCKS.setdefault(provider, asyncio.Lock())
        except TypeError:
            return await self._fetch_snapshot(provider, pr_info)
        # The review and security passes search at the same time; share one download.
        async with lock:
            if key not in cache:
                cache[key] = await self._fetch_snapshot(provider, pr_info)
            return cache[key]

    @staticmethod
    async def _fetch_snapshot(
        provider: SnapshotRepositoryProvider, pr_info: PRInfo
    ) -> dict[str, str] | None:
        try:
            return await provider.get_repo_snapshot(pr_info, pr_info.head_sha)
        except Exception as exc:
            logger.warning(
                "Repository snapshot failed for %s/%s; searching a limited number of files: %s",
                pr_info.owner,
                pr_info.repo,
                exc,
            )
            return None

    async def _grep(self, params: JsonObject) -> str:
        pattern = _string_parameter(params, "pattern")
        path_glob = _string_parameter(params, "path_glob", "*")
        if params.get("path_only") is True:
            try:
                regex = re.compile(pattern)
            except re.error:
                return "\n".join(
                    path
                    for path in self._repo_tree
                    if fnmatch.fnmatch(path, path_glob) and pattern in path
                )
            return "\n".join(
                path
                for path in self._repo_tree
                if fnmatch.fnmatch(path, path_glob) and regex.search(path)
            )

        snapshot = await self._repository_snapshot()
        if snapshot is not None:
            self._file_cache.update(snapshot)
            if not self._repo_tree:
                self._repo_tree = list(snapshot)
        max_files = 1_000 if snapshot is not None else _MAX_GREP_FILES

        flags = re.IGNORECASE if params.get("ignore_case") is True else 0
        regex = re.compile(pattern, flags)
        matches: list[str] = []
        files_scanned = 0
        for path in self._repo_tree:
            if files_scanned >= max_files or len(matches) >= _MAX_GREP_MATCHES:
                break
            if not fnmatch.fnmatch(path, path_glob) or not _grep_candidate(path):
                continue
            files_scanned += 1
            try:
                content = await self._read_file(path)
            except Exception:
                continue
            for number, line in enumerate(content.splitlines(), 1):
                if regex.search(line):
                    snippet = line[:_MAX_GREP_LINE_CHARS]
                    if len(line) > _MAX_GREP_LINE_CHARS:
                        snippet += "…"
                    matches.append(f"{path}:{number}:{snippet}")
                    if len(matches) >= _MAX_GREP_MATCHES:
                        break
        if matches:
            return "\n".join(matches)
        return f"[no matches; scanned {files_scanned} files. Use path_glob to narrow the search.]"
