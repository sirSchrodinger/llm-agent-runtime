# karpathy — Mimari

**Başlangıç:** 21 May 2026. **Konum:** `~/karpathy/`. **Daemon host:** Lenovo
(always-on). **Frontend:** TBD (Tauri vs Textual vs hybrid — UI fork bekliyor).

## Misyon

Alperen bir hedef tarif eder; sistem kendisini master → director → worker
hiyerarşisinde parçalara böler; cross-family LLM panelinden geçirip kalite
kontrolü uygular; idle saatte de proaktif "şunu düşündüm" notları üretir.

## papers-net'ten gelen dersler (re-implement, copy DEĞİL)

**Korunur:**
- Event bus merkezli sinir sistemi
- Per-domain director kişiliği (artık per-goal)
- Worker = primary + cross-family verify
- Mailbox (agent ↔ agent)
- Three-tier dispatcher (free → cheap → expensive)
- Subscription-first cost model (claude_sub = $0)
- MoA + Jury patterns
- Audit trail (master_decisions)

**Düzeltilir:**
1. Tight coupling to "paper" → generalize "goal".
2. Subprocess CLI primary → SDK direct (cache_control için), CLI fallback.
3. Sync DB-poll bus → async + WebSocket fan-out.
4. Flat memory blob → episodic / semantic / procedural / working ayrı.
5. Status-only web UI → live Inbox + canlı badge + chat (UI seçimi pending).
6. No ideator → first-class.
7. No narrator → first-class.
8. No executor → first-class.
9. Brittle daemon → proper watchdog + telemetry + cost throttling.
10. No self-improve closure → meta template + git commit.

## Karpathy LLM Council entegrasyonu

`brains/council.py` — anonymized 3-stage:
1. Propose (N model paralel, bağımsız)
2. Rank (her model peer'ları **anonim** sıralar + critique)
3. Chairman (designated, rotasyon) ranking weight'leriyle sentez

Sub-quota yandığında panel daralır. T3 (yüksek-stake) packet'larda otomatik.

## Repo ağacı

```
~/karpathy/
├── pyproject.toml
├── karpathy.db
├── karpathy/                       # Python package
│   ├── cli.py                      # CLI (Faz 0)
│   ├── core/                       # sinir sistemi
│   │   ├── db.py                   # ✓ Faz 0
│   │   ├── goal.py                 # ✓ Faz 0
│   │   ├── events.py               # Faz 2
│   │   ├── mailbox.py              # Faz 2
│   │   ├── memory.py               # Faz 2
│   │   └── telemetry.py            # Faz 1
│   ├── brains/                     # Faz 1
│   │   ├── provider.py
│   │   ├── claude_api.py / claude_sub.py
│   │   ├── openai_api.py / codex_cli.py
│   │   ├── gemini_api.py / gemini_cli.py
│   │   ├── deepseek.py / openrouter.py
│   │   ├── council.py              # Karpathy 3-stage
│   │   ├── moa.py
│   │   ├── jury.py
│   │   └── router.py
│   ├── agents/                     # Faz 2-5
│   │   ├── base.py
│   │   ├── master.py / director.py / worker.py
│   │   ├── ideator.py / narrator.py
│   │   ├── critic.py / referee.py
│   │   └── executor.py
│   └── server/                     # Faz 6 (UI fork sonrası karara göre)
├── goals/<goal-key>/
│   ├── goal.md
│   ├── packets/<id>.md
│   ├── findings/<id>.md
│   ├── transcripts/<id>.jsonl
│   └── state.yaml
├── templates/                      # Faz 3
├── prompts/                        # Faz 1+
├── migrations/                     # ✓ 001_schema_v1.sql
├── bin/                            # CLI launchers
├── systemd/                        # daemon units
├── tests/
└── docs/
```

## Faz planı

| Faz | İçerik | Süre | Smoke |
|---|---|---|---|
| **0** | Skeleton: dizin + DB schema + minimal CLI | 30-60 dk | `karpathy goal add "X"` |
| **1** | Brain layer: provider + council + moa + jury + router + quota watchdog | 1-2 gün | `karpathy ask "X"` → council yanıt |
| **2** | Event bus + Master tick + Worker + systemd timer | 1-2 gün | `karpathy tick` → packet running → finding |
| **3** | Director + goal lifecycle + templates | 1 gün | goal → decompose → 3 packet → integrate |
| **4** | Ideator + Narrator | 1-2 gün | idle 15dk → thought → /inbox |
| **5** | Executor + MCP | 1 gün | "screenshot al + raporla" goal'u |
| **6** | Frontend (UI fork) | 2-3 gün | desktop/TUI/web canlı |
| **7** | Self-improve loop + git | 1 gün | "ideator gürültülü" goal'u kendini düzeltsin |
| **8** | papers-net migrate | 0.5 gün | paper → research-template goal |

## DB Schema v1 özet

- `goals` (key, title, template, status, urgency, acceptance, intake)
- `packets` (id, goal_key, type, status, assigned_to, verify_by, body_path)
- `findings` (packet_id, role, agent, content_path, cost, latency, cache_hit)
- `events` (kind, goal_key, packet_id, payload, ts, handled_at)
- `mailbox` (from, to, kind, subject, body, thread_id)
- `memory_episodic / semantic / procedural / working` (4 ayrı tablo)
- `cross_goal_link` (explicit cross-goal sharing permission)
- `agent_state` (per-agent live status)
- `telemetry` (her brain call'da cost + latency + cache_hit)
- `master_decisions` (audit trail)
- `thoughts` (ideator outputs)

Detay: `migrations/001_schema_v1.sql`.

## Yasaklar

- Sonnet primary/verify (project-wide).
- claude_sub haftalık quota'yı yakacak hacimde primary.
- "Yarın bakarım" planlama.
- Admirasyon kodası.
- macOS estetiği dışında dizayn.
- Topbar nav unutmak (yeni route eklenirken).
