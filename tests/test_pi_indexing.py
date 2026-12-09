"""Standalone indexing must use the Pi worker when that engine is enabled."""

from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from mira.config import MiraConfig, ReviewConfig
from mira.index.indexer import create_indexing_llm, index_diff, index_repo
from mira.index.store import IndexStore
from mira.platforms.fetch import RepoFetcher


@pytest.fixture
def pi_index_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = tmp_path / "fake-pi-worker"
    worker.write_text(
        """#!/usr/bin/env python3
import json
import sys

request = json.loads(sys.stdin.readline())
assert request['model'] == 'hy4-flash'
assert request['thinking_level'] == 'off'
tool = request['result_tool']
if tool == 'submit_file_summaries':
    result = {'files': [{'path': 'src/math_helpers.py', 'summary': 'Arithmetic helpers'}]}
elif tool == 'submit_directory_summaries':
    result = {'directories': [{'path': 'src', 'summary': 'Math utilities'}]}
else:
    assert tool == 'submit_directory_summary', tool
    result = {'summary': 'Math utilities'}
print(json.dumps({'type': 'done', 'result': json.dumps(result)}), flush=True)
""",
        encoding="utf-8",
    )
    worker.chmod(0o755)
    monkeypatch.setenv("MIRA_PI_WORKER", str(worker))
    monkeypatch.setenv("MIRA_PI_SESSION_DIR", str(tmp_path / "sessions"))


@pytest.mark.asyncio
@pytest.mark.parametrize("incremental", [False, True], ids=["full", "incremental"])
async def test_standalone_indexing_uses_pi_worker(
    pi_index_worker: None, tmp_path: Path, incremental: bool
) -> None:
    config = MiraConfig(review=ReviewConfig(engine="pi_agent"))
    config.llm.model = "gpt-5.6-luna"
    config.llm.indexing_model = "configured-model"
    config.llm.review_reasoning_effort = "high"
    db = Mock()
    db.get_setting.side_effect = {"indexing_model": "hy4-flash"}.get
    file_path = "src/math_helpers.py"
    content = "\n".join(f"def add_{n}(x: int) -> int:\n    return x + {n}\n" for n in range(20))
    fetcher = AsyncMock(spec=RepoFetcher)
    fetcher.repo_tree.return_value = [file_path]
    fetcher.repo_tarball.return_value = {file_path: content}
    fetcher.file_content.return_value = content
    store = IndexStore(str(tmp_path / "index.db"))
    try:
        with patch("mira.dashboard.api._app_db", db):
            if incremental:
                count = await index_diff(
                    "org",
                    "repo",
                    config=config,
                    store=store,
                    fetcher=fetcher,
                    changed_paths=[file_path],
                )
            else:
                count = await index_repo(
                    "org",
                    "repo",
                    config=config,
                    store=store,
                    fetcher=fetcher,
                    branch="main",
                )
        assert count == 1
        summary = store.get_summary(file_path)
        assert summary is not None and summary.summary == "Arithmetic helpers"
        directory = store.get_directory_summary("src")
        assert directory is not None and directory.summary == "Math utilities"
    finally:
        store.close()


def test_pipeline_indexing_keeps_native_provider() -> None:
    config = MiraConfig()
    config.llm.indexing_model = "configured-model"
    with (
        patch("mira.dashboard.api._app_db", None),
        patch("mira.index.indexer.create_llm") as create,
    ):
        assert create_indexing_llm(config) is create.return_value
    create.assert_called_once()
    assert create.call_args.args[0].model == "configured-model"
    assert create.call_args.args[0].reasoning_effort is None
