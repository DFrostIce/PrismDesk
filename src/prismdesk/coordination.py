"""Cross-process resource locking and per-task audit ledger for PrismDesk v0.2.

Provides two lightweight, zero-dependency coordination primitives so multiple
parallel AI agents (across separate MCP client processes or concurrent tool
calls) can share a Windows desktop safely without silent collisions or
"parallel doubt":

1. ``ResourceLockManager`` — SQLite WAL lease table with ``BEGIN IMMEDIATE``
   atomic transactions, automatic TTL expiration, optional bounded waiting,
   and structured conflict reports for shared resources such as:
   ``foreground``, ``hwnd:<id>``, ``cdp:<session_id>``, ``file:<path>``.

2. ``TaskLedger`` — Persistent per-task proof records saved as JSON + a
   self-contained dark Liquid-Glass HTML report under
   ``%LOCALAPPDATA%\\PrismDesk\\runs\\`` (override via ``PRISMDESK_DATA_DIR``),
   recording goal, agent ID, step timeline, files touched, verification
   checks, duration, and optional token/cost metadata.
"""

from __future__ import annotations

import html
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def resolve_data_dir() -> Path:
    """Return the PrismDesk persistent data directory (does not require network)."""
    override = os.environ.get("PRISMDESK_DATA_DIR", "").strip()
    if override:
        base = Path(override)
    else:
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            base = Path(local_app) / "PrismDesk"
        else:
            base = Path.home() / ".prismdesk"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_id(raw: str, fallback_prefix: str = "id") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (raw or "").strip()).strip("._-")
    if not cleaned:
        return f"{fallback_prefix}_{uuid.uuid4().hex[:8]}"
    return cleaned[:64]


def normalize_resource_name(resource: str) -> str:
    """Normalize resource identifiers so equivalent targets map to the same lock key."""
    raw = (resource or "").strip()
    if not raw:
        return ""
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        p_low = prefix.strip().lower()
        r_clean = rest.strip()
        if p_low == "file" and r_clean:
            try:
                norm = os.path.normcase(os.path.abspath(r_clean))
            except Exception:
                norm = r_clean.lower()
            return f"file:{norm}"
        return f"{p_low}:{r_clean}"
    return raw.lower()


class ResourceLockManager:
    """Cross-process lease manager backed by SQLite in WAL mode."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        if db_path is None:
            self._db_path = resolve_data_dir() / "coordination.db"
        else:
            self._db_path = Path(db_path)
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=5.0,
            isolation_level=None,  # explicit BEGIN IMMEDIATE control
        )
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS leases (
                        resource TEXT PRIMARY KEY,
                        owner TEXT NOT NULL,
                        acquired_at REAL NOT NULL,
                        expires_at REAL NOT NULL,
                        metadata TEXT NOT NULL DEFAULT '{}'
                    )
                    """
                )
            finally:
                conn.close()

    def acquire(
        self,
        resource: str,
        owner: str = "default",
        ttl_s: float = 60.0,
        wait_ms: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Acquire or renew a lease on ``resource`` for ``owner``.

        If another owner currently holds an unexpired lease, optionally waits up
        to ``wait_ms`` before returning a structured ``resource_locked`` conflict.
        """
        res = normalize_resource_name(resource)
        if not res:
            return {"ok": False, "reason": "invalid_resource", "error": "resource must be non-empty"}
        own = (owner or "default").strip() or "default"
        ttl = max(1.0, min(float(ttl_s), 3600.0))
        wait_sec = max(0.0, min(float(wait_ms) / 1000.0, 30.0))
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)
        t0 = time.perf_counter()
        deadline = time.monotonic() + wait_sec
        contended_with: str | None = None

        while True:
            now = time.time()
            expires_at = now + ttl
            conflict: dict[str, Any] | None = None

            with self._lock:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("DELETE FROM leases WHERE expires_at <= ?", (now,))
                    row = conn.execute(
                        "SELECT owner, acquired_at, expires_at, metadata FROM leases WHERE resource = ?",
                        (res,),
                    ).fetchone()
                    if row is None or row[0] == own:
                        renewed = row is not None
                        acq = row[1] if renewed else now
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO leases (resource, owner, acquired_at, expires_at, metadata)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (res, own, acq, expires_at, meta_json),
                        )
                        conn.execute("COMMIT")
                        waited_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                        out: dict[str, Any] = {
                            "ok": True,
                            "resource": res,
                            "owner": own,
                            "renewed": renewed,
                            "ttl_s": round(ttl, 2),
                            "acquired_at": acq,
                            "expires_at": expires_at,
                            "expires_in_s": round(ttl, 2),
                            "waited_ms": waited_ms,
                        }
                        if contended_with is not None:
                            out["contended_with"] = contended_with
                        return out
                    else:
                        conn.execute("ROLLBACK")
                        contended_with = str(row[0])
                        holder_meta: dict[str, Any] = {}
                        try:
                            holder_meta = json.loads(row[3]) if row[3] else {}
                        except Exception:
                            holder_meta = {}
                        conflict = {
                            "ok": False,
                            "reason": "resource_locked",
                            "resource": res,
                            "requested_by": own,
                            "held_by": row[0],
                            "expires_at": row[2],
                            "expires_in_s": round(max(0.0, row[2] - now), 2),
                            "waited_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "holder_metadata": holder_meta,
                        }
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise
                finally:
                    conn.close()

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if conflict is not None:
                    conflict["waited_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
                return conflict or {
                    "ok": False,
                    "reason": "resource_locked",
                    "resource": res,
                    "waited_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                }
            time.sleep(min(0.05, remaining))

    def renew(
        self,
        resource: str,
        owner: str = "default",
        ttl_s: float = 60.0,
    ) -> dict[str, Any]:
        """Extend an active lease only if currently owned by ``owner``."""
        res = normalize_resource_name(resource)
        if not res:
            return {"ok": False, "reason": "invalid_resource"}
        own = (owner or "default").strip() or "default"
        ttl = max(1.0, min(float(ttl_s), 3600.0))
        now = time.time()
        expires_at = now + ttl

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM leases WHERE expires_at <= ?", (now,))
                row = conn.execute(
                    "SELECT owner, acquired_at FROM leases WHERE resource = ?",
                    (res,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return {"ok": False, "reason": "not_found", "resource": res}
                if row[0] != own:
                    conn.execute("ROLLBACK")
                    return {
                        "ok": False,
                        "reason": "held_by_other",
                        "resource": res,
                        "held_by": row[0],
                    }
                conn.execute(
                    "UPDATE leases SET expires_at = ? WHERE resource = ? AND owner = ?",
                    (expires_at, res, own),
                )
                conn.execute("COMMIT")
                return {
                    "ok": True,
                    "resource": res,
                    "owner": own,
                    "ttl_s": round(ttl, 2),
                    "expires_at": expires_at,
                    "expires_in_s": round(ttl, 2),
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def release(
        self,
        resource: str,
        owner: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Release a resource lease (only if owned by ``owner``, unless ``force=True``)."""
        res = normalize_resource_name(resource)
        if not res:
            return {"ok": False, "reason": "invalid_resource"}
        now = time.time()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM leases WHERE expires_at <= ?", (now,))
                row = conn.execute(
                    "SELECT owner FROM leases WHERE resource = ?",
                    (res,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return {"ok": True, "resource": res, "released": False, "note": "not_held"}
                if not force and owner is not None and row[0] != owner:
                    conn.execute("ROLLBACK")
                    return {
                        "ok": False,
                        "reason": "held_by_other",
                        "resource": res,
                        "held_by": row[0],
                    }
                conn.execute("DELETE FROM leases WHERE resource = ?", (res,))
                conn.execute("COMMIT")
                return {
                    "ok": True,
                    "resource": res,
                    "released": True,
                    "previous_owner": row[0],
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def release_owner(self, owner: str) -> int:
        """Release all active leases belonging to ``owner``."""
        own = (owner or "").strip()
        if not own:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute("DELETE FROM leases WHERE owner = ?", (own,))
                conn.execute("COMMIT")
                return int(cur.rowcount or 0)
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def list_leases(self) -> list[dict[str, Any]]:
        """Prune expired leases and return all currently active leases."""
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM leases WHERE expires_at <= ?", (now,))
                rows = conn.execute(
                    "SELECT resource, owner, acquired_at, expires_at, metadata "
                    "FROM leases ORDER BY acquired_at ASC"
                ).fetchall()
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

        out: list[dict[str, Any]] = []
        for res, own, acq, exp, meta_s in rows:
            try:
                meta = json.loads(meta_s) if meta_s else {}
            except Exception:
                meta = {}
            out.append(
                {
                    "resource": res,
                    "owner": own,
                    "acquired_at": acq,
                    "expires_at": exp,
                    "expires_in_s": round(max(0.0, exp - now), 2),
                    "metadata": meta,
                }
            )
        return out


class TaskLedger:
    """Persistent per-task audit & proof ledger (JSON + standalone HTML report)."""

    def __init__(self, runs_dir: Path | str | None = None) -> None:
        if runs_dir is None:
            self._runs_dir = resolve_data_dir() / "runs"
        else:
            self._runs_dir = Path(runs_dir)
        self._runs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._active_by_agent: dict[str, str] = {}

    @property
    def runs_dir(self) -> Path:
        return self._runs_dir

    def _json_path(self, task_id: str) -> Path:
        return self._runs_dir / f"{_safe_id(task_id, 'task')}.json"

    def _html_path(self, task_id: str) -> Path:
        return self._runs_dir / f"{_safe_id(task_id, 'task')}.html"

    def _read_unlocked(self, task_id: str) -> dict[str, Any] | None:
        path = self._json_path(task_id)
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _write_unlocked(self, record: dict[str, Any]) -> Path:
        path = self._json_path(record["task_id"])
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        return path

    def active_task_id(self, agent_id: str = "default") -> str | None:
        with self._lock:
            return self._active_by_agent.get((agent_id or "default").strip() or "default")

    def start_task(
        self,
        goal: str,
        agent_id: str = "default",
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a new tracked task record and bind it as active for ``agent_id``."""
        agent = (agent_id or "default").strip() or "default"
        now = time.time()
        stamp = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
        tid = _safe_id(task_id, "task") if task_id else f"task_{stamp}_{uuid.uuid4().hex[:6]}"

        record: dict[str, Any] = {
            "task_id": tid,
            "agent_id": agent,
            "goal": (goal or "").strip() or "Untitled task",
            "status": "in_progress",
            "started_at": now,
            "started_iso": _utc_iso(now),
            "finished_at": None,
            "finished_iso": None,
            "duration_s": None,
            "summary": "",
            "verification": [],
            "files_touched": [],
            "resources_used": [],
            "lock_events": [],
            "cost_usd": None,
            "tokens": None,
            "metadata": metadata or {},
            "steps": [],
        }

        with self._lock:
            json_path = self._write_unlocked(record)
            self._active_by_agent[agent] = tid

        return {
            "ok": True,
            "task_id": tid,
            "agent_id": agent,
            "goal": record["goal"],
            "status": record["status"],
            "json_path": str(json_path),
        }

    def log_step(
        self,
        task_id: str,
        tool: str,
        summary: str,
        ok: bool = True,
        elapsed_ms: float = 0.0,
        target: str | None = None,
        files_touched: list[str] | None = None,
        verification: str | None = None,
        resources: list[str] | None = None,
    ) -> dict[str, Any]:
        """Append a structured execution step to an existing task record."""
        now = time.time()
        with self._lock:
            record = self._read_unlocked(task_id)
            if record is None:
                return {"ok": False, "error": f"Task not found: {task_id}"}

            step = {
                "index": len(record["steps"]) + 1,
                "timestamp": now,
                "iso": _utc_iso(now),
                "tool": tool,
                "summary": (summary or "")[:400],
                "ok": bool(ok),
                "elapsed_ms": round(float(elapsed_ms), 1),
            }
            if target:
                step["target"] = str(target)[:200]
            record["steps"].append(step)

            if files_touched:
                existing_files = set(record["files_touched"])
                for f in files_touched:
                    fs = str(f).strip()
                    if fs and fs not in existing_files:
                        record["files_touched"].append(fs)
                        existing_files.add(fs)

            if resources:
                existing_res = set(record["resources_used"])
                for r in resources:
                    rs = str(r).strip()
                    if rs and rs not in existing_res:
                        record["resources_used"].append(rs)
                        existing_res.add(rs)

            if verification and str(verification).strip():
                record["verification"].append(
                    {
                        "iso": _utc_iso(now),
                        "check": str(verification).strip(),
                        "passed": bool(ok),
                    }
                )

            self._write_unlocked(record)
            return {
                "ok": True,
                "task_id": record["task_id"],
                "step_index": step["index"],
                "total_steps": len(record["steps"]),
            }

    def log_for_agent(
        self,
        agent_id: str,
        tool: str,
        summary: str,
        ok: bool = True,
        elapsed_ms: float = 0.0,
        target: str | None = None,
        files_touched: list[str] | None = None,
        verification: str | None = None,
        resources: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Auto-log a step if ``agent_id`` currently has an active task."""
        tid = self.active_task_id(agent_id)
        if not tid:
            return None
        return self.log_step(
            task_id=tid,
            tool=tool,
            summary=summary,
            ok=ok,
            elapsed_ms=elapsed_ms,
            target=target,
            files_touched=files_touched,
            verification=verification,
            resources=resources,
        )

    def log_lock_event(
        self,
        task_id: str,
        resource: str,
        outcome: str,
        held_by: str | None = None,
        waited_ms: float = 0.0,
        detail: str = "",
    ) -> dict[str, Any]:
        """Record a resource-lease contention event (bounced or waited) onto a task record."""
        now = time.time()
        with self._lock:
            record = self._read_unlocked(task_id)
            if record is None:
                return {"ok": False, "error": f"Task not found: {task_id}"}
            events = record.setdefault("lock_events", [])
            ev = {
                "index": len(events) + 1,
                "timestamp": now,
                "iso": _utc_iso(now),
                "resource": str(resource),
                "outcome": str(outcome),
                "held_by": held_by,
                "waited_ms": round(float(waited_ms), 1),
                "detail": (detail or "")[:300],
            }
            events.append(ev)
            if resource and resource not in record["resources_used"]:
                record["resources_used"].append(resource)
            step_summary = (
                detail
                if detail
                else f"lease {outcome} on {resource}"
                + (f" (held by {held_by})" if held_by else "")
                + (f" after {ev['waited_ms']} ms" if ev["waited_ms"] > 0 else "")
            )
            record["steps"].append(
                {
                    "index": len(record["steps"]) + 1,
                    "timestamp": now,
                    "iso": _utc_iso(now),
                    "tool": "resource_lock",
                    "summary": step_summary[:400],
                    "ok": outcome != "bounced",
                    "elapsed_ms": ev["waited_ms"],
                    "target": str(resource)[:200],
                }
            )
            self._write_unlocked(record)
            return {
                "ok": True,
                "task_id": record["task_id"],
                "lock_event_index": ev["index"],
                "total_lock_events": len(events),
            }

    def log_lock_event_for_agent(
        self,
        agent_id: str,
        resource: str,
        outcome: str,
        held_by: str | None = None,
        waited_ms: float = 0.0,
        detail: str = "",
    ) -> dict[str, Any] | None:
        """Auto-log a resource-lease contention event if ``agent_id`` has an active task."""
        tid = self.active_task_id(agent_id)
        if not tid:
            return None
        return self.log_lock_event(
            task_id=tid,
            resource=resource,
            outcome=outcome,
            held_by=held_by,
            waited_ms=waited_ms,
            detail=detail,
        )

    def finish_task(
        self,
        task_id: str,
        status: str = "completed",
        verification: str | list[str] | None = None,
        summary: str | None = None,
        files_touched: list[str] | None = None,
        cost_usd: float | None = None,
        tokens: dict[str, Any] | int | None = None,
        export_html: bool = True,
    ) -> dict[str, Any]:
        """Finalize a task record, compute duration, and optionally emit HTML proof."""
        now = time.time()
        valid_status = (status or "completed").strip().lower()
        if valid_status not in ("completed", "failed", "cancelled", "partial"):
            valid_status = "completed"

        with self._lock:
            record = self._read_unlocked(task_id)
            if record is None:
                return {"ok": False, "error": f"Task not found: {task_id}"}

            record["status"] = valid_status
            record["finished_at"] = now
            record["finished_iso"] = _utc_iso(now)
            record["duration_s"] = round(max(0.0, now - float(record.get("started_at", now))), 2)
            if summary is not None:
                record["summary"] = str(summary).strip()
            if cost_usd is not None:
                record["cost_usd"] = round(float(cost_usd), 6)
            if tokens is not None:
                record["tokens"] = tokens

            if files_touched:
                existing_files = set(record["files_touched"])
                for f in files_touched:
                    fs = str(f).strip()
                    if fs and fs not in existing_files:
                        record["files_touched"].append(fs)
                        existing_files.add(fs)

            if verification is not None:
                items = [verification] if isinstance(verification, str) else list(verification)
                for item in items:
                    text = str(item).strip()
                    if text:
                        record["verification"].append(
                            {
                                "iso": _utc_iso(now),
                                "check": text,
                                "passed": valid_status == "completed",
                            }
                        )

            json_path = self._write_unlocked(record)

            # Unbind active pointer if it still points to this task
            agent = record.get("agent_id", "default")
            if self._active_by_agent.get(agent) == record["task_id"]:
                self._active_by_agent.pop(agent, None)

        html_path: str | None = None
        if export_html:
            html_path = self.export_html(record["task_id"])

        return {
            "ok": True,
            "task_id": record["task_id"],
            "agent_id": record["agent_id"],
            "status": record["status"],
            "duration_s": record["duration_s"],
            "total_steps": len(record["steps"]),
            "files_touched": record["files_touched"],
            "verification_count": len(record["verification"]),
            "cost_usd": record["cost_usd"],
            "tokens": record["tokens"],
            "json_path": str(json_path),
            "html_path": html_path,
        }

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._read_unlocked(task_id)

    def list_tasks(
        self,
        limit: int = 20,
        agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List recent task records sorted newest-first."""
        cap = max(1, min(int(limit), 200))
        items: list[dict[str, Any]] = []
        with self._lock:
            files = sorted(
                self._runs_dir.glob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for p in files:
                try:
                    rec = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if agent_id and rec.get("agent_id") != agent_id:
                    continue
                items.append(
                    {
                        "task_id": rec.get("task_id"),
                        "agent_id": rec.get("agent_id"),
                        "goal": rec.get("goal"),
                        "status": rec.get("status"),
                        "started_iso": rec.get("started_iso"),
                        "finished_iso": rec.get("finished_iso"),
                        "duration_s": rec.get("duration_s"),
                        "steps": len(rec.get("steps", [])),
                        "files_touched": len(rec.get("files_touched", [])),
                        "verifications": len(rec.get("verification", [])),
                        "cost_usd": rec.get("cost_usd"),
                        "json_path": str(p),
                        "html_path": str(self._html_path(rec["task_id"]))
                        if self._html_path(rec["task_id"]).is_file()
                        else None,
                    }
                )
                if len(items) >= cap:
                    break
        return items

    def export_html(self, task_id: str) -> str:
        """Render a self-contained dark Liquid-Glass HTML proof report for ``task_id``."""
        with self._lock:
            rec = self._read_unlocked(task_id)
            if rec is None:
                raise FileNotFoundError(f"Task not found: {task_id}")
            html_out = _render_task_html(rec)
            out_path = self._html_path(rec["task_id"])
            tmp = out_path.with_suffix(".html.tmp")
            tmp.write_text(html_out, encoding="utf-8")
            os.replace(tmp, out_path)
            return str(out_path)


def _render_task_html(rec: dict[str, Any]) -> str:
    """Build a standalone, zero-external-asset HTML audit report."""
    esc = html.escape
    status = str(rec.get("status", "in_progress")).lower()
    status_color = {
        "completed": "#34d399",
        "in_progress": "#38bdf8",
        "partial": "#fbbf24",
        "failed": "#f87171",
        "cancelled": "#94a3b8",
    }.get(status, "#38bdf8")

    duration = rec.get("duration_s")
    duration_str = f"{duration:.2f}s" if isinstance(duration, (int, float)) else "running"

    cost = rec.get("cost_usd")
    tokens = rec.get("tokens")
    cost_parts: list[str] = []
    if isinstance(cost, (int, float)):
        cost_parts.append(f"${cost:.4f}")
    if isinstance(tokens, dict) and tokens:
        cost_parts.append(", ".join(f"{esc(str(k))}: {esc(str(v))}" for k, v in tokens.items()))
    elif tokens is not None:
        cost_parts.append(esc(str(tokens)))
    cost_meta_box = (
        f'<div class="meta-box"><div class="meta-k">Cost / Tokens</div><div class="meta-v">{" · ".join(cost_parts)}</div></div>'
        if cost_parts
        else ""
    )

    files_list = rec.get("files_touched") or []
    files_section = (
        '<section class="card"><h2>Files Touched</h2><div class="pills">'
        + "".join(f'<span class="pill">{esc(f)}</span>' for f in files_list)
        + "</div></section>"
        if files_list
        else ""
    )

    res_list = rec.get("resources_used") or []
    res_section = (
        '<section class="card"><h2>Shared Resources Used</h2><div class="pills">'
        + "".join(f'<span class="pill">{esc(r)}</span>' for r in res_list)
        + "</div></section>"
        if res_list
        else ""
    )

    ver_items = []
    for v in rec.get("verification") or []:
        if isinstance(v, dict):
            icon = "✓" if v.get("passed", True) else "✕"
            cls = "ok" if v.get("passed", True) else "fail"
            ver_items.append(
                f'<li class="{cls}"><span class="badge">{icon}</span> '
                f'<span>{esc(str(v.get("check", "")))}</span> '
                f'<span class="ts">{esc(str(v.get("iso", "")))}</span></li>'
            )
        else:
            ver_items.append(f'<li class="ok"><span class="badge">✓</span> {esc(str(v))}</li>')
    ver_section = (
        f'<section class="card"><h2>Verification &amp; Proof</h2><ul class="verify-list">{"".join(ver_items)}</ul></section>'
        if ver_items
        else ""
    )

    step_rows = []
    for s in rec.get("steps", []):
        ok_cls = "ok" if s.get("ok", True) else "fail"
        ok_txt = "OK" if s.get("ok", True) else "ERR"
        target_part = f' <span class="target">{esc(str(s["target"]))}</span>' if s.get("target") else ""
        step_rows.append(
            "<tr>"
            f'<td class="num">{int(s.get("index", 0))}</td>'
            f'<td class="ts">{esc(str(s.get("iso", "")))}</td>'
            f'<td class="tool"><code>{esc(str(s.get("tool", "")))}</code></td>'
            f'<td>{esc(str(s.get("summary", "")))}{target_part}</td>'
            f'<td class="ms">{float(s.get("elapsed_ms", 0.0)):.1f} ms</td>'
            f'<td><span class="st {ok_cls}">{ok_txt}</span></td>'
            "</tr>"
        )
    steps_body = (
        "".join(step_rows)
        or '<tr><td colspan="6" class="muted">No steps logged yet.</td></tr>'
    )

    lock_events = rec.get("lock_events") or []
    lock_rows = []
    for ev in lock_events:
        out_s = str(ev.get("outcome", "bounced")).lower()
        ev_cls = "fail" if out_s == "bounced" else "ok"
        lock_rows.append(
            "<tr>"
            f'<td class="ts">{esc(str(ev.get("iso", "")))}</td>'
            f'<td><code>{esc(str(ev.get("resource", "")))}</code></td>'
            f'<td><span class="st {ev_cls}">{esc(out_s.upper())}</span></td>'
            f'<td>{esc(str(ev.get("held_by") or "—"))}</td>'
            f'<td class="ms">{float(ev.get("waited_ms", 0.0)):.1f} ms</td>'
            f'<td>{esc(str(ev.get("detail", "")))}</td>'
            "</tr>"
        )
    lock_section = (
        '<section class="card"><h2>Lease Contention &amp; Waits</h2>'
        "<table><thead><tr><th>UTC</th><th>Resource</th><th>Outcome</th><th>Held By</th><th>Wait</th><th>Detail</th></tr></thead>"
        f"<tbody>{''.join(lock_rows)}</tbody></table></section>"
        if lock_rows
        else ""
    )

    summary_block = (
        f'<section class="card"><h2>Outcome Summary</h2><p>{esc(str(rec["summary"]))}</p></section>'
        if rec.get("summary")
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>PrismDesk Task Audit — {esc(str(rec.get("task_id", "")))}</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #080d16;
    --glass: rgba(19, 28, 43, 0.84);
    --border: rgba(148, 163, 184, 0.22);
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --ok: #34d399;
    --fail: #f87171;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 32px 24px;
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
    background: radial-gradient(circle at 18% 0%, #12233d 0%, var(--bg) 55%);
    color: var(--text);
    line-height: 1.5;
  }}
  .wrap {{ max-width: 1020px; margin: 0 auto; }}
  header {{
    background: var(--glass);
    border: 1px solid var(--border);
    border-radius: 18px;
    padding: 22px 26px;
    margin-bottom: 18px;
    box-shadow: 0 18px 48px rgba(0, 0, 0, 0.45);
  }}
  .top-row {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }}
  .brand {{ font-size: 12px; letter-spacing: 0.14em; text-transform: uppercase; color: var(--accent); font-weight: 700; }}
  .status-pill {{
    font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em;
    padding: 4px 12px; border-radius: 999px;
    color: {status_color}; border: 1px solid {status_color}; background: rgba(15, 23, 42, 0.7);
  }}
  h1 {{ margin: 10px 0 8px; font-size: 22px; font-weight: 650; }}
  .meta-grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 10px; margin-top: 16px;
  }}
  .meta-box {{
    background: rgba(10, 16, 28, 0.65); border: 1px solid var(--border);
    border-radius: 12px; padding: 10px 12px;
  }}
  .meta-k {{ font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.06em; }}
  .meta-v {{ font-size: 14px; font-weight: 600; margin-top: 2px; word-break: break-word; }}
  .card {{
    background: var(--glass); border: 1px solid var(--border);
    border-radius: 16px; padding: 18px 22px; margin-bottom: 16px;
  }}
  h2 {{ margin: 0 0 12px; font-size: 14px; text-transform: uppercase; letter-spacing: 0.08em; color: var(--accent); }}
  .pills {{ display: flex; flex-wrap: wrap; gap: 8px; }}
  .pill {{
    background: rgba(56, 189, 248, 0.12); border: 1px solid rgba(56, 189, 248, 0.35);
    color: #bae6fd; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-family: Consolas, monospace;
  }}
  .muted {{ color: var(--muted); font-size: 13px; }}
  .verify-list {{ list-style: none; padding: 0; margin: 0; display: grid; gap: 8px; }}
  .verify-list li {{ display: flex; align-items: center; gap: 10px; font-size: 13.5px; }}
  .verify-list li.ok .badge {{ color: var(--ok); font-weight: 700; }}
  .verify-list li.fail .badge {{ color: var(--fail); font-weight: 700; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 9px 10px; border-bottom: 1px solid rgba(148, 163, 184, 0.14); vertical-align: top; }}
  th {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.07em; color: var(--muted); }}
  td.num {{ color: var(--muted); width: 38px; }}
  td.ts, span.ts {{ color: var(--muted); font-family: Consolas, monospace; font-size: 11.5px; white-space: nowrap; }}
  td.ms {{ color: var(--muted); font-family: Consolas, monospace; font-size: 12px; white-space: nowrap; }}
  code {{ background: rgba(15, 23, 42, 0.8); padding: 2px 6px; border-radius: 6px; color: #7dd3fc; font-size: 12px; }}
  .target {{ display: inline-block; margin-left: 6px; font-size: 11.5px; color: #cbd5e1; background: rgba(148,163,184,0.14); padding: 1px 6px; border-radius: 6px; }}
  .st {{ font-size: 11px; font-weight: 700; padding: 2px 7px; border-radius: 999px; }}
  .st.ok {{ color: var(--ok); background: rgba(52, 211, 153, 0.14); }}
  .st.fail {{ color: var(--fail); background: rgba(248, 113, 113, 0.14); }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="top-row">
      <span class="brand">PrismDesk v0.2 · Task Audit Record</span>
      <span class="status-pill">{esc(status)}</span>
    </div>
    <h1>{esc(str(rec.get("goal", "")))}</h1>
    <div class="meta-grid">
      <div class="meta-box"><div class="meta-k">Task ID</div><div class="meta-v">{esc(str(rec.get("task_id", "")))}</div></div>
      <div class="meta-box"><div class="meta-k">Agent</div><div class="meta-v">{esc(str(rec.get("agent_id", "default")))}</div></div>
      <div class="meta-box"><div class="meta-k">Started</div><div class="meta-v">{esc(str(rec.get("started_iso", "")))}</div></div>
      <div class="meta-box"><div class="meta-k">Duration</div><div class="meta-v">{esc(duration_str)}</div></div>
      <div class="meta-box"><div class="meta-k">Steps</div><div class="meta-v">{len(rec.get("steps", []))}</div></div>
      {cost_meta_box}
    </div>
  </header>
  {summary_block}
  {ver_section}
  {files_section}
  {res_section}
  {lock_section}
  <section class="card">
    <h2>Step Timeline</h2>
    <table>
      <thead><tr><th>#</th><th>UTC</th><th>Tool</th><th>Action</th><th>Time</th><th>State</th></tr></thead>
      <tbody>{steps_body}</tbody>
    </table>
  </section>
</div>
</body>
</html>
"""
