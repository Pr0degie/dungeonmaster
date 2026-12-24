# architecture.md — AI Dungeon Master (system-agnostic)

> Working name: **Cogitator** (just a codename — the DM is not tied to any one setting).

A local, **system-agnostic** AI game master for tabletop RPGs over Discord: voice-only
interaction, dice and turn mechanics as text buttons, German play language. You load a
ruleset/adventure as PDFs; the DM learns the setting (RAG) and the mechanics (a per-system
**profile** it proposes from the rulebook) and runs the game. It runs locally by default;
an optional second LLM backend (Claude, over the operator's own subscription, never an API key)
can take over the narration; when it fails the game pauses until it answers again, and the local
path stays complete as the way back (ADR 061).

**The first campaign** is Warhammer 40,000 with **Imperium Maledictum**, in the grimdark
tone of Dan Abnett's *Eisenhorn* — but that is just the first loaded system + tone layer,
not baked into the DM.

> Note: the docs and code are English for token efficiency. The *game content* (the DM
> persona prompt, tone overlays, anything the DM says) stays German — that is a separate path.

---

## 1. Overview & design principles

- **Two bots, clean separation.** The existing music bot stays untouched and only
  gains a thin output channel (`/speak`). All the "uncharted territory" (voice
  receive) lives isolated in the new bot — if it breaks, the music bot keeps running.
- **Every layer testable on its own.** Bridge, STT, LLM, TTS, RAG, memory can each
  be checked independently via CLI/curl before the full loop exists.
- **Separate determinism from the LLM.** Dice, success levels and turn order are
  computed by *code*, not the language model. The LLM narrates, the code rolls.
- **Latency is acceptable, not irrelevant.** A "thinking" DM may take a few seconds;
  the chain is still kept lean (LAN instead of cloud, streaming TTS).

---

## 2. Hardware topology

**Important up front:** both bots talk to Discord's servers, not to each other or to
the players' home networks. Voice audio flows player → Discord → DMbot and
Bot A → Discord → player. **Where the bots run is irrelevant to Discord** — Tobi and
his colleague do *not* need to be on the same network. The only internal links are
DMbot → Ollama and DMbot → Bot A (the bridge).

**Bot A and DMbot run on the same machine by default** (the bridge passes a *file path* to the
WAV — a shared filesystem). They can also be **split across machines over Tailscale**: when
`DM_BRIDGE_HOST` is remote, DMbot sends the WAV *bytes* instead of a path and Bot A plays its own
copy (hybrid transport, ADR 010 — relaxes this co-location for the bridge). Ollama splits off the
same way (JSON over HTTP, no path).

### Development (MVP) — everything on one machine

| Machine | GPU | Tasks |
|---|---|---|
| **Tobi's PC** | RTX 4070 (12 GB) | **everything**: Bot A, DMbot, VAD, STT, TTS, RAG, **and Ollama locally** |

Mistral Nemo 12B (Q4, ~8 GB) fits alongside Whisper-small and Piper in 12 GB. No
internal network, no Tailscale setup — and the separate networks are a non-issue for
the whole MVP. Tobi develops and debugs locally (you do not want to debug real-time
audio on someone else's hardware).

> **Runtime environment: Windows.** Both bots and the whole pipeline run on Windows.
> A few consequences must be respected in code (see §11): no `/tmp` (use the OS temp
> dir via `tempfile.gettempdir()`), the Opus DLL for discord.py voice, and
> the cuDNN/cuBLAS DLLs for faster-whisper on the GPU (from the NVIDIA wheels, loaded in code, no `PATH`
> entry, §3). uv, Ollama, Piper and
> faster-whisper all run natively on Windows.

### Later upgrade — LLM onto the stronger card

| Machine | GPU | Tasks |
|---|---|---|
| **Tobi's PC** | RTX 4070 (12 GB) | Bot A, DMbot, VAD, STT, TTS, RAG |
| **Colleague** | RTX 5080 (16 GB) | Ollama only (+ embeddings) — bigger model possible |

If Nemo 12B feels too weak, **only the LLM** moves to the 5080. Switching = one line of
`OLLAMA_HOST` (the host is deliberately not hardcoded). Reachable via
**Tailscale/WireGuard** (free Personal plan, P2P latency negligible against token
generation). Then the LLM has the 16 GB card to itself; STT/TTS stay on the 4070.

---

## 3. Components

### Bot A — Output / DMBridge (existing music bot)
- **Stack:** discord.py
- **Status: IMPLEMENTED.** Lives in a **separate repo** (`Pr0degie/musicbot`, branch
  `dungeon_master`, as of commit `249cc38`) as the cog `cogs/dm_bridge.py` (DMBridge).
  Music/queue/autoplay/radio logic is untouched (two-bot isolation).
- **Why reuse the music bot?** It is already in the voice channel and can play audio —
  the playback logic already exists.

#### Bridge contract (what DMbot builds against)
An `aiohttp` server on `DM_BRIDGE_HOST`:`DM_BRIDGE_PORT` (defaults `127.0.0.1:8765`, via the music
bot's `config.py` / `.env`). Localhost by default; bind a Tailscale/LAN IP for the split topology.

- `GET /health` → `{"status":"ok","bot":"<name>"}` — liveness check.
- `POST /speak` — **two transports** (ADR 010), both blocking until playback finishes:
  - **path mode** (loopback): JSON `{"path": "<abs WAV path>", "guild_id": <optional int>}`
    → plays from the shared disk, responds `{"status":"played","path":...}`.
  - **bytes mode** (remote): raw body, `Content-Type: audio/wav`, headers `X-DM-Guild-Id` +
    `X-DM-Secret` → Bot A writes the bytes to its own temp dir, plays, deletes; responds
    `{"status":"played"}`.
  Errors: `400` invalid/empty/unsupported, `401` secret mismatch (off-loopback), `404` file not
  found (path mode), `409` not connected to voice, `413` too large, `500` write/playback failed.
  Calls are serialized by a lock; any running music is stopped first. Playback uses
  `discord.FFmpegOpusAudio` (ffmpeg already a music-bot dependency).
- `!dm` — Discord command, shows bridge status (server, voice connection).

**Signalling:** the blocking return is the *only* "done" signal — no callback, no shared
state (matches D15; an earlier Bot-A→DMbot callback was removed as redundant).

**DMbot's side of the contract:** write the TTS WAV to a real file (OS temp dir, Windows), then
`POST` to `http://DM_BRIDGE_HOST:DM_BRIDGE_PORT/speak` — its *path* when the host is loopback
(shared disk), or its *bytes* when the host is remote (ADR 010). DMbot deletes its WAV after the
call returns. It *may* pause its own VAD around the blocking `await` (belt-and-braces) — but that is
**opt-in and off by default** now (`DM_PAUSE_VAD_WHILE_SPEAKING=0`, §5 / D25); layer-1 user-ID
filtering protects regardless.

### DMbot — Receiver / DM brain (new)
- **Stack:** discord.py + `discord-ext-voice-recv` (the only real research part)
- **Responsibility:** voice receive, VAD, STT, orchestration (LLM + RAG + memory),
  TTS, bridge call, text-channel mechanics (buttons). Pure *outbound* HTTP client toward
  the bridge — needs no inbound HTTP server of its own.

### Inference & pipeline building blocks

| Step | Component | Note |
|---|---|---|
| Receive voice | `discord-ext-voice-recv` (+ `davey`) | real-time streaming sinks, per-user audio (48 kHz stereo). `davey` decrypts Discord's **DAVE/E2EE** layer on receive — calls are end-to-end encrypted (ADR 006) |
| Resampling | `soxr` (streaming) | 48 kHz stereo → 16 kHz mono for VAD/STT, one `ResampleStream` per user (ADR 007) |
| VAD/segmentation | `silero-vad` via `onnxruntime` | neural VAD run through onnxruntime (no torch), model vendored in-repo; cuts utterances on silence (ADR 007) |
| STT | `faster-whisper` (CTranslate2) | small/medium on the 4070 (GPU float16, CPU int8 fallback). cuDNN/cuBLAS via the `nvidia-*-cu12` wheels; DLLs registered in-code (`stt/transcriber.py`), no manual `PATH`. Runs on a worker thread off the audio path |
| LLM | **Ollama** (local/5080) + `httpx` | DM system prompt + history + RAG context + JSON state |
| Embeddings | **`bge-m3`** via Ollama | for the rulebook RAG — multilingual (German questions must hit English rule text; `nomic-embed-text` (D28) failed that live, ADR 019). The store's meta table pins the model |
| LLM, optional second backend | `claude-agent-sdk` (drives the installed native `claude` CLI) | `ClaudeClient` behind the `LLMClient` seam (`dmbot/llm/client.py`): Opus for prose, Haiku for schema-constrained side calls, on the operator's own subscription login, never an API key. Imported lazily — the Ollama path never loads it. The dependency is the only way to use the subscription without an API key (golden rule #9 → ADR 061, which also lists where the SDK differs from the plan) |
| LLM failover | `dmbot/llm/failover.py` (own code, no dependency) | With `DM_LLM_BACKEND=claude` the brain talks to a `FailoverClient(ClaudeClient, OllamaClient)`: what a backend error means is `DM_LLM_ON_FAILURE`. `pause` (default): the game waits — one ⏸ notice in chat and voice per outage, no call reaches Ollama, the turn core keeps the unanswered turn's player lines, and the DMCog's watcher probes the primary at a doubling interval (`DM_LLM_PAUSE_RETRY_S` → 300 s, or the reported rate-limit reset) and answers the kept turn itself after a pause shorter than `DM_LLM_PAUSE_AUTO_TURN_S`. `fallback`: the same call is re-issued on Ollama, one ⚠ line per outage, the primary is retried after `DM_LLM_FAILOVER_COOLDOWN_S`. In both positions a stream is only taken off the primary before its first delta, and `!backend ollama` pins the local model for the session. `check_claude` pings both tiers at boot |
| PDF→Markdown (ingestion prep) | `pymupdf4llm` (on PyMuPDF) | **offline** step: converts a legally-owned rulebook PDF to clean Markdown (reconstructs reading order, renders tables) so RAG chunks aren't multi-column layout garbage (CLAUDE.md). CLI `tools/pdf_to_md.py` → `data/pdfs/md/`, **not** the bot runtime; feeds Phase-10 ingestion (golden rule #9) |
| RAG store | **`sqlite-vec`** (`data/vectordb/rag.db`) | searchable rulebook chunks, cosine KNN + relevance threshold; built offline via `python -m dmbot.rag.ingest`. Played-session transcripts join at runtime (`dmbot.rag.ingest_session` on `!leave`, own vec table + FTS5 mirror, hybrid retrieval — ADR 054). The adventure stays OUT (scene cards instead, ADR 019) |
| TTS | `coqui-tts` (XTTS v2) **default**, `piper-tts` fallback | XTTS (default): ~58 built-in speakers + voice cloning, rich but heavy (**pulls torch/torchaudio/torchcodec — from the CUDA `cu130` index** (covers Ada + Blackwell) so it runs on the GPU, not the CPU-only build; transformers pinned <5); device per `TTS_DEVICE` (cuda/cpu), auto-degrades to CPU if CUDA is absent or OOMs. Piper: fast, lean, fixed German voice (`de_DE-thorsten`) → WAV — the fallback when XTTS won't load. Selectable per `TTS_ENGINE` (golden rule #9: the CUDA torch stack is the cost of GPU XTTS → ADR 009) |
| Bridge client | `httpx`/`aiohttp` | `POST` to Bot A `/speak` |
| Dice thumbnails | `pillow` | `dmbot/dice_images.py` renders the rolled value as an ASCII-art d20 (`tools/generate_dice.py`) on first use into the git-ignored `data/dice/<palette>/`, posted as a small embed thumbnail on every dice result. Palette from the engine's `critical`/`fumble` flags (gold/green, else red). Presentation only — never fed to the DM or the replay journal; fail-open (no picture, result still posted); `DM_DICE_IMAGES=0` = plain text. A test's post shows “Zielwert ≤target” as text and the steel target die (a d20 with numbers on every face) big in a picture-only box (button below), and the click swaps in a throw GIF (`tools/dice_throw.py`, pre-rendered pool in `data/dice/anim/`) before the big static result — two cosmetic edits in their own task, the engine result and the DM feed never wait for them; trajectory from a cosmetic RNG, not the engine's; `DM_DICE_ANIMATION=0` = no GIF (D128). With `DM_DICE_ASSET_CHANNEL` the 75 flight-only GIFs are uploaded once to that channel and a click only points at them; the result picture stays a real attachment (ADR 064). Pillow was already a transitive dependency of the TTS stack; declared because we import it directly (golden rule #9) |
| Pause box (terminal) | `rich` | animated `Live` "PAUSIERT" panel in the DMbot console while the game is frozen (pause via Esc; the Discord ⏸ button mirrors it). Pure-Python, light — the cost of the animated box (golden rule #9 → ADR 013) |

---

## 4. Data flow (per utterance)

```
Player speaks (freely, among themselves)
   │
   ▼
[DMbot] sink yields per-user PCM ──► resample 48k/stereo → 16k/mono
   │                                 (Bot A's user-ID is filtered out!)
   ▼
silero-vad cuts utterances ──► faster-whisper ──► transcript
   │
   ▼
transcripts are BUFFERED per player (DM does NOT answer yet)
   │            └─► each DM-routed line is also posted to the text channel as
   │                "🗣 **Figur:** …" (DM_POST_PLAYER_LINES), so the channel reads as the story
   │
   ▼
Button "End turn" / "DM, respond"  ◄── triggers the DM turn
   │
   ▼
Orchestrator builds the prompt:
   GM core persona + campaign tone overlay (e.g. Eisenhorn)
   + active system profile (dice/resolution rules)
   + session recap (memory narrative)
   + adventure summary + CURRENT scene card (code-owned pointer state.scene_id, ADR 019)
   + JSON world state (characters, HP, inventory, NPCs, flags)
   + Regelwerk hits (rulebook chunks, only when the input matches rule text)
   + buffered player utterances since the last DM turn
   │
   ▼
Ollama ──► answer text, STREAMED as deltas (narration only; a roll is detected separately)
   │            │
   │            └─► roll-detection router (default): a constrained-JSON call fired at
   │                generation-end, CONCURRENT with playback, classifies the action → dice
   │                button (appears while the DM still speaks). On Ollama the router wins
   │                the dedupe (D43); on a Claude-narrated turn a valid inline <<TEST>>
   │                marker wins and the router is the fallback (D140); a repeated marker
   │                is honoured on both. Router off: the marker alone.
   │                rules/ rolls per the profile + SL ──► result feeds back into the next
   │                prompt, with an explicit narrate-the-consequence directive + echo guard
   │                (ADR 014, timing D40, dedupe/echo ADR 018)
   ▼
StreamAssembler cuts complete sentences (hold-back rules, ADR 017) as the deltas arrive
   │
   ▼
piper/xtts-tts ──► one <TEMP>/dm_<id>.wav PER SENTENCE (synth N+1 while N plays)
   │
   ▼
httpx POST {wav_path} to Bot A /speak, sequentially  (layer-2 mute, if on, spans the whole answer)
   │
   ▼
[Bot A] plays each WAV ── and only responds when finished (blocking, D15 = the queue)
   │
   ▼
[DMbot] last return = "done" ──► VAD active again, buffer cleared, next turn
```

> **Streaming (ADR 017, `DM_STREAMING=1`).** The first sentence is synthesised + spoken while the
> rest is still generating, so time-to-first-audio drops from "whole generation + whole synthesis"
> to "first sentence". The stored history is byte-identical to the non-streaming path (one
> `finalize_answer_trimmed` chain shared by both). `DM_STREAMING=0` = the old single-WAV-per-turn path.
> An LLM call that fails before the first word is no answer on either path: the table reads an error
> line (in a Claude pause the ⏸ notice instead) and the turn's player lines, dice results and notes wait
> for the next turn (D159/D163). A Claude stream that goes silent for 120 s while speaking ends with the
> partial answer (D160, ADR 061).

> **Consistency guard (ADR 045, `DM_CONSISTENCY_GUARD=1`).** Before a batch-path answer reaches
> TTS/post, deterministic code (`llm/consistency.py`, no LLM judge) checks it against the world
> state: a dead or scene-absent registered NPC must not get speech attributed (mere mention is
> fine — heuristics are deliberately conservative). On a violation the turn is regenerated **once**
> with a concrete German correction; strictly fail-open (a still-violating retry is delivered +
> warn log — the guard never blocks the session). On the streaming path the full text exists only
> after the audio played, so the guard logs only there.

---

## 5. Feedback-loop protection (mandatory)

DMbot also hears Bot A in the same channel — without protection it transcribes its own
DM voice. Two layers:

1. **The sink filters out Bot A's user-ID entirely** (cleanest solution, primary —
   **always on**, golden rule #4). This alone stops the DM from transcribing its own voice.
2. **DMbot pauses the VAD during the `/speak` call** — belt and braces. Because `/speak`
   blocks until playback is finished, DMbot knows exactly when it may listen again.
   **Now opt-in and off by default** (`DM_PAUSE_VAD_WHILE_SPEAKING=0`, D25): with layer 1
   already preventing self-transcription and the push-to-talk routing gate keeping
   narration-time table talk out of the DM, pausing was redundant and stopped the table
   from being transcribed during the DM's narration — which players wanted in the record.
   Turn it on if mic-to-speaker bleed gets transcribed as a player during narration.

_Separate control, same mechanism:_ the **pause freeze** (Esc in the DMbot terminal **or** a Discord
⏸ button, ADR 013) also calls `sink.mute()` to halt the whole VAD/STT pipeline while the game is
paused — and blocks DM turns until resumed.

---

## 6. Conversational control, registration & turn-taking

### When does the DM speak?
Core problem: with 2–5 people in voice, the bot does not know whether it is being
addressed or whether you are just talking among yourselves. Solution in the MVP: DMbot
**transcribes continuously** (with the user-ID filter) and **buffers** utterances per
player, but **only answers on a button press** ("End turn" / "DM, respond"). That way
the DM never talks over anyone, table talk stays out of the game, and it is naturally
semi-turn-based. **VAD only segments clean utterances — the button triggers the DM
turn, not the VAD.**

Once triggered, the answer is **streamed and spoken sentence-by-sentence** (ADR 017,
`DM_STREAMING=1`): each sentence is synthesised and played via a sequential `/speak` while the
next generates, so the first audio starts after the first sentence rather than the whole turn. If
layer-2 mute is on (`DM_PAUSE_VAD_WHILE_SPEAKING=1`), the sink stays muted across the **entire**
streamed answer (not per WAV); a pause/Esc (ADR 013) mid-stream stops further sentences cleanly and
resume does not replay.

> **Later goal:** a wake word ("Magos, …") that triggers the DM turn instead of the
> button. The button is the robust path to get there (see ADR 003 / Part 2 of the roadmap).

### Character registration (session start)
DMbot gets the Discord user-ID via `voice-recv`, but it must know who plays which
character — otherwise it cannot address anyone and cannot know whose stats a roll uses.
Flow: **guided and sequential.** The bot walks through the loaded characters ("Who
plays **Brother Castor**? Press the button.") — the first click maps that user-ID to
the character, then the next, until everyone is mapped. The user-ID → character mapping
goes into the session JSON.

> **As built (ADR 003, amendment 2026-11-13):** there is no guided button flow. The party file's
> `aliases` map (Discord display name → character name, `characters.json`) resolves who plays
> whom; at `!join` the bot captures the Discord user id of every member it can resolve
> (`SessionRuntime._seed_speaker_identities`), so a later nickname change does not break it. A
> speaker without a sheet keeps their display name. The mapping lives in memory for the session
> and is not written to the session JSON.

### Turn-taking
- **Session scope:** one history **per voice channel**; the orchestrator keeps state per channel.
- **MVP:** a lightweight turn indicator in the text channel ("whose turn it is"),
  advanced manually via "End turn". Buttons (`View`/`Button`) for: roll, declare action,
  end turn.
- **Real combat initiative** (rolled order, rounds, per-character declarations) is a
  separate mode and comes **later** (late Phase 8 / Part 2) — otherwise you build combat
  rules before a free scene even runs.

---

## 7. Memory (two-part)

The LLM has a finite context window — a whole campaign does not fit. Hence two separate
stores:

**a) Structured world state (JSON / SQLite) — the "hard facts"**
```jsonc
{
  "session_id": "...",
  "system": "imperium_maledictum",   // which system profile is active (see §9)
  "characters": [
    // only what changes in play; characteristics and skills stay in the sheet (see below)
    { "name": "...", "wounds": 8, "max_wounds": 12,
      "inventory": ["..."], "conditions": ["..."] }
  ],
  "npcs":   [ { "name": "...", "wounds": 10, "max_wounds": 10, "attitude": "hostile", "scene": "..." } ],
  "quests": [ { "title": "...", "status": "open", "detail": "...", "given_by": "...", "is_mission": true } ],
  "location": "...",
  "time_ingame": "Tag 2, 14:30",       // rendered mirror — the counter below is the model (ADR 048)
  "time_minutes": 2310,                // minutes since day 1, 00:00; code-owned
  "deadlines": [ { "id": "zug", "label": "Der Zug nach Hive Sibellus", "due_minutes": 3750 } ],
  "clocks": [ { "id": "arbites", "name": "Arbites-Ermittlung", "size": 6, "filled": 3 } ]
}
```
Advanced deterministically by code (e.g. HP after damage). Goes into the prompt as a compact,
**structured** German block (`world_state_summary_de` — key:value lines, not prose; CLAUDE.md),
after the recap and before the history.

> **Consequence clocks (ADR 047).** Blades-style progress clocks give the world visible pressure.
> Code-owned like every hard fact: humans create/remove them (`!uhr neu "<Name>" <4|6|8>`,
> `!uhr tick/zurück/weg`, `!uhren`), the model only *requests* a tick via `<<UHR id>>` (validated,
> clamped to **+1 per clock per turn**, confirm button under the same `DM_FLAG_CONFIRM` knob as
> element flags; unknown ids are dropped, never guessed). Clocks render in an edit-in-place
> Discord panel (◉◉◉○○○) and as a `Uhren:` line in the state summary. A **full** clock queues a
> one-shot `[Regie]` directive into the next turn ("the consequence hits now") and stays visible
> until `!uhr weg`. The schema's `visible` field is reserved for hidden GM clocks — the UI ignores
> it for now (deliberate first cut). `<<UHR>>` is exempt from the results-only marker suppression:
> the post-roll consequence turn is the canonical tick moment. **Kill switch `DM_CLOCKS=0`**
> (D118): the adventure's clocks are not seeded, no clock reaches the prompt or the panel,
> `<<UHR>>` is stripped and then ignored, and the `!uhr` commands answer with a hint. It hides,
> it never deletes — saved clocks stay in the state file; deadlines and in-game time keep running.

> **In-game time + deadlines (ADR 048).** Time is one code-owned int: `time_minutes` since
> day 1, 00:00 (fresh campaigns start day 1, 08:00; pre-048 states migrate there with a log).
> Everything else is derived rendering (`dmbot/memory/gametime.py`, pure): "Tag 2, 14:30" + a
> day phase (Morgen 05–11, Tag 11–17, Abend 17–22, Nacht 22–05) the persona plays narratively.
> The model *requests* an advance via `<<ZEIT +30m>>`/`<<ZEIT +4h>>` (units tolerant; **first
> valid marker per turn only** — advances aren't idempotent — clamped to **+12h**, confirm
> button under `DM_FLAG_CONFIRM`); humans are unclamped via `!zeit +6h` / `!zeit tag` (next
> morning). A real scene move costs `DM_SCENE_TIME_ADVANCE` (default 30 min). **Deadlines** are
> human-only (`!frist neu "<Label>" <+Dauer>` / `!frist weg` / `!fristen`), render with coarse
> remaining time in the state summary ("noch ~1 Tag"), and on expiry queue the one-shot
> `[Regie]` consequence directive (latched `notified` — fires exactly once), staying visible as
> ABGELAUFEN until removed. Time + deadlines share the clocks' edit-in-place pressure panel — or, with the
> player panel on (the default), sit in the player panel instead of a message of their own (D133).

> **Sheet vs. state — the split (ADR 015).** The schema above is split across two files so the
> hand-authored source stays pristine while code advances the live state:
>
> - **`data/sessions/<channel>/characters.json`** — the **read-only sheet** (characteristics,
>   skills, `max_wounds`, aliases), transferred **once** from the player sheets (ADR 004). Code
>   never rewrites it. A git-ignored `characters.local.json` in the same folder wins over it — a
>   per-machine party edit that never shows up as a repo change.
> - **`data/sessions/<channel>/state.json`** — the **code-owned mutable layer** (`dmbot/memory/state.py`; its records in `records.py`, its German prompt/panel lines in `state_text.py`):
>   current `wounds`/`conditions`/`inventory` per character, the `npcs`, `quests`, `location`,
>   `time_minutes`/`time_ingame`/`deadlines` (ADR 048), and the stored `recap`. **Seeded once**
>   from the sheet on the first `!join` (the seeded `inventory` merges the sheet's `inventory`,
>   `equipment` and `weapons` names, deduped; the prompt's state block lists it per character as
>   `Ausrüstung`, D122),
>   then written by code on **every** change (atomic temp + `os.replace`) so an HP change survives
>   a restart. Reset a session by deleting it; an unreadable one makes
>   `!join` refuse and stays untouched (D161). Per-channel and git-ignored
>   (checked in are only party files: `_example`, `_default` and the live channel's `characters.json`).
> - **`data/sessions/<channel>/history.jsonl`** — the **conversation autosave** (`dmbot/memory/history.py`,
>   D41, `DM_AUTOSAVE=1`): append-only, one JSON line per completed DM turn (`{ts, user_msg, answer,
>   redo}`), written off the event loop after every turn. **Restored** into an empty in-memory
>   history on `!join` (capped at `max_history_turns`; a `redo` record replaces the prior turn; after
>   an auto-recap only the turns behind its `{"kind": "compact"}` event, since the recap holds the rest —
>   the event is written only once that recap is in `state.json`), and
>   **rotated** to `history.<timestamp>.jsonl` on `!leave` so the next session starts fresh while the
>   record survives (a debug-campaign run rotates to `history.<stamp>.debug.jsonl` — the ADR 055
>   sandbox marker). Crash recovery for the *narrative thread* (`state.json` already covers the hard
>   facts). Code-owned like `state.json` — the read-only `characters.json` split is unchanged.
>   Since ADR 053 the journal also carries `{"kind": "scene"}` events (from the single scene
>   mutator + every `!join`) and `time_minutes` per turn record — chunk metadata for the
>   campaign-memory ingest (layer f below): every rotated journal feeds the session RAG on `!leave`.
>   _Known limitation:_ the session's `last_turn` isn't restored, so `!redo` is unavailable for the restored last turn.
>   **Doubles as the replay journal (ADR 046):** the turn records additionally carry the replay
>   fields (structured `lines`/`results`/`notes`, the raw pre-sanitize LLM text, queued `markers`,
>   the router verdict, `state_before` + scene/flag/clock/time verdicts) plus a `{"kind": "session"}` header per
>   `!join` — all invisible to the crash restore. Trimmed copies become the golden transcripts
>   `uv run dm-eval` replays as a refactor regression gate (`tests/golden/`).
>
> **Character sheets are the source of this JSON, not RAG.** The *shape* of a character (which
> characteristics, skills, resource tracks exist) is dictated by the active **system profile**
> (§9) — so it differs between D&D, IM, etc. That lets the engine roll stat-aware and track the
> right resource (HP/wounds/stress/…). The vector store holds only the *rulebook/lore corpus*
> and *played-session transcripts* (ADR 054, §8) — never the sheets; the adventure takes the
> scene-card path (§8). A player's explicit question about their own abilities ("Was kann ich?")
> is answered from this data in code (D154): `characters.is_sheet_question` recognises the line,
> the speaker's characteristics, skills, talents, powers and Fate are posted as a text message
> (`SessionRuntime._post_sheet_answer`), and the line still reaches the DM for the narration.

> **Auto-applied combat damage (Phase 9, ADR 015).** On a successful **attack** test (skill ∈ the
> profile's `combat.attack_skills`) the engine rolls the weapon's damage and the cog applies
> **weapon damage + SL − soak** (the profile's soak; IM: armour only, D155) to a target's wounds, then feeds
> the result back so the DM narrates the consequence — dice *and* damage are code, never the LLM
> (golden rule #2). The target is auto-hit if there's one candidate, else picked from a dropdown
> over the scene's NPCs + party; `!npc add` registers enemies, `!damage`/`!heal` are GM overrides.
> All profile-driven (a `combat` block: `attack_skills`, a `weapons` damage table, `default_damage`,
> a `soak` source) so it stays system-agnostic — a profile without that block simply has no
> auto-damage. A **psychic power that deals damage the moment it manifests** is booked the same
> way (D153, ADR 022 amendment): the power's structured `damage` block in the profile's catalog is
> resolved by `combat.resolve_power_damage`, the target comes from the psyker's own line or the
> picker (which also offers "nobody"), and the wounds go through the same booking as a weapon hit.
> Powers without such a block, and those whose block says `"targets": "area"` (Nova), stay narration.

**b) Session recaps (free text) — the "narrative thread"**
On session end (the `wrap up` command) — or on context overflow — the LLM produces a
"story so far" summary. These recaps are stored and placed at the front of the prompt
next time as narrative memory. The story stays coherent without dragging the whole raw
history along. (The rolling mid-session summary exists: when a turn's prompt nears the context
budget — `OLLAMA_NUM_CTX`, 24576 by default — the history is compacted into the recap after the
turn was spoken, `DM_AUTORECAP=1`, ADR 027.)

**c) NPC memory (ADR 044) — what each NPC remembers**
Per-NPC memories (`memories: [NpcMemory]` on the NPC entries in `state.json`,
`dmbot/memory/npc_memory.py`): gist + optional verbatim key quote (promises/lies/threats),
scoped to the group or single PCs, capped at 30/NPC. Extracted by one LLM call at **scene
exit** and on `wrap up` (never per turn), then applied by code — the recap pattern, per NPC.
The NPC stores what it *believes* (a player's lie included, `believed: true`); when a lie is
revealed, **code** flips the entry, records the reveal (importance 5) and steps the attitude
toward `hostile`. **Attitude stays a code-owned hard field:** the extractor only *proposes*;
code clamps to ±1 step per scene on the fixed scale `hostile→wary→neutral→friendly→loyal`
(golden rule #3, same request/validate/apply pattern as dice). Important news (importance ≥ 4)
spreads deterministically to same-`faction` NPCs as hearsay (`source: "gossip"`, no quote,
importance −1, no re-gossip). While an NPC is in the current scene, its top-K memories
(`DM_NPC_MEMORY_TOP_K`, revealed lies always included) ride in the prompt as a compact German
`[NPC-Gedächtnis: …]` block between world state and RAG; gossip renders as „Hörensagen".
`DM_NPC_MEMORY=0` switches the subsystem off; `!npcmem <name>` is the read-only debug view.

> **Who is here (ADR 062).** An NPC counts as present in a scene when it is alive and either on
> the scene card's `npcs_here` or was last seen there (`Combatant.scene`). A post-turn presence
> classifier (aux tier, on the same turn boundary as the scene and fact classifiers — one
> `gather` of three calls — `DM_NPC_ROUTER=1`,
> `!automatik nscs`) lists who newly appears in person — including people the DM improvised — and
> code places them: a known NPC moves, a new one is registered with its adventure statblock or the
> profile's `combat.improvised_npc` numbers. The prompt's "NSCs in der Szene" line, the NPC-memory
> block and the attack target picker all use this one definition; NPCs elsewhere are never targets.
> A hit whose attacker named exactly one present NPC in their own line lands on that NPC without the
> picker (D151); in every other case the picker asks, named NPCs on top and the party last.
> A sighting is filed under the scene the pointer stands on when the turn is over and follows a
> move until the next turn boundary (classifier, `<<ORT>>` button, `!ort`, ↩ — not the flag
> gate); one that is a scene-card person of that scene or of a
> reachable exit (by statblock, name or role) is that person, never a second entry. A card
> person of the scene being left stays there (amendment 2026-11-13).

> **Fate (ADR 063).** Player characters carry `fate_total` / `fate_spent` in the state (profile
> block `fate`, IM 3 at start; spent Fate recovers on `!join`). A failed test by a character with
> Fate left offers "🙏 Neu würfeln" / "Hinnehmen" before the DM narrates; spending rerolls through
> the engine and the second result stands.

**d) NPC agendas (ADR 049) — the world moves offscreen**
A few explicitly marked NPCs (2–5 intended) pursue a goal *between* scenes: a non-empty
`goal` on the NPC (set by humans via `!agenda <npc> "<Ziel>"` / removed with `weg`, or
authored as `goal_de` on the `npcs.json` statblock — never LLM output) makes it an **agenda
NPC**. The **same** scene-change extractor call (no second call — latency) may propose one
`agenda_step` per agenda NPC: 1–2 sentences of what it did offscreen for its goal, plausible
against the elapsed in-game time (ADR 048). Code clamps to **max one step per NPC per scene
change**, discards steps for goalless/dead NPCs, and appends to `agenda_log`
(`AgendaStep{ts_ingame, text}`, FIFO-capped at 10). Steps are **narrative only** — hard
mutations (death, relocating scene NPCs) stay code/command territory. Injection is
two-sided: a *present* agenda NPC carries goal + recent steps in its `[NPC-Gedächtnis]`
block; *absent* ones get one line in the world-state block so the DM surfaces offscreen
movement as rumours and traces. `!agenden` lists goals + recent steps; the whole feature
rides inside the ADR-044 extraction (`DM_NPC_MEMORY=0` disables it too).

**e) Chekhov list (ADR 050) — loose threads + callbacks**
Unresolved details of a session — mentioned objects, hints, open promises, unanswered
questions (explicitly NOT active quests) — live as a code-managed thread list in
`data/sessions/<channel>/chekhov.json` (`dmbot/memory/chekhov.py`; atomic writes like
`state.json`): `Thread{id, detail, origin_scene, created_session, status, weight 1–3}`,
capped at 20 open (overflow evicts the oldest lightest). Extracted at **wrap-up only**
(threads are session-granularity) by the *same* ADR-044 extractor call — its input gains the
open threads plus the session history before the scene window as a labelled threads-only
context block, its output a `chekhov` section: up to 5 new details per session and ids of
threads the session resolved (**recognised, not forced** — code flips the status; new details
are deduped against all threads via normalised substring/word-overlap). The **top 3** open
threads (weight, then *older first* — old threads make the best callbacks) ride in the
world-state block as a small „Lose Fäden" offer the persona may pick up when it fits, never
forced. Humans keep their hands on the list: `!fäden`, `!faden neu "<Detail>" [1-3]`,
`!faden erledigt <id>`, `!faden weg <id>` (thin ChekhovCog). Rides inside the ADR-044
extraction (`DM_NPC_MEMORY=0` disables it too).

**f) Episodic session memory (ADR 054/055) — verbatim scenes from played sessions**
On `!leave` the just-rotated journal is chunked per scene (the ADR 053 events are the
boundaries; redos collapsed; each chunk opens with `[Session vom <Datum>, Szene: <id>]`) and
embedded into the existing RAG store under `session_<channel_id>` — its own vec0 table
(`session_chunks_vec`, so book and session corpora can't starve each other) plus an FTS5
mirror for exact-term proper-noun recall. A `!join` catch-up scan ingests missing stamps
(crash recovery + one-time backfill); the live journal is never ingested. Retrieval is
hybrid: KNN under `SESSION_MAX_DISTANCE=0.38` with a mild recency malus, merged with a
df-gated FTS rescue for rare names — at most `SESSION_TOP_K=2` chunks *after* Weltwissen,
labelled `## Früher in der Kampagne … aktueller Status hat Vorrang` (episodic colour only;
hard facts stay with the state, golden rule #3). `DM_SESSION_MEMORY=0` disables ingest and
retrieval together. **Debug-campaign runs are sandboxed (ADR 055):** detected by the
testplan sidecar's file presence, their archives carry a `.debug` filename marker and route —
by filename alone — into `session_debug_<channel_id>`; catch-up and retrieval see only their
own mode, so cross-contamination with the live campaign's memory is structurally impossible
(reset via `python -m dmbot.rag.ingest_session --wipe-debug <channel_id>`, which first moves the
`.debug` files to `logs/archive/sandbox/<stamp>_<channel_id>/` — a reset never deletes a session record).

> Interplay: JSON = state (what *is*), recap = story (what *was*), NPC memories = what each
> NPC believes happened, agendas = what important NPCs are *doing about it*, the Chekhov
> list = what the story still *owes* the table, session memory = what was literally said
> weeks ago (fallible, always subordinate to state).

---

## 8. Adventure & books into the DM: the 3-stage hybrid (ADR 019)

The naive plan (vector-RAG everything) failed structurally for the **adventure**: similarity
search can't answer "where are we in the plot", and it surfaces part-3 spoilers in part 1. So the
adventure and the rulebook take **different paths**:

- **Stage 1 — adventure summary (always in the prompt):** a ~300-token German GM-knowledge
  digest of the arc (`data/adventures/<id>/adventure.json: summary_de`), marked never-read-aloud.
- **Stage 2 — scene tracker (deterministic, golden rule #3):** the adventure is authored once,
  offline, into German **scene cards** (description, NPCs present, opportunities with
  profile-aligned skills/difficulties, secrets flagged never-say, leads_to, off-script guidance)
  plus `npcs.json` statblocks (`!npc add` resolves them). A code-owned pointer —
  `WorldState.scene_id`, persisted like HP — selects the **one** card injected per turn. Humans
  move the pointer (`!ort <id>` / `!szenen`), or the model *requests* a move via `<<ORT id>>`
  (validated + human-confirmed, ADR 026) — it never writes the pointer itself. The card is
  **state-aware** (ADR 043): opportunities/secrets carry element ids (`[opp-1]`, explicit ids via
  the `{"id","text_de"}` entry form) and can be flagged resolved — via the `<<ERLEDIGT id>>`
  marker (confirm button, `DM_FLAG_CONFIRM`) or `!erledigt`/`!offen` — moving them to „Bereits
  geschehen"/„Bekannt" on the render (flag store: code-owned `WorldState.scene_flags`); NPCs the
  engine downed render `(tot)`; `leads_to` entries may be gated
  (`{"ziel","requires"}` — hidden and rejected until the required element of the owning scene is
  flagged; `frei` mode and manual `!ort` bypass). **The adventure is NOT in
  the vector store** (spoiler discipline). Compendium content is a derivative of a bought book —
  it stays untracked (`data/**`), like the PDFs, while the repo is public.
- **Stage 3 — rulebook RAG (vector search where lookup is the right shape):** md (from
  `tools/pdf_to_md.py`) → heading-aware ~400-token chunks → Ollama `/api/embed` (**`bge-m3`**,
  multilingual — German questions against English rule text; D28's `nomic-embed-text` failed
  that, the store's meta table pins the model) → **sqlite-vec** (`data/vectordb/rag.db`,
  cosine). Offline CLI: `python -m dmbot.rag.ingest <md> --source rulebook`. Per turn the brain
  embeds the player input (a turn without a player line — a roll to narrate, a director note —
  is not looked up; the lookup's time is `rag=` in the `[latency]` line, and the embed call keeps
  the embedder loaded for 30 minutes); chunks join the prompt **only above a relevance
  threshold**, so narration turns stay lean — grouped as `## Regelwerk` (source `rulebook`, rules ground truth)
  and `## Weltwissen` (sources `lore_imperium` + `lore_chaos`: the curated German Imperium/Chaos
  compendium `data/lore/*.md`, hand-authored, local-only — ADR 021; and `setting`: the Starter
  Set's Rokarth Setting Guide, ingested **without** its "Villains on Voll" spoiler chapter —
  D46). Block order: rules truth → broad lore → local Rokarth colour. The wiki lore corpora
  (D28) can join as further `source`s later if play demands breadth (Tyranids/Necrons/T'au are
  deliberately absent).
- **Played sessions join the store — the spoiler boundary sharpened, not weakened (ADR 054):**
  rotated session journals are chunked per scene and ingested at runtime
  (`dmbot/rag/ingest_session.py`; `!leave` background ingest + `!join` catch-up) under
  `session_<channel_id>` — a **separate** vec0 table plus an FTS5 mirror, with hybrid
  KNN+FTS retrieval on its own budget/threshold (≤2 chunks after Weltwissen, §7f). Only what
  was *played* enters the store; the adventure text stays out exactly as before, and the
  book path is byte-identical (test-pinned). Debug-campaign runs route into the sandboxed
  `session_debug_<channel_id>` source via the `.debug` archive marker (ADR 055).
  `DM_SESSION_MEMORY=0` switches ingest + retrieval off together.
- **Character sheets do NOT go into RAG** — they are structured JSON (§7).
- **Still open (Phase 10's second half):** the **profile bootstrap** — on first load of a new
  ruleset the DM reads the core-mechanics passages and proposes the profile (§9, ADR 005).
- **Source discipline:** rule questions are answered from the rulebook chunk, not from the
  model's gut — reduces hallucination. This matters more now: the DM learns *unfamiliar*
  systems from the PDF, so it must lean on retrieval rather than half-remembered rules.

---

## 9. Dice & resolution: generic engine + system profiles (code, not LLM)

The DM is system-agnostic, so dice logic is **not** hardcoded for one game. It is split in
two: a generic engine (code) and a per-system **profile** (data).

### System profile (data, per ruleset)
A small declarative file (`data/systems/<system>.json`) describing the core mechanic:
```jsonc
{
  "name": "imperium_maledictum",
  "dice": "1d100",
  "resolution": "roll_under",        // roll_under | roll_over | pool | sum_vs_target | ...
  "target_source": "skill_value",    // where the target number comes from
  "degrees": "tens_difference",      // how degrees/levels of success are computed
  "difficulty_ladder": {             // difficulty NAME → modifier (the number lives here, not in the LLM)
    "Einfach": 40, "Herausfordernd": 0, "Schwer": -20, "Sehr schwer": -30
  },
  "default_difficulty": "Herausfordernd",
  "advantage": "flip_d100",          // optional, system-specific
  "damage": "d10/d5 + modifiers",    // free-text or structured, optional
  "character_schema": {              // which stat/skill/resource fields a character has
    "characteristics": ["WS","BS","Str","Tgh","Ag","Int","Per","Wil","Fel"],
    "resource": "wounds",
    "skills": "list"
  }
}
```
Other systems are just other profiles (d20 roll-over vs DC; 2d6+mod PbtA; d6 success pool; …).

### Generic engine (`dmbot/rules/engine.py`)
Pure Python, fully decoupled from the LLM. Rolls dice (RNG **is always code**) and applies
the active profile to produce success/degrees. Unit-tested against each profile (IM first).
**Golden rule generalized:** dice *and* their resolution are code-driven via engine +
profile — never invented by the LLM.

### Profile bootstrap (MVP — proposed from the PDF, confirmed by the user)
On first load of a new ruleset, the DM reads the core-mechanics passages (RAG) and
**proposes a draft profile**; the user reviews/confirms/edits it once in the text channel;
the confirmed profile is saved to `data/systems/`. This is what realizes "paste the PDFs
and the DM knows what's played" for the *mechanics*. IM is simply the first profile
produced (or seeded) this way.

### How a test is requested
**Primary (default — the roll-detection router, ADR 014):** a **separate, stateless constrained-JSON
LLM call** classifies the player's latest action → `{needs_test, skill, difficulty}` (the `skill`
enum-constrained to the acting character's sheet, `difficulty` to the profile ladder); on a positive
verdict the engine rolls and the dice button is posted. This exists because the **inline marker
proved unreliable live** — narration models self-resolve uncertain actions ("du bemerkst …") instead
of requesting a roll, a *documented, model-size-independent* LLM-GM failure; as a *separate* step the
same 12B classifies reliably (nemo 8/8). On by default (`DM_ROLL_ROUTER`); the call is **stateless**
(its tiny prompt isn't the DM history and its JSON never re-enters that context), so it doesn't bloat
the narration context.

> **Timing (D40 — supersedes ADR 014's "after playback", not its design):** the classifier fires at
> **generation-end** and posts the dice button **concurrently with playback**, so the 🎲 appears
> while the DM still speaks instead of after the whole turn. On a single GPU Ollama serialises, so
> firing at turn-start would only queue the classifier behind the narration anyway — firing once the
> narration generation frees the GPU is the earliest point that doesn't delay the narration.
> **One narration at a time (D152, ADR 067):** a roll pressed during playback still starts the next turn early,
> but narration calls never overlap (one lock in the delivery pipeline), every answer is spoken whole
> after the one before it, and a turn with several dice buttons is narrated once, when its last roll is
> in (`DM_ROLL_BATCH_WAIT_SECONDS` bounds the wait for a roll nobody makes).
> **Dedupe (D43/ADR 018 — flips D40's marker-wins):** when the router is on, the **router wins** —
> the model's inline `<<TEST>>` requests are stripped from the text and *discarded*
> (`roll_button_source`): the constrained classifier picks reliable skills, the narration model
> doesn't (seen live: `<<TEST Heimlichkeit>>` for an attack). Exactly one button per action.
> **On Claude the marker decides (D140/ADR 018 amendment 2026-11-14):** when Claude narrated the
> turn (`marker_decides` reads the narrator recorded with the queued markers, so a Nemo fallback turn keeps D43), a valid
> marker — character on the sheet, skill on that sheet, difficulty on the profile ladder or an
> alias — is what gets rolled; the router classifies every speaker no valid marker covers (no
> marker, or an invalid one). **Safety net, both backends:** a marker repeated for the same
> character + skill in consecutive turns with no roll in between is honoured where the router
> posted nothing for that character (`MarkerRepeats`) — the narration model is otherwise stuck
> re-narrating a moment that waits for a roll. A Manifest request covers the psyker's action on
> every path. The router picks the difficulty from the situation (the middle only when nothing
> points easier or harder).

**Fallback (inline marker, only when the router is off):** with `DM_ROLL_ROUTER=0` an emitted
marker, e.g. `<<TEST Wahrnehmung Schwer für Tobi>>`, posts the button. The orchestrator
(`rules/marker.py`) detects it, strips it from the spoken text, and shows the dice button.
A bracketed marker is more reliable for a 12B model than strict JSON.

Either way the engine then rolls per the active profile and computes the result, which feeds back into
the next prompt (the DM narrates the consequence).

**The difficulty is a *word*, not a number — "dice = code" (golden rule #2):** the LLM picks a
rung from the profile's `difficulty_ladder` (e.g. *Schwer*); the engine looks up the modifier
(−20). The **target** is then resolved entirely in code: `target = skill value (character JSON,
`rules/characters.py`) + difficulty modifier (profile ladder)`. The LLM supplies neither number —
it only *names* the skill and how hard it feels. The GM thus rolls **for** the player (the table's
request, ADR 012). An explicit `±N` in the marker is accepted as a manual override.

**Fallback:** an unparseable `<<TEST …>>` is still stripped and yields a generic manual button;
if no character/skill value is on file the engine rolls the die and asks the player to compare
against their sheet — no break in flow. See ADR 004 + ADR 005 + ADR 012.

---

## 10. Model choice (German, fits in 12 GB)

Starting recommendation (runs on the 4070, later also on the 5080):

- **Primary: Mistral Nemo 12B (instruct).** Strong German, 128k context (good for long
  sessions + RAG), ~7–9 GB at Q4 — lots of headroom, runs on the 4070 too.
- **More quality: Mistral Small 24B (Q4 ~14 GB)** or **Qwen2.5 14B** — stronger, but tighter.
- **Embeddings:** `bge-m3` (multilingual; the initial `nomic-embed-text` plan failed
  German→English retrieval — ADR 019).
- **TTS voice:** `de_DE-thorsten-medium` as a start; test `thorsten_emotional` for more
  expression.

Final choice via taste test (Phase 0): the same German Eisenhorn prompt to several
models, compare tone & speed.

### The backend seam and the Claude backend (ADR 061)

Everything above the client talks to one surface, the `LLMClient` protocol in
`dmbot/llm/client.py`: `chat`, `chat_stream`, `last_stats`, `model`, `aclose`. Three things
implement it — `OllamaClient` (unchanged, the default), `ClaudeClient`
(`dmbot/llm/claude_client.py`) and `FailoverClient` (`dmbot/llm/failover.py`), which wraps the
other two when `DM_LLM_BACKEND=claude`. Orchestrator, routers, extractors, delivery, markers and
the replay harness do not know which one answers.

- **Tier rule.** `ClaudeClient` picks the model from the call's shape: a JSON-schema `format`
  means a classifier or extractor and goes to `CLAUDE_MODEL_AUX` (Haiku); every other call is
  prose and goes to `CLAUDE_MODEL_NARRATION` (Opus). No call site names a model.
- **Stateless.** One SDK `query()` per call; `DMBrain` stays the only owner of history, which is
  rendered into the prompt as a labelled transcript. No SDK session, no tools (Phase 12).
- **Not mappable on Claude:** `temperature` (the intro temperature of D83 is a no-op), server-side
  `stop` sequences, `repeat_penalty` / `repeat_last_n` / `top_p`. The client-side speaker-label
  cut stays the anti-puppeting guard. `num_ctx` is a *nominal* budget (`CLAUDE_NUM_CTX`, equal to
  Ollama's) so auto-recap and the `[ctx]` warning keep their cadence; on this backend the warning
  says that nothing is truncated. The recap call has its own output cap while Claude answers
  (2000 tokens, `dmbot.llm.recap_cap`), so a recap is not cut at its newest events; degraded or
  pinned to Ollama, Nemo keeps its 400.
- **`num_predict` is enforced by the client, on the text.** Opus thinks even with thinking
  disabled, and thinking counts against the CLI's per-request cap. Narration therefore runs with
  `effort="low"`, the per-request cap gets 1024 tokens of thinking headroom, and the client holds
  a *streamed* turn to `num_predict` × 3.4 characters — Nemo's spoken length for the same budget
  (Opus writes ~2 characters per token). Batch prose (the recap) has no spoken budget, only the
  per-request cap. A `max_tokens` stop cuts only once text has begun; before that the CLI's
  resume is read on. A cut
  reports `truncated` (the `✂` WARNING, `cut` in the `[latency]` line; `think=` shows the thinking
  tokens). End-of-answer markers still sit where the cap cuts — measured this phase, removed in
  Phase 12. (ADR 061, amendment 2026-10-25.)
- **Structured output is a tool call**, not a constrained decode: schema calls get three turns
  and a floor of 1024 output tokens, and a verdict that does not arrive is a lost verdict
  (callers fail open), not a backend failure.
- **The post-turn classifiers stay three calls (ADR 066).** After a turn the scene, fact and
  presence questions are three schema calls — three CLI starts, the answer sent three times
  (about 6,700 Haiku input tokens per turn, measured 2026-11-14). One combined call was built
  and removed again after its parity pass: its only failures were two timeouts on turns where
  someone new appears, and a timeout loses all three verdicts of the turn at once.
- **Isolation.** Empty working directory, no settings, skills, plugins, MCP servers or session
  file — otherwise the CLI would load this repo's `CLAUDE.md` into the DM's context.
- **Stats.** Narration and schema calls report into separate slots (`last_stats` /
  `last_aux_stats`), so a classifier running beside a narration stream cannot feed the turn's
  `[latency]` line or the auto-recap trigger. `OllamaClient` still has one slot.
- **Never an API key.** The CLI ranks `ANTHROPIC_API_KEY` above the subscription login; the
  backend refuses to run while it is set (`CLAUDE_ALLOW_API_KEY=1` overrides). The bot must run
  on the operator's own machine when this backend is on.

The full list of places where the installed SDK differs from the plan is ADR 061, "Amendment
(2026-10-06, build)".

_Re-confirmed 2026-06-08:_ gemma3:12b narrates a touch cleaner but did **not** fix the dice-marker
problem — both models self-resolve actions, which the **roll-detection router** (ADR 014) solves
*independently of model size*. **nemo kept** for tone; "upgrade to a bigger model" would not have
fixed the markers.

---

## 11. Risks & sticking points (honest)

- **Latency chain:** hear → VAD → STT → LLM → TTS → bridge → playback adds up.
  Mitigation: LAN/Tailscale instead of cloud, smaller Whisper model,
  sentence-by-sentence streaming TTS (ADR 017).
- **Feedback loop:** without the user-ID filter, DMbot transcribes its own DM voice →
  mandatory mitigation.
- **`discord-ext-voice-recv`:** less well-trodden than plain discord.py — the only real
  research part, but isolated in DMbot.
- **Two tokens/processes:** two bot applications, both must join the channel.
- **VAD false triggers with 2–5 people:** push-to-talk as an emergency exit if needed.
- **Remote Ollama reachability:** the colleague must be online & reachable; Tailscale
  recommended.
- **Rule hallucination:** contained by RAG + code-side dice/success logic.
- **Subscription policy (Claude backend):** using the Agent SDK on a personal subscription is
  permitted for individual use today and can change without notice. Mitigation: the Ollama path
  is never removed: `DM_LLM_BACKEND=ollama` or `!backend ollama` plays on locally, so a policy
  change costs quality, not the evening (ADR 061).
- **Windows specifics:** (a) **no `/tmp`** — build WAV paths via `tempfile.gettempdir()`,
  never hardcoded. (b) **Opus DLL** — discord.py voice (send *and* receive) needs libopus;
  on Windows you may have to ship the DLL and call `discord.opus.load_opus(...)`
  explicitly. (c) **faster-whisper on GPU** — CTranslate2 needs the cuDNN/cuBLAS/cudart
  DLLs; `stt/transcriber.py` registers and preloads them from the `nvidia-*-cu12` wheels before it
  imports faster-whisper, so nothing has to be on the `PATH`. Without the wheels it falls back to CPU int8.

---

## 12. Project structure (proposal)

This is the **DMbot repo**. Bot A is **not** part of it — it lives in the separate music
bot repo (`Pr0degie/musicbot`, branch `dungeon_master`); DMbot talks to it over HTTP per
the contract in §3. Do not create a `bot_a_bridge/` folder here.

```
cogitator/                 # = the DMbot repo
├── dmbot/                 # the DM bot
│   ├── voice/             # recv, resample, VAD + the Discord cogs (voicecog/dicecog/dmcog + scenecog/lorecog/npccog split off in ADR 039, clockcog/timecog/chekhovcog from ADR 047/048/050) + dice/ (DiceCog's method groups as mixins, ADR 065: routing, damage, manifest) + delivery.py (turn-delivery pipeline, ADR 035)
│   ├── stt/               # faster-whisper wrapper
│   ├── tts/               # piper + xtts (Coqui XTTS v2) wrappers
│   ├── llm/               # LLMClient seam: Ollama client, Claude client, failover; prompt building
│   ├── rag/               # ingestion + retrieval (the profile bootstrap, Phase 10b, is not built yet)
│   ├── memory/            # JSON state + recaps
│   ├── rules/             # engine.py + combat.py (attack/Warp resolution, ADR 037) + profile loader  ← deterministic core
│   ├── discord_ui/        # buttons, turn-order view
│   ├── orchestrator.py    # the DM brain (history + buffer → LLM)
│   ├── brain/             # DMBrain's records (channel.py, re-exported by orchestrator, ADR 034) and its method groups as mixins (ADR 065): pending, opening, side_calls, generation
│   ├── session/           # SessionRuntime's method groups as mixins (ADR 065): ingest, clocks, npcs, panels, persistence, seeding, scenes
│   ├── tools/             # dev CLIs: dm-check, dm-eval, dm-sync, logruns, text_replay
│   ├── config.py          # every setting, read from the environment / .env
│   ├── bridge.py          # HTTP client to Bot A (§3)
│   ├── turn_timing.py, gpu_health.py, shutdown.py, logsetup.py, logarchive.py   # latency record, CUDA latch, teardown, logs
│   ├── dice_images.py, dice_assets.py, ready_sound.py   # presentation only
│   └── runtime.py         # SessionRuntime — shared session state/services, injected into the cogs (ADR 029)
├── data/
│   ├── systems/           # system profiles, e.g. imperium_maledictum.json (§9)
│   ├── pdfs/              # loaded rulebook/lore/adventure PDFs (for RAG)
│   ├── sessions/          # JSON world state + recaps (per voice channel)
│   └── vectordb/          # vector store
├── prompts/
│   ├── dm_core_de.md      # generic GM persona (GERMAN — game content)
│   ├── campaign_tone_de.md # current campaign's tone/setting overlay (GERMAN)
│   ├── chekhov_extract_de.md     # extractor prompt: loose threads (ADR 050)
│   └── npc_memory_extract_de.md  # extractor prompt: NPC memory (ADR 044)
├── tests/                 # the suite; golden/ = the goldens for dm-eval
├── tools/                 # offline helpers (PDF → Markdown, dice renderer, …) + hooks/pre-push
├── docs/
│   ├── decisions/         # ADRs
│   └── verstehen/         # German chapters that explain the bot to a reader
├── SETUP.md               # install · run · external prerequisites · fresh-machine checklist
├── CLAUDE.md
├── roadmap.md
├── progress.md
└── architecture.md
```

> Bot A (the music bot) is a separate repo: the `cogs/dm_bridge.py` cog providing
> `GET /health` + blocking `POST /speak` (see §3).
>
> **Persona is layered:** `prompts/dm_core_de.md` is the generic, system- and
> setting-agnostic GM core. The *tone/setting* (e.g. Eisenhorn grimdark) is the campaign
> overlay `prompts/campaign_tone_de.md`, combined with the active system profile (§9) at
> runtime. Swapping campaign = swap overlay + profile, same DM.
>
> **MVP = one campaign**, so the layout above is flat. Multiple saved campaigns (a
> `data/campaigns/<name>/` library bundling its own pdfs/sessions/tone) is a Part-2 item.
