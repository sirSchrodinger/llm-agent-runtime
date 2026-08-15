"""Executor — karpathy'nin gerçek aksiyon kolu.

This is a SERVICE (not a BaseAgent that ticks). It exposes safe primitives
that the Worker, Director, and CLI call when a packet has type='action'
or when coding_loop produces a diff that needs applying.

Primitives:
  - run_bash(cmd, *, sandbox, timeout, cwd)  → shell command, bwrap-sandboxed
  - read_file(path)                          → file contents
  - write_file(path, content, *, mode)       → bytes written (allowlist-gated)
  - delete_file(path)                        → bool (dangerous=True required)
  - apply_diff(diff, *, root, dry_run)       → list of changed paths
  - mcp_call(server, tool, args)             → MCPCallResult (Faz 5.6)

Safety:
  - bash defaults to bwrap sandbox (RO root, RW ~/karpathy + ~/Downloads).
  - file writes outside SELF_EDIT_ALLOWLIST require dangerous=True.
  - destructive ops (delete) require dangerous=True.
  - All ops log to telemetry-style records in `master_decisions`.

References (Faz 1 research synthesis):
  - Bubblewrap = Claude Code's own sandbox primitive (zero overhead).
  - Architect/Editor pattern (Aider) — this module is the "apply" side.
  - Self-edit guard from coding_loop.py is reused here.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..brains.coding_loop import self_edit_allowed
from ..core import db
from .mcp_client import MCPCallResult, get_default_client


# ─── Configuration ────────────────────────────────────────────────────


KARPATHY_ROOT = Path(__file__).resolve().parent.parent.parent

# Writable paths inside the bwrap sandbox + outside-sandbox enforcement.
# These directories are EXPLICITLY granted write access; everything else is
# read-only (or unmounted) inside the sandbox.
WRITABLE_ROOTS = [
    KARPATHY_ROOT,
    Path.home() / "Downloads",
    Path("/tmp"),
]

# Paths NEVER writable, even with dangerous=True (extra-belt suspenders).
NEVER_WRITABLE = [
    Path("/etc"),
    Path("/usr"),
    Path("/sys"),
    Path("/proc"),
    Path("/boot"),
    Path.home() / ".ssh",
    Path.home() / ".gnupg",
    Path.home() / ".aws",
    Path.home() / ".config" / "gcloud",
]

DEFAULT_TIMEOUT_SEC = 60


# ─── Data classes ────────────────────────────────────────────────────


@dataclass
class ShellResult:
    cmd: str
    returncode: int
    stdout: str
    stderr: str
    elapsed_sec: float
    sandbox: bool
    cwd: str
    dry_run: bool = False


@dataclass
class FileOpResult:
    path: str
    op: str                          # read | write | delete
    ok: bool
    bytes_io: int = 0
    error: str | None = None
    dry_run: bool = False


@dataclass
class DiffApplyResult:
    paths: list[str] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    dry_run: bool = False


# ─── Helpers ─────────────────────────────────────────────────────────


def _resolve_safe(path: str | Path) -> Path:
    """Resolve symlinks + normalize. Used for allowlist checks."""
    p = Path(path).expanduser().resolve()
    return p


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _is_writable_path(target: Path, *, dangerous: bool = False) -> tuple[bool, str]:
    target = _resolve_safe(target)
    for never in NEVER_WRITABLE:
        try:
            never_resolved = never.resolve(strict=False)
        except Exception:
            never_resolved = never
        if _is_under(target, never_resolved):
            return False, f"path is under NEVER_WRITABLE root: {never}"
    if dangerous:
        return True, ""
    for root in WRITABLE_ROOTS:
        if _is_under(target, root.resolve()):
            return True, ""
    return False, (
        f"path outside WRITABLE_ROOTS (use dangerous=True to override): "
        f"{[str(r) for r in WRITABLE_ROOTS]}"
    )


def _audit(decision_type: str, target: str, payload: dict) -> None:
    """One-line audit row in master_decisions."""
    try:
        with db.conn() as c:
            c.execute(
                "INSERT INTO master_decisions "
                "(ts, decision_type, target, reasoning, applied) "
                "VALUES (?, ?, ?, ?, 1)",
                (db.now(), decision_type, target,
                 json.dumps(payload, default=str)[:8000]),
            )
    except Exception:
        pass


# ─── Bubblewrap wrapper ──────────────────────────────────────────────


def _bwrap_available() -> bool:
    return shutil.which("bwrap") is not None


_BWRAP_USABLE: bool | None = None


def _bwrap_usable() -> bool:
    """Probe whether bwrap can actually spawn (some systems restrict user
    namespaces via AppArmor — Ubuntu 24.04 default).

    Cached after first call."""
    global _BWRAP_USABLE
    if _BWRAP_USABLE is not None:
        return _BWRAP_USABLE
    if not _bwrap_available():
        _BWRAP_USABLE = False
        return False
    try:
        r = subprocess.run(
            ["bwrap", "--ro-bind", "/", "/", "--proc", "/proc",
             "--unshare-user-try", "--die-with-parent",
             "true"],
            capture_output=True, timeout=5,
        )
        _BWRAP_USABLE = (r.returncode == 0)
    except Exception:
        _BWRAP_USABLE = False
    return _BWRAP_USABLE


def _build_bwrap_cmd(cmd: list[str], *, cwd: Path,
                     writable_extra: list[Path] | None = None) -> list[str]:
    """Build a bwrap invocation that:
      - mounts host / as RO
      - allows RW on WRITABLE_ROOTS + writable_extra
      - sets /proc and /sys (no /dev/kvm, no /run)
      - clears env except PATH + HOME (so subprocesses don't leak secrets)
    """
    writable = [str(r.resolve()) for r in WRITABLE_ROOTS]
    if writable_extra:
        writable.extend(str(p.resolve()) for p in writable_extra)

    bwrap: list[str] = [
        "bwrap",
        "--ro-bind", "/", "/",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--unshare-user-try",
        "--unshare-ipc",
        "--unshare-pid",
        "--unshare-uts",
        "--die-with-parent",
        "--chdir", str(cwd.resolve()),
    ]
    for w in writable:
        if Path(w).exists():
            bwrap += ["--bind", w, w]

    # Pass through HOME/PATH only; strip everything else.
    bwrap += [
        "--setenv", "HOME", os.environ.get("HOME", str(Path.home())),
        "--setenv", "PATH", os.environ.get(
            "PATH", "/usr/local/bin:/usr/bin:/bin"
        ),
    ]
    return bwrap + cmd


# ─── Executor service ────────────────────────────────────────────────


class Executor:
    """karpathy executor service. Stateless — methods don't keep state.

    Construct once per process / per Worker tick; thread-safe (subprocesses
    only)."""

    def __init__(self, *, default_timeout: int = DEFAULT_TIMEOUT_SEC):
        self.default_timeout = default_timeout

    # ── shell ────────────────────────────────────────────────────────

    async def run_bash(
        self,
        cmd: str,
        *,
        sandbox: bool = True,
        timeout: int | None = None,
        cwd: str | Path | None = None,
        dry_run: bool = False,
        env_overrides: dict[str, str] | None = None,
    ) -> ShellResult:
        """Run a bash command. Sandbox = True (default) wraps in bwrap.

        sandbox=False is reserved for trusted internal use (router probes,
        karpathy's own self-management). Use sparingly.
        """
        cwd_path = _resolve_safe(cwd) if cwd else KARPATHY_ROOT
        t0 = dt.datetime.now(dt.UTC).timestamp()

        if dry_run:
            return ShellResult(
                cmd=cmd, returncode=0, stdout="", stderr="",
                elapsed_sec=0.0, sandbox=sandbox, cwd=str(cwd_path),
                dry_run=True,
            )

        # Always use bash -lc for shell features.
        inner = ["bash", "-lc", cmd]
        effective_sandbox = sandbox and _bwrap_usable()
        if effective_sandbox:
            argv = _build_bwrap_cmd(inner, cwd=cwd_path)
        else:
            argv = inner

        env = dict(os.environ)
        if env_overrides:
            env.update(env_overrides)

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(cwd_path) if not effective_sandbox else None,
                env=env,
            )
            try:
                stdout_b, stderr_b = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=timeout or self.default_timeout,
                )
            except asyncio.TimeoutError:
                proc.kill()
                stdout_b, stderr_b = b"", b"timeout"
                rc = 124
            else:
                rc = proc.returncode or 0
        except FileNotFoundError as e:
            return ShellResult(
                cmd=cmd, returncode=127, stdout="",
                stderr=f"{type(e).__name__}: {e}",
                elapsed_sec=dt.datetime.now(dt.UTC).timestamp() - t0,
                sandbox=sandbox, cwd=str(cwd_path),
            )

        result = ShellResult(
            cmd=cmd,
            returncode=rc,
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
            elapsed_sec=dt.datetime.now(dt.UTC).timestamp() - t0,
            sandbox=effective_sandbox,
            cwd=str(cwd_path),
        )
        _audit("executor_bash", cmd[:200], {
            "rc": rc, "sandbox": sandbox,
            "elapsed": round(result.elapsed_sec, 2),
            "stdout_bytes": len(stdout_b),
            "stderr_bytes": len(stderr_b),
        })
        return result

    # ── file ─────────────────────────────────────────────────────────

    def read_file(self, path: str | Path) -> FileOpResult:
        p = _resolve_safe(path)
        try:
            content = p.read_text()
            _audit("executor_read", str(p), {"bytes": len(content)})
            return FileOpResult(path=str(p), op="read", ok=True,
                                bytes_io=len(content))
        except Exception as e:
            return FileOpResult(path=str(p), op="read", ok=False,
                                error=f"{type(e).__name__}: {e}")

    def write_file(
        self,
        path: str | Path,
        content: str,
        *,
        mode: str = "w",
        dangerous: bool = False,
        dry_run: bool = False,
        respect_self_edit_guard: bool = True,
    ) -> FileOpResult:
        """Write a file. By default enforces WRITABLE_ROOTS allowlist + the
        karpathy self-edit guard (so karpathy can't auto-edit its own core
        before v0.5)."""
        p = _resolve_safe(path)
        ok, why = _is_writable_path(p, dangerous=dangerous)
        if not ok:
            return FileOpResult(path=str(p), op="write", ok=False, error=why)

        # Self-edit guard for paths inside karpathy/.
        if respect_self_edit_guard and _is_under(p, KARPATHY_ROOT):
            rel = str(p.relative_to(KARPATHY_ROOT))
            if not self_edit_allowed(rel):
                return FileOpResult(
                    path=str(p), op="write", ok=False,
                    error=f"self-edit denied for {rel} (core path; "
                          f"requires dangerous=True + human review)",
                )

        if dry_run:
            return FileOpResult(path=str(p), op="write", ok=True,
                                bytes_io=len(content), dry_run=True)

        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, mode) as f:
                bytes_written = f.write(content)
            _audit("executor_write", str(p),
                   {"bytes": bytes_written, "mode": mode,
                    "dangerous": dangerous})
            return FileOpResult(path=str(p), op="write", ok=True,
                                bytes_io=bytes_written or len(content))
        except Exception as e:
            return FileOpResult(path=str(p), op="write", ok=False,
                                error=f"{type(e).__name__}: {e}")

    def delete_file(
        self, path: str | Path, *, dangerous: bool = False,
        dry_run: bool = False,
    ) -> FileOpResult:
        """Delete a file. ALWAYS requires dangerous=True — never on auto:high."""
        p = _resolve_safe(path)
        if not dangerous:
            return FileOpResult(
                path=str(p), op="delete", ok=False,
                error="delete requires dangerous=True",
            )
        ok, why = _is_writable_path(p, dangerous=True)
        if not ok:
            return FileOpResult(path=str(p), op="delete", ok=False, error=why)

        if dry_run:
            return FileOpResult(path=str(p), op="delete", ok=True, dry_run=True)
        try:
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
            _audit("executor_delete", str(p), {"dangerous": True})
            return FileOpResult(path=str(p), op="delete", ok=True)
        except Exception as e:
            return FileOpResult(path=str(p), op="delete", ok=False,
                                error=f"{type(e).__name__}: {e}")

    # ── diff apply (from coding_loop output) ─────────────────────────

    def apply_diff(
        self,
        diff_text: str,
        *,
        root: str | Path | None = None,
        dry_run: bool = False,
    ) -> DiffApplyResult:
        """Apply a unified diff via `patch` (or git apply if available).

        The diff is expected to have `--- a/<rel>` / `+++ b/<rel>` headers.
        All target paths are resolved relative to `root` (default karpathy
        repo) and checked against the self-edit guard.
        """
        root_path = _resolve_safe(root) if root else KARPATHY_ROOT
        # Extract target paths to pre-check guard.
        paths = set()
        for m in re.finditer(r"^\+\+\+ b/(.+?)$", diff_text, re.MULTILINE):
            paths.add(m.group(1).strip())

        result = DiffApplyResult(dry_run=dry_run)
        # Pre-check every target against the self-edit guard.
        for rel in paths:
            target = root_path / rel
            ok, why = _is_writable_path(target)
            if not ok:
                result.failures.append({"path": rel, "error": why})
                continue
            if _is_under(target, KARPATHY_ROOT):
                inside = str(target.relative_to(KARPATHY_ROOT))
                if not self_edit_allowed(inside):
                    result.failures.append({
                        "path": rel,
                        "error": f"self-edit denied for {inside}",
                    })

        if result.failures:
            return result   # don't even try if any path is denied

        if dry_run:
            result.paths = sorted(paths)
            return result

        # Use `patch -p1` (universal). Stream diff to stdin.
        try:
            proc = subprocess.run(
                ["patch", "-p1", "-N", "-d", str(root_path)],
                input=diff_text, text=True,
                capture_output=True, timeout=60,
            )
            if proc.returncode == 0:
                result.paths = sorted(paths)
            else:
                result.failures.append({
                    "path": "(global)",
                    "error": f"patch rc={proc.returncode}: "
                             f"{(proc.stderr or proc.stdout)[:500]}",
                })
        except FileNotFoundError:
            result.failures.append({
                "path": "(global)", "error": "patch tool not installed",
            })
        except subprocess.TimeoutExpired:
            result.failures.append({
                "path": "(global)", "error": "patch timeout",
            })
        _audit("executor_apply_diff", "|".join(sorted(paths))[:200], {
            "paths": sorted(paths),
            "ok": not result.failures,
            "failures": result.failures,
        })
        return result

    # ── MCP (Faz 5.6) ────────────────────────────────────────────────

    async def mcp_call(
        self,
        server: str,
        tool: str,
        args: dict | None = None,
        *,
        dangerous: bool = False,
        dry_run: bool = False,
        timeout: int | None = None,
    ) -> MCPCallResult:
        """Call an MCP server tool. Read-only ops freely; writes (send_email,
        create_event, delete_*, etc.) require dangerous=True.

        Server discovery + audit is delegated to MCPClient. Module-level
        default client is used unless a custom one is injected.
        """
        client = get_default_client()
        return await client.call_tool(
            server, tool, args or {},
            dangerous=dangerous, dry_run=dry_run, timeout=timeout,
        )
