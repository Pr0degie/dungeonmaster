"""Claude backend behind the :class:`~dmbot.llm.client.LLMClient` seam (ADR 061, Phase 11).

Speaks the same ``chat`` / ``chat_stream`` / ``last_stats`` surface as ``OllamaClient`` through the
``claude-agent-sdk``, which drives the installed ``claude`` CLI on the operator's own subscription
login — no API key anywhere. The SDK is imported lazily, so the Ollama path never pulls it.

**Stateless.** Every call is one ``claude_agent_sdk.query()`` (one turn; a schema call may take
up to three, see ``_AUX_MAX_TURNS``). ``DMBrain`` stays the sole owner of history (redo,
echo-guard pair removal, auto-recap, crash restore); the history is rendered into the prompt
(:func:`render_transcript`), never resumed from an SDK session.

**Tier rule.** A call with a ``format`` is a classifier or extractor → the aux model; every other
call is prose → the narration model. The call sites don't know there are two models.

**Isolation.** The CLI would otherwise load this repo's ``CLAUDE.md``, skills, settings and MCP
servers into the DM's context. Every source is switched off explicitly in :meth:`_options`.

**Not mappable on Claude** (dropped here, the client-side guards above the seam stay in charge):
``temperature`` and server-side ``stop`` (logged once at first use), and the Nemo-specific
``repeat_penalty`` / ``repeat_last_n`` / ``top_p`` / ``num_ctx`` (silent — the caller never asked).

**The output cap is enforced here, not by the CLI.** ``CLAUDE_CODE_MAX_OUTPUT_TOKENS`` caps one
API request, but the CLI then asks the model to resume (up to three times) and finally fails the
run — measured live, not what the PRD assumed. So a narration answer is cut by this client: on
its text, at ``num_predict`` tokens' worth of characters, or at a ``max_tokens`` stop once text has
begun. That restores the hard cut ``num_predict`` means everywhere else. Opus thinks despite
``thinking`` disabled, so narration runs at low effort with thinking headroom on the per-request
cap (ADR 061, amendment 2026-10-25).

Where the installed SDK (checked against 0.2.163, CLI 2.1.291) differs from what the PRD assumed,
the code says so at the spot and ADR 061's SDK amendment records it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .client import LLMBackendError
from .cut_report import caller_reports

log = logging.getLogger(__name__)

_TRANSCRIPT_HEADER = "Setze die Sitzung fort; antworte nur als Spielleitung."
# ``<label>:`` on purpose, and exactly these two words: they are in ``sanitize._ROLE_LABELS``, so
# when the model echoes the transcript's form — opens with "Spielleitung:" or goes on to write a
# "Spieler: …" line itself — the speaker-label guards above the seam strip or cut it. Server-side
# `stop` does not exist here, so those guards are the only ones. A bracketed label was invisible
# to them.
_ROLE_LABELS = {"user": "Spieler:", "assistant": "Spielleitung:"}

# Floor for the per-request output cap of a schema call. The callers' ``num_predict`` is sized
# for Ollama's grammar-constrained JSON (80 for the roll router); Claude delivers structured
# output as a tool call it may precede with a sentence, and a cap that small made the CLI spend
# four requests on one verdict (measured: 5.4 s instead of one round trip).
_AUX_MIN_OUTPUT_TOKENS = 1024

# Structured output arrives as a ``StructuredOutput`` tool call. When the model answers in plain
# text first, the CLI needs a further turn to demand the call — with ``max_turns=1`` that run
# fails ("Reached maximum number of turns (1)", seen live). There are no other tools, so the
# extra turns can do nothing else. Narration stays at exactly one turn.
_AUX_MAX_TURNS = 3
# Ollama enforces ``format`` by grammar from the first token; here an instruction has to do it.
# Measured on Haiku: with this line the verdict comes in one request (1.5 s) instead of prose
# followed by the call (3 s).
_AUX_SYSTEM_SUFFIX = (
    "\n\nGib deine Antwort ausschließlich über das Werkzeug StructuredOutput ab, ohne Begleittext."
)

# Opus thinks even with ``thinking={"type": "disabled"}`` (CLI 2.1.310), and thinking counts
# against ``CLAUDE_CODE_MAX_OUTPUT_TOKENS`` — it can spend the whole cap before any text. Three
# things follow, for narration only: ``effort="low"`` keeps the thinking short (and the turn fast);
# the per-request cap gets this headroom on top of ``num_predict``; and the spoken budget is
# enforced on the text itself by this client (``_CHARS_PER_TOKEN``). ADR 061, amendment 2026-10-25.
_NARRATION_EFFORT = "low"
_THINKING_HEADROOM = 1024

# The longest silence between two messages of a stream that has begun to speak (s). Past the first
# delta there is no failover any more, but a CLI that hangs there would hold the narration lock
# until the bot is restarted. ADR 061, amendment 2026-12-23.
_STREAM_IDLE_LIMIT_S = 120.0

# The spoken budget of a streamed turn, in characters per ``num_predict`` token — sized so a
# turn may run as long as it could on Nemo (~3.4 chars/token), not as long as the same token
# count is on Opus (~2); the cap is meant as a brake on monologues that rarely engages (ADR 061,
# amendment 2026-10-25). Enforced as characters because the stream carries no per-delta token
# count.
_CHARS_PER_TOKEN = 3.4
# The recap's output cap on this backend (wired in by ``dmbot.llm.recap_cap``). The
# callers' 400 is an Ollama number that cut Opus recaps at their end — the newest events. The
# recap prompt names a hard length of 1200 characters, ~600 Opus tokens; this is room for more
# than three times that, so the cap is a brake on a runaway answer and never the thing that ends
# a recap. A cut still raises the ✂ WARNING. ADR 061, amendment 2026-11-13.
RECAP_OUTPUT_TOKENS = 2000


def render_transcript(messages: list[dict[str, str]]) -> str:
    """Render role-tagged history into the single prompt string a stateless call needs.

    One German instruction line, then one labelled block per message in order — the newest
    player line is last, so the model answers it. Pure; unknown roles are labelled by name.
    """
    blocks = [_TRANSCRIPT_HEADER]
    for message in messages:
        role = message.get("role", "")
        label = _ROLE_LABELS.get(role, f"{role}:")
        blocks.append(f"{label} {message.get('content', '')}")
    return "\n\n".join(blocks)


def _prompt(messages: list[dict[str, str]]) -> str:
    """The prompt for one call. A lone user message goes through verbatim: the routers,
    extractors and the recap send exactly one self-contained instruction, and the transcript
    header ("antworte nur als Spielleitung") would contradict it. Deviation from the PRD's
    "always a transcript", recorded in ADR 061's SDK amendment."""
    if len(messages) == 1 and messages[0].get("role") == "user":
        return messages[0].get("content", "")
    return render_transcript(messages)


def split_system(system: str, prompt: str) -> tuple[str, str]:
    """``(system file text, prompt)`` for one call — where the prompt cache can reach.

    The CLI sends our system prompt as ONE block with a cache breakpoint on it (captured request,
    CLI 2.1.325), so the cache only hits when the whole block is byte-identical to an earlier
    call's. A DM turn's system prompt changes every turn after its persona/recap head (scene card,
    state, RAG), which made every narration call a miss (D142). A
    :class:`~dmbot.llm.prompt_assembly.SystemPrompt` therefore sends only its ``stable`` head as
    the system prompt; the changing rest goes, verbatim and in the same order, in front of the
    prompt. Any other string goes through unchanged. Pure.
    """
    stable = getattr(system, "stable", "")
    if not stable or not system.startswith(stable):
        return str(system), prompt
    rest = system[len(stable):].lstrip("\n")
    if not rest:
        return stable, prompt
    return stable, f"{rest}\n\n{prompt}" if prompt else rest


def _sdk():
    """The lazily imported SDK module (kept out of the Ollama path, like ``xtts``)."""
    try:
        import claude_agent_sdk
    except ImportError as exc:
        raise LLMBackendError(f"claude-agent-sdk is not installed ({exc})") from exc
    return claude_agent_sdk


def _text_delta(event: dict[str, Any]) -> str:
    """The text of one raw stream event, or ``""`` for everything that isn't a text delta
    (thinking deltas, tool-use input deltas, block/message frames)."""
    if event.get("type") != "content_block_delta":
        return ""
    delta = event.get("delta") or {}
    if delta.get("type") != "text_delta":
        return ""
    return delta.get("text") or ""


def _prompt_tokens(usage: dict[str, Any]) -> tuple[int, int, int]:
    """``(prompt tokens, cache-read tokens, cache-write tokens)`` from a usage dict. The prompt
    is what the model read: fresh input + cache reads + cache writes (the three are disjoint).
    The write count tells "nothing is cached" from "cached every turn, never read" (D142)."""
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or 0)
    total = (
        int(usage.get("input_tokens") or 0)
        + cache_read
        + cache_write
    )
    return total, cache_read, cache_write


@dataclass
class _Call:
    """Everything one ``query()`` produced, collected while its messages go by."""

    model: str
    cap: int | None
    narration: bool
    started: float
    resolved_model: str = ""  # the id the answer came from — ``model`` may be an alias ("opus")
    spawn_ms: int | None = None
    texts: list[str] = field(default_factory=list)
    deltas: list[str] = field(default_factory=list)  # the same text, as it streamed in
    result: Any = None
    # From the raw stream frames — the only source when the call ends before its result.
    prompt_tokens: int | None = None
    cache_read: int = 0
    cache_write: int = 0
    output_tokens: int | None = None
    thinking_tokens: int | None = None
    stop_reason: str | None = None  # of the current API request (reset at each message_start)
    cut: bool = False  # ended by this client at the output cap
    text_budget: int | None = None  # streamed narration: the spoken budget in characters
    text_chars: int = 0
    budget_cut: bool = False  # the cut came from the text budget, not a max_tokens stop
    fields: str = ""  # a schema call's top-level field names — tells the ``[aux]`` lines apart


class ClaudeClient:
    """Async Claude client over the Agent SDK. One per bot; close it on shutdown."""

    def __init__(
        self,
        *,
        narration_model: str = "opus",
        aux_model: str = "haiku",
        fallback_model: str | None = None,
        num_ctx: int = 24576,
        cli_path: str | None = None,
        allow_api_key: bool = False,
        timeout: float = 120.0,
        app_version: str = "0.0.0",
    ) -> None:
        self._narration_model = narration_model
        self._aux_model = aux_model
        self._fallback_model = fallback_model or None
        # A nominal budget, not the model's real window: auto-recap (ADR 027) and the [ctx] warning
        # key on prompt_eval / num_ctx, so it stays equal to Ollama's to keep recap cadence identical.
        self._num_ctx = num_ctx
        self._cli_path = cli_path or None
        self._allow_api_key = allow_api_key
        # Batch calls: the whole call. Streaming: only until the first delta — after that the turn
        # is being spoken and only a silence of _STREAM_IDLE_LIMIT_S ends it.
        self._timeout = timeout
        self._app = f"cogitator-dmbot/{app_version}"
        # Working area under the system temp dir (never /tmp): `cwd/` stays EMPTY so the CLI finds
        # no CLAUDE.md / .claude there; `prompts/` holds the per-call system-prompt files.
        self._workdir = Path(tempfile.mkdtemp(prefix="cogitator-claude-", dir=tempfile.gettempdir()))
        self._cwd = self._workdir / "cwd"
        self._prompts = self._workdir / "prompts"
        self._cwd.mkdir()
        self._prompts.mkdir()
        self._warned: set[str] = set()
        self._stderr_tail: list[str] = []
        # Two slots, one per tier. The brain reads `last_stats` right after a narration call for
        # the [latency] line and the auto-recap trigger; a classifier that finishes while a
        # narration stream is still open (they run concurrently on this backend) must not put
        # its numbers there. Schema calls therefore report into `last_aux_stats` only.
        self.last_stats: dict | None = None
        self.last_aux_stats: dict | None = None

    @property
    def model(self) -> str:
        """The narration model — what the table hears. ``last_stats`` is the most recent prose
        call's accounting, ``last_aux_stats`` the most recent schema call's."""
        return self._narration_model

    # ---- request building --------------------------------------------------------------

    def _warn_once(self, knob: str, message: str) -> None:
        if knob not in self._warned:
            self._warned.add(knob)
            log.warning(message)

    def _on_stderr(self, line: str) -> None:
        """Keep the CLI's last stderr lines for the error message of a failed call."""
        self._stderr_tail.append(line.rstrip())
        del self._stderr_tail[:-5]

    def _options(self, system_file: Path, options: dict | None, format: dict | str | None):
        """Map one call onto ``ClaudeAgentOptions``. Returns ``(sdk options, model, output cap)``."""
        sdk = _sdk()
        options = options or {}
        if "temperature" in options:
            self._warn_once(
                "temperature",
                "Claude backend: `temperature` is not settable through the Agent SDK — ignored "
                "(the intro temperature of D83 is a no-op here; its retry guard still applies).",
            )
        if options.get("stop"):
            self._warn_once(
                "stop",
                "Claude backend: server-side `stop` sequences are not available through the Agent "
                "SDK — ignored (the client-side speaker-label cut stays the anti-puppeting guard).",
            )
        narration = format is None
        model = self._narration_model if narration else self._aux_model
        env = {"CLAUDE_AGENT_SDK_CLIENT_APP": self._app}
        cap = int(options["num_predict"]) if options.get("num_predict") else None
        if cap and not narration:
            cap = max(cap, _AUX_MIN_OUTPUT_TOKENS)
        if cap:
            # The SDK has no max_tokens field; the CLI reads this env var, per API request. The
            # cut itself (and with it the loss of end-of-answer markers) happens in _run().
            # Narration gets thinking headroom; its spoken budget is held on the text instead.
            request_cap = cap + _THINKING_HEADROOM if narration else cap
            env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(request_cap)
        sdk_options = sdk.ClaudeAgentOptions(
            # A system prompt of ours REPLACES the CLI's coding prompt (never the preset). Passed as
            # a file, not the plain string the PRD assumed: the SDK puts a string on the command
            # line, and persona + state + RAG outgrows Windows' 32,767-character limit.
            system_prompt={"type": "file", "path": str(system_file)},
            model=model,
            fallback_model=self._fallback_model,
            max_turns=1 if format is None else _AUX_MAX_TURNS,
            # Always on, also for batch calls: the raw frames carry the per-request stop reason
            # and usage, which is how the output cap is detected.
            include_partial_messages=True,
            # Not honoured by Opus on CLI 2.1.310 (see _NARRATION_EFFORT); kept for the models
            # that do honour it.
            thinking={"type": "disabled"},
            effort=_NARRATION_EFFORT if narration else None,
            # No tools this round (Phase 12).
            tools=[],
            allowed_tools=[],
            permission_mode="dontAsk",
            # Isolation — every source the CLI would load on its own, switched off one by one:
            cwd=str(self._cwd),          # an empty dir: no project CLAUDE.md / .claude to discover
            setting_sources=[],          # no user / project / local settings, memory or hooks
            skills=None,                 # no skills (a list here would re-enable setting sources)
            plugins=[],                  # no plugins
            mcp_servers={},              # no MCP servers of ours …
            strict_mcp_config=True,      # … and none from the operator's own Claude Code config
            # The SDK has no field for this (0.2.163); the CLI flag keeps every DM turn from being
            # written to ~/.claude/projects as a session transcript.
            extra_args={"no-session-persistence": None},
            env=env,
            cli_path=self._cli_path,
            stderr=self._on_stderr,
        )
        if isinstance(format, dict):
            sdk_options.output_format = {"type": "json_schema", "schema": format}
        return sdk_options, model, cap

    # ---- one query ---------------------------------------------------------------------

    async def _run(self, call: _Call, sdk_options, prompt: str, *, partial: bool) -> AsyncIterator[str]:
        """Drive one ``query()``: yield text deltas (streaming only), collect the rest into
        ``call``. Every failure leaves as :class:`LLMBackendError`. Closing this generator early
        closes the SDK stream, which ends the CLI subprocess."""
        sdk = _sdk()
        self._stderr_tail.clear()
        deadline: float | None = call.started + self._timeout  # None: speaking, the idle limit rules
        stream = sdk.query(prompt=prompt, options=sdk_options)
        messages = stream.__aiter__()
        try:
            while True:
                try:
                    message = await asyncio.wait_for(
                        messages.__anext__(),
                        _STREAM_IDLE_LIMIT_S if deadline is None
                        else max(deadline - time.monotonic(), 0.001),
                    )
                except StopAsyncIteration:
                    break
                if call.spawn_ms is None:
                    call.spawn_ms = round((time.monotonic() - call.started) * 1000)
                if isinstance(message, sdk.StreamEvent):
                    if message.parent_tool_use_id is not None:
                        continue
                    self._note_stream_frame(call, message.event)
                    delta = _text_delta(message.event)
                    if delta and call.text_budget is not None:
                        room = call.text_budget - call.text_chars
                        if len(delta) > room:
                            # The spoken budget: trim the overflowing delta and end the turn here.
                            delta = delta[:max(room, 0)]
                            call.cut = call.budget_cut = True
                    if delta:
                        call.text_chars += len(delta)
                        call.deltas.append(delta)
                    if delta and partial:
                        deadline = None  # speaking has begun — no failover past this point
                        yield delta
                    if call.budget_cut:
                        break
                    if (call.stop_reason == "max_tokens" and call.narration
                            and (call.deltas or call.texts)):
                        # The hard cut. Left alone, the CLI would now ask the model to resume and
                        # keep the turn talking past its spoken budget. A request that ended
                        # before any text (all thinking) is not cut: the resume brings the text.
                        call.cut = True
                        break
                elif isinstance(message, sdk.AssistantMessage):
                    if message.error == "max_output_tokens":
                        # A schema call that never got to its structured answer within the cap
                        # (the CLI's resume attempts are used up). Not a backend failure: the
                        # caller gets the text and fails open, as with a bad verdict from Ollama.
                        call.cut = True
                        break
                    if message.error:
                        # The text of such a message is the CLI's "API Error: …" prose — it must
                        # never reach the table as narration.
                        raise LLMBackendError(f"Claude answered with an error ({message.error})")
                    if message.model:
                        call.resolved_model = message.model
                    call.texts.extend(
                        block.text for block in message.content if isinstance(block, sdk.TextBlock)
                    )
                elif isinstance(message, sdk.RateLimitEvent):
                    self._on_rate_limit(message.rate_limit_info)
                elif isinstance(message, sdk.ResultMessage):
                    if message.is_error and message.subtype == "error_max_turns" and not call.narration:
                        # A schema call that used up its turns without the tool call. Like the
                        # spent cap above: this verdict is lost, the backend is not down — an
                        # error here would push the narration onto the fallback for a cooldown.
                        call.cut = True
                        break
                    if message.is_error:
                        detail = "; ".join(message.errors or []) or message.result or message.subtype
                        raise LLMBackendError(f"Claude returned an error result: {detail}")
                    call.result = message
        except LLMBackendError:
            raise
        except TimeoutError as exc:
            if deadline is None:
                raise LLMBackendError(
                    f"Claude stalled mid-answer for {_STREAM_IDLE_LIMIT_S:.0f}s ({call.model})"
                ) from exc
            raise LLMBackendError(
                f"Claude did not answer within {self._timeout:.0f}s ({call.model})"
            ) from exc
        except Exception as exc:  # noqa: BLE001 — see below
            # Deliberately everything: besides its own error types the SDK raises bare
            # `Exception` (a failed or timed-out initialize handshake), and anything that escaped
            # here unmapped would bypass the failover and leave the table with a silent turn.
            # Task cancellation is a BaseException and passes through untouched.
            tail = " | ".join(self._stderr_tail)
            raise LLMBackendError(
                f"Claude CLI failed ({exc.__class__.__name__}): {exc}" + (f" — {tail}" if tail else "")
            ) from exc
        finally:
            # Also the early-close path (pause, speaker-label abort, the output-cap cut). `query()`
            # does not close its inner generator on an early exit (PEP 533; the SDK only does so
            # one level down), so the subprocess is ended by the event loop finalising that
            # generator: stdin EOF, up to 5 s grace, then terminate. Measured: the CLI process is
            # gone about 5 s after this line, and on an early close this line returns at once —
            # which is what a turn wants. On a timeout or a cancelled task the SDK generator has
            # already run that same shutdown inline, so those two paths do wait for it. Recorded
            # in ADR 061's SDK amendment.
            await stream.aclose()

    def _note_stream_frame(self, call: _Call, event: dict[str, Any]) -> None:
        """Track usage and stop reason from the raw frames. The first ``message_start`` also sets
        provisional ``last_stats``, so an aborted stream (which never reaches its result) doesn't
        leave the previous call's numbers behind."""
        kind = event.get("type")
        if kind == "message_start":
            call.stop_reason = None  # a new API request (the CLI's resume after a cap)
            if call.prompt_tokens is None:
                usage = (event.get("message") or {}).get("usage") or {}
                call.prompt_tokens, call.cache_read, call.cache_write = _prompt_tokens(usage)
                self._store_stats(call, truncated=False)
        elif kind == "message_delta":
            call.stop_reason = (event.get("delta") or {}).get("stop_reason")
            usage = event.get("usage") or {}
            output_tokens = usage.get("output_tokens")
            if output_tokens is not None:
                call.output_tokens = output_tokens
            thinking = (usage.get("output_tokens_details") or {}).get("thinking_tokens")
            if thinking is not None:
                call.thinking_tokens = thinking

    def _store_stats(self, call: _Call, *, truncated: bool) -> dict:
        """Put the call's stats into its tier's slot (see ``__init__``) and return them."""
        stats = self._stats(call, truncated=truncated)
        if call.narration:
            self.last_stats = stats
        else:
            self.last_aux_stats = stats
        return stats

    @staticmethod
    def _log_aux(call: _Call, stats: dict) -> None:
        """One ``[aux]`` line per completed schema call, from that call's own numbers. Logging
        only. It is written here and not read from ``last_aux_stats`` by the caller: the three
        post-turn classifiers run side by side and share that slot, so a reader could not tell
        whose numbers it holds. ``fields`` are the schema's top-level names — what tells a scene
        verdict (``ziel``) from a fact verdict in the log. ``in`` counts cache reads in, like
        ``ctx=`` in the ``[latency]`` line; ``total`` is spawn to result."""
        def shown(value: object) -> object:
            return "?" if value is None else value

        log.info(
            "[aux] %s fields=%s in=%s cache=%s out=%s turns=%s spawn=%sms api=%sms total=%dms%s",
            call.model, call.fields or "—", shown(stats["prompt_eval_count"]),
            stats["cache_read"], shown(stats["eval_count"]),
            call.result.num_turns if call.result is not None else "?",
            shown(stats["spawn_ms"]), shown(stats["api_ms"]),
            round((time.monotonic() - call.started) * 1000),
            " cut" if stats["truncated"] else "",
        )

    def _stats(self, call: _Call, *, truncated: bool) -> dict:
        """The ``last_stats`` dict: Ollama's three keys plus the Claude extras."""
        result = call.result
        if result is not None and result.usage:
            prompt_tokens, cache_read, cache_write = _prompt_tokens(result.usage)
            output_tokens = result.usage.get("output_tokens")
            thinking = (result.usage.get("output_tokens_details") or {}).get("thinking_tokens")
        else:
            prompt_tokens, cache_read, cache_write = call.prompt_tokens, call.cache_read, call.cache_write
            output_tokens = call.output_tokens
            thinking = call.thinking_tokens
        return {
            "prompt_eval_count": prompt_tokens,
            "eval_count": output_tokens,  # thinking included, as billed
            "thinking": thinking,
            "num_ctx": self._num_ctx,
            "cache_read": cache_read,
            "cache_write": cache_write,
            "spawn_ms": call.spawn_ms,
            "api_ms": result.duration_api_ms if result is not None else None,
            "model": call.model,
            "resolved_model": call.resolved_model,
            "truncated": truncated,
        }

    def _on_rate_limit(self, info) -> None:
        if info.status == "rejected":
            raise LLMBackendError(
                f"Claude rate limit reached ({info.rate_limit_type or 'unknown'})",
                resets_at=info.resets_at,
            )
        if info.status == "allowed_warning":
            log.warning(
                "Claude rate limit warning — %s at %s, resets at %s",
                info.rate_limit_type or "limit",
                f"{info.utilization:.0%}" if info.utilization is not None else "unknown utilisation",
                time.strftime("%H:%M", time.localtime(info.resets_at)) if info.resets_at else "unknown",
            )

    def _finish(self, call: _Call) -> None:
        """Set the stats for a completed call and say so when the output cap cut it."""
        result = call.result
        stop_reason = (result.stop_reason if result is not None else None) or call.stop_reason
        output_tokens = (
            result.usage.get("output_tokens") if result is not None and result.usage
            else call.output_tokens
        )
        # The SDK does expose a stop reason (`ResultMessage.stop_reason`, and per request in the
        # raw frames); the token comparison is only the fallback for a call that carries none.
        if call.cut:
            truncated = True
        elif stop_reason is not None:
            truncated = stop_reason == "max_tokens"
        else:
            text_tokens = (
                output_tokens - (call.thinking_tokens or 0)
                if output_tokens is not None and call.narration else output_tokens
            )
            truncated = bool(call.cap and text_tokens is not None and text_tokens >= call.cap)
        stats = self._store_stats(call, truncated=truncated)
        if not call.narration:
            self._log_aux(call, stats)
        if not truncated:
            return
        if call.budget_cut:
            shown = call.cap  # cut exactly at the spoken budget
        elif output_tokens is not None:
            shown = output_tokens - (call.thinking_tokens or 0) if call.narration else output_tokens
        else:
            shown = "?"
        if call.narration:
            stats = self.last_stats
            stats["cut_tokens"], stats["cap"] = shown, call.cap
            if caller_reports():
                return  # a DM turn: the turn core writes the line, with the dropped characters
            # Measured, not fixed (ADR 061): every end-of-answer marker sits where the cap cuts.
            log.warning("✂ Antwort an der Ausgabegrenze abgeschnitten (%s/%s Tokens)", shown, call.cap or "?")
        else:
            log.warning(
                "Claude aux call (%s) hit the output cap without a complete answer (%s/%s tokens) "
                "— the caller falls back.", call.model, shown, call.cap or "?",
            )

    def _refuse_api_key(self) -> None:
        """The CLI ranks ``ANTHROPIC_API_KEY`` above the subscription login and would silently
        bill the API. Refusing per call (not only in the preflight) is what makes the failover
        take over when the key is present."""
        if not self._allow_api_key and os.environ.get("ANTHROPIC_API_KEY", "").strip():
            raise LLMBackendError(
                "ANTHROPIC_API_KEY is set — the Claude backend refuses to run, it would bill the "
                "API instead of the subscription (unset it, or CLAUDE_ALLOW_API_KEY=1)."
            )

    def _begin(self, system: str, messages: list[dict[str, str]], options: dict | None,
               format: dict | str | None, *, spoken: bool = False):
        """Prepare one call: ``(call, sdk options, system file, prompt)``."""
        self._refuse_api_key()
        system_file = self._prompts / f"system-{uuid.uuid4().hex}.md"
        if spoken and format is None and not getattr(system, "stable", ""):
            # A str operation on the way (concatenation, strip, f-string) turns the SystemPrompt
            # into a plain str and drops its head: the whole prompt goes out as the system block
            # and the narration cache silently stays at zero (D142). Say so instead.
            log.error(
                "spoken narration call without a stable system-prompt head (%s) — the whole "
                "system prompt is sent and the prompt cache cannot hit (D142)",
                type(system).__name__,
            )
        system, prompt = split_system(system, _prompt(messages))
        if isinstance(format, dict):
            system += _AUX_SYSTEM_SUFFIX
        try:
            sdk_options, model, cap = self._options(system_file, options, format)
            # The working area can vanish under a long-running bot (a temp cleaner); put it back
            # rather than fail every call until the next restart.
            self._cwd.mkdir(parents=True, exist_ok=True)
            self._prompts.mkdir(parents=True, exist_ok=True)
            # newline="\n": text mode on Windows wrote every line ending as CRLF into what the
            # model reads (seen in the captured request); the prompt over stdin has plain LF.
            system_file.write_text(system, encoding="utf-8", newline="\n")
        except LLMBackendError:
            raise
        except Exception as exc:  # noqa: BLE001 — same reason as in _run: nothing may bypass the failover
            raise LLMBackendError(
                f"Claude call could not be prepared ({exc.__class__.__name__}): {exc}"
            ) from exc
        call = _Call(model=model, cap=cap, narration=format is None, started=time.monotonic())
        if isinstance(format, dict):
            call.fields = ",".join(format.get("properties") or ())
        if spoken and cap:
            # Only a streamed turn is spoken as it arrives. Batch prose — the recap above all —
            # is held only by the per-request cap: a recap cut at the spoken budget loses exactly
            # its newest events (ADR 061, amendment 2026-10-25).
            call.text_budget = round(cap * _CHARS_PER_TOKEN)
        return call, sdk_options, system_file, prompt

    # ---- the seam ----------------------------------------------------------------------

    async def chat(
        self,
        system: str,
        messages: list[dict[str, str]],
        *,
        options: dict | None = None,
        format: dict | str | None = None,
    ) -> str:
        """One finished answer. With a JSON-schema ``format`` the validated object comes back as
        a JSON string, so the callers' ``json.loads`` + validators run unchanged. Raises
        :class:`LLMBackendError` on any failure."""
        call, sdk_options, system_file, prompt = self._begin(system, messages, options, format)
        try:
            async for _ in self._run(call, sdk_options, prompt, partial=False):
                pass
        finally:
            system_file.unlink(missing_ok=True)
        result = call.result
        if result is None and not call.cut:
            raise LLMBackendError("Claude ended the call without a result")
        self._finish(call)
        if isinstance(format, dict) and result is not None and result.structured_output is not None:
            return json.dumps(result.structured_output, ensure_ascii=False)
        text = result.result if result is not None else None
        if text is None:
            # A cut call has no result. The assistant message normally precedes the stop frame,
            # but the deltas are the same text and do not depend on that order.
            text = "".join(call.texts) or "".join(call.deltas)
        return text.strip()

    async def chat_stream(
        self,
        system: str,
        messages: list[dict[str, str]],
        *,
        options: dict | None = None,
    ) -> AsyncIterator[str]:
        """Like :meth:`chat`, but yield the answer's text deltas as they arrive. Stopping
        iteration / ``aclose()`` ends the generation (the client-side stop-label abort). An error
        before the first delta raises :class:`LLMBackendError` with nothing yielded, which is
        what lets the failover re-issue the turn; a stream that goes silent for
        ``_STREAM_IDLE_LIMIT_S`` after it raises the same error, with the partial answer already
        out. ``last_stats`` is final once the stream ends."""
        call, sdk_options, system_file, prompt = self._begin(system, messages, options, None, spoken=True)
        run = self._run(call, sdk_options, prompt, partial=True)
        try:
            async for delta in run:
                yield delta
        finally:
            await run.aclose()
            system_file.unlink(missing_ok=True)
        if call.result is None and not call.cut:
            raise LLMBackendError("Claude ended the stream without a result")
        self._finish(call)

    async def aclose(self) -> None:
        shutil.rmtree(self._workdir, ignore_errors=True)
