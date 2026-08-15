"""MCPClient — karpathy's Model Context Protocol (MCP) arm.

Faz 5.6: gives the Executor a `mcp_call(server, tool, args)` primitive so
worker packets can drive external MCP servers (Gmail / Drive / Calendar /
financial-datasets / any user-installed STDIO server) the same way the user's
Claude Code session does.

Design choices (Alperen — subscription-primary, full control):

  - **Transport**: both STDIO (`command` + `args`) and HTTP-streamable
    JSON-RPC. SSE is not implemented (deprecated by 2025-03-26 MCP spec in
    favor of streamable HTTP).
  - **Discovery**: read `~/.claude.json` mcpServers (top-level + per-project),
    fall back to `claude mcp list` parsing for OAuth-managed remote servers
    (Gmail/Drive/Calendar/Canva — these live in Claude's app-side state, not
    JSON). Cached in-memory after first call.
  - **Write protection**: every `call_tool` checks an internal allowlist —
    anything matching `WRITE_TOOL_PATTERNS` (send_email, create_event,
    create_file, …) requires `dangerous=True`. Read-only ops flow freely.
  - **Lazy connection**: STDIO subprocesses spawn only on first `call_tool` /
    `list_tools` for that server, and persist for the life of the client.
  - **Auth**: HTTP servers with no bearer token in config are marked
    `requires_oauth` (no auto-call possible from outside the Claude app —
    OAuth tokens are stored in Claude Code's keyring). Optional override via
    `MCP_<NAME>_TOKEN` env var.
  - **Audit**: every call writes a one-line `mcp_call` row to
    `master_decisions` (server, tool, ok, elapsed, secret-redacted args).

No external SDK (raw httpx + asyncio subprocess for STDIO) so karpathy does
not gain an `mcp` package dep.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ..core import db


# ─── Configuration ────────────────────────────────────────────────────


CLAUDE_JSON = Path.home() / ".claude.json"
MCP_NEEDS_AUTH_CACHE = Path.home() / ".claude" / "mcp-needs-auth-cache.json"

# Tool name patterns that are considered WRITE / DANGEROUS — must NOT run on
# auto:high without `dangerous=True`. Read-only ops (list/search/get/read)
# flow freely.
WRITE_TOOL_PATTERNS = (
    r"^send_",          # send_email, send_message
    r"^create_",        # create_event, create_file, create_draft (Gmail draft is borderline — keep guarded)
    r"^update_",
    r"^delete_",
    r"^remove_",
    r"^write_",
    r"^upload_",
    r"^copy_",          # drive copy_file — writes a new file
    r"^move_",
    r"^add_",
    r"^edit_",
    r"^modify_",
    r"^post_",
    r"^respond_to_",    # respond_to_event = calendar RSVP
    r"^label_",         # label_thread = mutates labels
    r"^unlabel_",
    r"^authenticate$",
    r"^complete_authentication$",
)
_WRITE_RE = [re.compile(p) for p in WRITE_TOOL_PATTERNS]

DEFAULT_TIMEOUT_SEC = 30


# ─── Data classes ────────────────────────────────────────────────────


@dataclass
class MCPServerConfig:
    name: str
    transport: str                       # "stdio" | "http"
    # STDIO:
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    # HTTP:
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    # Auth state:
    requires_oauth: bool = False         # Claude-managed remote OAuth
    # Source for audit:
    source: str = ""                     # "claude.json" | "claude_cli_list"


@dataclass
class MCPToolDef:
    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)


@dataclass
class MCPCallResult:
    server: str
    tool: str
    ok: bool
    result: dict[str, Any] | None = None
    error: str | None = None
    elapsed_sec: float = 0.0
    dry_run: bool = False


# ─── Helpers ─────────────────────────────────────────────────────────


def _is_write_tool(tool_name: str) -> bool:
    return any(rx.match(tool_name) for rx in _WRITE_RE)


_SECRET_KEYS = ("token", "secret", "password", "api_key", "authorization",
                "access_token", "refresh_token", "bearer")


def _redact(args: dict[str, Any]) -> dict[str, Any]:
    """Shallow-redact suspected-secret values for audit logging."""
    out = {}
    for k, v in args.items():
        if any(s in k.lower() for s in _SECRET_KEYS):
            out[k] = "<redacted>"
        elif isinstance(v, str) and len(v) > 500:
            out[k] = v[:200] + f"...<+{len(v)-200}b>"
        else:
            out[k] = v
    return out


def _audit(decision_type: str, target: str, payload: dict) -> None:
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


# ─── Discovery ───────────────────────────────────────────────────────


def discover_servers() -> dict[str, MCPServerConfig]:
    """Walk ~/.claude.json + parse `claude mcp list`. Return {name: config}.

    Sources:
      1. claude.json `mcpServers` (top-level + per-project).
      2. `claude mcp list` (catches OAuth-managed Claude.ai-side remote
         servers like Gmail/Drive/Calendar that aren't in JSON).

    Env override: `MCP_<NORMNAME>_TOKEN` injects Bearer auth on any HTTP
    server (norm = upper, non-alnum -> _).
    """
    servers: dict[str, MCPServerConfig] = {}

    # 1. claude.json — walk for any nested mcpServers dict.
    if CLAUDE_JSON.exists():
        try:
            data = json.loads(CLAUDE_JSON.read_text())
        except Exception:
            data = {}

        def visit(node: Any) -> None:
            if isinstance(node, dict):
                ms = node.get("mcpServers")
                if isinstance(ms, dict):
                    for name, cfg in ms.items():
                        if not isinstance(cfg, dict) or name in servers:
                            continue
                        servers[name] = _parse_json_server(name, cfg)
                for v in node.values():
                    visit(v)

        visit(data)

    # 2. `claude mcp list` — for OAuth-managed remote servers not in JSON.
    try:
        out = subprocess.run(
            ["claude", "mcp", "list"],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0:
            for line in out.stdout.splitlines():
                m = re.match(r"^(.+?):\s+(https?://\S+).*?-\s+(.+?)\s*$", line)
                if not m:
                    continue
                name, url, status = m.group(1).strip(), m.group(2), m.group(3)
                if name in servers:
                    continue
                needs_auth = "auth" in status.lower() or "needs" in status.lower()
                # If Claude lists it but it's not in JSON, it's a remote
                # server managed by Claude's own OAuth — not callable from
                # outside without token plumbing.
                servers[name] = MCPServerConfig(
                    name=name, transport="http", url=url,
                    requires_oauth=True,
                    source="claude_cli_list",
                )
                if needs_auth:
                    servers[name].requires_oauth = True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    # 3. Apply env-var token overrides.
    for name, cfg in servers.items():
        norm = re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")
        tok = os.environ.get(f"MCP_{norm}_TOKEN")
        if tok and cfg.transport == "http":
            cfg.headers["Authorization"] = f"Bearer {tok}"
            cfg.requires_oauth = False    # token now provided

    return servers


def _parse_json_server(name: str, cfg: dict) -> MCPServerConfig:
    """Translate a claude.json mcpServers entry into MCPServerConfig."""
    ttype = (cfg.get("type") or "").lower()
    if ttype in ("http", "streamable-http") or cfg.get("url"):
        return MCPServerConfig(
            name=name, transport="http",
            url=cfg.get("url"),
            headers=dict(cfg.get("headers") or {}),
            requires_oauth=not bool(cfg.get("headers", {}).get("Authorization")
                                    or cfg.get("token")),
            source="claude.json",
        )
    # STDIO default.
    return MCPServerConfig(
        name=name, transport="stdio",
        command=cfg.get("command"),
        args=list(cfg.get("args") or []),
        env=dict(cfg.get("env") or {}),
        source="claude.json",
    )


# ─── Client ─────────────────────────────────────────────────────────


class MCPClient:
    """Thin MCP JSON-RPC client. Speaks STDIO + streamable HTTP.

    One MCPClient per process is fine — connections are cached lazily, keyed
    by server name. Re-uses the same subprocess / httpx.AsyncClient across
    calls.
    """

    def __init__(self, *, default_timeout: int = DEFAULT_TIMEOUT_SEC):
        self.default_timeout = default_timeout
        self._servers: dict[str, MCPServerConfig] | None = None
        self._stdio_procs: dict[str, asyncio.subprocess.Process] = {}
        self._http_clients: dict[str, httpx.AsyncClient] = {}
        self._tools_cache: dict[str, list[MCPToolDef]] = {}
        self._initialized: set[str] = set()
        self._req_id = 0
        self._stdio_locks: dict[str, asyncio.Lock] = {}

    # ── public API ───────────────────────────────────────────────────

    def servers(self) -> dict[str, MCPServerConfig]:
        if self._servers is None:
            self._servers = discover_servers()
        return self._servers

    async def list_tools(self, server: str) -> list[MCPToolDef]:
        """List tools exposed by `server`. Cached after first call."""
        if server in self._tools_cache:
            return self._tools_cache[server]
        cfg = self._get_cfg(server)
        await self._ensure_initialized(cfg)
        resp = await self._rpc(cfg, "tools/list", {})
        tools = []
        for t in (resp.get("result") or {}).get("tools", []):
            tools.append(MCPToolDef(
                name=t["name"],
                description=t.get("description", ""),
                input_schema=t.get("inputSchema") or {},
            ))
        self._tools_cache[server] = tools
        return tools

    async def call_tool(
        self,
        server: str,
        tool: str,
        args: dict[str, Any] | None = None,
        *,
        dangerous: bool = False,
        dry_run: bool = False,
        timeout: int | None = None,
    ) -> MCPCallResult:
        """Call `server.tool(**args)`. Read-only ops flow freely; writes
        require `dangerous=True`."""
        args = args or {}
        t0 = dt.datetime.now(dt.UTC).timestamp()

        # Write-protection gate (audited as gate-reject).
        if _is_write_tool(tool) and not dangerous:
            out = MCPCallResult(
                server=server, tool=tool, ok=False,
                error=f"tool `{tool}` matches WRITE_TOOL_PATTERNS — "
                      f"call again with dangerous=True to confirm",
            )
            _audit("mcp_call", f"{server}.{tool}", {
                "ok": False, "gate": "write_protection",
                "args": _redact(args), "error": out.error,
            })
            return out

        # Discover (no auth gate yet — dry-run should bypass auth).
        try:
            cfg = self._get_cfg(server)
        except KeyError as e:
            out = MCPCallResult(server=server, tool=tool, ok=False,
                                error=str(e))
            _audit("mcp_call", f"{server}.{tool}", {
                "ok": False, "gate": "unknown_server",
                "error": out.error,
            })
            return out

        if dry_run:
            return MCPCallResult(
                server=server, tool=tool, ok=True, dry_run=True,
                result={"would_send": _redact(args)},
            )

        # Auth gate runs only for real calls.
        if cfg.requires_oauth and "Authorization" not in cfg.headers:
            out = MCPCallResult(
                server=server, tool=tool, ok=False,
                error=f"server `{server}` requires OAuth — set "
                      f"MCP_{re.sub(r'[^A-Z0-9]+', '_', server.upper()).strip('_')}_TOKEN "
                      f"or call from inside Claude Code session",
            )
            _audit("mcp_call", f"{server}.{tool}", {
                "ok": False, "gate": "oauth_required",
                "args": _redact(args), "error": out.error,
            })
            return out

        try:
            await self._ensure_initialized(cfg)
            resp = await self._rpc(
                cfg, "tools/call",
                {"name": tool, "arguments": args},
                timeout=timeout,
            )
            if "error" in resp:
                err = resp["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                out = MCPCallResult(
                    server=server, tool=tool, ok=False, error=msg,
                    elapsed_sec=dt.datetime.now(dt.UTC).timestamp() - t0,
                )
            else:
                out = MCPCallResult(
                    server=server, tool=tool, ok=True,
                    result=resp.get("result"),
                    elapsed_sec=dt.datetime.now(dt.UTC).timestamp() - t0,
                )
        except Exception as e:
            out = MCPCallResult(
                server=server, tool=tool, ok=False,
                error=f"{type(e).__name__}: {e}",
                elapsed_sec=dt.datetime.now(dt.UTC).timestamp() - t0,
            )

        _audit("mcp_call", f"{server}.{tool}", {
            "ok": out.ok,
            "elapsed": round(out.elapsed_sec, 2),
            "args": _redact(args),
            "error": out.error,
            "dangerous": dangerous,
        })
        return out

    async def aclose(self) -> None:
        """Tear down all subprocesses + http clients."""
        for p in list(self._stdio_procs.values()):
            try:
                p.terminate()
                await asyncio.wait_for(p.wait(), timeout=3)
            except Exception:
                try: p.kill()
                except Exception: pass
        self._stdio_procs.clear()
        for c in list(self._http_clients.values()):
            try: await c.aclose()
            except Exception: pass
        self._http_clients.clear()

    # ── internals ────────────────────────────────────────────────────

    def _get_cfg(self, server: str) -> MCPServerConfig:
        s = self.servers()
        if server not in s:
            raise KeyError(
                f"unknown MCP server `{server}` — known: {sorted(s)}"
            )
        return s[server]

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    async def _ensure_initialized(self, cfg: MCPServerConfig) -> None:
        """JSON-RPC `initialize` handshake (once per server)."""
        if cfg.name in self._initialized:
            return
        await self._rpc(cfg, "initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "karpathy", "version": "0.5"},
        })
        # initialized notification (no id, no response expected).
        await self._notify(cfg, "notifications/initialized", {})
        self._initialized.add(cfg.name)

    async def _rpc(
        self,
        cfg: MCPServerConfig,
        method: str,
        params: dict,
        *,
        timeout: int | None = None,
    ) -> dict:
        msg = {"jsonrpc": "2.0", "id": self._next_id(),
               "method": method, "params": params}
        if cfg.transport == "stdio":
            return await self._stdio_send(cfg, msg, timeout=timeout)
        return await self._http_send(cfg, msg, timeout=timeout)

    async def _notify(self, cfg: MCPServerConfig, method: str,
                      params: dict) -> None:
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if cfg.transport == "stdio":
            await self._stdio_send(cfg, msg, expect_response=False)
        else:
            await self._http_send(cfg, msg, expect_response=False)

    # ── HTTP transport ──────────────────────────────────────────────

    async def _http_send(
        self,
        cfg: MCPServerConfig,
        msg: dict,
        *,
        timeout: int | None = None,
        expect_response: bool = True,
    ) -> dict:
        client = self._http_clients.get(cfg.name)
        if client is None:
            client = httpx.AsyncClient(
                timeout=httpx.Timeout(timeout or self.default_timeout),
                headers={"Accept": "application/json, text/event-stream",
                         "Content-Type": "application/json",
                         **cfg.headers},
            )
            self._http_clients[cfg.name] = client
        r = await client.post(cfg.url, json=msg)
        r.raise_for_status()
        if not expect_response:
            return {}
        ctype = r.headers.get("content-type", "")
        if "event-stream" in ctype:
            # Streamable HTTP: server may stream multiple events. We grab the
            # first non-empty `data: ...` JSON line.
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if payload:
                        return json.loads(payload)
            return {}
        return r.json()

    # ── STDIO transport ─────────────────────────────────────────────

    async def _stdio_send(
        self,
        cfg: MCPServerConfig,
        msg: dict,
        *,
        timeout: int | None = None,
        expect_response: bool = True,
    ) -> dict:
        proc = await self._stdio_proc(cfg)
        lock = self._stdio_locks.setdefault(cfg.name, asyncio.Lock())
        async with lock:
            line = (json.dumps(msg) + "\n").encode()
            proc.stdin.write(line)
            await proc.stdin.drain()
            if not expect_response:
                return {}
            raw = await asyncio.wait_for(
                proc.stdout.readline(),
                timeout=timeout or self.default_timeout,
            )
            if not raw:
                raise RuntimeError("stdio server closed connection")
            return json.loads(raw.decode())

    async def _stdio_proc(self, cfg: MCPServerConfig) -> asyncio.subprocess.Process:
        proc = self._stdio_procs.get(cfg.name)
        if proc is not None and proc.returncode is None:
            return proc
        env = dict(os.environ)
        env.update(cfg.env or {})
        proc = await asyncio.create_subprocess_exec(
            cfg.command, *cfg.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        self._stdio_procs[cfg.name] = proc
        return proc


# ─── Module-level convenience (used by Executor.mcp_call) ────────────


_DEFAULT_CLIENT: MCPClient | None = None


def get_default_client() -> MCPClient:
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        _DEFAULT_CLIENT = MCPClient()
    return _DEFAULT_CLIENT
