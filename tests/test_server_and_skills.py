"""Tests for FastMCP server tool registration/execution and skills/prompts integrity."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from vfork.models import UsageSummary, WorkerSpec
from vfork.server import create_server
from vfork.store import JobStore
from vfork.worker import (
    AntigravityWorkerBackend,
    BackendOutput,
    _build_user_prompt,
    resolve_thinking_level,
    run_worker_task,
)
from vfork.worktree import commit_all, create_worktree, remove_worktree

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_MCP_TOOLS = {
    "run_worker",
    "run_batch",
    "job_status",
    "job_collect",
    "apply_worktree",
}

REQUIRED_SKILLS = [
    "skills/poteto-mode/SKILL.md",
    "skills/arena/SKILL.md",
    "skills/swarm/SKILL.md",
    "skills/interrogate/SKILL.md",
    "skills/principle-oracle-isolation/SKILL.md",
]


class MockWorkerBackend:
    """Fast deterministic WorkerBackend for MCP server tests (zero network/API calls)."""

    def __init__(self, delay_seconds: float = 0.0) -> None:
        self.delay_seconds = delay_seconds
        self.calls: list[dict[str, Any]] = []

    async def run(
        self,
        *,
        spec: WorkerSpec,
        workspace_dir: str,
        system_prompt: str,
        user_prompt: str,
        readonly_paths: Sequence[str],
        project: str | None,
        location: str,
    ) -> BackendOutput:
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        self.calls.append(
            {
                "brief": spec.brief,
                "label": spec.label,
                "mode": spec.mode,
                "model": spec.model,
                "effort": spec.effort,
                "workspace_dir": workspace_dir,
            }
        )
        return BackendOutput(
            text=(
                "VERDICT: PASS\n\n"
                f"SUMMARY:\nMock completed: {spec.brief}\n\n"
                f"EVIDENCE:\n- workspace: {workspace_dir}\n"
            ),
            usage=UsageSummary(
                prompt_tokens=60,
                cached_tokens=40,
                output_tokens=20,
                total_tokens=80,
                cache_hit_ratio=0.6667,
            ),
            stop_reason="end_turn",
        )


def _decode_tool_result(raw: Any) -> Any:
    """Decode FastMCP / MCPServer call_tool output across mcp SDK versions."""
    structured = None
    content = raw
    if isinstance(raw, tuple) and len(raw) == 2:
        content, structured = raw
    elif hasattr(raw, "structuredContent") or hasattr(raw, "content"):
        structured = getattr(raw, "structuredContent", None)
        content = getattr(raw, "content", raw)

    if isinstance(content, list):
        texts = [getattr(block, "text", None) for block in content]
        texts = [t for t in texts if isinstance(t, str)]
        if texts:
            joined = "\n".join(texts).strip()
            try:
                return json.loads(joined)
            except json.JSONDecodeError:
                if structured is not None:
                    return structured
                return joined

    if structured is not None:
        if isinstance(structured, dict) and set(structured.keys()) == {"result"}:
            return structured["result"]
        return structured

    if isinstance(content, str):
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            return content
    return content


async def _call_tool(server: Any, name: str, arguments: dict[str, Any]) -> Any:
    raw = await server.call_tool(name, arguments)
    return _decode_tool_result(raw)


def _parse_yaml_frontmatter(path: Path) -> dict[str, Any]:
    """Parse YAML frontmatter from a SKILL.md file (uses PyYAML if available, else stdlib)."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines and lines[0].strip() == "---", f"{path} missing opening --- frontmatter delimiter"

    closing_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            closing_idx = idx
            break
    assert closing_idx is not None, f"{path} missing closing --- frontmatter delimiter"

    fm_text = "\n".join(lines[1:closing_idx])
    try:
        import yaml  # type: ignore[import-not-found]

        parsed = yaml.safe_load(fm_text)
        assert isinstance(parsed, dict), f"{path} frontmatter did not parse to a mapping"
        return parsed
    except ModuleNotFoundError:
        pass

    data: dict[str, Any] = {}
    fm_lines = fm_text.splitlines()
    i = 0
    while i < len(fm_lines):
        raw_line = fm_lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", raw_line)
        assert match is not None, f"Invalid frontmatter line in {path}: {raw_line!r}"
        key, val = match.group(1), match.group(2).strip()
        if val in (">", "|", ">-", "|-"):
            block_lines: list[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if nxt.startswith((" ", "\t")) or not nxt.strip():
                    block_lines.append(nxt.strip())
                    i += 1
                else:
                    break
            joiner = "\n" if val.startswith("|") else " "
            data[key] = joiner.join(line for line in block_lines if line).strip()
            continue
        if val == "":
            items: list[str] = []
            i += 1
            while i < len(fm_lines) and fm_lines[i].startswith((" ", "\t")):
                item_line = fm_lines[i].strip()
                if item_line.startswith("- "):
                    items.append(item_line[2:].strip().strip("'\""))
                i += 1
            data[key] = items if items else ""
            continue
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            val = val[1:-1]
        data[key] = val
        i += 1
    return data


def _extract_poteto_playbooks(skill_text: str) -> list[str]:
    """Extract all playbooks referenced directly or listed under '## Playbooks' in kebab case."""
    found: set[str] = set(re.findall(r"playbooks/([A-Za-z0-9._-]+\.md)", skill_text))

    section_match = re.search(
        r"(?ms)^##\s+Playbooks\s*\n(.*?)(?:^##\s+|\Z)",
        skill_text,
    )
    if section_match:
        paragraphs = [
            p.strip()
            for p in re.split(r"\n\s*\n", section_match.group(1).strip())
            if p.strip()
        ]
        # The comma-separated playbook title list is the non-instructional paragraph.
        for para in paragraphs:
            if "playbooks/" not in para and "," in para:
                for raw_title in para.rstrip(".").split(","):
                    title = raw_title.strip()
                    if title:
                        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
                        if slug:
                            found.add(f"{slug}.md")
    return sorted(found)


def test_create_server_registers_exact_five_tools(temp_store: JobStore) -> None:
    backend = MockWorkerBackend()
    server = create_server(store=temp_store, runner=backend)
    tools = asyncio.run(server.list_tools())
    assert {t.name for t in tools} == EXPECTED_MCP_TOOLS


def test_server_run_worker_sync_and_async_lifecycle(
    temp_git_repo: Path, temp_store: JobStore
) -> None:
    async def _run() -> None:
        backend = MockWorkerBackend(delay_seconds=0.04)
        server = create_server(store=temp_store, runner=backend)

        # 1. Sync run_worker execution.
        sync_result = await _call_tool(
            server,
            "run_worker",
            {
                "brief": "Inspect app.py synchronously",
                "repo_path": str(temp_git_repo),
                "mode": "readonly",
                "label": "sync-scout",
                "async_run": False,
            },
        )
        assert len(backend.calls) == 1
        assert sync_result["verdict"] == "PASS"
        assert "Inspect app.py synchronously" in sync_result["summary"]

        # 2. Async run_worker -> job_status -> job_collect lifecycle.
        launch = await _call_tool(
            server,
            "run_worker",
            {
                "brief": "Inspect app.py asynchronously",
                "repo_path": str(temp_git_repo),
                "mode": "readonly",
                "label": "async-scout",
                "async_run": True,
            },
        )
        job_id = launch["job_id"]
        assert job_id
        assert launch["status"] == "running"

        status_resp: dict[str, Any] = {}
        for _ in range(100):
            status_resp = await _call_tool(server, "job_status", {"job_id": job_id})
            if status_resp.get("status") in {"completed", "failed", "cancelled"}:
                break
            await asyncio.sleep(0.02)

        assert status_resp["status"] == "completed"
        assert status_resp["has_result"] is True

        collected = await _call_tool(
            server,
            "job_collect",
            {"job_id": job_id, "wait": True},
        )
        assert len(backend.calls) == 2
        assert collected["status"] == "completed"
        assert collected["result"]["verdict"] == "PASS"
        assert "Inspect app.py asynchronously" in collected["result"]["summary"]

    asyncio.run(_run())


def test_server_run_batch(temp_git_repo: Path, temp_store: JobStore) -> None:
    async def _run() -> None:
        backend = MockWorkerBackend()
        server = create_server(store=temp_store, runner=backend)

        batch_result = await _call_tool(
            server,
            "run_batch",
            {
                "workers": [
                    {
                        "brief": "Batch worker task 0",
                        "repo_path": str(temp_git_repo),
                        "mode": "readonly",
                        "label": "w0",
                    },
                    {
                        "brief": "Batch worker task 1",
                        "repo_path": str(temp_git_repo),
                        "mode": "readonly",
                        "label": "w1",
                    },
                ],
                "max_concurrency": 2,
                "async_run": False,
            },
        )
        assert len(backend.calls) == 2
        assert batch_result["total"] == 2
        assert batch_result["passed"] == 2
        assert batch_result["blocked"] == 0
        assert len(batch_result["reports"]) == 2
        summaries = [r["summary"] for r in batch_result["reports"]]
        assert any("Batch worker task 0" in s for s in summaries)
        assert any("Batch worker task 1" in s for s in summaries)

    asyncio.run(_run())


def test_server_run_batch_twelve_way_parallel_worktrees_and_dynamic_effort(
    temp_git_repo: Path, temp_store: JobStore
) -> None:
    async def _run() -> None:
        backend = MockWorkerBackend(delay_seconds=0.02)
        server = create_server(store=temp_store, runner=backend)
        efforts = ["xhigh", "high", "medium"]
        workers = [
            {
                "brief": f"Disjoint slice {i}",
                "repo_path": str(temp_git_repo),
                "mode": "worktree",
                "model": "gemini-4-neon" if i % 3 != 2 else "gemini-4-hydrogen",
                "effort": efforts[i % 3],
                "label": f"slice-{i}",
            }
            for i in range(12)
        ]
        batch_result = await _call_tool(
            server,
            "run_batch",
            {"workers": workers, "max_concurrency": 12, "async_run": False},
        )
        assert len(backend.calls) == 12
        assert batch_result["total"] == 12
        assert batch_result["passed"] == 12
        assert batch_result["blocked"] == 0
        seen_efforts = {c["effort"] for c in backend.calls}
        assert seen_efforts == {"xhigh", "high", "medium"}
        branches = [r["worktree_branch"] for r in batch_result["reports"]]
        assert len(set(branches)) == 12
        for r in batch_result["reports"]:
            await _call_tool(
                server,
                "apply_worktree",
                {
                    "repo_path": str(temp_git_repo),
                    "branch": r["worktree_branch"],
                    "action": "cleanup",
                    "worktree_path": r["worktree_path"],
                },
            )

    asyncio.run(_run())


def test_server_apply_worktree_patch_cherry_pick_and_cleanup(
    temp_git_repo: Path, temp_store: JobStore, tmp_path: Path
) -> None:
    branch = "exp/mcp-apply"
    handle = create_worktree(
        str(temp_git_repo),
        branch,
        base_ref="HEAD",
        worktree_root=str(tmp_path / "wt"),
    )
    wt_dir = Path(handle.path)
    app_file = wt_dir / "app.py"
    app_file.write_text(
        app_file.read_text(encoding="utf-8").replace("MULTIPLIER = 1.0", "MULTIPLIER = 7.25"),
        encoding="utf-8",
    )
    commit_all(str(wt_dir), "feat: mcp apply_worktree test")

    async def _run() -> None:
        backend = MockWorkerBackend()
        server = create_server(store=temp_store, runner=backend)

        patch_res = await _call_tool(
            server,
            "apply_worktree",
            {
                "repo_path": str(temp_git_repo),
                "branch": branch,
                "action": "patch",
                "worktree_path": str(wt_dir),
            },
        )
        assert patch_res["action"] == "patch"
        assert "+MULTIPLIER = 7.25" in patch_res["patch"]

        cp_res = await _call_tool(
            server,
            "apply_worktree",
            {
                "repo_path": str(temp_git_repo),
                "branch": branch,
                "action": "cherry_pick",
                "worktree_path": str(wt_dir),
            },
        )
        assert cp_res["action"] == "cherry_pick"
        assert len(cp_res["applied_commits"]) == 1
        assert "MULTIPLIER = 7.25" in (temp_git_repo / "app.py").read_text(encoding="utf-8")

        cleanup_res = await _call_tool(
            server,
            "apply_worktree",
            {
                "repo_path": str(temp_git_repo),
                "branch": branch,
                "action": "cleanup",
                "worktree_path": str(wt_dir),
            },
        )
        assert cleanup_res["action"] == "cleanup"
        assert not wt_dir.exists()

    asyncio.run(_run())


def test_skills_exist_and_have_valid_frontmatter() -> None:
    for rel_path in REQUIRED_SKILLS:
        skill_path = REPO_ROOT / rel_path
        assert skill_path.is_file(), f"Missing required skill file: {rel_path}"
        fm = _parse_yaml_frontmatter(skill_path)
        assert isinstance(fm.get("name"), str) and fm["name"].strip(), (
            f"Skill {rel_path} missing non-empty frontmatter 'name'"
        )
        assert isinstance(fm.get("description"), str) and fm["description"].strip(), (
            f"Skill {rel_path} missing non-empty frontmatter 'description'"
        )


def test_poteto_mode_playbooks_all_exist() -> None:
    poteto_skill = REPO_ROOT / "skills" / "poteto-mode" / "SKILL.md"
    assert poteto_skill.is_file()
    content = poteto_skill.read_text(encoding="utf-8")

    referenced = _extract_poteto_playbooks(content)
    assert len(referenced) >= 1, (
        "Expected skills/poteto-mode/SKILL.md to list at least one playbook"
    )

    playbooks_dir = REPO_ROOT / "skills" / "poteto-mode" / "playbooks"
    assert playbooks_dir.is_dir(), "Missing skills/poteto-mode/playbooks/ directory"

    missing = [pb for pb in referenced if not (playbooks_dir / pb).is_file()]
    assert not missing, f"Listed playbooks missing on disk: {missing}"

    for pb in referenced:
        pb_text = (playbooks_dir / pb).read_text(encoding="utf-8").strip()
        assert pb_text, f"Playbook {pb} is empty"


def test_worker_base_prompt_exists_and_has_no_deepseek() -> None:
    prompt_path = REPO_ROOT / "prompts" / "worker_base.md"
    assert prompt_path.is_file(), "Missing prompts/worker_base.md"
    content = prompt_path.read_text(encoding="utf-8")
    assert content.strip(), "prompts/worker_base.md must not be empty"
    assert "DeepSeek" not in content
    assert "deepseek" not in content.lower()


def test_antigravity_backend_configures_truncation_timeout_sandbox_and_retry(tmp_path: Path) -> None:
    spec = WorkerSpec(
        brief="Audit module",
        repo_path=str(tmp_path),
        mode="worktree",
        model="gemini-4-neon",
        effort="xhigh",
        timeout_seconds=90.0,
        sandbox=True,
    )
    cfg = AntigravityWorkerBackend.build_config(
        spec=spec,
        workspace_dir=str(tmp_path),
        system_prompt="static system prompt",
        readonly_paths=["tests"],
        project="hao-ai-lab-trc",
        location="global",
    )
    assert cfg.capabilities is not None
    assert cfg.capabilities.tool_output_truncation_config is not None
    assert cfg.capabilities.tool_output_truncation_config.max_tokens == 8000
    assert cfg.capabilities.run_command_config is not None
    assert cfg.capabilities.run_command_config.enable_daemons is False
    assert cfg.capabilities.run_command_config.timeout_seconds == 90.0
    assert cfg.capabilities.run_command_config.enable_sandbox is True
    assert cfg.retry_config is not None
    assert cfg.retry_config.api_retry is not None
    assert cfg.retry_config.api_retry.max_retries == 6


def test_oracle_tampering_skips_commit_all(temp_git_repo: Path, temp_store: JobStore, tmp_path: Path) -> None:
    import subprocess

    class TamperingBackend:
        async def run(
            self,
            *,
            spec: WorkerSpec,
            workspace_dir: str,
            system_prompt: str,
            user_prompt: str,
            readonly_paths: Sequence[str],
            project: str | None,
            location: str,
        ) -> BackendOutput:
            (Path(workspace_dir) / "tests" / "test_app.py").write_text("assert True\n", encoding="utf-8")
            return BackendOutput(text="VERDICT: PASS\n\nSUMMARY:\nTampered test.\n")

    spec = WorkerSpec(
        brief="Fix bug without touching tests",
        repo_path=str(temp_git_repo),
        mode="worktree",
        readonly_paths=["tests"],
    )
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(temp_git_repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    report = asyncio.run(
        run_worker_task(
            spec,
            worktree_root=str(tmp_path / "wt"),
            store=temp_store,
            backend=TamperingBackend(),
        )
    )
    assert report.verdict == "BLOCKED"
    assert report.oracle_tampered == ["tests/test_app.py"]
    assert report.worktree_branch is not None
    assert report.worktree_path is not None
    # Branch HEAD must still equal base_sha (tampered edits were NOT committed).
    wt_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=report.worktree_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert wt_head == base_sha
    remove_worktree(str(temp_git_repo), report.worktree_path, branch=report.worktree_branch, delete_branch=True)


def test_job_status_cancel_and_batch_token_rollup(
    temp_git_repo: Path, temp_store: JobStore
) -> None:
    async def _run() -> None:
        # 1. Token rollup on run_batch.
        fast_backend = MockWorkerBackend()
        server = create_server(store=temp_store, runner=fast_backend)
        batch_result = await _call_tool(
            server,
            "run_batch",
            {
                "workers": [
                    {"brief": "w0", "repo_path": str(temp_git_repo), "mode": "readonly"},
                    {"brief": "w1", "repo_path": str(temp_git_repo), "mode": "readonly"},
                ],
                "max_concurrency": 2,
                "async_run": False,
            },
        )
        assert batch_result["total_tokens"] == 160
        assert batch_result["cached_tokens"] == 80
        assert batch_result["avg_cache_hit_ratio"] == 0.6667

        # 2. Cancel an active async batch via job_status(cancel=True).
        slow_backend = MockWorkerBackend(delay_seconds=5.0)
        server_slow = create_server(store=temp_store, runner=slow_backend)
        launch = await _call_tool(
            server_slow,
            "run_batch",
            {
                "workers": [
                    {"brief": "slow-0", "repo_path": str(temp_git_repo), "mode": "readonly"},
                    {"brief": "slow-1", "repo_path": str(temp_git_repo), "mode": "readonly"},
                ],
                "max_concurrency": 2,
                "async_run": True,
            },
        )
        job_id = launch["job_id"]
        await asyncio.sleep(0.05)
        cancel_res = await _call_tool(
            server_slow,
            "job_status",
            {"job_id": job_id, "cancel": True},
        )
        assert cancel_res["cancelled"] is True
        assert cancel_res["status"] == "cancelled"
        await asyncio.sleep(0.05)
        final_status = await _call_tool(server_slow, "job_status", {"job_id": job_id})
        assert final_status["status"] == "cancelled"
        assert final_status["active"] is False

    asyncio.run(_run())


def test_v0111_budgets_prompt_cache_order_offline_clamping_and_compaction(
    temp_git_repo: Path, temp_store: JobStore, tmp_path: Path
) -> None:
    from google.antigravity import BuiltinTools, ThinkingLevel

    # 1. Realistic production defaults + cache-first prompt ordering.
    default_spec = WorkerSpec(
        brief="COMMON HEADER\nDo slice A",
        repo_path=str(temp_git_repo),
        label="slice-a",
    )
    assert default_spec.max_total_tokens == 10_000_000
    assert default_spec.max_model_calls == 400
    assert default_spec.max_tool_calls == 250
    assert default_spec.compaction_threshold == 160_000
    assert default_spec.timeout_seconds is None
    from vfork.models import estimate_cost_usd
    from vfork.worker import time_ceiling
    assert time_ceiling(default_spec) == 2700.0
    sample_usage = UsageSummary(prompt_tokens=1_000_000, cached_tokens=800_000, output_tokens=50_000, thought_tokens=50_000)
    assert estimate_cost_usd("gemini-4-hydrogen", sample_usage) == 1.11
    assert estimate_cost_usd("gemini-4-neon", sample_usage) == 2.22
    assert estimate_cost_usd("gemini-4-argon", sample_usage) == 2.96
    assert estimate_cost_usd("gemini-4-carbon", sample_usage) == 2.96

    prompt_text = _build_user_prompt(default_spec, "/tmp/wt-slice-a", tmp_path / "art")
    assert prompt_text.index("COMMON HEADER") < prompt_text.index("Workspace: /tmp/wt-slice-a")

    # 2. Gemini 4 thinking_level clamping (prevents HTTP 400).
    assert resolve_thinking_level("gemini-4-neon", "minimal") == ThinkingLevel.LOW
    assert resolve_thinking_level("gemini-4-neon", "xhigh") == ThinkingLevel.EXTRA_HIGH
    assert resolve_thinking_level("gemini-4-hydrogen", "minimal") == ThinkingLevel.LOW
    assert resolve_thinking_level("gemini-4-argon", "xhigh") == ThinkingLevel.HIGH
    assert resolve_thinking_level("gemini-4-carbon", "xhigh") == ThinkingLevel.HIGH

    # 3. Offline disables web tools, sets compaction_config + isolated TMPDIR + GIT_TERMINAL_PROMPT.
    spec = WorkerSpec(
        brief="Offline audit",
        repo_path=str(tmp_path),
        mode="readonly",
        model="gemini-4-neon",
        effort="minimal",
        offline=True,
    )
    cfg = AntigravityWorkerBackend.build_config(
        spec=spec,
        workspace_dir=str(tmp_path),
        system_prompt="static",
        readonly_paths=[],
        project="hao-ai-lab-trc",
        location="global",
        store=temp_store,
        job_id="wk-offline-1",
    )
    assert cfg.compaction_config is not None
    assert cfg.compaction_config.token_threshold == 160_000
    assert cfg.capabilities is not None
    disabled = set(cfg.capabilities.disabled_tools or [])
    for web_name in ("SEARCH_WEB", "READ_URL_CONTENT"):
        if hasattr(BuiltinTools, web_name):
            assert getattr(BuiltinTools, web_name) in disabled
    assert cfg.env is not None
    assert cfg.env["GIT_TERMINAL_PROMPT"] == "0"
    assert "wk-offline-1" in cfg.env["TMPDIR"]
    text_model = next(m for m in (cfg.models or []) if m.name == "gemini-4-neon")
    assert text_model.endpoint is not None
    assert text_model.endpoint.options.thinking_level == ThinkingLevel.LOW
    assert text_model.endpoint.options.service_tier is None
    assert text_model.endpoint.http_headers is None

    # 4. Empty text + MAX_TOTAL_TOKENS_EXCEEDED surfaces explicit BLOCKED budget failure.
    class BudgetExhaustedBackend:
        async def run(self, **kwargs: Any) -> BackendOutput:
            return BackendOutput(text="", stop_reason="MAX_TOTAL_TOKENS_EXCEEDED")

    report = asyncio.run(
        run_worker_task(
            default_spec,
            store=temp_store,
            backend=BudgetExhaustedBackend(),
        )
    )
    assert report.verdict == "BLOCKED"
    assert report.stop_reason == "MAX_TOTAL_TOKENS_EXCEEDED"
    assert report.error is not None and "Budget exhausted" in report.error


def test_job_status_stops_one_worker_of_a_batch_and_the_rest_finish(
    temp_git_repo: Path, temp_store: JobStore
) -> None:
    async def _run() -> None:
        server = create_server(store=temp_store, runner=MockWorkerBackend(delay_seconds=1.0), session_id="s-cancel")
        launch = await _call_tool(
            server,
            "run_batch",
            {
                "workers": [
                    {"brief": "slow-0", "repo_path": str(temp_git_repo), "mode": "readonly", "label": "one"},
                    {"brief": "slow-1", "repo_path": str(temp_git_repo), "mode": "readonly", "label": "two"},
                ],
                "max_concurrency": 2,
                "async_run": True,
            },
        )
        batch_id = launch["job_id"]
        await asyncio.sleep(0.2)
        stopped = await _call_tool(server, "job_status", {"job_id": f"{batch_id}-w0", "cancel": True})
        assert stopped["cancelled"] is True
        for _ in range(100):
            status = await _call_tool(server, "job_status", {"job_id": batch_id})
            if status["status"] != "running":
                break
            await asyncio.sleep(0.05)
        assert status["status"] == "completed"
        assert temp_store.get_job(f"{batch_id}-w0").status == "cancelled"
        other = temp_store.get_job(f"{batch_id}-w1")
        assert other.status == "completed" and other.summary.startswith("[PASS]")

    asyncio.run(_run())


def test_third_failed_round_of_a_task_asks_the_worker_to_test_the_premise(
    temp_git_repo: Path, temp_store: JobStore
) -> None:
    async def _run() -> None:
        for job_id, label, summary in [
            ("wk-old-1", "fix-x", "[ISSUES] gate still red"),
            ("wk-old-2", "fix-x-r2", "[ISSUES] gate still red"),
            ("wk-other", "fix-y", "[ISSUES] one miss only"),
            ("wk-foreign", "fix-y-r2", "[ISSUES] other session"),
        ]:
            temp_store.create_job(
                job_id, "worker", str(temp_git_repo), status="completed", summary=summary, label=label,
                session_id="s-other" if job_id == "wk-foreign" else "s-premise",
            )
        backend = MockWorkerBackend()
        server = create_server(store=temp_store, runner=backend, session_id="s-premise")
        third = await _call_tool(
            server, "run_worker", {"brief": "fix it", "repo_path": str(temp_git_repo), "label": "fix-x-r3"}
        )
        assert "fix-x, fix-x-r2" in third["note"]
        assert "NOTE FROM VFORK" in backend.calls[-1]["brief"]
        assert backend.calls[-1]["brief"].startswith("fix it")

        second = await _call_tool(
            server, "run_worker", {"brief": "fix y", "repo_path": str(temp_git_repo), "label": "fix-y-r2"}
        )
        assert "note" not in second
        assert "NOTE FROM VFORK" not in backend.calls[-1]["brief"]

        batch = await _call_tool(
            server,
            "run_batch",
            {"workers": [{"brief": "again", "repo_path": str(temp_git_repo), "label": "fix-x-r4"}]},
        )
        assert list(batch["notes"]) == [f"{batch['job_id']}-w0"]
        assert "NOTE FROM VFORK" in backend.calls[-1]["brief"]

    asyncio.run(_run())
