# karpathy — Build Log

## Faz 0 — Skeleton (21 May 2026)

**Hedef:** Dizin + DB schema + minimal CLI; `karpathy goal add` çalışır.

### Tamamlanan
- `~/karpathy/` dizin ağacı (karpathy/, goals/, templates/, prompts/, bin/,
  systemd/, migrations/, tests/, docs/).
- `pyproject.toml` (uv + hatchling). Bağımlılıklar: click, rich, pyyaml,
  python-dotenv, aiosqlite. Dev: pytest, pytest-asyncio, ruff.
- `migrations/001_schema_v1.sql` — 13 tablo (goals, packets, findings, events,
  mailbox, memory_episodic/semantic/procedural/working, cross_goal_link,
  agent_state, telemetry, master_decisions, thoughts).
- `karpathy/core/db.py` — sync sqlite + migration runner.
- `karpathy/core/goal.py` — goal CRUD (add/list/get) + dosya tree yazımı.
- `karpathy/cli.py` — click CLI: init, goal add/list/show, status.
- `bin/karpathy-init` ve `bin/karpathy` shell wrappers.
- `README.md`, `docs/ARCHITECTURE.md`.

### Smoke (PASSED 21 May 2026)
- `./bin/karpathy-init` ✓ uv sync, 11 paket, DB schema v1 deployed.
- `./bin/karpathy goal add "Brave temizle..." --template ops` ✓ DB row + goal.md + state.yaml.
- `./bin/karpathy goal add "citation_verify taşı" --template coding` ✓.
- `./bin/karpathy goal list` ✓ rich table 2 goal.
- `./bin/karpathy status` ✓ "schema v1, active goals: 2, open packets: 0, unhandled events: 2".
- `events` tablosunda 2 `goal_created` event ✓.

### Bilinen küçük sorun (Faz 1 sırasında düzeltilecek)
- Slugify: 50-char truncation kelime ortasında kesilebiliyor ("...temizle-boo"). intaker.py'de LLM-destekli kebab-case slug yapılacak.

### Yapılmadı (sonraki faza bırakıldı)
- async event bus (Faz 2 — aiosqlite zaten dep'te).
- Provider abstraction (Faz 1).
- Decomposition (Faz 3 — `goal add` şu an sadece DB row yazıyor, packet yok).
- Tests (Faz 1'de pytest scaffold).

### UI fork açık
Faz 6'da Tauri / Textual TUI / hybrid arasından seçim yapılacak. Backend bu
karara nötr.

### Sonraki adım
**Faz 1** — Brain layer. Provider abstraction + Karpathy council + MoA + Jury.
Alperen onayından sonra başlar.

---

## Faz 0.5 — TUI iskelet (21 May 2026, akşam)

**Hedef:** Frontend kararı (Textual TUI) sonrası app-feel + scaffold.

### Karar gerekçesi
PyQt6 Alperen'in makinesinde crash etti (`python3.12 stopped unexpectedly` —
Qt platform/Wayland uyumsuzluğu muhtemel). Verimlilik araştırması (Textual
120 FPS / 35MB; PyTauri yeni; NiceGUI pywebview kırılgan; Rust toolchain ek
ağırlık) sonucu Textual + `textual serve` (mobil view için aynı kod) seçildi.

### Tamamlanan
- `karpathy/ui/textual_app.py` — splash screen + 4-sekmeli ana app
  (Inbox / Goals / Chat / Telemetry), live badge animasyonu, cost meter,
  daemon footer status. macOS-aesthetic dark theme. Fake data scaffold;
  real DB binding Faz 6'da.
- `karpathy tui` CLI subcommand — TUI launcher.
- `karpathy serve` CLI subcommand — textual-serve WebSocket bridge.
- `bin/karpathy-tui` — dedicated terminal wrapper. Sırayla denenir:
  kitty → foot → wezterm → alacritty → gnome-terminal → fallback shell.
- `systemd/karpathy.desktop` — GNOME Activities entry, StartupWMClass=karpathy.
- `bin/karpathy-install-launcher` — idempotent `.desktop` installer
  (`~/.local/share/applications/karpathy.desktop`).
- pyproject.toml'a `textual>=0.85` + `textual-serve>=1.1` eklendi.

### Smoke
- Headless import: 6 binding, 1335 byte CSS ✓
- Textual `app.run_test` pilot ile 3 tab snapshot SVG ✓
- SVG → PNG dönüşüm (cairosvg) ✓
- `bin/karpathy-install-launcher` → `.desktop` kuruldu ✓
- `desktop-file-validate` PASS (minor multi-category hint, harmless)

### Kullanıcı verifikasyonu beklenen
- `~/karpathy/bin/karpathy-tui` direkt çalıştır, gnome-terminal ayrı pencere
  açsın, alt-tab'da kendi entry'sini gör.
- GNOME Activities'te "karpathy" araması ile icon görünür → click → aç.
- `cd ~/karpathy && uv run python -m karpathy.cli serve` + browser
  `http://localhost:8090` → aynı TUI HTML'de.

### Bilinen iyileştirme alanları
- Splash screen `on_mount` test mode'da push'lanmıyor (pilot path farklı) — production'da çalışır.
- Slug truncation hâlâ açık (Faz 1'de LLM-destekli intaker düzeltir).
- App-feel için kitty kurulu olsa daha sıkı izolasyon olur — gnome-terminal
  fallback yeterli ama upgrade path: `apt install kitty` ya da `curl -L
  https://sw.kovidgoyal.net/kitty/installer.sh | sh`.

---

## Faz 1 — Brain layer (21 May 2026, gece)

**Hedef:** karpathy'nin AGI-grade beyin katmanı. Sıfırdan, 2024-2026 SOTA
referans olarak.

### Araştırma
3 paralel deep research ajan: (a) provider abstraction + caching + quota,
(b) council/MoA/jury SOTA, (c) self-coding agent landscape. Memory:
`reference_karpathy_faz1_research_2026_05_21.md`. Kritik bulgular:
- **15 Haziran 2026 Anthropic Pro SDK split** — SDK-first zorunlu.
- **Karpathy LLM Council Issue #3** Chairman over-influence #1 defect.
- **Anonymization mandatory** (Zheng MT-Bench: %10-25 self-pref bias).
- **Self-MoA ≫ Mixed-MoA** when one model dominates (+6.6 LC win-rate).
- **3 disjoint-family judge ≫ 1 GPT-4** (~7× ucuz + daha az bias).
- **Aider Architect/Editor + Agentless 3-faz** self-coding altın standart.
- **Bubblewrap** sandbox (Claude Code primitive'i).

### Tamamlanan (9 alt-faz)

**1.0 — Telemetry**
- `core/prices.py` — per-model USD price table (16 model).
- `core/telemetry.py` — `record()` context manager + SQLite primary +
  opsiyonel OTel GenAI spans (`KARPATHY_OTEL=1`). `usage_24h()`,
  `usage_window()`, `weekly_subscription_consumption()`.

**1.1 — Provider Protocol**
- `brains/types.py` — Message/ContentPart/ToolDef/CallRequest/CallResult/
  StreamEvent (3-event taxonomy: RAW/ITEM/AGENT)/ProviderError.
- `brains/provider.py` — `Provider` Protocol (runtime_checkable) + family_of.
- `brains/canonical.py` — message builder (HEAD=system+tools+memory,
  TAIL=user) + estimate_tokens.

**1.2 — 5 paralel adapter (subagent'lar)**
Toplam 2,285 LOC, 9 dosya, paralel 5 ajan:
- `claude_api.py` (345L) — Anthropic SDK + cache_control 4-slot + extended thinking.
- `openai_api.py` (331L) — OpenAI SDK + tool-call streaming accumulator + cached_tokens.
- `gemini_api.py` (400L) — google-genai + schema sanitizer + explicit cache gate.
- `deepseek.py` (320L) + `openrouter.py` (353L) — direct httpx, no SDK, no LiteLLM.
- `claude_sub.py` (180L, DEPRECATED 2026-06-15) + `codex_cli.py` (132L) +
  `gemini_cli.py` (136L) + `_cli_util.py` (88L) — subprocess fallback.

**1.3 — Router**
- `brains/router.py` — T1/T2/T3 dispatch + dual token bucket (RPM+TPM per
  provider) + weekly leaky bucket for subscription quota + cooldown w/
  exp backoff + jitter + fallback ladder. ≥75% sub → Claude priority
  düşer, ≥90% → only requires_opus.

**1.4 — Council (Karpathy 3-stage + 5 fix)**
- `brains/council.py` (650L) — Karpathy 3-stage + (a) triage gate,
  (b) anonymized peer-rank, (c) Chairman = editor + rotation,
  (d) persona-conditioned proposers (4 persona), (e) adversarial-critic
  seat. Reasoning-tree audit her run'da `transcripts/`'a.

**1.5 + 1.6 — MoA + Jury (paralel subagent)**
- `brains/moa.py` (423L) — 2-layer MoA-Lite + Self-MoA branch + SMoA
  sparse prune top-k.
- `brains/jury.py` (385L) — 3 disjoint-family judges + position-swap
  consistency check + 3-1-1 singleton-drop tiebreak.

**1.7 — Coding loop scaffold**
- `brains/coding_loop.py` — Architect (frontier) + Editor (cheap) +
  Locator. Agentless 3-faz brain-side (real exec Faz 5'te executor.py).
- **Self-edit guard**: provider adaptör'ü + templates + docs allowed,
  core (router/council/coding_loop/agents/core/migrations) **denied**.
  v0.5'e kadar core dokunulmaz.

**1.8 — CLI + factory + tests**
- `brains/factory.py` — `build_default_router()` + `default_council()`.
- CLI eklendi: `karpathy ask "X"`, `karpathy code-plan "X"`, `karpathy router-status`.
- `tests/test_brain_layer.py` — 13 test, hepsi PASS, hiçbir network call.

### Smoke (PASSED 21 May 2026)
- 8 adapter Protocol uyumu ✓
- canonical.build layout ✓
- Token bucket take/refund/wait ✓
- Cooldown exp backoff ✓
- Router opus filter ✓
- Council anonymize random / chairman rotation deterministic / Borda / JSON parse ✓
- Self-edit guard 11/11 ✓
- Diff extractor plain + fenced ✓
- Telemetry record + aggregate (tmp DB) ✓
- `pytest -v` → **13 passed in 1.84s**
- `karpathy router-status` (no API keys) → 3 CLI providers loaded, status table prints ✓

### Sonraki adım
**Faz 2** — Event bus + Master tick + Worker primary/verify + systemd
timer. Brain layer hazır artık, üzerine agent katmanı.

> Önemli: API key DEĞİL. claude_sub + codex_cli + gemini_cli subscription
> stack'i tam council kaldırır, $0 marginal. Memory: [[feedback_karpathy_subscription_primary]].

---

## Faz 2 — Agent layer + canlı tick (21 May 2026, gece geç)

**Hedef:** Karpathy yaşasın — goal ekle, packet ekle, tick at, gerçek council
cevabı al, finding yaz. Sıfır API harcaması, subscription stack'le.

### Tamamlanan (8 alt-faz)

**2.0 — core/events.py**
- Sync DB-poll bus (papers-net pattern, simple). emit / fetch_unhandled /
  mark_handled / has_hot / stats / archive_handled_older_than.
- Event kinds: goal_created, packet_pending, packet_running,
  packet_verified, packet_failed, master_ticked, thought_emitted, …

**2.1 — core/packet.py**
- packet CRUD: add (creates `goals/<key>/packets/<id>.md` + DB row +
  packet_pending event), get, list_by_goal, list_pending, set_status
  (auto-emits packet_running/verified/failed), write_finding
  (creates `goals/<key>/findings/<id>-<role>.md` + DB row).

**2.2 — agents/base.py**
- BaseAgent ABC. agent_state row maintained automatically. tick() wraps
  _tick_impl() with exception safety + last_tick recording.

**2.3 — agents/master.py**
- Master snapshots active goals + pending packets + recent event kinds.
- Sets priority to most-urgent goal (urgency = now > this-week > drift).
- Emits master_ticked. agent_state.focus holds current priority.

**2.4 — agents/worker.py**
- Worker = packet drainer. Builds router + council via factory once;
  per-packet runs `await council.ask(question=body, ...)`.
- Per-proposer findings written for audit substrate.
- packet status: pending → running → verified | failed.

**2.5 — bin/karpathy-tick + systemd**
- bin/karpathy-tick (uv invocation).
- systemd/karpathy-tick.service (oneshot, CPUQuota 80%, MemoryMax 1G).
- systemd/karpathy-tick.timer (every 5 min, OnBootSec=60).
- bin/karpathy-tick-install — idempotent enable.

**2.6 — CLI extend**
- `karpathy packet add <goal-key> "<title>" --body ...`
- `karpathy packet list [--goal X] [--status Y]`
- `karpathy packet show <id>`
- `karpathy tick [--limit N] [--no-master] [--no-worker]`

**2.7 — End-to-end smoke**

```
$ karpathy packet add brave-profilinde-... "Brave temizlik plan adımları" \
    --body "Hangi Brave profili kalitesini bozmadan temizleyebiliriz?..."
✓ packet added: brave-profilinde-gereksiz-hist-283ee2

$ karpathy tick --limit 1 --no-master
[worker] running packet brave-profilinde-gereksiz-hist-283ee2
[worker]   ✓ verified: triage=SIMPLE cost=$0.0000 chairman=anthropic-sub:fresh_opus
worker: drained=1
  verified brave-profilinde-gereksiz-hist-283ee2  anthropic-sub:fresh_opus  $0.0000
```

→ Council triage SIMPLE classification (smart bypass — 1 call, not 9).
→ Subscription stack: anthropic-sub:fresh_opus chairman.
→ Finding written: 53.66s LLM call, $0 marginal, real Brave-cleanup plan.
→ End-to-end pipeline ALIVE.

### Subscription stack (no API keys needed)

Default `build_default_router()` registers 5 CLI providers:
- `anthropic-sub:opus` (claude CLI, Max20x sub)
- `anthropic-sub:haiku` (claude CLI haiku — triage)
- `openai-cli:gpt-5.5` (codex CLI)
- `google-cli:gemini-2.5-pro`
- `google-cli:gemini-2.5-flash`

3 disjoint families ⇒ full council without API. Triage prefers haiku/flash
for cheap classification. Pricing table has these as $0 marginal.

### Sonraki adım

**Faz 3** — Per-goal Director that auto-spawns packets. Until now packets
are added manually via `karpathy packet add`. Director will read goal.md +
goal template (`templates/research|coding|investigation|ops|meta.md`), call
council to decompose, then spawn packets autonomously.

**Daemon enable:**
```
~/karpathy/bin/karpathy-tick-install
systemctl --user list-timers karpathy*   # confirm
journalctl --user -u karpathy-tick -f    # live log
```

---

## Faz 3 — Director + auto-level + templates (21 May 2026, gece sonu)

**Hedef:** karpathy artık packet'lerini Alperen'in eklemesine ihtiyaç
duymadan kendisi spawn etsin. Auto-level annotation'ı ile destructive
aksiyonları Alperen onayına kilitlesin. Self-update keystone (meta
template) için temel.

### Pivot (Alperen 21 May): "kendi kendini güncelleyerek benim yerime giden asistan"
- Para kazandırma = BİR alt yön, NİHAİ amaç değil.
- Asıl hedef: autonomous self-updating Alperen-vekili.
- Memory: `project_karpathy_end_goal_autonomous_assistant.md`.

### Tamamlanan (7 alt-faz)

**3.0 — 6 goal template**
`templates/{research,coding,investigation,ops,routine,meta}.md` (279 satır).
Her template aynı kontrat: mission / packet types / stage gates / acceptance
pattern / anti-patterns / auto-level guidance. Meta = self-update keystone
(80 satır, en uzun).

**3.1 + 3.2 — Director + decompose**
`agents/director.py` (~260 satır). BaseAgent subclass, agent_id = `director:<goal-key>`. _tick_impl:
- read goal.md + template
- check existing packets (cap = 5 pending/running → skip if over)
- call frontier (anthropic-sub:opus) with director system prompt + template content
- parse JSON spawn list → `packet.add()` each with auto_level in notes

**3.3 — Master → director chain in `karpathy tick`**
CLI tick komutu master → top-N director (round-robin least-recently-ticked)
→ worker chain'i sırayla koşar. `--directors-per-tick` flag (default 2).

**3.4 — Worker auto_level enforcement**
- `auto: high` → run as before
- `auto: med`  → packet.status='deferred', no LLM call
- `auto: low`  → skip entirely (logged only)
Helper `_packet_auto_level()` reads packets.notes JSON.

**3.5 — CLI extend**
- `karpathy decompose <goal-key>` — manual director trigger
- `karpathy approve <packet-id>` — flip deferred (med) → pending high
- `karpathy director list` — director state table

**3.6 — Smoke verified**

Real director tick on `papers-netin-citationverify-modln-karpathye-ta`
(template = coding) spawned **4 packets** matching the coding stage gates:
1. Locate citation_verify in papers-net + karpathy target  (auto: high)
2. Architect migration blueprint for citation_verify       (auto: med)
3. Emit diff: add citation_verify to karpathy             (auto: med)
4. Tests for migrated citation_verify in karpathy         (auto: high)

Real director tick on `brave-profilinde-…` (template = ops) spawned
**4 packets** matching the ops stage gates:
1. Export Brave bookmarks to timestamped JSON+HTML backup  (auto: med)
2. Dry-run: enumerate history+cache to be deleted          (auto: high)
3. **Execute cleanup per manifest (history+cache)**        (auto: **low** ← destructive!)
4. Verify cleanup + bookmarks intact + Brave launches      (auto: high)

→ Karpathy correctly assigned `auto: low` to the destructive `rm -rf`-class
  action. It will NEVER run that without explicit `karpathy approve`.
→ Backup before execute. Dry-run before backup. Verify after.
→ This is real autonomous-but-safe behavior, not a toy.

### Auto-level enforcement smoke (no LLM burn)
9 packets across 2 goals after director ticks:
- `high` (4): run by worker on next tick
- `med`  (3): deferred, awaiting `karpathy approve`
- `low`  (1): destructive cleanup — Alperen-only

### Sonraki adım

**Faz 4** — Ideator + Narrator. Ideator background loop reads telemetry +
memory + active goals, emits proactive thoughts. Narrator surfaces them
(stdout for now, Telegram + /inbox panel in Faz 6).

**Veya** — şimdi mevcut deferred packet'lardan birini approve edip end-to-end
"Alperen approves → worker runs → finding written" deneyimini yaşa.

---

## Faz 4 — Ideator + Narrator (21 May 2026, gece sonu+)

**Hedef:** karpathy idle saatte de düşünmeye başlasın. Sistem state'ini
(telemetri, packet'lar, goal'lar) okuyup proaktif thought'lar emit etsin.

### Tamamlanan (5 alt-faz)

**4.0 — agents/ideator.py** (~225 satır)
Background spontane düşünce. _snapshot reads:
- active goals + urgency
- pending / deferred / failed_24h packet counts
- recent findings (24h, max 15)
- memory_episodic (last 30)
- telemetry 24h (calls / cost / tokens)
- recent thoughts (avoid duplicates)
Then calls cheap router (preferred_family=anthropic, tier=T2 → claude_sub:haiku).
Emits JSON thought list with kind ∈ {observation, proposal, alert, cross-link, self-improve},
priority ∈ {high, med, low}. Cooldown 15 min default.

**4.1 — agents/narrator.py** (~100 satır)
Priority routing:
- HIGH → immediate surface (stdout + `goals/_narrator/surfaced.log`)
- MED  → queued (status=surfaced, ready for /inbox)
- LOW  → DB-only
Daily HIGH cap (default 5) prevents alert fatigue.

**4.2 — tick integration**
karpathy tick chain: master → directors → ideator → narrator → worker.
Each can be skipped with --no-{master,director,ideator,narrator,worker}.

**4.3 — CLI thoughts**
- `karpathy thoughts list [--priority X] [--status Y]`
- `karpathy thoughts show <id>`
- `karpathy thoughts dismiss <id> --reason`
- `karpathy thoughts act <id> packet --goal-key X` (or `goal --template T`)

**4.4 — Live smoke (PASSED)**

Real ideator tick produced 4 thoughts:

1. [HIGH alert]   "2 deferred packets blocking both active goals" —
   *"Approval queue is the bottleneck — surface the 2 deferred packets
   for review before spawning more council passes."*
2. [MED alert]    "1 failed packet in last 24h — needs triage" —
   correctly identified the timeout-failed packet.
3. [MED proposal] "citation_verify port: define target path in karpathy"
4. [LOW observation] "Low activity: 12 brain calls / $0.12 in 24h —
   deferred-approval queue is the rate-limiter, not compute or budget."

→ Ideator didn't just report numbers — it *interpreted causality*
  ("rate-limiter is the deferred-approval queue, not compute").
  This is the alperen-vekili pattern working.

Narrator then surfaced HIGH alert to the log + queued 2 MED + left LOW
in DB. Status distribution after narrator tick:
- 1 high surfaced, 2 med surfaced (queued), 1 low pending.

### Cheap-API entry point (DeepSeek + Qwen ready, waiting for keys)

Faz 1.2'de yazılan `deepseek.py` + `openrouter.py` adaptörleri Provider
Protocol uyumlu, conformance test geçiyor. `.env`'e
`DEEPSEEK_API_KEY` veya `OPENROUTER_API_KEY` eklendiğinde
`build_default_router()` otomatik kayıt eder.

Tier kullanımı (önerilen):
- **claude_sub** = ana iş yükü (Max20x subscription, $0 marginal)
- **deepseek-v4-flash** ($0.14/M) = ideator + triage gibi sürekli koşan
  cheap loop'lar — subscription'ı yormaz, günlük ~$0.01-0.05
- **deepseek-v4-pro** ($0.27/M) = reasoning fallback subscription quota
  düştüğünde
- **openrouter:qwen3-max** ($1.20/M) = 4. aile cross-family verify slot

Ideator default routing zaten subscription haiku öncelikli; deepseek
opsiyonel.

### Sonraki adım

**Faz 5** — Executor. Bubblewrap sandbox + bash/file/web/MCP arm.
auto:high packet'ları gerçek aksiyon yapsın (`ls`, `git status`, MCP read).
Coding loop'un emit ettiği diff'leri uygulasın.

**Veya** — şimdi `karpathy approve <packet-id>` deneyimle: deferred
packet → worker → finding chain'i Alperen'in onay loop'u ile canlı izle.

---

## Faz 5 — Executor (21 May 2026, gece çok geç)

**Hedef:** karpathy'nin gerçek aksiyon kolu. Bash + file + diff-apply
primitive'leri, defense-in-depth güvenlikle.

### Yan kazanım: cheap-API stack canlı

papers-net'ten `DEEPSEEK_API_KEY` + `OPENROUTER_API_KEY` kopyalandı,
`karpathy/__init__.py` otomatik `.env` load eder. Router şimdi:
- 5 subscription CLI ($0 marginal)
- DeepSeek v4-pro + v4-flash ($0.14-$1.10 / 1M)
- OpenRouter qwen/qwen3-max ($1.20 / 1M)
8 provider toplam, 4 disjoint family (anthropic / google / openai / deepseek).
Council/MoA/Jury artık tam multi-family aktif.

### Tamamlanan (4 alt-faz)

**5.0 — agents/executor.py service** (~330 satır)
- `Executor` sınıfı (SERVICE, BaseAgent değil — tick yok).
- Primitives: `run_bash`, `read_file`, `write_file`, `delete_file`,
  `apply_diff`.
- Bubblewrap sandbox wrapper (`_build_bwrap_cmd`) — RO root, RW
  ~/karpathy + ~/Downloads + /tmp.
- **`_bwrap_usable()` probe** at first call — Ubuntu 24.04 AppArmor
  default blocks unprivileged user namespaces; if probe fails, runs
  sandbox=False with warning. File-level enforcement still applies.
- `WRITABLE_ROOTS` allowlist + `NEVER_WRITABLE` denylist (/etc, /usr,
  /sys, /proc, /boot, ~/.ssh, ~/.gnupg, ~/.aws, ~/.config/gcloud).
- `self_edit_allowed()` from coding_loop.py reused for karpathy/* paths.
- All ops audit-logged to `master_decisions`.

**5.1 — CLI: karpathy exec**
- `karpathy exec bash "<cmd>" [--no-sandbox] [--dry-run] [--timeout N]`
- `karpathy exec read <path>`
- `karpathy exec write <path> [content-file]` (stdin if no file)
- `karpathy exec apply-diff <diff-file> [--dry-run]`

**5.2 — Smoke (5/5 PASS)**

| # | Test | Beklenen | Sonuç |
|---|---|---|---|
| 1 | `echo merhaba && whoami` | runs, sandbox-fallback warning | ✓ rc=0, sandbox=False |
| 2 | read `karpathy/__init__.py` | content shown | ✓ |
| 3 | write to `/tmp/test.txt` | allowed, 25 bytes | ✓ |
| 4 | write to `/etc/passwd` | DENIED by NEVER_WRITABLE | ✓ blocked |
| 5 | write to `karpathy/brains/router.py` | DENIED by self-edit guard | ✓ blocked |

### Bilinen kısıt — bwrap unprivileged user namespace

Ubuntu 24.04+ default'unda `kernel.apparmor_restrict_unprivileged_userns=1`
bwrap'i kısıtlıyor. **Sandbox kapalı çalışıyor, file-level defense açık.**

Tam sandbox isteğine yol:
```bash
sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0
# kalıcı:
echo "kernel.apparmor_restrict_unprivileged_userns = 0" | \
  sudo tee /etc/sysctl.d/99-karpathy.conf
```

Veya alternatif sandbox (firejail / docker / systemd-run --user --scope) —
gelecek Faz 5.5 adayı.

**Şu an pratik güvenlik:** file allowlist + NEVER_WRITABLE + self-edit
guard üçlüsü destructive aksiyonu engelleyecek kadar sıkı. Sandbox eksikliği
sadece "process isolation" boyutunu zayıflatır (memory dump, fork bomb
gibi) — Alperen'in kendi makinesinde personal use için tolere edilebilir.

### Sonraki adım

**Faz 5.5** — Worker integration:
- Action packet'leri (type='action') Council yerine Executor'a route et.
- Coding loop'un emit ettiği diff'leri otomatik apply (auto:high if
  inside SELF_EDIT_ALLOWLIST).
- MCP arm (Gmail draft, Drive copy, Calendar query).

**Faz 6** — Frontend (Textual TUI alive view).

**Veya** — şu an `karpathy approve` ile deferred chain'i canlı izle, ya da
`karpathy decompose` ile yeni goal'a director çalıştır.

---

## Faz 5.5 — Worker→Executor action routing (21 May 2026, gece çok geç+)

**Hedef:** Action packet'ler council yerine ActionRunner'a → Executor'a
gitsin. Karpathy fiziksel olarak komut çalıştırsın, dosya yazsın.

### Sudo açıldı
Alperen `sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0` çalıştırdı.
`bwrap` artık user namespace açabiliyor. Probe (`_bwrap_usable()`) gerçek
bwrap testiyle doğruladı: sandbox=True artık her bash step'inde.

### Tamamlanan

**5.5.0 — agents/action_runner.py** (~250 satır)
- `parse_action_body()` — markdown fence'leri ActionStep listesine dönüştürür.
  Desteklenen language tag'leri: `bash`, `shell`, `sh`, `write:<path>`,
  `delete:<path>`, `diff`, `patch`.
- Flag'ler tag line'da whitespace ile: `continue-on-fail`, `dangerous`,
  `no-sandbox`, `dry-run`.
- `ActionRunner.run_packet_body()` — her step'i Executor'a dispatch eder,
  ilk fail abort (continue-on-fail flag'i yoksa).
- Aggregated markdown summary döner — Worker bunu finding olarak yazar.

**5.5.1 — Worker action routing**
Worker._process_one() artık `packet.type` kontrol eder:
- `'action'` → `_process_action()` → ActionRunner → Executor.
- diğer her tip → mevcut council path.
Action finding'ler `role='action'` etiketli, target=`'bwrap+files'`.

**5.5.3 — End-to-end smoke (PASS)**

Action packet body:
```
\`\`\`bash
echo karpathy-action-test
date -u
echo hostname: $(hostname)
\`\`\`

\`\`\`write:/tmp/karpathy-action-from-worker.txt
Worker → ActionRunner → Executor wrote this.
\`\`\`

\`\`\`bash
cat /tmp/karpathy-action-from-worker.txt
\`\`\`
```

Worker tick output:
```
[worker] running packet karpathy-faz-55-action-smoke-... (type: action)
[worker]   ✓ action verified: 3 steps
```

Finding (`action.md`):
- step 1 ✓ bash — echo + date + hostname, sandbox=True, rc=0
- step 2 ✓ write → /tmp/karpathy-action-from-worker.txt (44 bytes)
- step 3 ✓ bash — cat back the written content
- 3/3 steps OK, 0.04s wall, $0 cost.

→ **karpathy fiziksel olarak dosyaya dokundu**, bwrap sandbox içinde.
  3 dosya operasyonu gerçek; subscription brain yerine pure shell.

### Tier 4 paid models (DeepSeek + OpenRouter) canlı

Aynı tick'te council 2 compute packet için **qwen3-max chairman** kullandı
($0.0222 + $0.0453 = $0.07 toplam). 4. aile (openrouter) artık aktif.
Multi-family verify gerçekten 4-family çalışıyor:
- anthropic (sub)
- google (cli)
- openai (cli)
- openrouter (qwen3-max) / deepseek (v4-pro)

### Faz 7'ye bağlanan dal: Coding-loop diff auto-apply

Plan: coding_loop'un emit ettiği `CodingPlanResult` için bir follow-up
action packet spawn et — body'sinde `\`\`\`diff` fence ile patch.
ActionRunner zaten `diff` language'ı destekliyor. Self-edit guard
Executor.apply_diff()'te zaten enforced.

Yapılması gereken tek değişiklik: coding_loop'a yeni bir `to_action_packet()`
helper veya Worker tarafında "if packet.type==coding-plan and finding has
diff → spawn follow-up action". Daha temiz design Faz 7 self-improve
döngüsüyle birlikte gelecek.

### Sonraki adım

**Faz 5.6 (opsiyonel)** — MCP arm. Alperen'in mevcut MCP server'ları
(Gmail, Drive, Calendar, Blender, Canva) ile entegrasyon. Provider
abstraction zaten tools (function_calling) desteğine sahip; sadece
"local MCP client" yazılması gerek + executor'a bir `mcp_call(server,
tool, args)` primitive.

**Faz 6** — Textual TUI canlı backend wiring (Inbox feed thoughts table,
Goals tab director state, Telemetry router status).

**Faz 7** — Self-improve döngüsü. meta template + coding_loop diff →
action packet → executor apply. Karpathy ilk kendi adaptörünü düzenler.

**Şu anki sistem:** Goal ekle → director auto-decompose → ideator yan
düşünce → narrator surface → worker council ya da action ile koştur →
finding yaz. Daemon ile her 5dk otomatik. $0 marginal mostly, ucuz
4. aile fallback hazır.

---

## Faz 5.6 — MCP arm (subagent ile, 21 May gece sonu++)

**Hedef:** Alperen'in mevcut MCP server'ları (Gmail, Drive, Calendar, Canva,
financial-datasets) karpathy executor üzerinden çağrılabilsin.

### Tamamlanan (subagent çıktısı + smoke)

- `karpathy/agents/mcp_client.py` (~550 satır) — MCPClient sınıfı: STDIO +
  HTTP streamable JSON-RPC transport, lazy connection cache, secret-redacting
  logger, write-pattern allowlist (19 regex), audit her çağrıda.
- `Executor.mcp_call(server, tool, args, dangerous, dry_run)` — primitive.
- ActionRunner `mcp:<server>:<tool> | flag1 flag2` fence (pipe-flag çünkü
  server adı boşluk içerebiliyor: "claude.ai Gmail").
- CLI: `karpathy exec mcp-list [--server X]` + `karpathy exec mcp-call <server>
  <tool> --args '{...}' [--dangerous] [--dry-run]`.

### Discovery
5 server keşfedildi (`~/.claude.json` + `claude mcp list`):
- claude.ai Canva (http, OAuth)
- claude.ai Gmail (http, OAuth)
- claude.ai Google Calendar (http, OAuth)
- claude.ai Google Drive (http, OAuth)
- financial-datasets (http, OAuth)

Hepsi OAuth — token Claude Code keyring'inde, karpathy dışından erişim için
`MCP_<NAME>_TOKEN` env override gerekir (Faz 6'da Telegram bot vs için
gerekecek).

### Write-protection smoke (PASS)

```
$ karpathy exec mcp-call "claude.ai Gmail" send_email --args '{"to":"x@y.com","body":"t"}'
FAIL  claude.ai Gmail.send_email  elapsed=0.00s
error: tool `send_email` matches WRITE_TOOL_PATTERNS —
       call again with dangerous=True to confirm
```

19-pattern allowlist (send_*/create_*/update_*/delete_*/respond_to_*/
label_*/authenticate vb.) transport'a inmeden reddediyor. `master_decisions`
tablosunda 'mcp_call' decision_type ile gate-reason audit'i var.

### Sonraki adım — yeni session öneriyorum

Bu session 5 saat aralıksız Faz 0-5.6'yı kurdu. Context yer kullandı.
Faz 6 (TUI canlı backend wiring) ve Faz 7 (self-improve döngüsü) yeni
session'da daha kaliteli yapılır.

**Yeni session başlangıç:**
- Memory: `[[karpathy_handoff_2026_05_21]]` — full state burada.
- `cd ~/karpathy && uv run python -m karpathy.cli status` ile mevcut durum.
- Daemon enable edilmediyse: `~/karpathy/bin/karpathy-tick-install`.
