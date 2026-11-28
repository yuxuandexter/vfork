"""Minimal human-only task-card web board for monitoring vfork across all clients."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import webbrowser
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from vfork.models import JobRecord
from vfork.store import JobStore
from vfork.worktree import apply_worktree_changes


def _short_model(model: str) -> str:
    m = (model or "").lower()
    if "hydrogen" in m:
        return "hydrogen"
    if "neon" in m:
        return "neon"
    if "argon" in m:
        return "argon"
    if "carbon" in m:
        return "carbon"
    return model or "worker"


def _classify_column(rec: JobRecord) -> str:
    if rec.status in {"running", "queued"}:
        if rec.cancel_requested:
            return "attention"
        return "running"
    if rec.resolved_at is not None:
        return "landed"
    if rec.status in {"failed", "cancelled"}:
        return "attention"
    if rec.phase in {"running", "ready", "landed", "attention"}:
        return rec.phase
    # Fallback for older v0.108/v0.109 records without phase column populated
    if rec.error:
        return "attention"
    if rec.summary.startswith("[BLOCKED]") or rec.summary.startswith("[ISSUES]"):
        return "attention"
    if rec.branch or rec.worktree_branches:
        return "ready"
    return "landed"


def _card_payload(rec: JobRecord, now: float) -> dict[str, Any]:
    col = _classify_column(rec)
    elapsed = int(max(0.0, (now if rec.status == "running" else rec.updated_at) - rec.created_at))
    stalled = rec.status == "running" and (now - rec.updated_at) >= 90.0
    repo_name = Path(rec.repo_path).name if rec.repo_path else "repo"
    title = rec.label or rec.summary or rec.job_id
    status_line = rec.last_event or rec.summary or rec.status
    if rec.resolved_at is not None and rec.resolution:
        status_line = f"Resolved · {rec.resolution}"
    if stalled and not rec.cancel_requested:
        status_line = f"Stalled {int(now - rec.updated_at)}s · {status_line}"
    alert_kind = "error" if ("readonly" in status_line.lower() or "blocked" in status_line.lower()) else "warning"
    return {
        "id": rec.job_id,
        "parent_id": rec.parent_id,
        "col": col,
        "repo": repo_name,
        "repo_path": rec.repo_path,
        "title": title,
        "status_line": status_line,
        "alert_kind": alert_kind,
        "stalled": stalled,
        "model": _short_model(rec.model),
        "effort": rec.effort or "high",
        "mode": rec.mode or ("worktree" if rec.branch else "readonly"),
        "branch": rec.branch or (rec.worktree_branches[0] if rec.worktree_branches else None),
        "elapsed": elapsed,
        "cost_usd": round(rec.cost_usd, 4),
        "tokens_total": rec.tokens_total,
        "cache_hit_ratio": rec.cache_hit_ratio,
        "status": rec.status,
        "updated_at": rec.updated_at,
    }


OTHER_SESSION = "other"
CLAUDE_HOME = Path.home() / ".claude"
_SESSION_INFO_TTL = 5.0
_session_info_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_transcript_cache: dict[str, tuple[float, int, dict[str, Any]]] = {}


def load_sessions(store: JobStore) -> list[dict[str, Any]]:
    """Session tabs from <db dir>/sessions.json: {"sessions": [{"id", "label", "repos": [path prefixes]}]}.
    `repos` attributes jobs that carry no session_id (written by an older vfork-mcp) by repo path."""
    path = store.db_path.parent / "sessions.json"
    try:
        items = json.loads(path.read_text(encoding="utf-8")).get("sessions") or []
    except (OSError, json.JSONDecodeError, AttributeError):
        items = []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "").strip()
        if sid:
            out.append({
                "id": sid,
                "label": str(item.get("label") or sid[:8]),
                "repos": [str(r).rstrip("/") for r in (item.get("repos") or []) if str(r).strip()],
            })
    return out


def assign_session(rec: JobRecord, sessions: list[dict[str, Any]]) -> str:
    if rec.session_id:
        return rec.session_id
    for s in sessions:
        for prefix in s["repos"]:
            if rec.repo_path == prefix or rec.repo_path.startswith(prefix + "/"):
                return s["id"]
    return OTHER_SESSION


def _live_pid(session_id: str) -> int | None:
    for entry in (CLAUDE_HOME / "sessions").glob("*.json"):
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("sessionId") != session_id:
            continue
        try:
            pid = int(data.get("pid") or entry.stem)
        except ValueError:
            continue
        try:
            os.kill(pid, 0)
            return pid
        except PermissionError:
            return pid
        except OSError:
            continue
    return None


def _assistant_text(entry: dict[str, Any]) -> str:
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        return "\n".join(p for p in parts if p.strip()).strip()
    return ""


def _latest_update(session_id: str) -> dict[str, Any]:
    """Latest main-thread assistant text and activity time from the session transcript (tail read, cached by mtime/size)."""
    paths = list((CLAUDE_HOME / "projects").glob(f"*/{session_id}.jsonl"))
    if not paths:
        return {}
    path = max(paths, key=lambda p: p.stat().st_mtime)
    st = path.stat()
    cached = _transcript_cache.get(str(path))
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]
    with path.open("rb") as fh:
        fh.seek(max(0, st.st_size - 1_048_576))
        lines = fh.read().splitlines()
    text, ts = "", ""
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        text = _assistant_text(entry)
        if text:
            ts = str(entry.get("timestamp") or "")
            break
    info = {
        "last_activity": st.st_mtime,
        "last_message": text if len(text) <= 1800 else text[:1800].rstrip() + " …",
        "last_message_at": ts,
    }
    _transcript_cache[str(path)] = (st.st_mtime, st.st_size, info)
    return info


def session_info(session_id: str, label: str) -> dict[str, Any]:
    now = time.time()
    hit = _session_info_cache.get(session_id)
    if hit and now - hit[0] < _SESSION_INFO_TTL:
        return hit[1]
    pid = _live_pid(session_id)
    info = {"id": session_id, "label": label, "alive": pid is not None, "pid": pid, **_latest_update(session_id)}
    _session_info_cache[session_id] = (now, info)
    return info


def _progress(store: JobStore, rec: JobRecord) -> str:
    """Live progress of a running worker: tool calls so far against its budget (token usage is only known at the end)."""
    calls = store.count_tool_calls(rec.job_id)
    try:
        cap = json.loads((store.artifact_dir(rec.job_id) / "spec.json").read_text(encoding="utf-8")).get("max_tool_calls")
    except (OSError, ValueError, json.JSONDecodeError):
        cap = None
    return f"{calls}/{cap} tool calls" if cap else f"{calls} tool calls"


def _snapshot(
    store: JobStore,
    repo_filter: str | None = None,
    limit: int = 200,
    session_filter: str | None = None,
) -> dict[str, Any]:
    now = time.time()
    sessions_cfg = load_sessions(store)
    labels = {s["id"]: s["label"] for s in sessions_cfg}
    workers = store.list_jobs(limit=limit, kind="worker")
    cards = []
    for w in workers:
        card = _card_payload(w, now)
        card["progress"] = _progress(store, w) if w.status == "running" else ""
        card["session"] = assign_session(w, sessions_cfg)
        card["session_label"] = labels.get(card["session"], "Other" if card["session"] == OTHER_SESSION else card["session"][:8])
        cards.append(card)

    order = [s["id"] for s in sessions_cfg]
    order += sorted({c["session"] for c in cards} - set(order) - {OTHER_SESSION})
    if any(c["session"] == OTHER_SESSION for c in cards):
        order.append(OTHER_SESSION)
    tabs = []
    for sid in order:
        mine = [c for c in cards if c["session"] == sid]
        tabs.append({
            "id": sid,
            "label": labels.get(sid, "Other" if sid == OTHER_SESSION else sid[:8]),
            "running": sum(1 for c in mine if c["col"] == "running"),
            "attention": sum(1 for c in mine if c["col"] == "attention"),
            "total": len(mine),
            "alive": None if sid == OTHER_SESSION else session_info(sid, labels.get(sid, sid[:8]))["alive"],
        })

    active_session = session_filter if session_filter and session_filter != "ALL" else "ALL"
    if active_session != "ALL":
        cards = [c for c in cards if c["session"] == active_session]
    repos = sorted({c["repo"] for c in cards if c["repo"]})
    if repo_filter and repo_filter != "ALL":
        cards = [c for c in cards if c["repo"] == repo_filter]

    job_sessions: dict[str, str] = {}

    def _decision_session(job_id: str) -> str:
        if job_id not in job_sessions:
            rec = store.get_job(job_id) if job_id else None
            job_sessions[job_id] = assign_session(rec, sessions_cfg) if rec else OTHER_SESSION
        return job_sessions[job_id]

    decisions = store.list_decisions(limit=80)
    dec_items = [
        {
            "id": d.id,
            "ts": d.ts,
            "time": time.strftime("%H:%M", time.localtime(d.ts)),
            "repo": Path(d.repo_path).name if d.repo_path else "",
            "task": d.task,
            "why": d.why,
            "outcome": d.outcome,
            "kind": d.kind,
        }
        for d in decisions
        if (not repo_filter or repo_filter == "ALL" or Path(d.repo_path).name == repo_filter)
        and (active_session == "ALL" or _decision_session(d.job_id) == active_session)
    ]

    counts = {
        "running": sum(1 for c in cards if c["col"] == "running"),
        "ready": sum(1 for c in cards if c["col"] == "ready"),
        "landed": sum(1 for c in cards if c["col"] == "landed"),
        "attention": sum(1 for c in cards if c["col"] == "attention"),
    }
    total_cost = round(sum(c["cost_usd"] for c in cards), 2)
    info = None
    if active_session not in {"ALL", OTHER_SESSION}:
        info = session_info(active_session, labels.get(active_session, active_session[:8]))
    return {
        "now": now,
        "repos": repos,
        "counts": counts,
        "total_cost_usd": total_cost,
        "tasks": cards,
        "decisions": dec_items,
        "sessions": tabs,
        "session": active_session,
        "session_info": info,
    }


def _task_detail(store: JobStore, job_id: str) -> dict[str, Any] | None:
    rec = store.get_job(job_id)
    if rec is None:
        return None
    card = _card_payload(rec, time.time())
    brief = ""
    try:
        bf = store.artifact_dir(job_id) / "brief.txt"
        if bf.is_file():
            brief = bf.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:  # noqa: BLE001
        pass

    report: dict[str, Any] = {}
    if rec.result_json:
        try:
            report = json.loads(rec.result_json)
        except json.JSONDecodeError:
            report = {}

    events = store.read_events(job_id, limit=60)
    steps = [e.get("text", "") for e in events if e.get("text")]
    if not steps and report.get("summary"):
        steps = [str(report["summary"])]

    diff_text = ""
    branch = card["branch"]
    if branch and rec.repo_path and Path(rec.repo_path).is_dir():
        try:
            patch_res = apply_worktree_changes(rec.repo_path, branch, "patch")
            diff_text = str(patch_res.get("patch") or "").strip()
        except Exception:  # noqa: BLE001
            diff_text = ""
    if not diff_text:
        if report.get("oracle_tampered"):
            diff_text = "# Blocked by Oracle Isolation (not committed)\n" + "\n".join(
                f"- tampered: {p}" for p in report["oracle_tampered"]
            )
        elif report.get("diff_stat"):
            diff_text = str(report["diff_stat"])
        elif card["mode"] == "readonly":
            diff_text = "# Readonly task — no code changes."
        else:
            diff_text = "# No uncommitted diff available."

    return {
        **card,
        "brief": brief or rec.summary or card["title"],
        "steps": steps,
        "diff": diff_text[:24_000],
        "verify_output_tail": str(report.get("verify_output_tail") or "")[-4000:],
        "summary": str(report.get("summary") or rec.summary or ""),
        "error": rec.error,
    }


def create_board_app(store: JobStore | None = None) -> Starlette:
    job_store = store or JobStore()

    async def index(_request: Request) -> HTMLResponse:
        return HTMLResponse(_BOARD_HTML)

    async def api_state(request: Request) -> JSONResponse:
        repo = request.query_params.get("repo") or "ALL"
        session = request.query_params.get("session") or "ALL"
        data = await asyncio.to_thread(_snapshot, job_store, repo, 200, session)
        return JSONResponse(data)

    async def api_task_detail(request: Request) -> JSONResponse:
        job_id = request.path_params["job_id"]
        detail = await asyncio.to_thread(_task_detail, job_store, job_id)
        if detail is None:
            return JSONResponse({"error": f"Job not found: {job_id}"}, status_code=404)
        return JSONResponse(detail)

    async def api_task_cancel(request: Request) -> JSONResponse:
        job_id = request.path_params["job_id"]
        ids = await asyncio.to_thread(job_store.request_cancel, job_id)
        if not ids:
            return JSONResponse({"error": f"Job not found: {job_id}"}, status_code=404)
        for jid in ids:
            rec = job_store.get_job(jid)
            if rec and rec.status in {"queued", "running"}:
                job_store.append_event(jid, "Stop requested from board", kind="warning", phase="attention")
        return JSONResponse({"cancelled_ids": ids})

    async def api_task_cleanup(request: Request) -> JSONResponse:
        job_id = request.path_params["job_id"]
        rec = job_store.get_job(job_id)
        if rec is None:
            return JSONResponse({"error": f"Job not found: {job_id}"}, status_code=404)
        branch = rec.branch or (rec.worktree_branches[0] if rec.worktree_branches else None)
        if not branch:
            return JSONResponse({"cleaned": False, "reason": "no_branch"})
        res = await asyncio.to_thread(apply_worktree_changes, rec.repo_path, branch, "cleanup")
        job_store.update_job(job_id, branch=None, worktree_branches=[])
        job_store.append_event(job_id, "Worktree cleaned up from board")
        return JSONResponse({"cleaned": True, **res})

    async def api_stop_all(request: Request) -> JSONResponse:
        repo = request.query_params.get("repo")
        session = request.query_params.get("session") or "ALL"
        if session != "ALL":
            sessions_cfg = load_sessions(job_store)
            ids = []
            active_jobs = [
                *job_store.list_jobs(limit=500, status="running"),
                *job_store.list_jobs(limit=500, status="queued"),
            ]
            for j in active_jobs:
                if assign_session(j, sessions_cfg) != session:
                    continue
                if repo and repo != "ALL" and Path(j.repo_path).name != repo:
                    continue
                ids.extend(await asyncio.to_thread(job_store.request_cancel, j.job_id))
            ids = sorted(set(ids))
            for jid in ids:
                job_store.append_event(jid, "Stop requested from board", kind="warning", phase="attention")
            return JSONResponse({"cancelled_ids": ids})
        repo_path: str | None = None
        if repo and repo != "ALL":
            active_jobs = [
                *job_store.list_jobs(limit=100, status="running"),
                *job_store.list_jobs(limit=100, status="queued"),
            ]
            for j in active_jobs:
                if Path(j.repo_path).name == repo:
                    repo_path = j.repo_path
                    break
        ids = await asyncio.to_thread(job_store.request_cancel_all, repo_path)
        for jid in ids:
            job_store.append_event(jid, "Stop requested from board", kind="warning", phase="attention")
        return JSONResponse({"cancelled_ids": ids})

    async def api_events(request: Request) -> StreamingResponse:
        repo = request.query_params.get("repo") or "ALL"
        session = request.query_params.get("session") or "ALL"

        async def _stream():
            last_sig = ""
            while not await request.is_disconnected():
                snap = await asyncio.to_thread(_snapshot, job_store, repo, 200, session)
                info = snap.get("session_info") or {}
                sig = json.dumps(
                    [
                        snap["counts"],
                        [(t["id"], t["col"], t["status_line"], t["updated_at"]) for t in snap["tasks"][:40]],
                        len(snap["decisions"]),
                        [(s["id"], s["running"], s["total"], s["alive"]) for s in snap["sessions"]],
                        [info.get("alive"), info.get("last_activity"), info.get("last_message_at")],
                    ]
                )
                if sig != last_sig or snap["counts"]["running"] > 0:
                    last_sig = sig
                    yield f"data: {json.dumps(snap)}\n\n"
                await asyncio.sleep(1.5)

        return StreamingResponse(_stream(), media_type="text/event-stream")

    app = Starlette(
        routes=[
            Route("/", index),
            Route("/api/state", api_state),
            Route("/api/task/{job_id}", api_task_detail),
            Route("/api/task/{job_id}/cancel", api_task_cancel, methods=["POST"]),
            Route("/api/task/{job_id}/cleanup", api_task_cleanup, methods=["POST"]),
            Route("/api/stop-all", api_stop_all, methods=["POST"]),
            Route("/api/events", api_events),
        ]
    )
    app.state.vfork_store = job_store
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the minimal vfork human monitoring board.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=4109, help="Bind port (default: 4109).")
    parser.add_argument("--db", default=None, help="Path to jobs.db (default: ~/.cache/vfork/jobs.db).")
    parser.add_argument("--open", action="store_true", help="Open the board in your default browser.")
    args = parser.parse_args(argv)

    store = JobStore(Path(args.db)) if args.db else JobStore()
    app = create_board_app(store)
    url = f"http://{args.host}:{args.port}"
    print(f"vfork-board listening on {url} (db: {store.db_path})", flush=True)
    if args.open:
        webbrowser.open(url)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


_BOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>vfork board</title>
  <style>
    :root {
      --bg: #fafafa; --card: #ffffff; --sub: #f4f4f5; --border: #e4e4e7;
      --fg: #18181b; --muted: #71717a; --primary: #2563eb;
      --ok: #16a34a; --warn: #d97706; --err: #dc2626;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0c0c0e; --card: #141417; --sub: #1c1c21; --border: #27272a;
        --fg: #f4f4f5; --muted: #a1a1aa; --primary: #60a5fa;
        --ok: #4ade80; --warn: #fbbf24; --err: #f87171;
      }
    }
    * { box-sizing: border-box; }
    body { margin: 0; background: var(--bg); color: var(--fg); font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; -webkit-font-smoothing: antialiased; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
    .wrap { max-width: 1360px; margin: 0 auto; padding: 24px; }
    header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 16px; padding-bottom: 16px; border-bottom: 1px solid var(--border); margin-bottom: 20px; }
    .left, .right { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
    .brand { display: flex; align-items: center; gap: 9px; font-weight: 600; font-size: 16px; letter-spacing: -0.01em; }
    .dot { width: 9px; height: 9px; border-radius: 999px; display: inline-block; }
    .pulse { animation: pulse 2s ease-in-out infinite; }
    @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
    .tabs { display: flex; gap: 4px; padding: 3px; background: var(--sub); border: 1px solid var(--border); border-radius: 8px; }
    .tab { border: 0; background: transparent; color: var(--muted); padding: 5px 12px; border-radius: 6px; font-size: 12px; font-weight: 500; cursor: pointer; }
    .tab.active { background: var(--card); color: var(--fg); box-shadow: 0 1px 2px rgba(0,0,0,0.06); }
    select { background: var(--card); color: var(--fg); border: 1px solid var(--border); border-radius: 7px; padding: 6px 10px; font-size: 12px; cursor: pointer; }
    .summary { font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }
    .btn { border: 1px solid var(--border); background: var(--card); color: var(--fg); border-radius: 7px; padding: 6px 12px; font-size: 12px; font-weight: 500; cursor: pointer; }
    .btn:hover { opacity: 0.85; }
    .btn-danger { color: var(--err); border-color: color-mix(in srgb, var(--err) 35%, transparent); background: color-mix(in srgb, var(--err) 8%, transparent); }
    .grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 20px; align-items: start; }
    @media (max-width: 1080px) { .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 640px) { .grid { grid-template-columns: 1fr; } }
    .col-head { display: flex; align-items: center; justify-content: space-between; padding: 0 4px 12px; font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); }
    .col-title { display: flex; align-items: center; gap: 8px; }
    .cards { display: flex; flex-direction: column; gap: 12px; min-height: 120px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 15px 16px; cursor: pointer; transition: border-color 0.15s; }
    .card:hover { border-color: color-mix(in srgb, var(--fg) 30%, transparent); }
    .card.alert { border-color: color-mix(in srgb, var(--err) 40%, transparent); }
    .card-title { font-size: 14px; font-weight: 500; line-height: 1.4; margin-bottom: 8px; word-break: break-word; }
    .card-status { font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-bottom: 10px; }
    .card-foot { display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); }
    .empty { border: 1px dashed var(--border); border-radius: 12px; padding: 28px 12px; text-align: center; font-size: 12px; color: var(--muted); }
    .c-run { color: var(--primary); } .c-ok { color: var(--ok); } .c-warn { color: var(--warn); } .c-err { color: var(--err); } .c-muted { color: var(--muted); }
    .log-box { background: var(--card); border: 1px solid var(--border); border-radius: 12px; overflow: hidden; }
    .log-head { padding: 14px 20px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
    .log-row { padding: 14px 20px; border-top: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; gap: 16px; }
    .pill { font-size: 12px; font-weight: 500; padding: 3px 10px; border-radius: 999px; white-space: nowrap; }
    .pill-success { color: var(--ok); background: color-mix(in srgb, var(--ok) 12%, transparent); }
    .pill-warning { color: var(--warn); background: color-mix(in srgb, var(--warn) 12%, transparent); }
    .pill-error { color: var(--err); background: color-mix(in srgb, var(--err) 12%, transparent); }
    .pill-info { color: var(--muted); background: var(--sub); }
    .hidden { display: none !important; }
    .backdrop { position: fixed; inset: 0; background: rgba(0,0,0,0.32); z-index: 40; }
    .drawer { position: fixed; top: 0; right: 0; height: 100%; width: 100%; max-width: 480px; background: var(--card); border-left: 1px solid var(--border); z-index: 50; display: flex; flex-direction: column; box-shadow: -8px 0 32px rgba(0,0,0,0.16); }
    .d-head { padding: 18px 22px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: start; gap: 12px; }
    .d-body { flex: 1; overflow-y: auto; padding: 20px 22px; display: flex; flex-direction: column; gap: 20px; }
    .d-foot { padding: 14px 22px; border-top: 1px solid var(--border); background: var(--sub); display: flex; justify-content: space-between; align-items: center; gap: 12px; }
    .sec-lbl { font-size: 12px; font-weight: 600; color: var(--muted); margin-bottom: 6px; }
    .step { display: flex; gap: 10px; font-size: 13px; margin-bottom: 8px; }
    .step-n { width: 20px; height: 20px; border-radius: 999px; background: var(--sub); border: 1px solid var(--border); color: var(--muted); display: inline-flex; align-items: center; justify-content: center; font-size: 11px; flex-shrink: 0; }
    pre.code { margin: 0; padding: 12px 14px; background: var(--sub); border: 1px solid var(--border); border-radius: 8px; font-size: 12px; line-height: 1.5; overflow-x: auto; white-space: pre-wrap; word-break: break-word; }
    .diff-add { color: var(--ok); } .diff-del { color: var(--err); }
    .stabs { display: flex; gap: 2px; border-bottom: 1px solid var(--border); margin: -8px 0 18px; overflow-x: auto; }
    .stab { border: 0; border-bottom: 2px solid transparent; background: transparent; color: var(--muted); padding: 9px 14px; font-size: 13px; font-weight: 500; cursor: pointer; white-space: nowrap; display: inline-flex; align-items: center; gap: 8px; }
    .stab:hover { color: var(--fg); }
    .stab.active { color: var(--fg); border-bottom-color: var(--primary); }
    .badge { font-size: 11px; font-variant-numeric: tabular-nums; padding: 1px 7px; border-radius: 999px; background: var(--sub); border: 1px solid var(--border); color: var(--muted); }
    .badge.run { color: var(--primary); border-color: color-mix(in srgb, var(--primary) 35%, transparent); }
    .spanel { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; margin-bottom: 20px; }
    .sp-head { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 12px; }
    .sp-msg { font-size: 13px; line-height: 1.55; white-space: pre-wrap; word-break: break-word; max-height: 280px; overflow-y: auto; padding: 12px 14px; background: var(--sub); border: 1px solid var(--border); border-radius: 8px; }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="left">
        <div class="brand"><span class="dot pulse" style="background:var(--ok)"></span>vfork</div>
        <div class="tabs">
          <button id="tabBoard" class="tab active" onclick="setView('board')">Task Board</button>
          <button id="tabLog" class="tab" onclick="setView('log')">Decision Log</button>
        </div>
        <select id="repoSelect" onchange="setRepo(this.value)"><option value="ALL">All repositories</option></select>
      </div>
      <div class="right">
        <span id="summary" class="summary">Loading…</span>
        <button id="stopAllBtn" class="btn btn-danger hidden" onclick="stopAll()">Stop running</button>
      </div>
    </header>

    <nav id="sessionTabs" class="stabs"></nav>
    <section id="sessionPanel" class="spanel hidden"></section>

    <main id="boardView" class="grid"></main>

    <section id="logView" class="log-box hidden">
      <div class="log-head">
        <div><div style="font-weight:600">Decision Log</div><div class="summary">What landed, what rolled back, and why.</div></div>
        <span class="mono summary">show-me-your-work</span>
      </div>
      <div id="logRows"></div>
    </section>
  </div>

  <div id="backdrop" class="backdrop hidden" onclick="closeDrawer()"></div>
  <aside id="drawer" class="drawer hidden">
    <div class="d-head">
      <div>
        <div id="dStatus" style="font-size:12px;font-weight:600;margin-bottom:4px"></div>
        <div id="dTitle" style="font-size:16px;font-weight:600"></div>
        <div id="dMeta" class="summary" style="margin-top:4px"></div>
      </div>
      <button class="btn" onclick="closeDrawer()">✕</button>
    </div>
    <div id="dBody" class="d-body"></div>
    <div id="dFoot" class="d-foot"></div>
  </aside>

  <script>
    const COLS = [
      { key: "running",   title: "Running",         color: "var(--primary)", pulse: true },
      { key: "ready",     title: "Ready to Land",   color: "var(--ok)",      pulse: false },
      { key: "landed",    title: "Landed",          color: "var(--muted)",   pulse: false },
      { key: "attention", title: "Needs Attention", color: "var(--err)",     pulse: false }
    ];
    let state = { repos: [], counts: { running:0, ready:0, landed:0, attention:0 }, total_cost_usd: 0, tasks: [], decisions: [], sessions: [], session_info: null };
    let view = "board", repo = "ALL", openId = null, es = null;
    let session = (() => { const m = location.hash.match(/s=([^&]+)/); return m ? decodeURIComponent(m[1]) : "ALL"; })();
    const ago = t => { const s = Math.max(0, Math.round(Date.now()/1000 - t)); return s < 60 ? `${s}s ago` : s < 3600 ? `${Math.floor(s/60)} min ago` : `${Math.floor(s/3600)} h ${Math.floor((s%3600)/60)} min ago`; };
    const q = () => `repo=${encodeURIComponent(repo)}&session=${encodeURIComponent(session)}`;

    function renderSessions() {
      const tabs = [{ id: "ALL", label: "All sessions", running: state.sessions.reduce((a,s)=>a+s.running,0), total: state.sessions.reduce((a,s)=>a+s.total,0), alive: null }, ...(state.sessions || [])];
      document.getElementById("sessionTabs").innerHTML = tabs.map(s => {
        const dot = s.alive === null ? "" : `<span class="dot" style="background:${s.alive ? "var(--ok)" : "var(--muted)"}"></span>`;
        const badge = `<span class="badge ${s.running ? "run" : ""}">${s.running ? s.running + " running · " : ""}${s.total}</span>`;
        return `<button class="stab ${s.id === session ? "active" : ""}" onclick="setSession('${esc(s.id)}')">${dot}${esc(s.label)}${badge}</button>`;
      }).join("");
      const panel = document.getElementById("sessionPanel");
      const info = state.session_info;
      if (!info) { panel.classList.add("hidden"); panel.innerHTML = ""; return; }
      panel.classList.remove("hidden");
      const live = info.alive ? `<span class="c-ok">live · pid ${esc(info.pid)}</span>` : `<span class="c-muted">not running</span>`;
      const act = info.last_activity ? ` · last activity ${ago(info.last_activity)}` : "";
      const at = info.last_message_at ? new Date(info.last_message_at).toLocaleString() : "";
      panel.innerHTML = `
        <div class="sp-head"><span class="dot ${info.alive ? "pulse" : ""}" style="background:${info.alive ? "var(--ok)" : "var(--muted)"}"></span>
          <span style="font-weight:600">${esc(info.label)}</span>
          <span class="summary">${live}${act} · <span class="mono">${esc(String(info.id).slice(0, 8))}</span></span></div>
        <div class="sec-lbl">Latest update from the session${at ? " · " + esc(at) : ""}</div>
        <div class="sp-msg">${info.last_message ? esc(info.last_message) : `<span class="c-muted">No assistant message found.</span>`}</div>`;
    }

    const esc = s => String(s || "").replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
    const fmtSec = s => s < 60 ? `${s}s` : `${Math.floor(s/60)}m ${s%60}s`;

    function render() {
      document.getElementById("tabBoard").classList.toggle("active", view === "board");
      document.getElementById("tabLog").classList.toggle("active", view === "log");
      document.getElementById("boardView").classList.toggle("hidden", view !== "board");
      document.getElementById("logView").classList.toggle("hidden", view !== "log");
      renderSessions();

      const sel = document.getElementById("repoSelect");
      const opts = ["ALL", ...state.repos];
      sel.innerHTML = opts.map(r => `<option value="${esc(r)}" ${r===repo?"selected":""}>${r==="ALL"?"All repositories":esc(r)}</option>`).join("");

      const c = state.counts;
      document.getElementById("summary").textContent = `${c.running} running · ${c.ready} ready · ${c.landed} landed · ${c.attention} attention · est. $${Number(state.total_cost_usd||0).toFixed(2)}`;
      document.getElementById("stopAllBtn").classList.toggle("hidden", c.running === 0);

      document.getElementById("boardView").innerHTML = COLS.map(col => {
        const items = state.tasks.filter(t => t.col === col.key);
        return `<div>
          <div class="col-head">
            <div class="col-title"><span class="dot ${col.pulse?"pulse":""}" style="background:${col.color}"></span>${col.title}</div>
            <span>${items.length}</span>
          </div>
          <div class="cards">${items.length ? items.map(cardHtml).join("") : `<div class="empty">Empty</div>`}</div>
        </div>`;
      }).join("");

      const decs = state.decisions || [];
      document.getElementById("logRows").innerHTML = decs.length ? decs.map(d => `
        <div class="log-row">
          <div style="display:flex;gap:14px;min-width:0;flex:1">
            <span class="mono summary">${esc(d.time)}</span>
            <div style="min-width:0"><div style="font-weight:500">${esc(d.task)}</div><div class="summary">${esc(d.why)}</div></div>
          </div>
          <span class="pill pill-${esc(d.kind)}">${esc(d.outcome)}</span>
        </div>`).join("") : `<div class="empty" style="margin:16px">No decisions recorded yet.</div>`;
    }

    function cardHtml(t) {
      const cls = t.col === "running" ? (t.stalled ? "c-warn" : "c-run")
                : t.col === "ready" ? "c-ok"
                : t.col === "attention" ? (t.alert_kind === "warning" ? "c-warn" : "c-err")
                : "c-muted";
      return `<article class="card ${t.col==='attention'?'alert':''}" onclick="openTask('${esc(t.id)}')">
        <div class="card-title">${esc(t.title)}</div>
        <div class="card-status ${cls}">${esc(t.status_line)}</div>
        <div class="card-foot"><span class="mono">${esc(t.model)} · ${esc(t.effort)}</span><span>${t.progress ? esc(t.progress) + " · " : ""}${fmtSec(t.elapsed)}</span></div>
      </article>`;
    }

    async function openTask(id) {
      openId = id;
      document.getElementById("backdrop").classList.remove("hidden");
      document.getElementById("drawer").classList.remove("hidden");
      const res = await fetch(`/api/task/${encodeURIComponent(id)}`);
      if (!res.ok) return;
      const t = await res.json();
      const map = { running:["Running","c-run"], ready:["Ready to Land","c-ok"], landed:["Landed","c-muted"], attention:["Needs Attention","c-err"] };
      const [lbl, cls] = map[t.col] || ["Task","c-muted"];
      document.getElementById("dStatus").innerHTML = `<span class="${cls}">${lbl}</span>`;
      document.getElementById("dTitle").textContent = t.title;
      document.getElementById("dMeta").textContent = `${t.repo} · ${t.model} (${t.effort}) · ${t.branch || "readonly"} · ${fmtSec(t.elapsed)} · est. $${Number(t.cost_usd||0).toFixed(2)}`;
      const diffHtml = esc(t.diff).split("\\n").map(l => l.startsWith("+") && !l.startsWith("+++") ? `<span class="diff-add">${l}</span>` : l.startsWith("-") && !l.startsWith("---") ? `<span class="diff-del">${l}</span>` : l).join("\\n");
      document.getElementById("dBody").innerHTML = `
        <div><div class="sec-lbl">Goal</div><div>${esc(t.brief)}</div></div>
        <div><div class="sec-lbl">Progress</div>${(t.steps||[]).map((s,i)=>`<div class="step"><span class="step-n">${i+1}</span><span>${esc(s)}</span></div>`).join("") || `<div class="summary">No steps yet.</div>`}</div>
        <div><div class="sec-lbl">Diff</div><pre class="code mono">${diffHtml}</pre></div>
        ${t.verify_output_tail ? `<div><div class="sec-lbl">Verification output</div><pre class="code mono">${esc(t.verify_output_tail)}</pre></div>` : ""}
      `;
      const foot = document.getElementById("dFoot");
      if (t.col === "running") {
        foot.innerHTML = `<span class="summary">Active worker</span><button class="btn btn-danger" onclick="cancelTask('${esc(t.id)}')">Stop worker</button>`;
      } else if (t.branch) {
        foot.innerHTML = `<span class="mono summary">${esc(t.branch)}</span><button class="btn" onclick="cleanupTask('${esc(t.id)}')">Clean worktree</button>`;
      } else {
        foot.innerHTML = `<span class="summary">No leftover worktree</span><span></span>`;
      }
    }

    function closeDrawer() { openId = null; document.getElementById("backdrop").classList.add("hidden"); document.getElementById("drawer").classList.add("hidden"); }
    async function cancelTask(id) { await fetch(`/api/task/${encodeURIComponent(id)}/cancel`, { method: "POST" }); await refresh(); if (openId === id) openTask(id); }
    async function cleanupTask(id) { await fetch(`/api/task/${encodeURIComponent(id)}/cleanup`, { method: "POST" }); await refresh(); if (openId === id) openTask(id); }
    async function stopAll() { await fetch(`/api/stop-all?${q()}`, { method: "POST" }); await refresh(); }
    function setView(v) { view = v; render(); }
    function setRepo(r) { repo = r; connect(); }
    function setSession(s) { session = s; repo = "ALL"; history.replaceState(null, "", s === "ALL" ? location.pathname : `#s=${encodeURIComponent(s)}`); connect(); }
    async function refresh() { const r = await fetch(`/api/state?${q()}`); state = await r.json(); render(); }

    function connect() {
      if (es) es.close();
      refresh();
      es = new EventSource(`/api/events?${q()}`);
      es.onmessage = e => { state = JSON.parse(e.data); render(); };
    }
    connect();
    setInterval(renderSessions, 30000);
  </script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
