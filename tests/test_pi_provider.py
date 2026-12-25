# pyright: standard

from __future__ import annotations

import asyncio
import io
import json
import os
import tarfile
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, call, patch

import httpx
import pytest
from pydantic import ValidationError
from tenacity import wait_none

from mira.config import LLMConfig, MiraConfig, ReviewConfig
from mira.core.passes import security_review_pass
from mira.dashboard import model_catalog
from mira.dashboard.models_config import llm_config_for
from mira.exceptions import LLMError, NonRetriableLLMError
from mira.llm import create_llm
from mira.llm.base import NativeAgentLoopProvider, RepositoryAwareProvider
from mira.llm.pi_provider import PiLLMProvider
from mira.llm.review_factory import create_review_llms
from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL, SUBMIT_WALKTHROUGH_TOOL
from mira.models import FileChangeType, FileDiff, PRInfo
from mira.providers.github import GitHubProvider


def _pi_provider() -> PiLLMProvider:
    return PiLLMProvider(
        model="deepseek/deepseek-v4-pro",
        thinking_level="high",
    )


@pytest.fixture
def fake_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    worker = tmp_path / "fake-pi-worker"
    _ = worker.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
import time

request = json.loads(sys.stdin.readline())
root = os.path.dirname(__file__)
scenario_file = os.path.join(root, "scenario")
scenario = open(scenario_file).read() if os.path.exists(scenario_file) else "success"
with open(os.path.join(root, "attempts"), "a") as attempts:
    attempts.write("x")
attempt = os.path.getsize(os.path.join(root, "attempts"))
if scenario == "error":
    print(json.dumps({"type": "error", "error": "worker exploded"}), flush=True)
elif scenario == "flaky" and attempt == 1:
    print(json.dumps({"type": "error", "code": "no_submission", "error": "no submit_review call"}), flush=True)
elif scenario.startswith("provider:"):
    print(json.dumps({"type": "error", "code": "provider_error", "error": scenario[9:]}), flush=True)
elif scenario == "model":
    print(json.dumps({"type": "error", "code": "model_not_found", "error": "Pi model not found: x"}), flush=True)
elif scenario == "crash":
    print("secret stack trace", file=sys.stderr, flush=True)
    sys.exit(1)
elif scenario == "large":
    print(json.dumps({"type": "done", "result": "x" * 200_000}), flush=True)
elif scenario == "child":
    import subprocess
    child = subprocess.Popen(["sleep", "30"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    open(os.path.join(root, "child.pid"), "w").write(str(child.pid))
    print(json.dumps({"type": "done", "result": "{}"}), flush=True)
elif scenario == "malformed":
    print("{not-json", flush=True)
elif scenario == "timeout":
    open(os.path.join(root, "worker.pid"), "w").write(str(os.getpid()))
    time.sleep(30)
elif scenario == "environment":
    print(json.dumps({"type": "done", "result": json.dumps(dict(os.environ))}), flush=True)
elif scenario == "security":
    print(json.dumps({"type": "done", "result": json.dumps({"comments": [], "summary": "ok"})}), flush=True)
elif scenario == "request":
    print(json.dumps({"type": "done", "result": json.dumps(request)}), flush=True)
elif scenario == "text":
    print(json.dumps({"type": "done", "result": json.dumps({"content": "plain response"})}), flush=True)
elif scenario == "json":
    schema = request["tools"][0]["function"]["parameters"]
    submission = {name: '{"overlaps": []}' for name in schema.get("required", [])}
    print(json.dumps({"type": "done", "result": json.dumps(submission)}), flush=True)
elif scenario == "trace":
    print(json.dumps({"type": "thinking_delta", "delta": "Inspecting the diff."}), flush=True)
    print(json.dumps({"type": "text_delta", "delta": "I found a likely issue."}), flush=True)
    print(json.dumps({"type": "tool_start", "id": "call-1", "tool": "read", "args": {"path": "src/app.py"}}), flush=True)
    print(json.dumps({"type": "tool_end", "id": "call-1", "tool": "read", "result": "1: pass", "is_error": False}), flush=True)
    print(json.dumps({"type": "done", "result": "{\\"summary\\":\\"ok\\"}", "usage": {"input": 7, "output": 4, "cacheRead": 2, "cacheWrite": 1, "total": 13}}), flush=True)
elif scenario == "tools":
    responses = []
    calls = [
        ("read", {"path": "src/app.py", "offset": 2, "limit": 1}),
        ("grep", {"pattern": "needle", "path_glob": "*.py"}),
        ("grep", {"pattern": "app", "path_only": True}),
        ("find", {"pattern": "src/*"}),
        ("ls", {"path": "src"}),
    ]
    for identifier, (method, params) in enumerate(calls, 1):
        print(json.dumps({"type": "tool_request", "id": identifier, "method": method, "params": params}), flush=True)
        responses.append(json.loads(sys.stdin.readline())["result"])
    print(json.dumps({"type": "done", "result": json.dumps(responses), "usage": {"input": 3, "output": 2}}), flush=True)
elif scenario == "grep_budget":
    print(json.dumps({"type": "tool_request", "id": 1, "method": "grep", "params": {"pattern": "absent"}}), flush=True)
    response = json.loads(sys.stdin.readline())
    print(json.dumps({"type": "done", "result": response["result"]}), flush=True)
else:
    print(json.dumps({"type": "tool_start", "tool": "submit_review", "args": {}}), flush=True)
    print(json.dumps({"type": "tool_end", "tool": "submit_review", "is_error": False}), flush=True)
    print(json.dumps({"type": "done", "result": '{"summary":"ok"}', "usage": {"input": 7, "output": 4}}), flush=True)
""",
        encoding="utf-8",
    )
    worker.chmod(0o755)
    monkeypatch.setenv("MIRA_PI_WORKER", str(worker))
    monkeypatch.setenv("MIRA_PI_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr("mira.llm.pi_provider._RETRY_WAIT", wait_none())
    return worker


def _attempts(worker: Path) -> int:
    return (worker.parent / "attempts").stat().st_size


@pytest.mark.asyncio
async def test_pi_worker_returns_structured_output(fake_worker: Path) -> None:
    assert fake_worker.is_file()
    provider = _pi_provider()

    result = await provider.review([{"role": "user", "content": "review"}])

    assert json.loads(result) == {"summary": "ok"}
    assert provider.usage == {"input_tokens": 7, "output_tokens": 4, "total_tokens": 11}


@pytest.mark.asyncio
async def test_pi_worker_honors_forced_result_tool(fake_worker: Path) -> None:
    _ = (fake_worker.parent / "scenario").write_text("request")
    provider = _pi_provider()
    result = await provider.complete_with_tools(
        [{"role": "user", "content": "review"}],
        [SUBMIT_WALKTHROUGH_TOOL, SUBMIT_REVIEW_TOOL],
        force_tool="submit_review",
    )
    assert json.loads(result)["result_tool"] == "submit_review"


@pytest.mark.asyncio
async def test_pi_worker_forwards_agent_trace_events(fake_worker: Path) -> None:
    _ = (fake_worker.parent / "scenario").write_text("trace")
    provider = _pi_provider()
    events: list[tuple[str, str, dict[str, object]]] = []
    provider.set_trace_sink(
        lambda event_type, detail, data: events.append((event_type, detail, dict(data)))
    )

    result = await provider.review([{"role": "user", "content": "review"}])

    assert json.loads(result) == {"summary": "ok"}
    assert [event[0] for event in events] == [
        "agent_start",
        "thinking_delta",
        "text_delta",
        "tool_start",
        "tool_end",
        "result",
        "agent_end",
    ]
    assert events[1][1] == "Inspecting the diff."
    assert events[3][2]["tool"] == "read"
    assert events[4][2]["result"] == "1: pass"
    assert events[-1][2]["usage"] == {
        "input": 7,
        "output": 4,
        "cacheRead": 2,
        "cacheWrite": 1,
        "total": 13,
    }


@pytest.mark.asyncio
async def test_pi_worker_receives_messages_model_and_thinking_level(fake_worker: Path) -> None:
    _ = (fake_worker.parent / "scenario").write_text("request")
    provider = PiLLMProvider(
        model="deepseek/deepseek-v4-flash",
        thinking_level="medium",
    )
    messages = [
        {"role": "system", "content": "System instructions"},
        {"role": "user", "content": "Review this"},
    ]

    request = cast(dict[str, object], json.loads(await provider.review(messages)))

    assert request["result_tool"] == "submit_review"
    assert request["messages"] == messages
    assert request["model"] == "deepseek/deepseek-v4-flash"
    assert request["thinking_level"] == "medium"
    tools = cast(list[dict[str, dict[str, object]]], request["tools"])
    assert [tool["function"]["name"] for tool in tools] == ["submit_review"]
    assert "result_mode" not in request
    assert "json_mode" not in request
    assert "pass_name" not in request


@pytest.mark.asyncio
async def test_pi_text_completion_uses_structured_submission(fake_worker: Path) -> None:
    _ = (fake_worker.parent / "scenario").write_text("text")

    result = await _pi_provider().complete(
        [{"role": "user", "content": "Answer the question"}],
        json_mode=False,
    )

    assert result == "plain response"


@pytest.mark.asyncio
async def test_pi_json_completion_declares_the_field_it_reads(fake_worker: Path) -> None:
    _ = (fake_worker.parent / "scenario").write_text("json")

    result = await _pi_provider().complete([{"role": "user", "content": "Compare the PRs"}])

    assert json.loads(result) == {"overlaps": []}


@pytest.mark.asyncio
async def test_pi_worker_receives_only_allowlisted_environment(
    fake_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ = (fake_worker.parent / "scenario").write_text("environment")
    monkeypatch.setenv("HOME", "/allowlisted-home")
    monkeypatch.setenv("OPENCODE_API_KEY", "opencode-secret")
    monkeypatch.setenv("DATABASE_URL", "postgresql://sensitive")
    monkeypatch.setenv("UNRELATED_SECRET", "do-not-forward")

    environment = cast(
        dict[str, str],
        json.loads(await _pi_provider().review([{"role": "user", "content": "review"}])),
    )

    assert environment["PATH"] == os.environ["PATH"]
    assert environment["HOME"] == "/allowlisted-home"
    assert environment["OPENCODE_API_KEY"] == "opencode-secret"
    assert environment["PI_OFFLINE"] == "1"
    assert environment["PI_SKIP_VERSION_CHECK"] == "1"
    assert environment["PI_TELEMETRY"] == "0"
    assert "DATABASE_URL" not in environment
    assert "UNRELATED_SECRET" not in environment
    assert "MIRA_PI_WORKER" not in environment


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "message"),
    [("error", "worker exploded"), ("malformed", "malformed protocol JSON")],
)
async def test_pi_worker_protocol_failures_are_explicit(
    fake_worker: Path,
    scenario: str,
    message: str,
) -> None:
    _ = (fake_worker.parent / "scenario").write_text(scenario)

    with pytest.raises(LLMError, match=message):
        _ = await _pi_provider().review([{"role": "user", "content": "review"}])

    assert _attempts(fake_worker) == 2


@pytest.mark.asyncio
async def test_pi_retries_once_without_reporting_a_failed_agent(fake_worker: Path) -> None:
    _ = (fake_worker.parent / "scenario").write_text("flaky")
    provider = _pi_provider()
    events: list[str] = []
    provider.set_trace_sink(lambda event_type, detail, data: events.append(event_type))

    result = await provider.review([{"role": "user", "content": "review"}])

    assert json.loads(result) == {"summary": "ok"}
    assert _attempts(fake_worker) == 2
    assert events.count("agent_start") == 2
    assert events.count("retry") == 1
    assert "error" not in events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "attempts", "safe_message"),
    [
        (
            "provider:OpenAI API error (401): key sk-secret expired",
            1,
            "Pi's model provider request failed (HTTP 401)",
        ),
        ("provider:410: model gone", 1, "Pi's model provider request failed (HTTP 410)"),
        ("provider:429: slow down", 2, "Pi's model provider request failed (HTTP 429)"),
        ("provider:503: unavailable", 2, "Pi's model provider request failed (HTTP 503)"),
        ("provider:socket closed", 2, "Pi's model provider request failed (no HTTP status)"),
        ("model", 1, "The configured model is not available in Pi"),
        ("crash", 2, "Pi worker exited without a result"),
    ],
)
async def test_pi_retries_only_failures_that_can_recover(
    fake_worker: Path, scenario: str, attempts: int, safe_message: str
) -> None:
    _ = (fake_worker.parent / "scenario").write_text(scenario)

    with pytest.raises(LLMError) as error:
        _ = await _pi_provider().review([{"role": "user", "content": "review"}])

    assert _attempts(fake_worker) == attempts
    assert error.value.safe_message == safe_message


@pytest.mark.asyncio
async def test_missing_pi_worker_is_not_retried() -> None:
    provider = PiLLMProvider("hy4", "off", command="/missing/worker")

    with pytest.raises(NonRetriableLLMError, match="Unable to start Pi worker"):
        _ = await provider.review([{"role": "user", "content": "review"}])


@pytest.mark.asyncio
async def test_pi_accepts_submissions_larger_than_the_default_line_limit(
    fake_worker: Path,
) -> None:
    _ = (fake_worker.parent / "scenario").write_text("large")

    result = await _pi_provider().review([{"role": "user", "content": "review"}])

    assert len(result) == 200_000


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")
async def test_pi_kills_processes_left_by_the_worker(fake_worker: Path) -> None:
    _ = (fake_worker.parent / "scenario").write_text("child")

    _ = await _pi_provider().review([{"role": "user", "content": "review"}])

    pid = int((fake_worker.parent / "child.pid").read_text())
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.02)
    pytest.fail("worker child is still running")


@pytest.mark.asyncio
async def test_pi_worker_timeout_cleans_up_process(
    fake_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = fake_worker.parent / "worker.pid"
    _ = (fake_worker.parent / "scenario").write_text("timeout")
    monkeypatch.setenv("MIRA_PI_TIMEOUT_SECONDS", "0.5")

    with pytest.raises(LLMError, match="timed out"):
        _ = await _pi_provider().review([{"role": "user", "content": "review"}])

    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
async def test_pi_repository_tools_use_public_provider_api(fake_worker: Path) -> None:
    _ = (fake_worker.parent / "scenario").write_text("tools")

    class RepositoryProvider:
        def __init__(self) -> None:
            self.read_paths: list[str] = []
            self.snapshot_calls = 0

        async def get_repo_tree(self, pr_info: PRInfo, ref: str) -> list[str]:
            del pr_info
            assert ref == "head123"
            return ["src/app.py", "src/other.py", "README.md"]

        async def get_file_content(self, pr_info: PRInfo, path: str, ref: str) -> str:
            del pr_info
            assert ref == "head123"
            self.read_paths.append(path)
            return {
                "src/app.py": "first\nneedle here\nthird",
                "src/other.py": "no match",
                "README.md": "# Project",
            }[path]

        async def get_repo_snapshot(self, pr_info: PRInfo, ref: str) -> dict[str, str]:
            del pr_info
            assert ref == "head123"
            self.snapshot_calls += 1
            return {
                "src/app.py": "first\nneedle here\nthird",
                "src/other.py": "no match",
                "README.md": "# Project",
            }

    repository = RepositoryProvider()
    pr_info = PRInfo("", "", "main", "feature", "", 1, "owner", "repo", "head123")
    provider = _pi_provider()
    await provider.bind_repository(repository, pr_info)

    result = cast(
        list[str], json.loads(await provider.review([{"role": "user", "content": "review"}]))
    )

    assert result == [
        "2: needle here",
        "src/app.py:2:needle here",
        "src/app.py",
        "src/app.py\nsrc/other.py",
        "app.py\nother.py",
    ]
    assert repository.read_paths == ["src/app.py"]
    assert repository.snapshot_calls == 1


@pytest.mark.asyncio
async def test_pi_grep_has_a_file_budget_and_skips_vendor_paths(fake_worker: Path) -> None:
    _ = (fake_worker.parent / "scenario").write_text("grep_budget")

    class RepositoryProvider:
        def __init__(self) -> None:
            self.read_paths: list[str] = []

        async def get_repo_tree(self, pr_info: PRInfo, ref: str) -> list[str]:
            del pr_info, ref
            return [
                "node_modules/package/index.js",
                "vendor/library.py",
                "package-lock.json",
                *[f"src/file_{index}.py" for index in range(30)],
            ]

        async def get_file_content(self, pr_info: PRInfo, path: str, ref: str) -> str:
            del pr_info, ref
            self.read_paths.append(path)
            return "nothing here"

    repository = RepositoryProvider()
    pr_info = PRInfo("", "", "main", "feature", "", 1, "owner", "repo", "head123")
    provider = _pi_provider()
    await provider.bind_repository(repository, pr_info)

    result = await provider.review([{"role": "user", "content": "review"}])

    assert "scanned 15 files" in result
    assert repository.read_paths == [f"src/file_{index}.py" for index in range(15)]


def _repository_archive(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path, content in files.items():
            data = content.encode()
            member = tarfile.TarInfo(f"owner-repo-head123/{path}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_concurrent_searches_share_one_github_archive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        await asyncio.sleep(0.01)
        return httpx.Response(200, content=_repository_archive({"src/app.py": "a\nneedle"}))

    client = httpx.AsyncClient
    monkeypatch.setattr(
        "mira.platforms.fetch.httpx.AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    tokens = AsyncMock(return_value="fresh-token")
    repository = GitHubProvider(tokens)
    monkeypatch.setattr(repository, "get_repo_tree", AsyncMock(return_value=["src/app.py"]))
    pr_info = PRInfo("", "", "main", "feature", "", 1, "owner", "repo", "head123")
    providers = [_pi_provider(), _pi_provider()]
    for provider in providers:
        await provider.bind_repository(repository, pr_info)

    results = await asyncio.gather(
        *(p._execute_repository_tool("grep", {"pattern": "needle"}) for p in providers)
    )

    assert results == ["src/app.py:2:needle"] * 2
    assert len(requests) == 1
    assert requests[0].url.path == "/repos/owner/repo/tarball/head123"
    assert requests[0].headers["Authorization"] == "Bearer fresh-token"


@pytest.mark.asyncio
async def test_search_reads_files_when_snapshot_fails(caplog: pytest.LogCaptureFixture) -> None:
    repository = AsyncMock(spec=GitHubProvider)
    repository.get_repo_tree.return_value = ["src/app.py"]
    repository.get_repo_snapshot.side_effect = RuntimeError("archive unavailable")
    repository.get_file_content.return_value = "needle"
    pr_info = PRInfo("", "", "main", "feature", "", 1, "owner", "repo", "head123")
    provider = _pi_provider()
    await provider.bind_repository(repository, pr_info)

    result = await provider._execute_repository_tool("grep", {"pattern": "needle"})

    assert result == "src/app.py:1:needle"
    assert "archive unavailable" in caplog.text


def test_create_review_llms_uses_configured_pipeline_models() -> None:
    config = MiraConfig()
    llm_config = config.llm
    review_config = object()
    indexing_config = object()
    review_llm = object()
    indexing_llm = object()

    with (
        patch(
            "mira.dashboard.models_config.llm_config_for",
            side_effect=[review_config, indexing_config],
        ) as resolve_config,
        patch(
            "mira.llm.review_factory.create_llm",
            side_effect=[review_llm, indexing_llm],
        ) as create,
    ):
        result = cast(tuple[object, object], create_review_llms(config))

    assert result == (review_llm, indexing_llm)
    assert resolve_config.call_args_list == [
        call("review", llm_config),
        call("indexing", llm_config),
    ]
    assert create.call_args_list == [call(review_config), call(indexing_config)]


def test_create_review_llms_builds_pi_providers_from_resolved_models() -> None:
    config = MiraConfig.model_validate(
        {
            "llm": {
                "provider": "pi",
                "review_model": "hy4",
                "indexing_model": "hy4-flash",
                "review_reasoning_effort": "high",
            }
        }
    )

    with patch("mira.dashboard.api._app_db", None):
        review_llm, indexing_llm = create_review_llms(config)

    assert isinstance(review_llm, PiLLMProvider)
    assert isinstance(indexing_llm, PiLLMProvider)
    assert (review_llm.model, review_llm.thinking_level) == ("hy4", "high")
    assert (indexing_llm.model, indexing_llm.thinking_level) == ("hy4-flash", "off")


@pytest.mark.parametrize(
    "settings",
    [{"llm": {"provider": "pi"}}, {"review": {"engine": "pi_agent"}}],
    ids=["provider", "deprecated-engine"],
)
@pytest.mark.parametrize("purpose", ["review", "security", "indexing"])
def test_every_model_tier_uses_pi_instead_of_http(
    settings: dict[str, dict[str, str]], purpose: str
) -> None:
    config = MiraConfig.model_validate(settings)

    with (
        patch("mira.dashboard.api._app_db", None),
        patch("mira.llm.provider.LLMProvider", side_effect=AssertionError("built HTTP client")),
    ):
        provider = create_llm(llm_config_for(purpose, config.llm))

    assert isinstance(provider, PiLLMProvider)


def test_pi_settings_come_from_llm_config() -> None:
    provider = create_llm(
        LLMConfig(
            provider="pi", pi_command="/opt/worker", pi_timeout_seconds=5, pi_session_dir="/data"
        )
    )

    assert isinstance(provider, PiLLMProvider)
    assert provider.command == "/opt/worker"
    assert provider.timeout_seconds == 5
    assert provider.session_dir == "/data"


@pytest.mark.asyncio
async def test_security_pass_uses_pi_tool_loop(fake_worker: Path) -> None:
    """Pi rejects Mira's read_file/grep_repo tools, so it must run its own loop."""
    _ = (fake_worker.parent / "scenario").write_text("security")
    file = FileDiff(path="src/app.py", change_type=FileChangeType.MODIFIED)
    fallback = AsyncMock()

    with patch("mira.core.passes.agentic_review_loop") as mira_loop:
        result = await security_review_pass(
            fallback,
            [file],
            [file],
            security_llm=_pi_provider(),
            agentic_executor_factory=lambda: object(),
        )

    mira_loop.assert_not_called()
    fallback.complete_with_tools.assert_not_called()
    assert result.failures == []


@pytest.mark.asyncio
async def test_model_catalog_lists_pi_worker_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = tmp_path / "worker"
    _ = worker.write_text(
        '#!/bin/sh\n[ "$1" = --list-models ] || exit 1\n'
        """echo '[{"id":"hy4","name":"Hy4"}]'\n"""
    )
    worker.chmod(0o755)
    monkeypatch.setattr(model_catalog, "_cache", {})

    catalog = await model_catalog.fetch_catalog(LLMConfig(provider="pi", pi_command=str(worker)))

    assert catalog == [{"value": "hy4", "label": "Hy4"}]
    assert model_catalog.build_options("pi", catalog, "review") == [
        {"value": "hy4", "label": "Hy4", "recommended": False}
    ]
    assert model_catalog.build_options("pi", None, "review") == []


def test_pi_capabilities_are_explicit() -> None:
    provider = _pi_provider()

    assert isinstance(provider, NativeAgentLoopProvider)
    assert isinstance(provider, RepositoryAwareProvider)


def test_pipeline_is_default_and_engine_value_is_validated() -> None:
    assert ReviewConfig().engine == "pipeline"
    assert ReviewConfig(engine="pi_agent").engine == "pi_agent"
    with pytest.raises(ValidationError):
        _ = ReviewConfig.model_validate({"engine": "shadow"})
