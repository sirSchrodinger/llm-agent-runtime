"""karpathy CLI — Faz 0 minimal.

Commands:
  karpathy init                       initialize DB (idempotent)
  karpathy goal add <title>           add a goal
  karpathy goal list [--status X]     list goals
  karpathy goal show <key>            goal detail + packets
  karpathy status                     short system health line
"""
from __future__ import annotations

import sys
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table

from .core import db, events, goal as goal_mod, packet as packet_mod

console = Console()


@click.group()
def cli():
    """karpathy — personal living AI agent system."""


@cli.command()
def init():
    """Initialize / migrate the DB."""
    version = db.init()
    console.print(f"[green]✓[/green] karpathy.db at schema v{version}")
    console.print(f"  path: [dim]{db.DB_PATH}[/dim]")


@cli.group()
def goal():
    """Goal commands."""


@goal.command("add")
@click.argument("title")
@click.option("--template", "-t", default="investigation",
              type=click.Choice(sorted(goal_mod.VALID_TEMPLATES)))
@click.option("--urgency", "-u", default="drift",
              type=click.Choice(sorted(goal_mod.VALID_URGENCY)))
@click.option("--criteria", "-c", default="",
              help="Acceptance criteria (newline-separated bullets).")
@click.option("--intake", "-i", default="",
              help="Full intake text (defaults to title).")
@click.option("--parent", "-p", "parent_key", default=None,
              help="Parent goal key — director will auto-prepend the parent's "
                   "top verified findings to every spawned packet body.")
def goal_add(title, template, urgency, criteria, intake, parent_key):
    """Add a new goal."""
    key = goal_mod.add(
        title,
        template=template,
        urgency=urgency,
        intake_raw=intake,
        acceptance_criteria=criteria,
    )
    console.print(f"[green]✓[/green] goal added: [bold]{key}[/bold]")
    console.print(f"  template: {template}  urgency: {urgency}")
    console.print(f"  dir: [dim]{goal_mod.GOALS_DIR / key}[/dim]")
    if parent_key:
        from .core.goal_inheritance import link_goals
        # Resolve fuzzy parent key
        with db.conn() as c:
            pr = c.execute("SELECT key FROM goals WHERE key=?", (parent_key,)).fetchone()
            if not pr:
                cands = c.execute("SELECT key FROM goals WHERE key LIKE ? LIMIT 5",
                                  (f"{parent_key}%",)).fetchall()
                if len(cands) == 1:
                    parent_key = cands[0]["key"]
                else:
                    console.print(f"[red]parent '{parent_key}' not found or ambiguous — skipping link[/]")
                    parent_key = None
        if parent_key:
            link_goals(key, parent_key, rationale=f"--parent flag on goal add")
            console.print(f"  [cyan]↳ linked to parent:[/] [bold]{parent_key}[/]")
    console.print(
        "  [yellow]Faz 3 ileri: director decomposition burada başlayacak.[/yellow]"
    )


@goal.command("link")
@click.argument("child")
@click.argument("parent")
@click.option("--rationale", "-r", default="",
              help="Why this child inherits from this parent.")
def goal_link(child, parent, rationale):
    """Link CHILD goal to PARENT — director will auto-prepend parent findings
    to every packet spawned for CHILD. Idempotent (safe to re-run).
    """
    from .core.goal_inheritance import link_goals
    with db.conn() as c:
        # Fuzzy resolve both keys
        def resolve(k):
            r = c.execute("SELECT key FROM goals WHERE key=?", (k,)).fetchone()
            if r:
                return r["key"]
            cands = c.execute("SELECT key FROM goals WHERE key LIKE ? LIMIT 5",
                              (f"{k}%",)).fetchall()
            if len(cands) == 1:
                return cands[0]["key"]
            if not cands:
                console.print(f"[red]no goal matches '{k}'[/]"); return None
            console.print(f"[yellow]ambiguous '{k}':[/]")
            for r in cands: console.print(f"  {r['key']}")
            return None
        child = resolve(child); parent = resolve(parent)
        if not child or not parent: return
    link_id = link_goals(child, parent, rationale=rationale, approved_by="user")
    console.print(f"[green]✓[/] linked [bold]{child}[/]")
    console.print(f"     ↳ parent [bold]{parent}[/]  (cross_goal_link.id={link_id})")


@cli.command("focus")
@click.argument("key")
def cli_focus(key):
    """Focus ONE goal — all other active goals get paused. Daemon ticks only this.

    Usage: karpathy focus <goal-key>
    """
    with db.conn() as c:
        g = c.execute("SELECT key, title, status FROM goals WHERE key = ?", (key,)).fetchone()
        if not g:
            # Fuzzy: prefix match
            candidates = c.execute(
                "SELECT key, title FROM goals WHERE key LIKE ? LIMIT 5",
                (f"{key}%",)
            ).fetchall()
            if not candidates:
                console.print(f"[red]no goal matches '{key}'[/]")
                return
            if len(candidates) > 1:
                console.print(f"[yellow]ambiguous '{key}' — be more specific:[/]")
                for r in candidates:
                    console.print(f"  {r['key']}")
                return
            g = candidates[0]
            key = g["key"]
        ts = db.now()
        # Pause all other actives, activate target.
        c.execute("UPDATE goals SET status='paused', updated_at=? "
                  "WHERE status='active' AND key != ?", (ts, key))
        c.execute("UPDATE goals SET status='active', updated_at=? WHERE key=?", (ts, key))
        # Update master's focus marker too.
        c.execute("UPDATE agent_state SET focus=?, updated_at=? WHERE agent_id='master'",
                  (key, ts))
    console.print(f"[green]✓[/] focused: [bold]{key}[/]")
    console.print(f"  [dim]all other active goals paused. "
                  f"Resume with `karpathy focus <other-key>`.[/]")


@goal.command("list")
@click.option("--status", "-s", default=None,
              type=click.Choice(["active", "paused", "done", "blocked", "abandoned"]))
def goal_list(status):
    """List goals."""
    rows = goal_mod.list_all(status=status)
    if not rows:
        console.print("[yellow]no goals yet — try `karpathy goal add \"X\"`[/yellow]")
        return
    t = Table(title=f"goals ({len(rows)})", title_style="bold")
    t.add_column("key", style="cyan")
    t.add_column("title")
    t.add_column("template", style="magenta")
    t.add_column("status")
    t.add_column("urgency", style="yellow")
    t.add_column("updated", style="dim")
    for r in rows:
        t.add_row(
            r["key"], r["title"], r["template"], r["status"],
            r["urgency"], r["updated_at"][:16],
        )
    console.print(t)


@goal.command("show")
@click.argument("key")
def goal_show(key):
    """Show goal detail."""
    g = goal_mod.get(key)
    if g is None:
        console.print(f"[red]no such goal:[/red] {key}")
        sys.exit(1)
    console.print(f"[bold cyan]{g['key']}[/bold cyan] — {g['title']}")
    console.print(f"  template: {g['template']}  urgency: {g['urgency']}  status: {g['status']}")
    console.print(f"  created: {g['created_at']}  updated: {g['updated_at']}")
    if g["acceptance_criteria"]:
        console.print(f"\n[bold]Acceptance criteria[/bold]\n{g['acceptance_criteria']}")
    if g["packets"]:
        console.print(f"\n[bold]Packets ({len(g['packets'])})[/bold]")
        for p in g["packets"]:
            console.print(f"  • {p['id']}  [{p['status']}]  {p['title']}")
    else:
        console.print(
            "\n[dim]no packets yet — director will populate (Faz 3).[/dim]"
        )
    md_path = goal_mod.GOALS_DIR / key / "goal.md"
    if md_path.exists():
        console.print(f"\n[dim]raw goal.md: {md_path}[/dim]")


@cli.command()
@click.argument("question")
@click.option("--agent", default="cli")
@click.option("--force-tier", default=None,
              type=click.Choice(["SIMPLE", "COMPLEX", "HIGH_STAKE"]))
def ask(question, agent, force_tier):
    """Ask the council a question (runs Karpathy 3-stage + fixes)."""
    import asyncio
    from pathlib import Path
    from .brains.factory import build_default_router, default_council

    router, skipped = build_default_router()
    if skipped:
        console.print(f"[yellow]skipped providers:[/] {', '.join(skipped)}")

    try:
        council = default_council(router, transcripts_dir=Path("goals/_cli/transcripts"))
    except RuntimeError as e:
        console.print(f"[red]error:[/] {e}")
        sys.exit(2)

    async def go():
        return await council.ask(
            question=question, agent=agent, force_tier=force_tier,
        )

    result = asyncio.run(go())
    console.print(f"\n[dim]triage:[/] {result.triage_tier}  "
                  f"[dim]elapsed:[/] {result.elapsed_sec}s  "
                  f"[dim]cost:[/] ${result.cost_usd_total}")
    console.print(f"[dim]chairman:[/] {result.chairman_real_provider}:"
                  f"{result.chairman_real_model}  "
                  f"override={result.chairman_override}\n")
    console.print(result.final)


@cli.command("code-plan")
@click.argument("task")
@click.option("--agent", default="cli")
def code_plan(task, agent):
    """Run the Architect/Editor coding loop — produces a plan + diffs (does NOT apply)."""
    import asyncio
    from pathlib import Path
    from .brains.factory import build_default_router
    from .brains.coding_loop import CodingLoop, CodingLoopConfig

    router, skipped = build_default_router()
    if skipped:
        console.print(f"[yellow]skipped:[/] {', '.join(skipped)}")

    keys = router.keys()

    def pick(want):
        for w in want:
            for k in keys:
                if w in k:
                    return k
        return None

    architect = pick(["anthropic:opus", "google:gemini-3.1-pro",
                      "openai:gpt-5.5", "deepseek:v4-pro"])
    editor = pick(["anthropic:haiku", "google:gemini-3.5-flash",
                   "deepseek:v4-flash", "openai:gpt-5.5"]) or architect
    locator = editor

    if not architect:
        console.print("[red]error:[/] no frontier model available for architect; set ANTHROPIC_API_KEY etc.")
        sys.exit(2)

    loop = CodingLoop(router, CodingLoopConfig(
        architect_provider=architect,
        editor_provider=editor,
        locator_provider=locator,
        transcripts_dir=Path("goals/_cli/transcripts"),
    ))

    async def go():
        return await loop.plan(
            task=task,
            repo_root=Path(__file__).resolve().parent.parent,
            agent=agent,
        )

    result = asyncio.run(go())
    console.print(f"\n[bold]Plan summary:[/]\n{result.plan.summary}\n")
    console.print(f"[bold]Files planned ({len(result.plan.files_to_touch)}):[/]")
    for f in result.plan.files_to_touch:
        console.print(f"  • {f.path}  [dim]({f.intent}) — {f.why}[/]")
    if result.self_edit_blocked:
        console.print(f"[red]blocked by self-edit guard:[/] {result.self_edit_blocked}")
    console.print(f"\n[bold]Patches drafted ({len(result.patches)}):[/]")
    for p in result.patches:
        if p.diff_text:
            console.print(f"  ✓ {p.file_path} ({len(p.diff_text)} bytes)")
        elif p.needs_content:
            console.print(f"  ? {p.file_path}  [yellow](needs file content)[/]")
        else:
            console.print(f"  ✗ {p.file_path}  [red]error: {p.error}[/]")
    console.print(f"\n[dim]cost ${result.cost_usd_total}, elapsed {result.elapsed_sec}s[/]")


@cli.command("router-status")
def router_status():
    """Show the brain layer router state: providers, quotas, cooldowns."""
    from .brains.factory import build_default_router

    router, skipped = build_default_router()
    if skipped:
        console.print(f"[yellow]skipped:[/] {', '.join(skipped)}")
    status = router.status()
    console.print(f"[bold]Router status[/] @ {status['checked_at']}")
    console.print(
        f"weekly subscription consumption: {status['weekly_sub_consumption']:.1%}"
    )
    t = Table()
    t.add_column("key", style="cyan")
    t.add_column("model")
    t.add_column("family", style="magenta")
    t.add_column("rpm")
    t.add_column("tpm")
    t.add_column("cooldown")
    for p in status["providers"]:
        t.add_row(
            p["key"], p["model"], p["family"],
            f"{p['rpm_avail']}/{p['rpm_cap']}",
            f"{p['tpm_avail']}/{p['tpm_cap']}",
            f"{p['cooldown_sec']}s" if p["in_cooldown"] else "-",
        )
    console.print(t)


@cli.group()
def packet():
    """Packet (sub-task) commands."""


@packet.command("add")
@click.argument("goal_key")
@click.argument("title")
@click.option("--body", "-b", default="",
              help="Body text. Reads from stdin if '-'.")
@click.option("--type", "-t", "type_", default="compute",
              type=click.Choice(sorted(packet_mod.VALID_TYPES)))
@click.option("--assigned-to", default="")
@click.option("--verify-by", default="")
def packet_add(goal_key, title, body, type_, assigned_to, verify_by):
    """Add a packet under a goal."""
    if body == "-":
        body = sys.stdin.read()
    try:
        pid = packet_mod.add(
            goal_key, title=title, body=body, type=type_,
            assigned_to=assigned_to, verify_by=verify_by,
        )
    except ValueError as e:
        console.print(f"[red]error:[/] {e}")
        sys.exit(2)
    console.print(f"[green]✓[/green] packet added: [bold]{pid}[/]")
    console.print(f"  goal: {goal_key}  type: {type_}")
    console.print(
        "  status: pending — fire `karpathy tick` or wait for the timer."
    )


@packet.command("list")
@click.option("--goal", default=None)
@click.option("--status", default=None,
              type=click.Choice(sorted(packet_mod.VALID_STATUSES)))
def packet_list(goal, status):
    """List packets, optionally filtered."""
    if goal:
        rows = packet_mod.list_by_goal(goal, status=status)
    else:
        # All goals — assemble across goal-keys.
        with db.conn() as c:
            q = ("SELECT id, goal_key, type, title, status, created_at "
                 "FROM packets")
            args: tuple = ()
            if status:
                q += " WHERE status = ?"
                args = (status,)
            q += " ORDER BY created_at DESC LIMIT 200"
            rows = [dict(r) for r in c.execute(q, args).fetchall()]
    if not rows:
        console.print("[yellow]no packets[/]")
        return
    t = Table(title=f"packets ({len(rows)})")
    t.add_column("id", style="cyan")
    t.add_column("goal", style="magenta")
    t.add_column("type")
    t.add_column("status")
    t.add_column("title")
    for r in rows:
        t.add_row(
            r["id"], r.get("goal_key", "")[:30],
            r["type"], r["status"], r["title"][:60],
        )
    console.print(t)


@packet.command("show")
@click.argument("packet_id")
def packet_show(packet_id):
    """Show packet detail + findings."""
    p = packet_mod.get(packet_id)
    if p is None:
        console.print(f"[red]no such packet:[/] {packet_id}")
        sys.exit(1)
    console.print(f"[bold cyan]{p['id']}[/] — {p['title']}")
    console.print(f"  goal: {p['goal_key']}  type: {p['type']}  status: {p['status']}")
    console.print(f"  assigned_to: {p['assigned_to'] or '(none)'}")
    console.print(f"  attempts: {p['attempts']}  notes: {p['notes'][:120] or '(none)'}")
    console.print(f"\n[bold]Body[/]\n{p['body']}")
    if p["findings"]:
        console.print(f"\n[bold]Findings ({len(p['findings'])})[/]")
        for f in p["findings"]:
            console.print(
                f"  • [{f['role']}] {f['agent']} → {f['target']}  "
                f"[dim]${f['cost_usd']:.4f} {f['duration_sec']:.1f}s[/]"
            )
            console.print(f"    [dim]{f['content_path']}[/]")


@cli.command()
@click.option("--limit", default=3, type=int,
              help="Max packets to drain in this tick.")
@click.option("--no-master", is_flag=True,
              help="Skip master tick.")
@click.option("--no-director", is_flag=True,
              help="Skip director ticks (no auto-decompose).")
@click.option("--no-worker", is_flag=True,
              help="Skip worker drain.")
@click.option("--no-ideator", is_flag=True,
              help="Skip ideator (background thoughts).")
@click.option("--no-narrator", is_flag=True,
              help="Skip narrator (surfacing).")
@click.option("--no-mailer", is_flag=True,
              help="Skip mailer agent (no email digest).")
@click.option("--directors-per-tick", default=2, type=int,
              help="Max directors to tick this round (round-robin across goals).")
def tick(limit, no_master, no_director, no_worker, no_ideator, no_narrator,
         no_mailer, directors_per_tick):
    """Run ONE karpathy tick: master + directors + worker drain.

    systemd timer calls this every 5 min."""
    import asyncio
    from .agents.master import Master
    from .agents.director import Director
    from .agents.ideator import Ideator
    from .agents.narrator import Narrator
    from .agents.worker import Worker
    from .core import goal as goal_mod
    from .core import cost_guard

    over, cost_24h, cap = cost_guard.check_24h_cap()
    if over:
        cost_guard.emit_throttle_event(cost_24h, cap)
        console.print(
            f"[red bold]✗ COST CAP HIT[/] 24h spend "
            f"[red]${cost_24h:.4f}[/] > cap [b]${cap:.2f}[/] — "
            f"tick is a no-op. Raise cap with "
            f"[cyan]KARPATHY_COST_CAP_USD=2.00[/] or stop the timer "
            f"([cyan]systemctl --user stop karpathy-tick.timer[/])."
        )
        return

    async def go():
        out = {}
        if not no_master:
            m = Master()
            out["master"] = await m.tick()

        if not no_director:
            active_goals = [g for g in goal_mod.list_all(status="active")]
            # Round-robin: pick the N least-recently-ticked directors.
            with db.conn() as c:
                state_rows = {
                    r["agent_id"]: r["last_tick_at"]
                    for r in c.execute(
                        "SELECT agent_id, last_tick_at FROM agent_state "
                        "WHERE role = 'director'"
                    ).fetchall()
                }
            active_goals.sort(
                key=lambda g: state_rows.get(f"director:{g['key']}", "0000") or "0000"
            )
            ticked = []
            for g in active_goals[:directors_per_tick]:
                d = Director(g["key"])
                ticked.append(await d.tick())
            out["directors"] = ticked

        if not no_ideator:
            i = Ideator()
            out["ideator"] = await i.tick()

        if not no_narrator:
            n = Narrator()
            out["narrator"] = await n.tick()

        if not no_worker:
            w = Worker(drain_limit=limit)
            out["worker"] = await w.tick()

        # Mailer runs last — uses fresh-from-this-tick verified packets / thoughts.
        if not no_mailer:
            from .agents.mailer_agent import MailerAgent
            mailer_agent = MailerAgent()
            out["mailer"] = await mailer_agent.tick()
        return out

    result = asyncio.run(go())
    if "master" in result:
        m = result["master"]
        console.print(
            f"[bold]master:[/] priority={m.get('priority') or '(none)'}  "
            f"active_goals={m.get('active_goals', '?') if isinstance(m.get('active_goals'), int) else len(m.get('active_goals', []))}  "
            f"pending={m.get('pending_packets', '?')}"
        )
    if "directors" in result and result["directors"]:
        console.print(f"[bold]directors:[/] {len(result['directors'])} ticked")
        for d in result["directors"]:
            if d.get("skipped"):
                console.print(f"  [dim]· {d.get('goal_key', '?')}: {d.get('reason', '')}[/]")
            else:
                spawned = d.get("spawned") or []
                console.print(
                    f"  [green]✓[/] {d.get('goal_key', '?')[:30]}: "
                    f"spawned {len(spawned)} packets "
                    + (", ".join(f"{s['id'][-8:]}({s['auto']})" for s in spawned[:5]))
                )

    if "ideator" in result:
        i = result["ideator"]
        if i.get("skipped"):
            console.print(f"[dim]ideator: {i.get('reason', '')}[/]")
        else:
            console.print(f"[bold]ideator:[/] emitted {i.get('emitted', 0)} thoughts")

    if "narrator" in result:
        n = result["narrator"]
        console.print(
            f"[bold]narrator:[/] surfaced {n.get('surfaced_high', 0)} HIGH, "
            f"queued {n.get('queued_med', 0)} MED  "
            f"(budget {n.get('high_budget_remaining', 0)}/{n.get('daily_high_cap', 0)} left)"
        )

    if "worker" in result:
        w = result["worker"]
        if w.get("skipped_reason"):
            console.print(f"[dim]worker:[/] {w['skipped_reason']}")
        else:
            console.print(f"[bold]worker:[/] drained={w.get('drained', 0)}")
            for o in w.get("outcomes", []):
                status = o["status"]
                color = "green" if status == "verified" else "red"
                console.print(
                    f"  [{color}]{status}[/] {o['packet_id']}  "
                    f"{o.get('chairman', '')}  "
                    f"${o.get('cost_usd', 0):.4f}"
                )


@cli.command()
@click.argument("packet_id")
def approve(packet_id):
    """Flip a deferred (auto:med) packet to runnable.

    The next worker tick will pick it up."""
    import json as _json
    p = packet_mod.get(packet_id)
    if p is None:
        console.print(f"[red]no such packet:[/] {packet_id}")
        sys.exit(1)
    notes = {}
    if p.get("notes"):
        try:
            notes = _json.loads(p["notes"])
        except _json.JSONDecodeError:
            pass
    notes["auto_level"] = "high"
    notes["approved_by"] = "alperen"
    notes["approved_at"] = db.now()
    with db.conn() as c:
        c.execute(
            "UPDATE packets SET notes = ?, status = 'pending' WHERE id = ?",
            (_json.dumps(notes), packet_id),
        )
    console.print(f"[green]✓[/green] approved {packet_id} — next tick will run it")


@cli.command()
@click.argument("goal_key")
def decompose(goal_key):
    """Force one Director tick on a specific goal (auto-spawn packets)."""
    import asyncio
    from .agents.director import Director

    async def go():
        d = Director(goal_key)
        return await d.tick()

    result = asyncio.run(go())
    if result.get("skipped"):
        console.print(f"[yellow]skipped:[/] {result.get('reason', '')}")
        return
    spawned = result.get("spawned") or []
    if not spawned:
        console.print("[yellow]no packets spawned (decompose returned empty)[/]")
        return
    console.print(f"[green]✓[/green] spawned {len(spawned)} packets:")
    for s in spawned:
        console.print(f"  • {s['id']}  [auto: {s['auto']}]")


@cli.group()
def director():
    """Director (per-goal owner) commands."""


@director.command("list")
def director_list():
    """List all directors and their last tick."""
    with db.conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT agent_id, status, focus, last_tick_at, tick_count "
            "FROM agent_state WHERE role = 'director' "
            "ORDER BY last_tick_at DESC NULLS LAST"
        ).fetchall()]
    if not rows:
        console.print("[yellow]no directors yet — `karpathy tick` to spawn[/]")
        return
    t = Table(title=f"directors ({len(rows)})")
    t.add_column("agent_id", style="cyan")
    t.add_column("status")
    t.add_column("ticks")
    t.add_column("last_tick", style="dim")
    for r in rows:
        t.add_row(
            r["agent_id"], r["status"], str(r["tick_count"]),
            r["last_tick_at"] or "-",
        )
    console.print(t)


@cli.group()
def thoughts():
    """Ideator thoughts inbox."""


@thoughts.command("list")
@click.option("--priority", "-p", default=None,
              type=click.Choice(["high", "med", "low"]))
@click.option("--status", "-s", default=None,
              type=click.Choice(["pending", "surfaced", "dismissed", "acted"]))
@click.option("--limit", default=20, type=int)
def thoughts_list(priority, status, limit):
    """List recent thoughts."""
    q = "SELECT id, ts, source, kind, priority, title, status FROM thoughts WHERE 1=1"
    args: list = []
    if priority:
        q += " AND priority = ?"; args.append(priority)
    if status:
        q += " AND status = ?";   args.append(status)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with db.conn() as c:
        rows = [dict(r) for r in c.execute(q, args).fetchall()]
    if not rows:
        console.print("[yellow]no thoughts (yet)[/]")
        return
    t = Table(title=f"thoughts ({len(rows)})")
    t.add_column("id", style="dim")
    t.add_column("ts", style="dim")
    t.add_column("kind")
    t.add_column("priority")
    t.add_column("status")
    t.add_column("title")
    for r in rows:
        color = {"high": "red", "med": "yellow", "low": "dim"}.get(r["priority"], "")
        prio = f"[{color}]{r['priority']}[/]" if color else r["priority"]
        t.add_row(
            str(r["id"]), r["ts"][:16],
            r["kind"], prio, r["status"], r["title"][:80],
        )
    console.print(t)


@thoughts.command("show")
@click.argument("thought_id", type=int)
def thoughts_show(thought_id):
    """Full body + state of a thought."""
    with db.conn() as c:
        row = c.execute("SELECT * FROM thoughts WHERE id = ?", (thought_id,)).fetchone()
    if not row:
        console.print(f"[red]no such thought:[/] {thought_id}")
        sys.exit(1)
    th = dict(row)
    console.print(f"[bold cyan]#{th['id']}[/]  [{th['priority']}] {th['kind']}")
    console.print(f"  ts: {th['ts']}  status: {th['status']}  source: {th['source']}")
    if th.get("goal_key"):
        console.print(f"  goal: {th['goal_key']}")
    console.print(f"\n[bold]{th['title']}[/]\n")
    console.print(th["body"])


@thoughts.command("dismiss")
@click.argument("thought_id", type=int)
@click.option("--reason", default="")
def thoughts_dismiss(thought_id, reason):
    """Mark a thought dismissed (won't surface again)."""
    ts = db.now()
    with db.conn() as c:
        c.execute(
            "UPDATE thoughts SET status='dismissed', acted_at=? WHERE id = ?",
            (ts, thought_id),
        )
    console.print(f"[green]✓[/green] dismissed thought {thought_id}"
                  + (f"  reason: {reason}" if reason else ""))


@thoughts.command("act")
@click.argument("thought_id", type=int)
@click.argument("action", type=click.Choice(["packet", "goal"]))
@click.option("--goal-key", default=None,
              help="For action=packet: which goal to attach to.")
@click.option("--template", default="investigation",
              help="For action=goal: which template.")
def thoughts_act(thought_id, action, goal_key, template):
    """Convert a thought into a packet (--goal-key) or a new goal."""
    with db.conn() as c:
        row = c.execute("SELECT * FROM thoughts WHERE id = ?", (thought_id,)).fetchone()
    if not row:
        console.print(f"[red]no such thought:[/] {thought_id}")
        sys.exit(1)
    th = dict(row)

    if action == "packet":
        if not goal_key:
            goal_key = th.get("goal_key")
        if not goal_key:
            console.print("[red]packet requires --goal-key (thought has none)[/]")
            sys.exit(2)
        pid = packet_mod.add(
            goal_key, title=th["title"][:80], body=th["body"],
            type="compute", spawned_by="thought",
        )
        console.print(f"[green]✓[/green] thought {thought_id} → packet {pid}")
    else:  # goal
        gkey = goal_mod.add(
            th["title"][:80], template=template, urgency="this-week",
            intake_raw=th["body"],
        )
        console.print(f"[green]✓[/green] thought {thought_id} → goal {gkey}")

    ts = db.now()
    with db.conn() as c:
        c.execute(
            "UPDATE thoughts SET status='acted', acted_at=? WHERE id = ?",
            (ts, thought_id),
        )


@cli.group()
def exec_():
    """Executor primitives — bash, file ops, diff apply."""


# click does not allow `exec` as a name (Python keyword conflict), so we
# expose it as the group label below.
exec_.name = "exec"
cli.add_command(exec_)


@exec_.command("bash")
@click.argument("cmd")
@click.option("--no-sandbox", is_flag=True,
              help="Skip bwrap sandbox (dangerous — use only for read-only inspection).")
@click.option("--dry-run", is_flag=True)
@click.option("--timeout", default=60, type=int)
def exec_bash(cmd, no_sandbox, dry_run, timeout):
    """Run a bash command (bwrap-sandboxed by default)."""
    import asyncio
    from .agents.executor import Executor

    async def go():
        e = Executor()
        return await e.run_bash(
            cmd, sandbox=not no_sandbox, dry_run=dry_run, timeout=timeout,
        )

    r = asyncio.run(go())
    if r.dry_run:
        console.print(f"[yellow]dry-run:[/] would run: {r.cmd}")
        return
    color = "green" if r.returncode == 0 else "red"
    console.print(
        f"[{color}]rc={r.returncode}[/]  elapsed={r.elapsed_sec:.2f}s  "
        f"sandbox={r.sandbox}"
    )
    if r.stdout:
        console.print("[bold]stdout[/]"); console.print(r.stdout)
    if r.stderr:
        console.print("[bold]stderr[/]"); console.print(r.stderr)


@exec_.command("read")
@click.argument("path")
def exec_read(path):
    """Read a file (read-only, no sandbox)."""
    from .agents.executor import Executor
    r = Executor().read_file(path)
    if not r.ok:
        console.print(f"[red]error:[/] {r.error}"); sys.exit(1)
    console.print(f"[dim]{r.bytes_io} bytes[/]")
    console.print(Path(path).expanduser().read_text())


@exec_.command("write")
@click.argument("path")
@click.argument("content_file", required=False)
@click.option("--dry-run", is_flag=True)
@click.option("--dangerous", is_flag=True,
              help="Allow write outside WRITABLE_ROOTS.")
def exec_write(path, content_file, dry_run, dangerous):
    """Write a file (content from stdin or --content-file)."""
    from .agents.executor import Executor
    if content_file:
        content = Path(content_file).read_text()
    else:
        content = sys.stdin.read()
    r = Executor().write_file(
        path, content, dry_run=dry_run, dangerous=dangerous,
    )
    if not r.ok:
        console.print(f"[red]error:[/] {r.error}"); sys.exit(1)
    if r.dry_run:
        console.print(f"[yellow]dry-run:[/] would write {r.bytes_io} bytes to {r.path}")
    else:
        console.print(f"[green]✓[/] wrote {r.bytes_io} bytes to {r.path}")


@exec_.command("mcp-list")
@click.option("--server", default=None,
              help="If given, also list tools exposed by this server.")
def exec_mcp_list(server):
    """List MCP servers (and optionally tools exposed by one)."""
    import asyncio
    from .agents.mcp_client import get_default_client

    client = get_default_client()
    servers = client.servers()
    if not servers:
        console.print("[yellow]no MCP servers discovered.[/]")
        return
    t = Table(title=f"MCP servers ({len(servers)})")
    t.add_column("name", style="cyan")
    t.add_column("transport", style="magenta")
    t.add_column("endpoint")
    t.add_column("auth")
    t.add_column("source", style="dim")
    for name, cfg in sorted(servers.items()):
        endpoint = cfg.url or f"{cfg.command} {' '.join(cfg.args)}"
        auth = "[red]OAuth[/]" if cfg.requires_oauth else "[green]ready[/]"
        t.add_row(name, cfg.transport, endpoint[:60], auth, cfg.source)
    console.print(t)

    if server:
        async def go():
            return await client.list_tools(server)
        try:
            tools = asyncio.run(go())
        except Exception as e:
            console.print(f"[red]list-tools error:[/] {e}")
            sys.exit(1)
        tt = Table(title=f"tools on `{server}` ({len(tools)})")
        tt.add_column("name", style="cyan")
        tt.add_column("description")
        for tool in tools:
            tt.add_row(tool.name, tool.description[:80])
        console.print(tt)


@exec_.command("mcp-call")
@click.argument("server")
@click.argument("tool")
@click.option("--args", default="{}",
              help="JSON object of tool args (default: {}).")
@click.option("--dangerous", is_flag=True,
              help="Required for write/destructive tools (send_*, create_*, "
                   "delete_*, etc.).")
@click.option("--dry-run", is_flag=True)
def exec_mcp_call(server, tool, args, dangerous, dry_run):
    """Call <server>.<tool> with --args '{...}'. Read-only ops flow freely."""
    import asyncio
    import json as _json
    from .agents.executor import Executor

    try:
        parsed = _json.loads(args)
    except _json.JSONDecodeError as e:
        console.print(f"[red]bad --args JSON:[/] {e}")
        sys.exit(2)
    if not isinstance(parsed, dict):
        console.print("[red]--args must be a JSON object[/]")
        sys.exit(2)

    async def go():
        return await Executor().mcp_call(
            server, tool, parsed,
            dangerous=dangerous, dry_run=dry_run,
        )

    r = asyncio.run(go())
    if r.dry_run:
        console.print(
            f"[yellow]dry-run:[/] would call {r.server}.{r.tool} with "
            f"{r.result}"
        )
        return
    color = "green" if r.ok else "red"
    console.print(
        f"[{color}]{'OK' if r.ok else 'FAIL'}[/]  "
        f"{r.server}.{r.tool}  elapsed={r.elapsed_sec:.2f}s"
    )
    if r.error:
        console.print(f"[red]error:[/] {r.error}")
    if r.result is not None:
        console.print(_json.dumps(r.result, indent=2, default=str)[:4000])


@exec_.command("apply-diff")
@click.argument("diff_file")
@click.option("--dry-run", is_flag=True)
def exec_apply_diff(diff_file, dry_run):
    """Apply a unified diff to the karpathy repo (self-edit guard enforced)."""
    from .agents.executor import Executor
    diff_text = Path(diff_file).read_text()
    r = Executor().apply_diff(diff_text, dry_run=dry_run)
    if r.failures:
        console.print(f"[red]apply failed ({len(r.failures)} errors):[/]")
        for f in r.failures:
            console.print(f"  • {f['path']}: {f['error']}")
        sys.exit(1)
    if r.dry_run:
        console.print(f"[yellow]dry-run:[/] would touch {len(r.paths)} files:")
    else:
        console.print(f"[green]✓[/] patched {len(r.paths)} files:")
    for p in r.paths:
        console.print(f"  • {p}")


@cli.command()
def tui():
    """Launch the Textual TUI (Inbox / Goals / Chat / Telemetry)."""
    from .ui.textual_app import KarpathyApp
    KarpathyApp().run()


@cli.command()
@click.option("--host", default="0.0.0.0")
@click.option("--port", default=8090, type=int)
def serve(host, port):
    """Serve the TUI as a WebSocket-backed web app (for mobile view)."""
    from textual_serve.server import Server
    cmd = f"{sys.executable} -m karpathy.cli tui"
    console.print(
        f"[green]→[/green] serving karpathy TUI at [cyan]http://{host}:{port}[/]"
    )
    console.print(f"  command: [dim]{cmd}[/]\n")
    Server(command=cmd, host=host, port=port, title="karpathy").serve()


@cli.command()
def status():
    """One-line system health."""
    if not db.DB_PATH.exists():
        console.print("[red]karpathy.db missing[/red] — run `karpathy init`")
        sys.exit(1)
    with db.conn() as c:
        n_goals = c.execute(
            "SELECT COUNT(*) AS n FROM goals WHERE status='active'"
        ).fetchone()["n"]
        n_packets = c.execute(
            "SELECT COUNT(*) AS n FROM packets WHERE status IN ('pending','running')"
        ).fetchone()["n"]
        n_events = c.execute(
            "SELECT COUNT(*) AS n FROM events WHERE handled_at IS NULL"
        ).fetchone()["n"]
        ver = c.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()["v"]
    console.print(
        f"karpathy v{__import__('karpathy').__version__}  "
        f"schema v{ver}  "
        f"active goals: {n_goals}  "
        f"open packets: {n_packets}  "
        f"unhandled events: {n_events}"
    )


# ─── audit + proposal commands ──────────────────────────────────────────


@cli.group()
def audit():
    """Self-improve audit commands."""


@audit.command("run")
@click.option("--window-hours", "-w", default=24, type=int)
def audit_run(window_hours):
    """Run one audit pass over the last N hours of telemetry + code."""
    from .agents.auditor import run_audit
    result = run_audit(window_hours=window_hours)
    console.print(f"[green]✓[/] audit: [bold]{result['audit_id']}[/]")
    console.print(f"  report:    {result['report_path']}")
    console.print(f"  findings:  {result['findings_count']}")
    console.print(f"  proposals: [bold]{result['proposals_count']}[/]")
    for pid in result['proposal_ids']:
        from .core import proposals as pmod
        p = pmod.get(pid)
        if p:
            console.print(f"    · [{p.tier}] [bold]{pid}[/]  {p.title[:60]}")


@cli.group()
def proposal():
    """Self-improve proposal commands."""


@proposal.command("list")
@click.option("--status", "-s", default=None,
              type=click.Choice(["pending","diff_ready","approved","applied",
                                 "rejected","failed","superseded"]))
@click.option("--tier", "-t", default=None,
              type=click.Choice(["green","yellow","red"]))
def proposal_list(status, tier):
    """List queued proposals."""
    from .core import proposals as pmod
    rows = pmod.list_all(status=status, tier=tier)
    if not rows:
        console.print("[yellow]no proposals[/]")
        return
    t = Table(title=f"proposals ({len(rows)})", title_style="bold")
    t.add_column("id"); t.add_column("tier"); t.add_column("status")
    t.add_column("target"); t.add_column("title")
    for p in rows:
        tier_color = {"green":"green","yellow":"yellow","red":"red"}.get(p.tier,"white")
        status_color = {"pending":"cyan","diff_ready":"cyan","applied":"green",
                        "failed":"red","rejected":"dim"}.get(p.status,"white")
        t.add_row(p.id, f"[{tier_color}]{p.tier}[/]", f"[{status_color}]{p.status}[/]",
                  p.target_path[:30], p.title[:50])
    console.print(t)


@proposal.command("show")
@click.argument("proposal_id")
def proposal_show(proposal_id):
    """Show a proposal's full detail (rationale + diff if ready)."""
    from .core import proposals as pmod
    # Fuzzy: prefix match
    rows = pmod.list_all(limit=200)
    matches = [p for p in rows if p.id.startswith(proposal_id)]
    if len(matches) != 1:
        console.print(f"[red]ambiguous or unknown '{proposal_id}' ({len(matches)} matches)[/]")
        return
    p = matches[0]
    console.print(f"[bold]{p.title}[/]")
    console.print(f"  id:     {p.id}")
    console.print(f"  tier:   [{p.tier}]{p.tier}[/]   status: {p.status}")
    console.print(f"  target: [cyan]{p.target_path}[/]")
    console.print(f"  audit:  {p.audit_id}")
    console.print(f"  lines:  {p.diff_lines}")
    console.print()
    console.print("[bold]rationale[/]")
    console.print(p.rationale)
    if p.expected_impact:
        console.print(); console.print("[bold]expected impact[/]")
        console.print(p.expected_impact)
    if p.diff_path:
        console.print(); console.print("[bold]diff[/]")
        diff = pmod.read_diff(p.id)
        if diff:
            console.print(f"[dim]({p.diff_lines} lines, see {p.diff_path})[/]")
            console.print(diff[:3000])
            if len(diff) > 3000:
                console.print(f"[dim]... ({len(diff)-3000} more chars)[/]")
    else:
        console.print()
        console.print(f"[yellow]no diff yet[/]  generate with: "
                      f"[bold]karpathy proposal generate-diff {p.id}[/]")


@proposal.command("generate-diff")
@click.argument("proposal_id")
def proposal_generate_diff(proposal_id):
    """Use coding_loop to produce a unified diff for this proposal."""
    from .core import proposals as pmod
    rows = pmod.list_all(limit=200)
    matches = [p for p in rows if p.id.startswith(proposal_id)]
    if len(matches) != 1:
        console.print(f"[red]ambiguous or unknown '{proposal_id}'[/]"); return
    p = matches[0]
    if p.status != 'pending':
        console.print(f"[yellow]status={p.status}, not 'pending' — refusing to regenerate[/]")
        return

    from .brains.coding_loop import CodingLoop, CodingLoopConfig
    from .brains.factory import build_router

    config = CodingLoopConfig()
    router = build_router()
    loop = CodingLoop(router=router, config=config)
    task = (f"{p.title}\n\nRationale:\n{p.rationale}\n\n"
            f"Target file: {p.target_path}\n\n"
            f"Produce a small, focused unified diff. "
            f"Do NOT introduce new files. Preserve existing behavior elsewhere.")
    console.print(f"[cyan]running coding_loop for {p.id}...[/]")
    try:
        result = __import__('asyncio').run(loop.run(task))
    except Exception as e:
        console.print(f"[red]coding_loop failed: {e}[/]")
        pmod.set_status(p.id, "failed", notes=f"coding_loop: {e}")
        return

    diff = None
    for attempt in result.patches:
        if attempt.diff_text and attempt.diff_text.strip():
            diff = attempt.diff_text; break
    if not diff:
        console.print("[red]coding_loop produced no diff[/]")
        pmod.set_status(p.id, "failed", notes="coding_loop returned empty diff")
        return

    diff_path = pmod.attach_diff(p.id, diff)
    p2 = pmod.get(p.id)
    console.print(f"[green]✓[/] diff written: {diff_path}")
    console.print(f"  lines: {p2.diff_lines}  tier (re-classified): [{p2.tier}]{p2.tier}[/]")
    console.print(f"  preview: [bold]karpathy proposal show {p.id}[/]")


@proposal.command("apply")
@click.argument("proposal_id")
@click.option("--no-test", is_flag=True, help="Skip pytest run")
@click.option("--no-commit", is_flag=True, help="Skip git commit")
def proposal_apply(proposal_id, no_test, no_commit):
    """Apply a proposal: executor.apply_diff + pytest + git commit (or revert)."""
    from .core import proposals as pmod
    rows = pmod.list_all(limit=200)
    matches = [p for p in rows if p.id.startswith(proposal_id)]
    if len(matches) != 1:
        console.print(f"[red]ambiguous or unknown '{proposal_id}'[/]"); return
    p = matches[0]
    if p.tier == 'red':
        console.print(f"[red]tier=red — cannot auto-apply, target in denylist. "
                      f"Apply manually to {p.target_path}[/]")
        return
    result = pmod.apply_proposal(p.id, run_tests=not no_test, commit=not no_commit)
    if result.get("ok"):
        console.print(f"[green]✓[/] {result['message']}")
        if result.get("commit_sha"):
            console.print(f"  commit: {result['commit_sha'][:12]}")
    else:
        console.print(f"[red]✗[/] {result['message']}")
        if result.get("failures"):
            for f in result["failures"]:
                console.print(f"  · {f}")
        if result.get("test_output"):
            console.print(f"[dim]test tail:[/]\n{result['test_output']}")


@proposal.command("reject")
@click.argument("proposal_id")
@click.option("--reason", "-r", default="user rejected")
def proposal_reject(proposal_id, reason):
    """Mark a proposal as rejected (won't appear in pending lists)."""
    from .core import proposals as pmod
    rows = pmod.list_all(limit=200)
    matches = [p for p in rows if p.id.startswith(proposal_id)]
    if len(matches) != 1:
        console.print(f"[red]ambiguous or unknown '{proposal_id}'[/]"); return
    pmod.set_status(matches[0].id, "rejected", notes=reason)
    console.print(f"[yellow]✗[/] proposal {matches[0].id} rejected")


# ─── procedural memory (lessons) ────────────────────────────────────────


@cli.group()
def mem():
    """Procedural-memory (lessons) the director reads every tick."""


@mem.command("add")
@click.argument("pattern_name")
@click.argument("description")
@click.option("--content", "-c", default="", help="when / how to apply the rule")
def mem_add(pattern_name, description, content):
    """Add/update a durable, goal-agnostic methodology lesson."""
    from .core import memory as memmod
    memmod.add_procedural(pattern_name, description, content)
    console.print(f"[green]✓[/] lesson '{pattern_name}' stored")


@mem.command("list")
def mem_list():
    """List stored procedural lessons (what the director currently reads)."""
    from .core import memory as memmod
    rows = memmod.list_procedural()
    if not rows:
        console.print("[dim]no lessons yet[/]")
        return
    t = Table("pattern", "description", "net", "last used")
    for r in rows:
        t.add_row(r["pattern_name"], (r["description"] or "")[:64],
                  f"+{r['success_count']}/-{r['fail_count']}", (r["last_used_at"] or "—")[:10])
    console.print(t)


@mem.command("rm")
@click.argument("pattern_name")
def mem_rm(pattern_name):
    """Delete a lesson by exact pattern_name."""
    with db.conn() as c:
        c.execute("DELETE FROM memory_procedural WHERE pattern_name = ?", (pattern_name,))
    console.print(f"[yellow]✗[/] removed '{pattern_name}'")


if __name__ == "__main__":
    cli()
