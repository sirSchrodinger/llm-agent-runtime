"""karpathy status report — modern editorial brand layout.

Brand: navy (#0B0E1A) + amber (#E8A428, ψ) + cream (#FAFAF7) body.
Style references: Stripe annual reports (whitespace + annotated charts),
Linear quarterly (eyebrow labels + restraint), Anthropic RSP (warm cream
+ generous margins), Vercel state-of (dark hero treatment).

Real metrics only — no filler. Active-goal card, council family diversity,
auto-retry success, running-packet ETAs, top-cost packets, recent verified,
HIGH alerts, watchdog status.

Never raises. ~3-5s wall time.
"""
from __future__ import annotations

import datetime as dt
import os
import statistics
import subprocess
import traceback
from pathlib import Path

from . import db


LOGO_PATH = Path("<home>/karpathy/assets/karpathy-mark.png")

# ─── Brand palette ─────────────────────────────────────────────────────────
NAVY        = '#0B0E1A'
NAVY_2      = '#161B2E'   # secondary navy (slightly lighter for accents)
AMBER       = '#E8A428'
AMBER_SOFT  = '#F2C26B'
CREAM       = '#FAFAF7'
WARM_WHITE  = '#F0EFE8'
INK         = '#1A1D2E'   # near-black for body text
INK_SOFT    = '#5A6075'   # secondary text
INK_FAINT   = '#9AA0B5'   # tertiary / meta
RULE        = '#D9D5C9'   # divider warm grey
SUCCESS     = '#2D8F4A'
WARN        = '#D89818'
ERROR       = '#C9453F'


def generate_report_pdf(out_dir: Path | str | None = None) -> Path | None:
    try:
        return _generate(out_dir)
    except Exception:
        try:
            log = Path("<home>/karpathy/reports/_errors")
            log.mkdir(parents=True, exist_ok=True)
            (log / f"err-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.txt").write_text(
                traceback.format_exc())
        except Exception:
            pass
        return None


def _esc(s) -> str:
    if s is None: return ''
    return (str(s)
            .replace('\\', '\\textbackslash{}')
            .replace('&', '\\&').replace('%', '\\%')
            .replace('$', '\\$').replace('#', '\\#')
            .replace('_', '\\_').replace('{', '\\{').replace('}', '\\}')
            .replace('~', '\\textasciitilde{}').replace('^', '\\^{}'))


def _trunc_esc(s, n):
    s = (s or '')
    if len(s) > n: s = s[:n] + '…'
    return _esc(s)


def _fmt_duration(seconds):
    if seconds is None: return '—'
    if seconds < 60: return f"{seconds:.0f}s"
    if seconds < 3600: return f"{seconds/60:.1f}m"
    return f"{seconds/3600:.1f}h"


def _generate(out_dir):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.patches import FancyBboxPatch

    if out_dir is None:
        out_dir = Path("<home>/karpathy/reports") / dt.datetime.now().strftime("%Y-%m-%d-%H%M")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Matplotlib style — clean editorial, minimal gridlines
    plt.rcParams.update({
        'font.family': 'DejaVu Sans', 'font.size': 9,
        'axes.titlesize': 10, 'axes.titleweight': 'bold',
        'axes.titlepad': 8, 'axes.titlelocation': 'left',
        'axes.titlecolor': NAVY,
        'axes.labelsize': 8.5, 'axes.labelcolor': INK_SOFT,
        'figure.facecolor': CREAM,
        'axes.facecolor': CREAM,
        'axes.edgecolor': INK_FAINT, 'axes.linewidth': 0.4,
        'axes.spines.top': False, 'axes.spines.right': False,
        'axes.spines.left': False,
        'axes.grid': True, 'axes.grid.axis': 'y',
        'grid.color': RULE, 'grid.alpha': 0.6, 'grid.linewidth': 0.4,
        'xtick.color': INK_SOFT, 'ytick.color': INK_SOFT,
        'xtick.labelsize': 8, 'ytick.labelsize': 8,
        'xtick.major.size': 0, 'ytick.major.size': 0,
        'xtick.major.pad': 4, 'ytick.major.pad': 4,
    })

    # ─── Data collection ─────────────────────────────────────────────────────
    with db.conn() as c:
        hourly = list(c.execute("""
            SELECT strftime('%H', ts, 'localtime') AS hr, COUNT(*) AS n
            FROM telemetry
            WHERE datetime(ts) > datetime('now','-24 hours')
            GROUP BY strftime('%Y-%m-%d %H', ts, 'localtime')
            ORDER BY strftime('%Y-%m-%d %H', ts, 'localtime')
        """))
        providers = list(c.execute("""
            SELECT provider, COUNT(*) AS n, COALESCE(SUM(cost_usd),0) AS c
            FROM telemetry
            WHERE datetime(ts) > datetime('now','-24 hours')
            GROUP BY provider ORDER BY n DESC
        """))
        family_data = list(c.execute("""
            SELECT
              CASE
                WHEN provider IN ('anthropic-sub','anthropic') THEN 'anthropic'
                WHEN provider IN ('openai-cli','openai') THEN 'openai'
                WHEN provider IN ('google-cli','google') THEN 'google'
                WHEN provider='deepseek' THEN 'deepseek'
                WHEN provider='openrouter' THEN 'openrouter'
                ELSE 'other'
              END AS family,
              COUNT(*) AS n
            FROM telemetry
            WHERE datetime(ts) > datetime('now','-24 hours')
              AND role LIKE 'council%' AND error IS NULL
            GROUP BY family
        """))
        cost_rows = list(c.execute("""
            SELECT SUM(cost_usd) OVER (ORDER BY id) AS cum
            FROM telemetry WHERE datetime(ts) > datetime('now','-24 hours')
        """))
        active_goal = c.execute(
            "SELECT key, title, template, urgency, intake_raw, acceptance_criteria "
            "FROM goals WHERE status='active' ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        parent_links = []
        if active_goal:
            parent_links = list(c.execute(
                "SELECT target_goal FROM cross_goal_link WHERE source_goal=?",
                (active_goal['key'],)
            ))
        goal_pkt = list(c.execute("""
            SELECT g.key, g.title, p.status AS pstatus, COUNT(p.id) AS n
            FROM goals g LEFT JOIN packets p ON p.goal_key=g.key
            WHERE g.status IN ('active','paused','done') AND p.id IS NOT NULL
            GROUP BY g.key, p.status
        """))
        recent_verified = list(c.execute("""
            SELECT id, goal_key, title, datetime(updated_at,'localtime') AS u
            FROM packets
            WHERE status='verified' AND datetime(updated_at) > datetime('now','-24 hours')
            ORDER BY updated_at DESC LIMIT 6
        """))
        high_thoughts = list(c.execute("""
            SELECT datetime(ts,'localtime') AS t, kind, substr(title,1,75) AS title
            FROM thoughts
            WHERE priority='high' AND status='surfaced'
              AND datetime(ts) > datetime('now','-24 hours')
            ORDER BY id DESC LIMIT 4
        """))
        expensive = list(c.execute("""
            SELECT p.id, p.title, SUM(t.cost_usd) AS cost,
                   SUM(t.latency_ms)/1000.0 AS dur_s, COUNT(t.id) AS calls
            FROM telemetry t JOIN packets p ON p.id=t.packet_id
            WHERE datetime(t.ts) > datetime('now','-24 hours')
              AND t.packet_id IS NOT NULL
            GROUP BY t.packet_id ORDER BY cost DESC LIMIT 3
        """))
        retry_stats = c.execute("""
            SELECT
              SUM(CASE WHEN attempts > 1 AND status='verified' THEN 1 ELSE 0 END) AS rec,
              SUM(CASE WHEN attempts > 1 THEN 1 ELSE 0 END) AS retried_total
            FROM packets WHERE datetime(updated_at) > datetime('now','-24 hours')
        """).fetchone()
        running = list(c.execute("""
            SELECT id, title, datetime(updated_at,'localtime') AS started
            FROM packets WHERE status='running'
        """))
        completed_durations = list(c.execute("""
            SELECT (julianday(updated_at) - julianday(created_at)) * 86400 AS dur_s
            FROM packets WHERE status='verified'
              AND datetime(updated_at) > datetime('now','-24 hours')
        """))
        durations = [r['dur_s'] for r in completed_durations if r['dur_s'] and r['dur_s'] > 0]
        median_dur = statistics.median(durations) if durations else 300.0
        last_master_event = c.execute(
            "SELECT datetime(ts,'localtime') AS t FROM events "
            "WHERE kind='master_ticked' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        pending_proposals = list(c.execute("""
            SELECT id, tier, title, target_path, status,
                   COALESCE(diff_lines, 0) AS diff_lines
            FROM proposals
            WHERE status IN ('pending','diff_ready')
            ORDER BY
              CASE tier WHEN 'green' THEN 0 WHEN 'yellow' THEN 1 ELSE 2 END,
              created_at DESC
            LIMIT 8
        """))
        # SLO state for status table (Faz 2B addition)
        slo_states = list(c.execute("""
            SELECT slo_name, last_eval_value, last_breach_ts, healthy_since_ts,
                   breach_count_24h
            FROM karpathy_slo_state
            ORDER BY slo_name
        """))

    sub_providers = {'anthropic-sub', 'openai-cli', 'google-cli'}
    total_calls = sum(r['n'] for r in providers)
    total_cost = sum(r['c'] for r in providers)
    sub_calls = sum(r['n'] for r in providers if r['provider'] in sub_providers)
    sub_pct = 100 * sub_calls / total_calls if total_calls else 0
    retry_rec = retry_stats['rec'] or 0
    retry_total = retry_stats['retried_total'] or 0
    retry_success_pct = (100 * retry_rec / retry_total) if retry_total else None
    n_distinct_families = len([f for f in family_data if f['n'] > 0])

    # ─── Plot 1: Timeline with annotated stall + peak ───────────────────────
    fig, ax = plt.subplots(figsize=(8.5, 2.3))
    if hourly:
        xs = list(range(len(hourly)))
        ys = [r['n'] for r in hourly]
        # Find stall (min consecutive run) and peak
        peak_i = ys.index(max(ys))
        stall_i = None
        for i, y in enumerate(ys):
            if y == 0:
                stall_i = i; break
        bar_colors = []
        for i in range(len(ys)):
            if i == peak_i: bar_colors.append(AMBER)
            elif stall_i is not None and i == stall_i: bar_colors.append(ERROR)
            else: bar_colors.append(NAVY)
        ax.bar(xs, ys, color=bar_colors, edgecolor='none', width=0.7)
        ax.set_xticks(xs)
        ax.set_xticklabels([r['hr'] for r in hourly], fontsize=7.5)
        ax.set_ylabel('çağrı', fontsize=8)
        # Annotations
        if stall_i is not None:
            ax.annotate('sessizlik', xy=(stall_i, 5), xytext=(stall_i, max(ys)*0.4),
                        fontsize=8, color=ERROR, ha='center', fontweight='bold',
                        arrowprops=dict(arrowstyle='->', color=ERROR, lw=0.7))
        ax.annotate(f'tepe {ys[peak_i]}', xy=(peak_i, ys[peak_i]),
                    xytext=(peak_i+0.6, ys[peak_i]*0.85), fontsize=8, color=AMBER,
                    ha='left', fontweight='bold')
    ax.set_title('24h saatlik LLM aktivitesi  ·  saat (lokal)')
    plt.tight_layout()
    plt.savefig(out_dir / 'timeline.png', dpi=170, bbox_inches='tight',
                facecolor=CREAM)
    plt.close()

    # ─── Plot 2: Provider bars ──────────────────────────────────────────────
    fig, ax = plt.subplots(figsize=(7, 2.4))
    if providers:
        pnames = [r['provider'] for r in providers]
        pcalls = [r['n'] for r in providers]
        pcost = [r['c'] for r in providers]
        colors = [SUCCESS if p in sub_providers else ERROR for p in pnames]
        bars = ax.barh(pnames, pcalls, color=colors, edgecolor='none', height=0.55)
        ax.set_xlabel('24h çağrı', fontsize=8)
        for i, (n, c) in enumerate(zip(pcalls, pcost)):
            cost_str = f"\\${c:.3f}" if c > 0 else "$0"
            ax.text(n + max(pcalls)*0.015, i, f"{n}  {cost_str}",
                    va='center', fontsize=7.8, color=INK_SOFT)
        ax.set_xlim(0, max(pcalls) * 1.45)
        ax.invert_yaxis()
    ax.set_title(f'Provider mix  ·  subscription pay %{sub_pct:.0f}')
    plt.tight_layout()
    plt.savefig(out_dir / 'providers.png', dpi=170, bbox_inches='tight',
                facecolor=CREAM)
    plt.close()

    # ─── Plot 3: Family donut ───────────────────────────────────────────────
    fam_totals = {r['family']: r['n'] for r in family_data}
    fig, ax = plt.subplots(figsize=(4.0, 3.3))
    if fam_totals:
        fam_colors = {
            'anthropic':'#C97A3F','openai':'#10A37F','google':'#4285F4',
            'deepseek':'#7C3AED','openrouter':'#64748B','other':'#888888',
        }
        labels = list(fam_totals.keys())
        sizes = list(fam_totals.values())
        wedges, _ = ax.pie(
            sizes, colors=[fam_colors.get(l,'#888') for l in labels],
            startangle=90,
            wedgeprops={'width':0.34,'edgecolor':CREAM,'linewidth':2.5},
        )
        ax.text(0, 0.10, str(sum(sizes)), ha='center', va='center',
                fontsize=24, fontweight='bold', color=NAVY)
        ax.text(0, -0.18, 'council çağrı', ha='center', va='center',
                fontsize=8, color=INK_SOFT)
        ax.text(0, -0.42, f'{n_distinct_families} aktif family',
                ha='center', va='center', fontsize=7.5, color=AMBER,
                fontweight='bold')
        ax.legend(wedges, [f'{l}  {s}' for l,s in zip(labels,sizes)],
                  loc='center left', bbox_to_anchor=(1.05, 0.5),
                  fontsize=8, frameon=False, labelcolor=INK)
    ax.set_title('Council family çeşitliliği')
    plt.tight_layout()
    plt.savefig(out_dir / 'family.png', dpi=170, bbox_inches='tight',
                facecolor=CREAM)
    plt.close()

    # ─── Plot 4: Goal × packet stacked ──────────────────────────────────────
    goals_seen = []; goal_titles = {}
    matrix: dict[str, dict[str, int]] = {}
    for r in goal_pkt:
        if r['key'] not in matrix:
            matrix[r['key']] = {'verified':0,'pending':0,'running':0,'failed':0,'abandoned':0}
            goals_seen.append(r['key'])
            t = (r['title'] or '')[:26]
            goal_titles[r['key']] = t + ('…' if len(r['title'] or '') > 26 else '')
        if r['pstatus'] in matrix[r['key']]:
            matrix[r['key']][r['pstatus']] = r['n']
    fig, ax = plt.subplots(figsize=(8.5, 2.6))
    if goals_seen:
        statuses = ['verified','pending','running','failed','abandoned']
        status_colors = {'verified':SUCCESS,'pending':NAVY,'running':AMBER,
                         'failed':ERROR,'abandoned':INK_FAINT}
        xs = list(range(len(goals_seen)))
        bottoms = [0]*len(goals_seen)
        for s in statuses:
            vals = [matrix[gk][s] for gk in goals_seen]
            ax.bar(xs, vals, bottom=bottoms, color=status_colors[s], label=s,
                   edgecolor='none', width=0.55)
            bottoms = [b+v for b,v in zip(bottoms,vals)]
        # Total label above each
        for i, gk in enumerate(goals_seen):
            total = sum(matrix[gk].values())
            ax.text(i, total+0.5, str(total), ha='center', fontsize=8.5,
                    color=NAVY, fontweight='bold')
        ax.set_xticks(xs)
        ax.set_xticklabels([goal_titles[gk] for gk in goals_seen],
                           fontsize=7.5, rotation=10, ha='right')
        ax.set_ylabel('packet', fontsize=8)
        ax.legend(loc='upper right', fontsize=7.5, framealpha=0.95, ncols=5,
                  bbox_to_anchor=(1.0, 1.18), frameon=False)
    ax.set_title('Goal × packet status')
    plt.tight_layout()
    plt.savefig(out_dir / 'packets.png', dpi=170, bbox_inches='tight',
                facecolor=CREAM)
    plt.close()

    # ─── Plot 5: Cost cumulative ────────────────────────────────────────────
    fig, ax = plt.subplots(figsize=(8.5, 2.1))
    last = 0
    if cost_rows:
        cum_y = [r['cum'] or 0 for r in cost_rows]
        xs = range(len(cum_y))
        ax.plot(xs, cum_y, color=AMBER, linewidth=2)
        ax.fill_between(xs, 0, cum_y, color=AMBER, alpha=0.22)
        last = cum_y[-1]
        # End-of-line label
        ax.annotate(f'\\${last:.3f}', xy=(len(cum_y)-1, last),
                    xytext=(len(cum_y)*0.95, last+0.08),
                    fontsize=9, color=AMBER, fontweight='bold')
    ax.axhline(1.0, color=ERROR, linestyle=(0,(4,3)), linewidth=0.9)
    ax.text(0, 1.02, '$1.00 günlük cap', fontsize=7.5, color=ERROR, va='bottom')
    ax.set_xlabel('çağrı sırası (24h)', fontsize=8)
    ax.set_ylabel('kümülatif $', fontsize=8)
    ax.set_title(f'Kümülatif maliyet  ·  \\${last:.3f} kullanıldı  '
                 f'({100*last:.0f}% cap)')
    ax.set_ylim(0, max(1.15, last*1.2))
    plt.tight_layout()
    plt.savefig(out_dir / 'cost.png', dpi=170, bbox_inches='tight',
                facecolor=CREAM)
    plt.close()

    # ─── LaTeX assembly ─────────────────────────────────────────────────────
    if active_goal:
        ag_title_raw = active_goal['title'] or ''
        ag_title = _esc(ag_title_raw)
        ag_title_short = _trunc_esc(ag_title_raw, 60)
        ag_key = _esc(active_goal['key'])
        ag_template = _esc(active_goal['template'])
        ag_urgency = _esc(active_goal['urgency'])
        ag_intake = _trunc_esc(active_goal['intake_raw'] or '', 360)
        crit_lines = [l.strip().lstrip('-•').strip()
                      for l in (active_goal['acceptance_criteria'] or '').split('\n')
                      if l.strip()][:4]
        crit_items = '\n'.join(f'\\item {_trunc_esc(l, 140)}' for l in crit_lines)
        parents_str = ', '.join(
            f'\\texttt{{{_trunc_esc(p["target_goal"], 32)}}}' for p in parent_links
        ) if parent_links else '\\textit{(yok)}'
    else:
        ag_title = '(no active goal)'; ag_title_short = ag_title
        ag_key = ''; ag_template = ''; ag_urgency = ''
        ag_intake = ''; crit_items = ''; parents_str = ''

    running_rows = []
    now_dt = dt.datetime.now()
    for r in running:
        try:
            started = dt.datetime.strptime(r['started'], '%Y-%m-%d %H:%M:%S')
            elapsed = (now_dt - started).total_seconds()
            eta = max(0, median_dur - elapsed)
            running_rows.append((r['id'][-6:], r['title'][:55],
                                 _fmt_duration(elapsed), _fmt_duration(eta)))
        except Exception:
            running_rows.append((r['id'][-6:], r['title'][:55], '?', '?'))
    running_table = '\n'.join(
        f"\\texttt{{{_esc(rid)}}} & {_esc(t)} & {_esc(el)} & {_esc(eta)} \\\\"
        for rid, t, el, eta in running_rows
    ) or "\\multicolumn{4}{c}{\\textit{(şu an running packet yok)}} \\\\"

    verified_rows = '\n'.join(
        f"{_esc(r['u'])} & \\texttt{{{_esc(r['goal_key'][:16])}…}} & {_esc(r['title'][:60])} \\\\"
        for r in recent_verified
    ) or "\\multicolumn{3}{c}{\\textit{(son 24h verified yok)}} \\\\"

    high_rows = '\n'.join(
        f"{_esc(r['t'])} & \\textbf{{{_esc(r['kind'])}}} & {_esc(r['title'])} \\\\"
        for r in high_thoughts
    ) or "\\multicolumn{3}{c}{\\textit{(HIGH alert yok --- sistem temiz)}} \\\\"

    expensive_rows = '\n'.join(
        f"\\texttt{{{_esc(r['id'][-6:])}}} & {_esc(r['title'][:44])} & {r['calls']} & "
        f"{_esc(_fmt_duration(r['dur_s'] or 0))} & \\${r['cost']:.4f} \\\\"
        for r in expensive
    ) or "\\multicolumn{5}{c}{\\textit{(maliyet datası yok)}} \\\\"

    def _tier_color(t):
        return {'green':'success','yellow':'warn','red':'err'}.get(t, 'inkSoft')

    def _slo_dot(s):
        breached = (s["last_breach_ts"] is not None and
                    (not s["healthy_since_ts"] or
                     s["last_breach_ts"] > s["healthy_since_ts"]))
        return "err" if breached else "success", "BREACH" if breached else "healthy"

    slo_rows = '\n'.join(
        f"\\textcolor{{{_slo_dot(s)[0]}}}{{\\textbullet}} & "
        f"\\texttt{{{_esc(s['slo_name'])}}} & "
        f"{s['last_eval_value']:.3f} & "
        f"{_slo_dot(s)[1]}"
        + (f" ({s['breach_count_24h']}× 24h)" if _slo_dot(s)[1] == 'BREACH' else "")
        + " \\\\"
        for s in slo_states
    ) or "\\multicolumn{4}{c}{\\textit{(no SLO state yet — metrics initialising)}} \\\\"
    n_slo_breaches = sum(1 for s in slo_states if _slo_dot(s)[1] == 'BREACH')

    proposal_rows = '\n'.join(
        f"\\texttt{{{_esc(r['id'][:8])}}} & "
        f"\\textcolor{{{_tier_color(r['tier'])}}}{{{_esc(r['tier'])}}} & "
        f"{_esc(r['status'])} & "
        f"\\texttt{{{_trunc_esc(r['target_path'], 32)}}} & "
        f"{_trunc_esc(r['title'], 55)} \\\\"
        for r in pending_proposals
    ) or "\\multicolumn{5}{c}{\\textit{(bekleyen proposal yok)}} \\\\"
    n_pending_proposals = len(pending_proposals)

    last_tick = _esc(last_master_event['t']) if last_master_event else '(yok)'
    retry_str = (f"\\%{retry_success_pct:.0f}  ({retry_rec}/{retry_total})"
                 if retry_success_pct is not None else "(retry yok)")
    now_str = dt.datetime.now().strftime('%d %B %Y  ·  %H:%M')
    short_date = dt.datetime.now().strftime('%y.%m.%d')
    # Cover mark: oversized amber ψ glyph as decorative brand element.
    cover_mark = "{\\fontsize{120pt}{120pt}\\selectfont\\color{amber}ψ}"

    tex = r"""\documentclass[10pt,a4paper]{article}
\usepackage[a4paper,top=2.0cm,bottom=2.0cm,left=2.0cm,right=2.0cm]{geometry}
\usepackage{fontspec}
\setmainfont{DejaVu Sans}
\setmonofont{DejaVu Sans Mono}[Scale=0.82]
\newfontfamily\titlefont{DejaVu Sans Mono}
\newfontfamily\eyebrowfont{DejaVu Sans Mono}[Scale=0.78,LetterSpace=12.0]
\usepackage{graphicx}
\usepackage{booktabs}
\usepackage{xcolor}
\usepackage{titlesec}
\usepackage{tabularx}
\usepackage{enumitem}
\usepackage[most]{tcolorbox}
\usepackage{fancyhdr}
\usepackage{lastpage}
\usepackage[hidelinks]{hyperref}
\usepackage{microtype}
\usepackage{tikz}
\usepackage{needspace}

% ─── Brand palette ─────────────────────────────────────────────────────
\definecolor{navy}{HTML}{0B0E1A}
\definecolor{navyTwo}{HTML}{161B2E}
\definecolor{amber}{HTML}{E8A428}
\definecolor{amberSoft}{HTML}{F2C26B}
\definecolor{cream}{HTML}{FAFAF7}
\definecolor{warmwhite}{HTML}{F0EFE8}
\definecolor{ink}{HTML}{1A1D2E}
\definecolor{inkSoft}{HTML}{5A6075}
\definecolor{inkFaint}{HTML}{9AA0B5}
\definecolor{rule}{HTML}{D9D5C9}
\definecolor{success}{HTML}{2D8F4A}
\definecolor{warn}{HTML}{D89818}
\definecolor{err}{HTML}{C9453F}

\pagecolor{cream}
\color{ink}

% ─── Footer ────────────────────────────────────────────────────────────
\pagestyle{fancy}
\fancyhf{}
\renewcommand{\headrulewidth}{0pt}
\renewcommand{\footrulewidth}{0pt}
\fancyfoot[L]{\footnotesize\color{inkFaint}\titlefont karpathy\,/\,autonomous}
\fancyfoot[C]{\color{amber}\large\textbf{ψ}}
\fancyfoot[R]{\footnotesize\color{inkFaint}""" + short_date + r"""\,\,·\,\,\thepage\,/\,\pageref*{LastPage}}

% ─── Section heading: amber eyebrow + big bold title + amber underline
\titleformat{\section}
  [block]
  {\sffamily\normalsize\bfseries\color{navy}}
  {}
  {0pt}
  {\Large}
  [\vspace{1pt}\color{rule}\hrule height 0.5pt]
\titlespacing*{\section}{0pt}{18pt}{6pt}

\setlength{\parindent}{0pt}
\setlength{\parskip}{3pt}

% ─── Custom commands ───────────────────────────────────────────────────
\newcommand{\eyebrow}[2]{%
  \needspace{6\baselineskip}%
  {\eyebrowfont\color{amber}\footnotesize\MakeUppercase{#1\,\,·\,\,#2}}\par%
  \vspace{-2pt}%
  \nopagebreak%
}

\newcommand{\chartcaption}[1]{%
  {\footnotesize\color{inkSoft}\itshape #1}\par%
  \vspace{3pt}%
}

% Cover banner — navy block w/ amber accent stripe
\newtcolorbox{cover}{
  enhanced, boxrule=0pt, frame hidden,
  colback=navy, coltext=warmwhite,
  arc=0pt, sharp corners,
  left=22pt, right=22pt, top=18pt, bottom=18pt,
  borderline north={2pt}{0pt}{amber},
  borderline south={1pt}{0pt}{amber},
}

% Metric tile
\newtcolorbox{metric}{
  enhanced, boxrule=0pt, frame hidden,
  colback=warmwhite, coltext=ink,
  arc=4pt, left=10pt, right=10pt, top=8pt, bottom=10pt,
}

% Highlighted info card — amber left-rail
\newtcolorbox{rail}{
  enhanced, boxrule=0pt, frame hidden,
  colback=warmwhite, coltext=ink,
  arc=0pt, sharp corners=east,
  left=14pt, right=12pt, top=10pt, bottom=10pt,
  borderline west={3pt}{0pt}{amber},
}

% Soft note card
\newtcolorbox{note}{
  enhanced, boxrule=0.5pt,
  colback=cream, colframe=rule,
  arc=3pt, left=10pt, right=10pt, top=8pt, bottom=8pt,
}

\begin{document}

% ════════════════════════════════════════════════════════════════════════
% COVER
% ════════════════════════════════════════════════════════════════════════
\begin{cover}
\begin{minipage}[c]{0.70\linewidth}
\raggedright
{\eyebrowfont\color{amber}\small\MakeUppercase{autonomous status report}}\\[8pt]
{\titlefont\fontsize{42pt}{46pt}\selectfont\bfseries\color{warmwhite}karpathy}\\[6pt]
{\titlefont\large\color{amberSoft}— v0.6\,/\,faz 9.5  ·  Lenovo daemon}\\[14pt]
{\color{warmwhite}\small\texttt{""" + _esc(now_str) + r"""}}\\[3pt]
{\color{amberSoft}\footnotesize aktif odak  →  \color{warmwhite}\textbf{""" + ag_title_short + r"""}}
\end{minipage}\hfill
\begin{minipage}[c]{0.28\linewidth}
\centering
""" + cover_mark + r"""
\end{minipage}
\end{cover}

\vspace{12pt}

% ════════════════════════════════════════════════════════════════════════
% METRIC STRIP — 4 hero numbers
% ════════════════════════════════════════════════════════════════════════
\noindent
\begin{minipage}[t]{0.245\linewidth}
\begin{metric}
{\eyebrowfont\color{inkFaint}\scriptsize 24H ÇAĞRI}\\[4pt]
{\titlefont\fontsize{26pt}{28pt}\selectfont\bfseries\color{navy}""" + str(total_calls) + r"""}\\[2pt]
{\footnotesize\color{inkSoft}LLM toplam}
\end{metric}
\end{minipage}\hfill
\begin{minipage}[t]{0.245\linewidth}
\begin{metric}
{\eyebrowfont\color{inkFaint}\scriptsize 24H MALİYET}\\[4pt]
{\titlefont\fontsize{26pt}{28pt}\selectfont\bfseries\color{amber}\$""" + f"{total_cost:.3f}" + r"""}\\[2pt]
{\footnotesize\color{inkSoft}\$1.00 cap / """ + f"{100*total_cost:.0f}" + r"""\% kullanıldı}
\end{metric}
\end{minipage}\hfill
\begin{minipage}[t]{0.245\linewidth}
\begin{metric}
{\eyebrowfont\color{inkFaint}\scriptsize SUBSCRIPTION}\\[4pt]
{\titlefont\fontsize{26pt}{28pt}\selectfont\bfseries\color{success}""" + f"{sub_pct:.0f}" + r"""\%}\\[2pt]
{\footnotesize\color{inkSoft}pay (\$0 marjinal)}
\end{metric}
\end{minipage}\hfill
\begin{minipage}[t]{0.245\linewidth}
\begin{metric}
{\eyebrowfont\color{inkFaint}\scriptsize ŞU AN RUNNING}\\[4pt]
{\titlefont\fontsize{26pt}{28pt}\selectfont\bfseries\color{navyTwo}""" + str(len(running)) + r"""}\\[2pt]
{\footnotesize\color{inkSoft}median süre """ + _fmt_duration(median_dur) + r"""}
\end{metric}
\end{minipage}

% ════════════════════════════════════════════════════════════════════════
% 01 · BAĞLAM — active goal
% ════════════════════════════════════════════════════════════════════════
\section*{}
\eyebrow{bölüm 01}{bağlam}
\section*{Aktif Goal}

\begin{rail}
\textbf{\large """ + ag_title + r"""}\\[3pt]
{\footnotesize\color{inkSoft}\texttt{""" + ag_key + r"""}  ·  template \textbf{""" + ag_template + r"""}  ·  urgency \textbf{""" + ag_urgency + r"""}  ·  parent  """ + parents_str + r"""}

\vspace{8pt}
{\small\textit{Intake özet}}\\[2pt]
\small """ + ag_intake + r"""

\vspace{6pt}
{\small\textit{Acceptance criteria}}
\begin{itemize}[leftmargin=14pt,itemsep=2pt,topsep=2pt,parsep=0pt]
""" + crit_items + r"""
\end{itemize}
\end{rail}

% ════════════════════════════════════════════════════════════════════════
% 02 · AKTİVİTE
% ════════════════════════════════════════════════════════════════════════
\eyebrow{bölüm 02}{aktivite}
\section*{Saatlik LLM Çağrıları + Kümülatif Maliyet}

\includegraphics[width=\linewidth]{timeline.png}

\chartcaption{Lacivert = normal aktivite · amber = günün tepe saati · kırmızı + ok = stall (varsa). Tepe genelde manuel tetik veya council burst'e işaret eder.}

\vspace{4pt}
\includegraphics[width=\linewidth]{cost.png}

\chartcaption{Maliyet eğrisi düz çıkışlı: subscription-primary politika sayesinde her LLM çağrısı \$0. Paid API sadece fallback'te tetiklenir; kırmızı çıkış noktası odur.}

% ════════════════════════════════════════════════════════════════════════
% 03 · AJAN SAĞLIĞI
% ════════════════════════════════════════════════════════════════════════
\eyebrow{bölüm 03}{ajan sağlığı}
\section*{Provider Mix + Council Family Çeşitliliği}

\noindent
\begin{minipage}[t]{0.60\linewidth}
\vspace{0pt}
\includegraphics[width=\linewidth]{providers.png}

\chartcaption{Yeşil bar = subscription pay (\$0). Kırmızı = paid API. Ratio sub yönündeyse marjinal maliyet düşük.}
\end{minipage}\hfill
\begin{minipage}[t]{0.38\linewidth}
\vspace{0pt}
\includegraphics[width=\linewidth]{family.png}

\vspace{4pt}
\begin{note}
{\footnotesize
\textbf{Devil's Advocate}: """ + str(n_distinct_families) + r""" farklı family aktif → council çeşitliliği sağlanmış. Tek family = monoculture = critic disrupt edemez.\\[4pt]
\textbf{Auto-retry başarı}: \textcolor{success}{""" + retry_str + r"""} \emph{(failed → retried → verified)}
}
\end{note}
\end{minipage}

% ════════════════════════════════════════════════════════════════════════
% 04 · ŞU AN
% ════════════════════════════════════════════════════════════════════════
\eyebrow{bölüm 04}{şu an}
\section*{Aktif Running Packet'ler}

{\footnotesize
\begin{tabularx}{\linewidth}{@{}l X r r@{}}
\toprule
\textbf{id} & \textbf{başlık} & \textbf{geçen} & \textbf{eta} \\
\midrule
""" + running_table + r"""
\bottomrule
\end{tabularx}}

\chartcaption{ETA = median verified-packet süresi (""" + _fmt_duration(median_dur) + r""") − geçen süre. Negatifse muhtemelen council/critic son tur veya packet ortalamadan uzun.}

\section*{Goal × Packet Durumu}

\includegraphics[width=\linewidth]{packets.png}

\chartcaption{Yeşil = verified · navy = pending · amber = running · kırmızı = failed · gri = abandoned. Üstteki rakamlar toplam packet sayısıdır.}

% ════════════════════════════════════════════════════════════════════════
% 05 · ÇIKTI
% ════════════════════════════════════════════════════════════════════════
\eyebrow{bölüm 05}{çıktı}
\section*{Son 24h — Verified Findings}

{\footnotesize
\begin{tabularx}{\linewidth}{@{}l l X@{}}
\toprule
\textbf{zaman} & \textbf{goal} & \textbf{başlık} \\
\midrule
""" + verified_rows + r"""
\bottomrule
\end{tabularx}}

\section*{En Pahalı 3 Packet}

{\footnotesize
\begin{tabularx}{\linewidth}{@{}l X r r r@{}}
\toprule
\textbf{id} & \textbf{başlık} & \textbf{call} & \textbf{süre} & \textbf{cost} \\
\midrule
""" + expensive_rows + r"""
\bottomrule
\end{tabularx}}

\chartcaption{Genelde chairman / synthesis / verdict tipindeki packet'ler pahalıdır (çoklu council brain × propose + critic + vote).}

% ════════════════════════════════════════════════════════════════════════
% 06A · SLO STATUS  (Faz 2B — self-metrics layer)
% ════════════════════════════════════════════════════════════════════════
\needspace{10\baselineskip}
\eyebrow{bölüm 06a}{slo durum}
\section*{Service Level Objectives  ·  """ + str(n_slo_breaches) + r""" breach}

{\footnotesize
\begin{tabularx}{\linewidth}{@{}c l r X@{}}
\toprule
\textbf{durum} & \textbf{slo} & \textbf{son değer} & \textbf{not} \\
\midrule
""" + slo_rows + r"""
\bottomrule
\end{tabularx}}

\chartcaption{karpathy kendi performansını 7 SLO ile izliyor: cost\_burn, family\_diversity (entropy bits), retry\_success, failure\_rate, workers\_wedged, throughput, unhandled\_events. Breach → HIGH alert thought (cooldown 2-24h per SLO). Schema v3 \texttt{karpathy\_metrics} + \texttt{karpathy\_slo\_state}.}

% ════════════════════════════════════════════════════════════════════════
% 06B · SELF-IMPROVE PROPOSALS  (auditor → Alperen review queue)
% ════════════════════════════════════════════════════════════════════════
\needspace{8\baselineskip}
\eyebrow{bölüm 06b}{self-improve}
\section*{karpathy'den """ + str(n_pending_proposals) + r""" iyileştirme önerisi}

{\footnotesize
\begin{tabularx}{\linewidth}{@{}l l l l X@{}}
\toprule
\textbf{id} & \textbf{tier} & \textbf{durum} & \textbf{hedef} & \textbf{başlık} \\
\midrule
""" + proposal_rows + r"""
\bottomrule
\end{tabularx}}

\chartcaption{Tier: \textcolor{success}{green} = ≤30 satır, allowlist hedefi (test geçerse auto-apply uygun); \textcolor{warn}{yellow} = daha geniş değişiklik, mail+onay gerekli; \textcolor{err}{red} = denylist hedefi (manuel apply). \texttt{karpathy proposal show <id>} → detay; \texttt{karpathy proposal apply <id>} → uygula.}

% ════════════════════════════════════════════════════════════════════════
% 07 · UYARILAR (high thoughts)
% ════════════════════════════════════════════════════════════════════════
\needspace{8\baselineskip}
\eyebrow{bölüm 07}{uyarılar}
\section*{HIGH Öncelikli Thoughts}

{\footnotesize
\begin{tabularx}{\linewidth}{@{}l l X@{}}
\toprule
\textbf{zaman} & \textbf{tür} & \textbf{başlık} \\
\midrule
""" + high_rows + r"""
\bottomrule
\end{tabularx}}

\vspace{12pt}

\begin{note}
{\footnotesize\color{inkSoft}
\textbf{\color{navy}Sistem sağlığı.}  Son master tick: \texttt{""" + last_tick + r"""}  ·  stall watchdog aktif (90dk sessizlik + open packets → HIGH thought, 6h cooldown)  ·  cost cap \$1.00/24h  ·  subscription-primary policy (paid API fallback only)  ·  cross-goal context inheritance via \texttt{cross\_goal\_link}.
}
\end{note}

\eyebrow{bölüm 08}{sonraki adımlar}
\section*{Beklenen Aktivite}

\begin{rail}
\small
\textbf{Daemon kadansı.}  Tick aralığı 5dk, sonraki tick \,$\sim$\,1--5dk içinde. Median packet süresi \textbf{""" + _fmt_duration(median_dur) + r"""}; """ + str(len(running)) + r""" aktif paket bu pencerede bitebilir.

\vspace{4pt}
\textbf{Director'un olası sonraki spawn'ları.}  Evidence packet'leri verified olduğunda director şablona göre \emph{synthesis} → \emph{chairman} → \emph{pessimist pre-mortem} → \emph{final verdict} sırasıyla yeni packet'ler üretir. Her spawn cross-goal context inheritance ile parent goal'un top-N verified primary finding'ini otomatik prepend eder.

\vspace{4pt}
\textbf{Maliyet projeksiyonu.}  Şu anki """ + f"\\${total_cost:.3f}" + r""" / 24h tempoyla aylık ekstrapolasyon \,$\approx$\, """ + f"\\${total_cost*30:.2f}" + r""" --- subscription pay \%""" + f"{sub_pct:.0f}" + r""" sayesinde paid API'a giden kısım ufak.

\vspace{4pt}
\textbf{Sıradaki digest.}  Mailer min-interval 60dk + daily cap 6; yeni substantif finding gelirse veya HIGH thought emit olursa daha erken tetiklenir (min-interval bypass). Her digest'e bu PDF rapor otomatik attach edilir.
\end{rail}

\end{document}
"""

    tex_path = out_dir / 'report.tex'
    tex_path.write_text(tex)

    cwd = os.getcwd()
    try:
        os.chdir(out_dir)
        for _ in range(2):
            result = subprocess.run(
                ['xelatex', '-interaction=nonstopmode', '-halt-on-error', 'report.tex'],
                capture_output=True, text=True, timeout=60,
            )
            if result.returncode != 0:
                (out_dir / 'compile-error.log').write_text(
                    result.stdout + '\n---STDERR---\n' + result.stderr)
                return None
    finally:
        os.chdir(cwd)

    pdf = out_dir / 'report.pdf'
    return pdf if pdf.exists() else None
