"""Shared pytest fixtures for vfork test suite."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Iterator

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


APP_PY_SOURCE = '''"""Sample target application for vfork tests."""

VERSION = 1
MULTIPLIER = 1.0


def compute(x: float) -> float:
    return x * MULTIPLIER


def score() -> float:
    return MULTIPLIER
'''

TEST_APP_PY_SOURCE = '''"""Protected oracle tests for app.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app


def test_compute_positive() -> None:
    assert app.compute(2.0) > 0.0
    assert app.score() >= 1.0


if __name__ == "__main__":
    test_compute_positive()
    print("TESTS_OK")
'''

BENCH_PY_SOURCE = '''"""Benchmark oracle script that runs tests/test_app.py and prints SCORE."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import app


def main() -> int:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "test_app.py")],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        if proc.stdout:
            print(proc.stdout, end="")
        if proc.stderr:
            print(proc.stderr, end="", file=sys.stderr)
        return proc.returncode
    if proc.stdout:
        print(proc.stdout, end="")
    if "SCORE:" not in proc.stdout and "SCORE=" not in proc.stdout:
        print(f"SCORE: {app.score()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


@pytest.fixture
def temp_git_repo(tmp_path: Path) -> Path:
    """Create a real local Git repo with app.py, tests/test_app.py, and bench.py."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)

    _git(repo, "init")
    _git(repo, "config", "user.name", "Neon Pstack Test")
    _git(repo, "config", "user.email", "test@vfork.local")
    _git(repo, "config", "commit.gpgsign", "false")

    (repo / "app.py").write_text(APP_PY_SOURCE, encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_app.py").write_text(TEST_APP_PY_SOURCE, encoding="utf-8")
    (repo / "bench.py").write_text(BENCH_PY_SOURCE, encoding="utf-8")

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "Initial commit")
    _git(repo, "branch", "-M", "main")
    return repo


@pytest.fixture
def temp_store(tmp_path: Path) -> Iterator[object]:
    """Create a real SQLite-backed JobStore in a temporary directory."""
    from vfork.store import JobStore

    store = JobStore(tmp_path / "jobs.db")
    try:
        yield store
    finally:
        close_fn = getattr(store, "close", None)
        if callable(close_fn):
            close_fn()
