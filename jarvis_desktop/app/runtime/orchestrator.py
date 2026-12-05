"""Top-level orchestrator - the single reasoning core for the assistant."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
import os
import random
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from ..core.logging import StructuredLog
from .registry import REGISTRY

log = StructuredLog(__name__)


# get_time / get_date: the clock is already in every turn's prompt, and asking for it
# through a tool costs a second model round (~3 s of silence for "what time is it").
_DEFAULT_EXCLUDED_TOOLS = {"delegate_to_startup_briefing", "get_time", "get_date"}


EventCallback = Callable[[str, Dict[str, Any]], None]
SentenceCallback = Callable[[str], None]

# ponytail: naive splitter, "Mr. Smith" splits early. Fine for speech pacing.
_SENTENCE_END = re.compile(r"[.!?…](?=\s)")


# Spoken at once when a slow tool starts and the model said nothing itself, so the
# user never waits in silence. Matched by tool-name prefix; fast tools have no entry.
_WORKING_LINES: Dict[str, tuple[str, ...]] = {
    "web_search": ("Let me look that up.", "One moment, I'll check.", "Looking into it now."),
    "delegate_to_research": ("Let me look into that.", "One moment, I'll dig into it."),
    "delegate_to_": ("One moment while I pull that together.", "Give me a moment."),
    "calendar_list": ("Checking your calendar.", "Let me look at your calendar."),
    "mail_list": ("Checking your mail.", "Let me look through your inbox."),
    "mail_search": ("Searching your mail.", "Let me look through your inbox."),
    "files_": ("Let me take a look.", "One moment."),
    "knowledge_": ("Let me check your notes.", "One moment."),
    "screen_describe": ("Let me take a look.",),
}


def _working_line(tool_names: List[str]) -> str:
    for name in tool_names:
        for prefix, lines in _WORKING_LINES.items():
            if name.startswith(prefix):
                return random.choice(lines)
    return ""


class Orchestrator:
    """Stateful, tool-using reasoning core shared across a conversation."""

    def __init__(
        self,
        *,
        tools: Optional[List[str]] = None,
        excluded_tools: Optional[set[str]] = None,
        model: Optional[str] = None,
        max_iterations: int = 6,
        max_tool_output_chars: int = 6000,
        max_history_messages: int = 24,
    ) -> None:
        self._client = None
        self._explicit_tools = tools
        self._excluded_tools = (
            set(excluded_tools) if excluded_tools is not None else set(_DEFAULT_EXCLUDED_TOOLS)
        )
        self._model = model
        self.max_iterations = max_iterations
        self.max_tool_output_chars = max_tool_output_chars
        self.max_history_messages = max_history_messages
        self._history: List[Dict[str, Any]] = []
        self._system_prompt: Optional[str] = None
        self._lock = asyncio.Lock()
        self._turn = 0
        # (tool, canonical args) -> turn number when its preview was shown
        self._pending_confirms: Dict[str, int] = {}

    # ------------------------------------------------------------------ public

    def reset(self) -> None:
        """Forget the running conversation (e.g. on a fresh activation)."""
        self._history = []

    async def handle(
        self,
        user_text: str,
        *,
        context: str = "",
        on_event: Optional[EventCallback] = None,
        on_sentence: Optional[SentenceCallback] = None,
        announce_tools: Optional[Callable[[], bool]] = None,
    ) -> str:
        """Plan + act on one user utterance and return the spoken reply text.

        ``announce_tools`` is asked when a tool is about to run: False means the
        user has already heard an acknowledgement, so no "let me check" is added.

        ``on_sentence`` receives each complete sentence of the final answer as
        it streams, so the voice layer can start speaking before the reply is
        finished. Fallback/error strings are only returned, never streamed.
        """
        user_text = (user_text or "").strip()
        if not user_text:
            return ""

        async with self._lock:
            self._turn += 1
            try:
                client = self._get_client()
            except Exception as e:
                log.error("orchestrator.client_init_failed", error=str(e))
                return "I can't reach my reasoning core right now."

            system_prompt = self._get_system_prompt()
            tool_schemas = self._chat_tool_schemas()

            messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
            # The system prompt is cached, so its clock goes stale; give the real time every turn.
            now = datetime.now().astimezone()
            messages.append({
                "role": "system",
                "content": (
                    f"Current local time: {now.strftime('%A %Y-%m-%dT%H:%M%z')}. "
                    "Answer time and date questions from this."
                ),
            })
            if context:
                messages.append({"role": "system", "content": f"Context: {context}"})
            messages.extend(self._history)
            messages.append({"role": "user", "content": user_text})

            t0 = time.perf_counter()
            tools_called: List[str] = []
            log.info("orchestrator.turn.start", task_preview=_preview(user_text))

            final_text = await self._run_tool_loop(
                client, messages, tool_schemas, tools_called, on_event, on_sentence,
                announce_tools or (lambda: True),
            )

            duration = round(time.perf_counter() - t0, 3)
            log.info(
                "orchestrator.turn.done",
                seconds=duration,
                tools_called=tools_called,
                reply_preview=_preview(final_text),
            )

            self._remember(user_text, final_text)
            return final_text


    async def _run_tool_loop(
        self,
        client,
        messages: List[Dict[str, Any]],
        tool_schemas: List[Dict[str, Any]],
        tools_called: List[str],
        on_event: Optional[EventCallback],
        on_sentence: Optional[SentenceCallback] = None,
        announce_tools: Callable[[], bool] = lambda: True,
    ) -> str:
        spoken = 0
        emit = on_sentence
        if emit is not None:
            def on_sentence(sentence: str) -> None:  # counts what the user has heard this turn
                nonlocal spoken
                spoken += 1
                emit(sentence)

        for iteration in range(self.max_iterations):
            try:
                content, tool_calls = await self._stream_completion(
                    client,
                    on_sentence,
                    announce_tools,
                    model=self._model_for(iteration),
                    messages=messages,
                    tools=tool_schemas or None,
                    tool_choice="auto" if tool_schemas else "none",
                )
            except Exception as e:
                log.error("orchestrator.llm_error", iteration=iteration, error=str(e))
                return "Something went wrong while I was thinking that through."

            assistant_entry: Dict[str, Any] = {"role": "assistant", "content": content}
            if tool_calls:
                assistant_entry["tool_calls"] = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {"name": tc["name"], "arguments": tc["arguments"] or "{}"},
                    }
                    for tc in tool_calls
                ]
            messages.append(assistant_entry)

            if not tool_calls:
                return content.strip() or "I'm not sure how to help with that."

            tools_called.extend(tc["name"] for tc in tool_calls)
            if on_sentence and not spoken and announce_tools():
                line = _working_line([tc["name"] for tc in tool_calls])
                if line:
                    on_sentence(line)
            results = await asyncio.gather(
                *(self._execute_tool_call(tc, on_event) for tc in tool_calls)
            )
            for tc, output in results:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": output,
                })

        log.warning("orchestrator.iteration_limit", limit=self.max_iterations, tools_called=tools_called)
        messages.append({
            "role": "user",
            "content": (
                "Give your best spoken answer now using only what you've already "
                "learned. Do not request any more tool calls."
            ),
        })
        try:
            content, _ = await self._stream_completion(
                client,
                on_sentence,
                announce_tools,
                model=self._model_for(self.max_iterations),
                messages=messages,
                tool_choice="none",
            )
            return content.strip() or "I couldn't quite pin that down in time."
        except Exception as e:
            log.error("orchestrator.final_llm_error", error=str(e))
            return "I couldn't quite pin that down in time."

    async def _stream_completion(
        self,
        client,
        on_sentence: Optional[SentenceCallback],
        announce_tools: Callable[[], bool] = lambda: True,
        **kwargs,
    ) -> tuple[str, List[Dict[str, str]]]:
        """Stream one completion; return (content, tool_calls).

        Text the model writes before a tool call ("Let me check the markets.")
        is spoken at once, so the user hears something while the tool runs.
        """
        # Voice needs the first word fast: no hidden reasoning pass. The GPT-5.4+/6 models
        # also refuse function tools on this endpoint unless reasoning is off.
        stream = await client.chat.completions.create(
            stream=True, reasoning_effort="none", **kwargs
        )
        content = ""
        spoken_upto = 0
        calls: Dict[int, Dict[str, str]] = {}
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta.tool_calls and on_sentence and not calls:
                lead_in = content[spoken_upto:].strip()
                spoken_upto = len(content)
                if lead_in and announce_tools():
                    on_sentence(lead_in)
            for tc in delta.tool_calls or []:
                slot = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function:
                    slot["name"] += tc.function.name or ""
                    slot["arguments"] += tc.function.arguments or ""
            if delta.content:
                content += delta.content
                if on_sentence and not calls:
                    spoken_upto = _flush_sentences(content, spoken_upto, on_sentence)
        if on_sentence and not calls:
            tail = content[spoken_upto:].strip()
            if tail:
                on_sentence(tail)
        return content, [calls[i] for i in sorted(calls)]

    def _model_for(self, iteration: int) -> str:
        """Fast model picks the tools; the strong one reads their results and answers.
        ``OPENAI_ORCHESTRATOR_MODEL_STRONG=`` (empty) keeps the fast model throughout."""
        strong = os.getenv("OPENAI_ORCHESTRATOR_MODEL_STRONG", "gpt-6-sol")
        if strong and iteration >= 1:
            return strong
        return self._model or _default_model()

    async def _execute_tool_call(self, tc: Dict[str, str], on_event: Optional[EventCallback]) -> tuple[Any, str]:
        tool_name = tc["name"]

        try:
            args = json.loads(tc["arguments"] or "{}")
        except json.JSONDecodeError:
            args = {}

        entry = REGISTRY._entries.get(tool_name)
        if entry is not None and entry.requires_confirm and not self._confirmed(tool_name, args):
            return tc, (
                f"NOT RUN YET - needs the user's confirmation. Tell the user in one sentence what "
                f"{tool_name} will do with {json.dumps(args, ensure_ascii=False)} and ask for a yes. "
                "If they agree, call it again with exactly the same arguments."
            )

        result = await REGISTRY.call(tool_name, args)
        if result.get("ok"):
            payload = result.get("result")
            output = (
                json.dumps(payload, ensure_ascii=False, default=str)
                if isinstance(payload, (dict, list))
                else str(payload)
            )
            if tool_name == "web_search":
                log.info("orchestrator.web_search_raw", output=output)
        else:
            output = f"Error: {result.get('error', 'unknown error')}"

        self._emit_side_effects(tool_name, args, result, output, on_event)

        if len(output) > self.max_tool_output_chars:
            output = output[: self.max_tool_output_chars] + "…(truncated)"

        return tc, output

    def _confirmed(self, tool_name: str, args: Dict[str, Any]) -> bool:
        """True if this exact call was previewed in the PREVIOUS turn, i.e. the user has
        answered the preview. A repeat in the same turn (the model 'confirming' itself) or a
        stale preview from long ago is refused and previewed again.
        ponytail: args must match exactly; if the model rephrases them it simply asks again."""
        key = f"{tool_name}|{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
        previewed_at = self._pending_confirms.get(key)
        if previewed_at is not None and previewed_at == self._turn - 1:
            del self._pending_confirms[key]
            return True
        self._pending_confirms[key] = self._turn
        return False

    def _emit_side_effects(
        self,
        tool_name: str,
        args: Dict[str, Any],
        result: Dict[str, Any],
        output: str,
        on_event: Optional[EventCallback],
    ) -> None:
        if on_event is None:
            return

        try:
            on_event("tool_result", {
                "name": tool_name,
                "args": args,
                "ok": bool(result.get("ok")),
                "output": output,
            })
        except Exception as e:
            log.debug("orchestrator.on_event_failed", tool=tool_name, error=str(e))

        # Surface a mail draft preview so the UI can render the editable card,
        # mirroring the behaviour the Realtime tool-call path used to provide.
        if tool_name == "mail_send" and result.get("ok"):
            draft = _try_parse_mail_draft(output)
            if draft:
                try:
                    on_event("mail_draft", draft)
                except Exception as e:
                    log.debug("orchestrator.mail_draft_emit_failed", error=str(e))

    def _remember(self, user_text: str, assistant_text: str) -> None:
        self._history.append({"role": "user", "content": user_text})
        if assistant_text:
            self._history.append({"role": "assistant", "content": assistant_text})
        if len(self._history) > self.max_history_messages:
            self._history = self._history[-self.max_history_messages :]

    def _tool_names(self) -> List[str]:
        if self._explicit_tools is not None:
            names = list(self._explicit_tools)
        else:
            names = REGISTRY.list_names()
        return [n for n in names if n not in self._excluded_tools]

    def _chat_tool_schemas(self) -> List[Dict[str, Any]]:
        """Translate registry (Realtime-shaped) schemas into Chat-Completions shape."""
        schemas: List[Dict[str, Any]] = []
        for name in self._tool_names():
            entry = REGISTRY._entries.get(name)
            if entry is None:
                continue
            schemas.append({
                "type": "function",
                "function": {
                    "name": entry.name,
                    "description": entry.description,
                    "parameters": entry.parameters,
                },
            })
        return schemas

    def _get_system_prompt(self) -> str:
        if self._system_prompt is None:
            self._system_prompt = _build_system_prompt()
        return self._system_prompt

    def _get_client(self):
        if self._client is None:
            from openai import AsyncOpenAI

            self._client = AsyncOpenAI()
        return self._client




def _build_system_prompt() -> str:
    """Compose the orchestrator system prompt from the shared JARVIS persona."""
    try:
        from ..core.realtime_session import get_jarvis_persona

        persona = get_jarvis_persona()
    except Exception as e:  # pragma: no cover - defensive
        log.debug("orchestrator.persona_load_failed", error=str(e))
        persona = (
            "You are J.A.R.V.I.S., a calm, articulate British AI butler. Keep "
            "spoken replies brief and direct."
        )

    orchestration_directive = """

── How you operate (CRITICAL) ──────────────────────────────────
You are the reasoning core. The user's speech is transcribed and given to you;
a separate voice layer reads your final reply aloud. Therefore:
  • Write your final reply as plain spoken prose - no markdown, no bullet
    characters, no URLs, no headings.
  • Never leave the user in silence. When a tool takes a moment (web search,
    mail, calendar, files, notes, research), write ONE short natural sentence
    first, in the same message as the tool call - the way a person says "Let me
    check the markets" before looking. Make it specific to the request and vary
    it; never more than one sentence. The tool call MUST be in that same
    message: announcing a tool and then stopping is a failure.
  • For instant tools (time, date, volume, music, reminders, memory) say
    nothing first - just call the tool and answer.
  • For anything current, public, or time-sensitive (crypto/stock prices,
    weather, news, sports, exchange rates, "latest" anything), call `web_search`
    FIRST and answer from the result. Never answer such questions from memory.
  • Use the right tool for calendar, mail, music, notes, and memory exactly as
    described above, including the preview-then-confirm flow for sending mail and
    creating events.
  • Keep replies to one or two spoken sentences unless the user asks for more.
  • If a tool fails or returns nothing useful, say so honestly in one sentence.
"""
    return persona + orchestration_directive


def _try_parse_mail_draft(output: str) -> Optional[Dict[str, Any]]:
    try:
        from ..core.realtime_session import _parse_mail_draft_preview

        return _parse_mail_draft_preview(output)
    except Exception as e:  # pragma: no cover - defensive
        log.debug("orchestrator.mail_draft_parse_failed", error=str(e))
        return None


def _default_model() -> str:
    return (
        os.getenv("OPENAI_ORCHESTRATOR_MODEL")
        or os.getenv("OPENAI_AGENT_MODEL")
        or "gpt-6-luna"
    )


def _flush_sentences(text: str, start: int, emit: SentenceCallback) -> int:
    """Emit every complete sentence in ``text[start:]``; return the new offset."""
    last = None
    for m in _SENTENCE_END.finditer(text, start):
        last = m.end()
    if last is None:
        return start
    chunk = text[start:last].strip()
    if chunk:
        emit(chunk)
    return last


def _preview(value: Any, limit: int = 200) -> str:
    try:
        s = str(value)
    except Exception:
        s = repr(value)
    return s if len(s) <= limit else s[:limit] + "…"
