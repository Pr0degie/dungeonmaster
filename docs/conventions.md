# Entwickler-Konventionen — Detailreferenz

Lade diese Datei **bei Bedarf**, nicht jeden Turn. Sie enthält die per-Modul-How-tos (DMbot,
Rules, Memory, RAG), Testing-, Runtime-/Operations-Details, das Troubleshooting („When you're
stuck on reality") und den Style-Detailteil. Die **nicht verhandelbaren Kurzfassungen** stehen
in [`../CLAUDE.md`](../CLAUDE.md) (Golden rules + Key gotchas) — dort wird auch hierher verwiesen.

## Bot A — the bridge (separate repo, already done)

Bot A is the existing music bot in its **own repo** (`Pr0degie/musicbot`, branch
`dungeon_master`, commit `249cc38`). It is **not** edited from this repo. What matters
here is its contract, which DMbot calls:

- `GET /health` → liveness. `POST /speak` with JSON `{"path","guild_id?"}` plays the WAV
  and **blocks until playback ends** — the return is the resume signal (no callback, no
  shared state). Localhost only, default `127.0.0.1:8765`. Full contract in `architecture.md` §3.
- **Two-bot isolation:** never propose changes to the music bot from here. If the bridge
  ever genuinely needs a change, that's a separate task in the music bot repo — keep it
  minimal there (the music/queue logic stays untouched).

## DMbot — DM conventions (`dmbot/`)

- **`discord-ext-voice-recv` is the only research part.** Less well-trodden than plain
  discord.py. Check against the *installed* version (the sink callback signature may
  differ), keep it isolated in `voice/`.
- **Audio reality:** per-user PCM arrives as 48 kHz **stereo**. VAD/STT need 16 kHz
  **mono** → resample before anything else. Wrong sample rate = garbage transcript,
  **not** an error — it won't surface on its own.
- **LLM wiring:** Ollama runs as its own process — in development **locally** (Tobi's
  4070, Nemo 12B), later optionally on the 5080 via Tailscale. **Never hardcode the
  host** — use env/config (`OLLAMA_HOST`), so the switch is a one-liner. Before blaming
  the client: `ollama list` — is the model even pulled?
- **LLM backends (`llm/client.py`, `llm/claude_client.py`, `llm/failover.py`, ADR 061):** the
  brain only knows the `LLMClient` protocol. `DM_LLM_BACKEND=ollama` (default) builds the
  `OllamaClient` alone; `claude` builds `FailoverClient(ClaudeClient, OllamaClient)`. What a
  failed Claude means is the pair's decision (`DM_LLM_ON_FAILURE`): `pause` (default) raises
  `LLMPausedError` and asks nobody else, `fallback` re-issues the call on Ollama. A new call
  site needs no backend check — but one that consumes input it cannot get back (player lines)
  must put it back on `LLMPausedError`, as the turn core does (`DMBrain._hold_turn`; since D159/D163 also
  when the call itself fails before the first word, `LLMCallFailedError`). **Tier
  rule:** a `format` schema → aux model (Haiku), anything else → narration model (Opus); never
  pass a model name from a call site. A new side call that wants Haiku must carry a schema.
  History goes into the prompt as a transcript labelled `Spieler:` / `Spielleitung:` — those
  two words must stay in `sanitize._ROLE_LABELS`, the label guards are the only anti-puppeting
  guard here. Claude ignores `temperature`, `stop` and the repeat penalties, cuts narration itself at
  `num_predict`, and keeps schema-call stats out of `last_stats` (`last_aux_stats`). Everything
  Claude-specific stays in `claude_client.py`; `OllamaClient` is not edited for it. Tests use a
  fake `claude_agent_sdk.query` with the real SDK dataclasses — check field names against the
  installed package, not the PRD.
- **Prompt building (`llm/`):** order = generic GM core → campaign tone overlay → recap →
  **adventure summary + current scene card** (code-owned pointer `state.scene_id`, ADR 019) →
  JSON state → Regelwerk hits (threshold-gated rulebook RAG) → recent history. Pass state and
  RAG as structured data, don't boil them into prose.
- **TTS:** Piper outputs a specific WAV format — confirm Bot A can play it.
- **Discord UI (`discord_ui/`):** buttons via `View`/`Button`. Dice buttons call the rules
  engine, never inline their own dice logic.
- **Dice result thumbnails (`dmbot/dice_images.py`):** a posted dice result goes through
  `DiceCog._result_edit` / `discord_ui.dice.result_embed` — the unchanged German line as the
  embed description, the rolled die as `set_thumbnail` — except a dice-button test: there the words ("Zielwert ≤37", later the result line) are the message text and the box holds only the big picture (`picture_embed`, no text, no colour), so the throw swaps nothing but the picture (2026-10-31). Show the **raw**
  face (`TestResult.roll`), not a modified value; the palette comes only from the engine flags
  via `palette_for` (the UI decides nothing). Fail-open: a render problem posts the embed without
  a picture. Stand-in runtimes without `_dice_images` keep plain text, so tests don't render.
  Cache `data/dice/` (git-ignored); pre-render with `uv run python tools/generate_dice.py`.
- **Target die + throw animation (D128–D133):** `DiceCog._post_dice_button` posts "🎲 Probe angefordert:
  Zielwert **≤37**" as message text with the steel target die in a picture-only box (`picture_embed`; an
  embed picture can't be the button, so 🎲 sits below). The click resolves and feeds the DM **at once**;
  only the cosmetic edits run in a task (`_animate_result`): the throw swaps **only the picture** (never
  `content`, or the box jumps), then `_result_edit(large=True)` puts the result line in the text and the
  die in the box. A Fate reroll is thrown the same way. The throw is picked and pre-rendered when the
  button is posted (`DiceCog._prepare_throw`, the only reader of `prepare_throw_async`). Renderer stages live in `tools/generate_dice.py`
  (`shaded_die` → `transform` → `ascii_pass`; move the *shaded* die, never the ASCII image); side faces
  carry `face_numbers` (fixed per value). PNGs are saved 600 px / 64 colours, GIFs 16 colours.
  `tools/dice_throw.py`: `simulate` is Tobi's tuned prototype — keep it verbatim; the frame plan around
  it (take-off frames, 60 ms flight, slide-in, settle) is ours. Changing the plan or the look → bump
  `FRAME_SET_VERSION` (pool frames) and re-run `--throw-pool`; GIF file names carry `gif_version()`.
  **Stored GIFs (ADR 064):** with `DM_DICE_ASSET_CHANNEL` set, `dmbot/dice_assets.py` uploads the 75
  flight-only GIFs once (`on_ready`; message ids in `data/dice/anim/assets.json`, links refreshed by
  re-fetching, never re-uploading) and `_animate_stored` points the box at the link; the result stays an
  uploaded attachment, started early by the learnt `_upload_lead_s`. The trajectory comes from
  `dice_images._THROW_RNG`, never `self._rt._rng`. Look at one throw: `--preview-throw <seed>`.
- **Dice mixins (`voice/dice/`, ADR 065 amendment 2026-11-27):** `routing`, `damage` and `manifest` hold
  methods of `DiceCog`; `self` is the cog, state is created in `DiceCog.__init__`. Whatever draws the throw or
  the result stays in `dicecog.py`: the dice tests replace seven names on the namespace `dmbot.voice.dicecog`
  (`get_dice_image_async`, `get_dice_gif_async`, `get_target_image_async`, `prepare_throw_async`,
  `flight_seconds`, `resolve_target`, `REVEAL_GRACE_S`), and only a function defined in that module sees the
  replacement. A mixin method that needs one of them calls a `DiceCog` method through `self`
  (`_prepare_throw`, `_animate_result`, `_result_edit`), never its own import. Commands never go on a mixin
  (ADR 039): a command cluster becomes a sub-cog, as `NpcCog` (`voice/npccog.py`) did for `!npc`, `!npcmem`,
  `!agenda`, `!agenden`.
- **Player panel (D132/D133):** posted once at the bottom, then only edited in place — never re-posted;
  after a restart `_adopt_old_panel` edits the bot's newest panel from the channel and deletes older
  duplicates (one per channel). With the panel on there is no separate pressure panel: time, deadlines
  and (if on) clocks are in it.
- **Auto-join + ready pop (D130):** a global before-invoke hook (`VoiceCog.auto_join`) joins the caller's
  voice channel before any DMbot command (not `!j`/`!leave`/`!vstatus`/`!help`; `DM_AUTO_JOIN`).
  `dmbot/ready_sound.py` plays a synthesised pop at "logged in as …" (`DM_READY_SOUND`, Windows only).

## Rules engine (`dmbot/rules/`)

- Pure Python, **fully decoupled** from the LLM. A **generic** engine: it rolls dice (RNG)
  and resolves them per the **active system profile** (`data/systems/<system>.json`) — it
  does not hardcode any one game. Profiles declare dice type, resolution (roll-under/over/
  pool/…), target source, degrees rule, and the character schema.
- IM is the first profile: `1d100`, roll-under, success level = tens-difference, damage
  d10/d5. Other systems are just other profiles.
- **Profile bootstrap:** on a new ruleset the DM proposes a draft profile from the rulebook
  (RAG) and the user confirms it; then the engine applies it. See `architecture.md` §9 + ADR 005.
- Pure functions, fixed seed in tests. The engine is unit-tested against each profile (IM
  first). This is the only part that is deterministically testable — use that.

## Memory (`dmbot/memory/`)

- JSON world state per voice channel in `data/sessions/`. Schema in `architecture.md` §7.
- Advancement is **deterministic in code** (e.g. HP after damage), never from LLM free text.
- Recaps: the LLM summarizes, code stores & re-injects at the front next time.
- Narrative layers follow the same split: NPC memories/agenda steps (ADR 044/049, in
  `state.json`) and the Chekhov thread list (ADR 050, `chekhov.json`) are LLM prose, but
  code owns every cap, dedupe, clamp and status transition — never read them as hard facts.
- `history.jsonl` (D41/ADR 046) is autosave AND replay journal AND, once rotated, the
  campaign-memory feed (ADR 053/054): scene events + `time_minutes` are chunk metadata —
  don't strip them, and never ingest the live (unrotated) file. Debug-run archives carry a
  `.debug` filename marker (ADR 055) — that marker IS the sandbox routing; never rename.
  An auto-recap leaves a `{"kind": "compact", "keep": n}` event (D136): the crash restore loads
  only the `n` turns before it and what follows; session ingest and `dm-eval` skip it.
- A debug run reads and writes `.debug` twins of state/history/chekhov/recap (ADR 056), so
  the two campaigns in one channel can't reach each other. Everything WITHOUT `.debug` in
  the name belongs to the real campaign — that is the rule for every manual cleanup.
- **Trimming a journal by hand** (only reason so far: turns landed in the wrong campaign's
  file before ADR 056). `tools/cleanup_15aug.py <data/sessions/<channel-id>>` reports what it
  would cut; `--apply` backs up to `history.jsonl.bak`, keeps the records before the cutoff
  date, and parks the rest **outside** the session folder — a `history.<stamp>.jsonl` left
  inside would be ingested on the next `!join`. Idempotent, and it lists the folder so a
  rotated archive from the bad evening shows up. Dated one-off, kept on Tobi's decision of
  2026-12-23. **The cutoff is fixed and the campaign went on after it: on a live session folder
  `--apply` now cuts every record since 2026-08-15. Run it without `--apply` first and read the
  report.** Never edit a journal in place without a backup — it is also the golden-transcript
  source (ADR 046).

## RAG (`dmbot/rag/`)

- Ingestion: PDF → chunks → `bge-m3` → vector store. **40k rulebooks are
  multi-column/table-heavy** — extracted text comes out scrambled. Inspect a real chunk
  before trusting retrieval.
- Answer rule questions from rulebook chunks; attach the source to the context.
- Session memory (ADR 054/055, `ingest_session.py` + the session half of `retrieve.py`):
  rotated journals → per-scene chunks under `session_<channel_id>` (own vec table + FTS5
  mirror; embed with the STORE's model, never trigger `ensure_schema`'s rebuild). Sources
  route by **filename** (`.debug` → `session_debug_<id>`); retrieval is hybrid KNN+FTS with
  its own budget/threshold. Everything here degrades silently — a missing table/store/FTS5
  build must return empty, never raise. Manual runs: `python -m dmbot.rag.ingest_session
  <dir|file>` (refuses the live journal); debug reset: `--wipe-debug <channel_id>` (moves the
  `.debug` files to `logs/archive/sandbox/<stamp>_<id>/` first — never deletes them).

## Testing

- **`rules/`:** pytest, deterministic — mandatory (see above).
- **Voice/VAD/STT/TTS/full loop:** verified manually per phase gate, proof in the
  `VERIFY EVIDENCE` field of the phase in `progress.md`. (Real-time audio can't be
  meaningfully unit-tested.)
- **Memory:** persistence test — a state change survives a restart.
- **RAG:** sanity check — a concrete IM rule question answered correctly from a PDF.

### Replay-Eval (`uv run dm-eval`, ADR 046)

Golden-Transcripts (`tests/golden/*.jsonl` — aufgezeichnete/synthetische Sessions im
erweiterten `history.jsonl`-Journal-Format) werden mit **gemocktem LLM** (Playback der
aufgezeichneten Roh-Antworten) durch die Pipeline gespielt; verglichen werden pro Turn die
deterministischen Entscheidungen — Turn-Komposition, Sanitizer-Antwort, geparste Marker,
Roll-Router-Verdikt, Szenen-/Flag-/Uhr-/Zeit-Verdikte (ADR 043/047/048). **Regression,
nicht Qualität.** Exit 0 grün / 1 Abweichung / 2 unbrauchbares Transcript.

- **Wann laufen lassen:** läuft nur in der vollen Stufe `uv run dm-check --full` mit, also im
  pre-push-Hook (wenn Code/Tests/Profile im Push sind) oder wenn Tobi es sagt — nicht im schnellen
  `uv run dm-check` und nicht beim Commit. Die Suite prüft Einheiten, `dm-eval` die aufgezeichnete
  End-to-End-Kette. Einzeln (`uv run dm-eval <datei>`) nur beim Ziehen eines neuen Goldens.
- **Gewollte Verhaltensänderung:** `dm-eval` schlägt an → Diff lesen, prüfen, dass nur die
  beabsichtigte Kategorie abweicht, dann Goldens **neu erzeugen** (synthetisch:
  `uv run python tests/golden/generate_synthetic.py`, dann den `.jsonl`-git-Diff absegnen;
  live gezogene: aus einer frischen Session neu ziehen). Goldens nie von Hand „grün editieren".
- **Frisches Golden aus einer Live-Session ziehen:** Anleitung in `tests/golden/README.md`
  (rotiertes Journal kopieren, kürzen, `dm-eval` muss sofort Exit 0 sein, committen).

## Code-Review-, Simplify- & Lint-Gates (was automatisch läuft vs. was du gezielt ziehst)

Zwei Ebenen, bewusst getrennt — die billige läuft von selbst, die teure nach Urteil.

**Ein Prüfbefehl, zwei Stufen** (`dmbot/tools/dm_check.py`, D158). **Schnell — `uv run dm-check`:**
**`ruff --select F`** (pyflakes: ungenutzte Importe/Namen, undefinierte Namen — fängt den
Dead-Import-Cruft, den eine Auslagerung hinterlässt) und **die Test-Suite**; das ist die Prüfung
im Arbeitsalltag und die Grundlage einer Fertig-Meldung. **Voll — `uv run dm-check --full`:**
zusätzlich **`dm-eval`**; läuft vor dem Push (Hook) oder auf Tobis Zuruf, nie von selbst nach
jedem Arbeitsschritt. Beide melden ein Gesamtergebnis
(Fix für ruff: `uv run --with ruff ruff check --select F --fix dmbot tests`). _Zeilenlänge/Style
(`E*`) bleibt bewusst aus — lange Doc-Zeilen sind Absicht, Re-Export-Shims tragen `# noqa: F401`._

**Ersatz in einer Linux- oder Cloud-Sitzung** (Tobis Entscheidung vom 23.12.2026). `uv run` bricht dort ab: das
Lock gilt nur für Windows (`[tool.uv] environments` in `pyproject.toml`), also starten weder `dm-check` noch
`dm-eval` (ein aktiver Hook würde dort jeden Code-Push abbrechen). Stattdessen die beiden Befehle der schnellen Stufe in einem einfachen virtualenv
mit Python 3.12 **außerhalb** des Repos laufen lassen, vom Repo-Wurzelordner aus:

```
ruff check --select F dmbot tests
python -m pytest -q --tb=short
```

Ins virtualenv gehören `ruff`, `pytest` und die Abhängigkeiten aus `pyproject.toml` ohne die `nvidia-*`-Pakete: die
drei gepinnten Voice-Pakete exakt, der Rest in den Versionen aus `uv.lock`, `torch`/`torchaudio`/`torchcodec` als
CPU-Bau von PyPI. `tests/test_adventure.py` überspringt dort einen Test (lokale Abenteuerdaten). Das ist
**kein** `dm-check`-Urteil: es entsteht kein Merkzettel, und im Bericht steht „ruff + Suite im Ersatz-virtualenv“.
`dm-check --full` muss danach auf dem PC laufen, auch wenn die Cloud-Sitzung schon gepusht hat. Zuletzt so gemacht im Repo-Audit
vom 23.12.2026.

**Merkzettel + pre-push-Hook** (`tools/hooks/pre-push`, aktiv über
`git config core.hooksPath tools/hooks`): Ist `dm-check` grün, schreibt er den git-Tree-Hash von
`dmbot/` `tests/` `data/systems/` im Arbeitsbaum (inkl. ungetrackter, nicht ignorierter Dateien)
samt der Stufe (`quick`/`full`) nach `.dm-check.stamp` (git-ignoriert). Beim Commit läuft nichts.
Der Hook läuft beim Push, und nur, wenn die gepushten Commits einen der drei Pfade anfassen (ein
neuer Remote-Branch zählt als „angefasst“); passt ein **voller** Merkzettel zum Arbeitsbaum
(`uv run dm-check --fresh --full`), geht der Push sofort durch, sonst läuft `dm-check --full` und
blockiert bei rot (`git push --no-verify` umgeht ihn). Ein schneller Merkzettel reicht dem Hook
nicht; ein schneller Lauf auf einem Baum, der schon voll grün war, behält die volle Stufe. Jede
Änderung an den drei Pfaden ändert den Hash; ein roter oder abgebrochener Lauf löscht den
Merkzettel vorher; fehlt er oder ist er unlesbar, läuft `dm-check --full`. Bis 2026-12-08 war es
ein pre-commit-Hook mit `dm-eval` in jedem Lauf — auf Tobis Wunsch geteilt und auf den Push
verschoben (Laufzeit, lief nach jedem Arbeitsschritt). Ein Stop-Hook ist seit
2026-10-31 auf Tobis Wunsch aus (er ließ die Suite nach jeder Antwort laufen).

**Manuell, gezielt — `/code-review`** ist abgerechnet + langsam, also **nicht vor jedem
Commit**, sondern wenn ein Commit/Batch eine heiße Zone anfasst. Trigger-Checkliste (greift
mind. eins → Review lohnt sich):
- [ ] **Echte Logik** geändert (engine / orchestrator / delivery / memory / rag) — nicht nur
  Docs, byte-exakte Moves, Renames, Konstanten.
- [ ] Eine der **vier Golden-Rule-Zonen** berührt: dice=code, memory-split, Feedback-Schutz
  (L1 Sink-User-ID-Filter / L2 VAD-Pause), Two-Bot-Isolation.
- [ ] **Nebenläufigkeit / Ressourcen-Lebenszyklus** (asyncio-Tasks, Threads, Temp-WAVs,
  Mute-Tiefenzähler) — da verstecken sich Regressionen, die die Suite selten fängt.
- [ ] **Neue Datei** oder nennenswert neue, nicht-triviale Logik (nicht bloß „verschoben").

Greift **kein** Kästchen → `dm-check` reicht. **Tagesende / vor einem Meilenstein**
mit viel akkumulierter Arbeit → der schwere Fan-out (`/code-review ultra` bzw. ein
Fan-out-Workflow über den Commit-Range): der **gibt verhaltenserhaltende Refactors verifiziert
frei**, statt einzelne Bugs zu suchen — genau dort liegt sein Wert. _Beleg D76: 14 Findings, 3
bestätigt, alle in neuem Logik-/Test-Code, kein einziger in den byte-exakten Move-Commits._

**Umgang mit Befunden.** Pro Runde läuft **höchstens ein** Review, am Ende der Runde.
- Befunde aus der **aktuellen Runde**, die sich deterministisch zeigen lassen → mit Test beheben.
- **Ältere** Befunde → nur dann unter `## Open questions` in `progress.md`, wenn sie am Tisch
  spürbar wären.
- Alle übrigen → je eine Zeile im Abschlussbericht, danach nicht weiterverfolgt.

**Manuell, schreibend — `/simplify`** ist ein Sonderfall: es findet nicht nur, es **schreibt
deinen Code um** (es *applied* die Cleanups). Darum **nie automatisch** und nur bewusst + mit
Blick auf den Diff — das Sicherheitsnetz (`dm-check`, voll im pre-push-Hook) fängt danach ab,
ob der Umbau etwas gebrochen hat. Andere Auslöser als bei `/code-review`:
- [ ] Gerade **fast-duplikaten** Code geschrieben (Copy-Paste über Branches/Dateien) oder die
  **dritte** Instanz eines Musters (rule of three → extrahieren).
- [ ] Eine Funktion wurde **lang / stark verzweigt / tief verschachtelt**.
- [ ] Nach einem Feature, **vor dem Commit**, ein bewusster Aufräum-Pass.

**Nicht** auf: byte-exakte **Moves**/Renames, **race-/nebenläufigkeitssensiblen** Code (dort von
Hand vereinfachen statt `/simplify` drüberlassen — D72-Lektion: der D40/D43-sensible Delivery-Tail
wurde absichtlich per Hand vereinheitlicht), winzige Diffs/Docs. _Deterministisch ist „vereinfachbar"
nicht messbar (anders als ein ungenutzter Import) — der Hook flaggt das nicht, das Urteil kommt
hier (ich schlage `/simplify` vor, wenn ein Batch die Trigger trifft)._

## Runtime / operations

- Python 3.12, managed with **uv**. No direct `pip`; `uv add`.
- **Runtime: Windows.** Both bots + pipeline run on Windows. Never hardcode POSIX paths —
  WAV temp via `tempfile.gettempdir()`, **never `/tmp`**.
- **Two processes, two tokens** — both bots must join the voice channel. Tokens in
  env/`.env`, **never commit them**.
- Ollama runs as its own process, not bundled with DMbot — in development locally on the
  4070, later optionally on the 5080 (Tailscale). Switchable via `OLLAMA_HOST`.
- **Claude backend (`DM_LLM_BACKEND=claude`):** needs the native `claude` CLI installed and
  logged in **on the Windows machine that runs the bot** (SETUP.md „Claude backend"). Ollama
  keeps running — it embeds for RAG and is the way out (`!backend ollama`, or the `fallback`
  position of `DM_LLM_ON_FAILURE`). Nemo is then not resident during play,
  so `TTS_DEVICE=cuda` fits on the 4070. On success boot logs one `Claude preflight OK — narration …: OK ·
  aux …: OK` line; a failure is one ERROR line whose wording depends on the cause; `!backend` shows which side answered and `!backend
  claude|ollama|auto` pins or releases it for the session. The `[latency]` line gains
  `spawn=…ms cache=…` and `cut` on a truncated answer.
- **`[classifier]` log line (both backends):** every side call logs `[classifier] roll|scene|fact|npcs
  <N>ms → <verdict>` from `DMBrain` — the wall time of the whole call, so „how long until the
  dice button" is a grep, not a stopwatch.
- **`[aux]` log line (Claude backend only):** every completed schema call logs `[aux] <model>
  fields=<schema fields> in=… cache=… out=… turns=… spawn=…ms api=…ms total=…ms` from
  `ClaudeClient` — the call's own tokens; `fields` tells the callers apart (ADR 061, amendment
  2026-11-13, third).
- Keep the latency chain lean (LAN/Tailscale). Streaming TTS is in and on by default
  (`DM_STREAMING=1`, ADR 017).
- **Two machines drift** — the must-haves that git doesn't carry (`data/adventures/`,
  `rag.db`, `.env` keys): run `uv run dm-sync` on both and diff the
  `[sync]` blocks; the differing line is what to send over / rebuild (details:
  SETUP.md „Staying in sync (second machine)").

## When you're stuck on reality

The pipeline doesn't lie about itself — but real-time audio and foreign libs do:
- **`discord-ext-voice-recv`:** check the sink callback signature against the installed version.
- **No sound?** First check: are *both* bots actually connected to the voice channel?
- **Garbage transcript?** Suspect the sample rate (16 kHz mono?) before the model.
- **LLM not answering?** `ollama list` + reachability of the host (ping/curl) before the client.
- **LLM not answering on the Claude backend?** First the boot log: search it for `Claude` —
  there is one ERROR line, and its wording is the diagnosis (`Claude backend refused:
  ANTHROPIC_API_KEY …`, `Claude CLI not found …`, `… is npm's batch shim …`, `… does not run`,
  or `Claude preflight FAILED — narration …: … · aux …: …` with the failing tier and cause;
  table in SETUP.md B10). Then, in the **same `cmd` window that starts the bot**:
  `claude -p "hi"` (does the login answer?), `claude auth status` (subscription login, not an
  API key?), `echo %ANTHROPIC_API_KEY%` (must print the name back, i.e. be unset — with a key
  the backend refuses to run). `where claude` must show a native `claude.exe`, not npm's
  `claude.cmd` (the SDK refuses the shim). A ⏸ line in the chat means Claude is out and the game is paused
  (`DM_LLM_ON_FAILURE=pause`): the bot probes on its own and posts ▶ when Claude answers again;
  `!backend` shows the cause and the next attempt, `!backend claude` retries at once,
  `!backend ollama` plays the rest of the session on the local model. A ⚠ line is the same
  outage in the `fallback` position: `!backend` shows the cause and until when. One tier wrong
  (login fine, one model FAILED) is a typo in `CLAUDE_MODEL_NARRATION` / `CLAUDE_MODEL_AUX`.
- **RAG hallucinating?** Look at a real extracted PDF chunk — probably layout garbage.
- **No sound despite correct code (Windows)?** Is the Opus DLL loaded for discord.py voice?
- **faster-whisper won't start (Windows)?** Are the three `nvidia-*-cu12` wheels installed (`uv sync`)?
  `stt/transcriber.py` loads their DLLs itself, no `PATH` entry needed; the log names a DLL it could not preload.
- **`FileNotFoundError` for the WAV?** `/tmp` hardcoded instead of `tempfile.gettempdir()` — Windows has no `/tmp`.

## Style

- Commit messages: imperative, scoped (`dmbot(stt): resample to 16k mono`,
  `rules(im): success-level calculation`).
- Small functions; prefer pure functions in `rules/` and `memory/` so they stay testable.
- Comments explain *why*, not *what*.
- For small manual edits, use an editor (nano/vim) rather than clever sed/awk one-liners.

## Repo layout

This is the **DMbot repo**. Bot A is a separate repo (the music bot) — not here.

```
dmbot/          the DM bot
  runtime.py    SessionRuntime — shared session state/services, injected into every cog (ADR 029)
  session/      SessionRuntime's method groups as mixins, one module per concern (ADR 065): ingest, clocks, npcs, panels, persistence, seeding, scenes
  voice/        recv, resample, VAD + the Discord cogs (voicecog / dicecog / dmcog + scenecog / lorecog / npccog / clockcog / timecog / chekhovcog, ADR 039/047/048/050) + dice/ (DiceCog's method groups as mixins, ADR 065: routing, damage, manifest) + delivery.py (the answer→audio turn-delivery pipeline, ADR 035)
  stt/          faster-whisper wrapper + segments.py (pure hallucination guard: confidence thresholds AND the outro-phrase blocklist, D114)
  tts/          piper + xtts (Coqui XTTS v2) wrappers
  llm/          the LLMClient seam (ADR 061): client.py (protocol + Ollama client), claude_client.py (Claude over the Agent SDK; tier rule: schema call → Haiku, prose → Opus), failover.py (a failed Claude pauses the game, or falls back loudly to Ollama — `DM_LLM_ON_FAILURE`), preflight.py (check_ollama / check_claude); prompt building + orchestrator's extracted pure helpers (sanitize / echo_guard / director_msgs / stream_assembler, ADR 034; prompt_assembly = system-prompt order owner, ADR 038; consistency = deterministic pre-delivery guard, ADR 045; turn_actions = one action per speaker, D111). Constrained-JSON side calls, all built like roll_router: scene_router (ADR 057), fact_router (ADR 058), npc_router (ADR 062)
  rag/          ingestion + retrieval (the profile bootstrap, Phase 10b, is not built yet)
  memory/       JSON state (state.py = WorldState; records.py = the records it holds — Combatant, Clock, Fact, Quest, …; state_text.py = its German prompt/panel renderings; both re-exported by state, ADR 034) + recaps + gametime.py (pure in-game-time helpers, ADR 048) + chekhov.py (loose-thread list, ADR 050)
  rules/        engine.py (generic) + combat.py (attack/Warp resolution, ADR 037) + scene_flow.py (exit resolution, flag gate, scene undo — ADR 057) + profile loader  ← deterministic core (tests in tests/)
  discord_ui/   buttons, turn-order view + panel.py (the player panel: scene, mission, time, what is still open) + undo.py (take back an automatic scene change, ADR 057)
  tools/        dev CLIs via [project.scripts]: sync_check (`uv run dm-sync`, D89/D90) + eval_replay (`uv run dm-eval`, golden-transcript regression replay, ADR 046 — goldens in tests/golden/) + dm_check (`uv run dm-check`, ruff F + suite; `--full` adds dm-eval; stamp for the pre-push hook); text_replay (`python -m dmbot.tools.text_replay dry|run|show`, six turns of the 2026-11-14 evening through the narration model with a persona variant — measures turn and sentence length before a persona change goes live; needs `logs/archive/pinned/2026-11-14_d1/debug.log`); logruns (`python -m dmbot.tools.logruns [--path N | --pin N]`, the archived runs)
  orchestrator.py   the DM brain (history + buffer → LLM)
  brain/        DMBrain's per-channel and per-turn records (channel.py: ChannelSession, TurnAnswer, …; re-exported by orchestrator, ADR 034) and its method groups as mixins, one module per concern (ADR 065): pending, opening, side_calls (classifiers, recap, rules answer), generation (one answer through the guards)
  __main__.py   start: config, logging, LLM preflight, cogs, shutdown
  config.py     every setting, read from the environment / .env once at start
  turn_timing.py  one turn's latency record ([latency]) + the context-budget warning
  gpu_health.py   the latch for CUDA faults (D125): one notice, restart needed
  shutdown.py   step-wise shutdown + worker threads that may be abandoned (ADR 020)
  bridge.py     HTTP client to Bot A's /speak
  logsetup.py   console (green chat) + file logging
  logarchive.py one run per log file: rotation at start, sandbox archive, archive limit, pinning (logs/archive/runs|sandbox|pinned)
  dice_images.py  dice pictures + throw GIFs: render-on-demand cache over tools/generate_dice.py (presentation only)
  dice_assets.py  the throw GIFs stored once in a Discord channel, clicks point at them (ADR 064)
  ready_sound.py  the pop when the bot has logged in (D130)
data/           committed seed/reference: systems/ (profiles), lore/ + rules_de/ (curated DE setting/rules), party/ (party JSONs), sessions/_example + the live channel's characters.json, adventures/debug-kampagne/ (the gate-run test campaign — original content). Generated/local (git-ignored — see the .gitignore allowlist): pdfs/ (RAG sources), the other adventures/ compendia (scene cards, bought-book derivatives), sessions/<id>/ state+recaps, vectordb/ (rag.db)
prompts/        dm_core_de.md (generic GM persona) + campaign_tone_de.md (campaign overlay) + the two extractor prompts chekhov_extract_de.md (loose threads, ADR 050) and npc_memory_extract_de.md (NPC memory, ADR 044)  — GERMAN, game content
tests/          the test suite; golden/ = the goldens for dm-eval, fakes.py = the shared doubles
tools/          offline helpers and one-offs (PDF → Markdown, dice renderer, RAG calibration, STT diagnosis) + hooks/pre-push
docs/           decisions/ (ADRs), plans/ (specs written before a build round + the findings they rest on), lessons/ (recurring corrections; README = the skimmed index), verstehen/ (ten German chapters that explain the bot to a reader), how-to-*.html + character-creation-prompt.md (player guides), speech-mode-comparison.md (the at-the-table A/B for the delivery modes). SETUP.md lives in the repo root.
```
