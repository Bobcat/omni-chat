"""Single-process temporary sessions. The guest and tab must both match."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing, contextmanager
import json
from secrets import token_urlsafe
from time import monotonic, time

from app.config import LIMITS, TemporaryChatOptions
from app.conversation.controller import Conversation
from app.conversation.model import ChatTurn
from app.tools.contract import ReplyTool
from app.upstreams.llm.client import LLMPool, PoolError
from app.upstreams.sandbox.files import Entry


class SessionFull(PoolError):
    code = "temporary_limit"


class Session:
    def __init__(self, owner: str, *, public: bool = False):
        self.owner = owner
        self.public = public
        self.started = time()
        self.touch()
        self.chat = Conversation(save_turn=self.save_turn, temporary=True)
        self.turns: dict[str, ChatTurn | dict[str, str]] = {}
        self.limit_reached = False
        self.files: dict[str, Entry] = {}
        self.used = self.streamed = 0
        self.writer: asyncio.Task | None = None
        self.closed = False

    def touch(self) -> None:
        self.last = time()
        self.expires = monotonic() + LIMITS.temporary_idle_s
        self.replacement = token_urlsafe(24)

    def charge(self, value: object) -> None:
        if self.closed:
            raise asyncio.CancelledError
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        amount = len(text.encode("utf-8"))
        if self.used + amount > LIMITS.temporary_content_bytes:
            self.limit_reached = True
            raise SessionFull(f"Temporary Chat reached its {LIMITS.temporary_content_bytes:,} byte limit.")
        self.used += amount
        self.streamed += amount

    @property
    def writing(self) -> bool:
        return self.writer is not None

    @contextmanager
    def operation(self):
        if self.closed or self.writing:
            raise RuntimeError("Temporary chat is unavailable.")
        self.writer = asyncio.current_task()
        try:
            yield
        finally:
            self.writer = None

    def close(self) -> None:
        self.closed = True
        if self.writer is not None and self.writer is not asyncio.current_task():
            self.writer.cancel()
        self.turns.clear()
        self.chat.turns.clear()
        self.files.clear()

    def save_turn(self, turn: ChatTurn) -> None:
        if self.closed:
            raise asyncio.CancelledError
        assert turn.request_id is not None
        # Replace provisional charges with the record, keeping omitted reasoning charged.
        self.used -= self.streamed
        if turn.reasoning_truncated:
            for step in turn.rounds:
                if part := step.get("reasoning"):
                    self.used += part["original_bytes"] - len((part["head"] + part["tail"]).encode("utf-8"))
        try:
            self.charge(turn.to_json())
        except SessionFull:
            self.turns[turn.request_id] = {"state": "unsaved", "files": turn.files or "unchanged"}
            raise
        turn.id = len(self.chat.turns) + 1
        self.turns[turn.request_id] = turn

    async def reply(self, pool: LLMPool, *, model: str, text: str, request_id: str, controls: dict,
                    handlers: list[ReplyTool], uploads: list[str] | None = None) -> AsyncIterator[dict]:
        self.limit_reached = False
        # Reserve the terminal state even if the answer fills the rest of the session.
        self.charge({"request_id": request_id, "state": "unconfirmed", "files": "unknown"})
        self.streamed = 0
        self.charge([text, model])
        attempt = {"state": "running"}
        self.turns[request_id] = attempt
        self.touch()
        self.chat.model = model
        state = "unconfirmed"
        try:
            async with aclosing(self.chat.reply(
                pool, text, handlers=handlers, request_id=request_id, controls=controls, charge=self.charge, uploads=uploads,
                on_unsaved_stop=lambda files: attempt.update(files=files),
            )) as events:
                async for event in events:
                    if self.closed:
                        return
                    self.touch()
                    if event.get("unsaved"):
                        attempt["files"] = event["files"]
                    yield event
        except (asyncio.CancelledError, GeneratorExit):
            state = "stopped"
            raise
        finally:
            if self.turns.get(request_id) is attempt:
                attempt["state"] = "unsaved" if self.limit_reached else state

    def outcome(self, request_id: str) -> dict:
        if request_id not in self.turns:
            # Seal the ID before restoring the draft so a late POST cannot start it.
            try:
                self.charge([request_id, "unstarted"])
            except SessionFull:
                return {"state": "unconfirmed", "turns": []}
            self.turns[request_id] = {"state": "unstarted"}
        turn = self.turns[request_id]
        if isinstance(turn, ChatTurn):
            return {"state": "saved", "turns": [turn.for_browser()]}
        return {**turn, "turns": []}


class TemporaryChats:
    def __init__(self, options: TemporaryChatOptions):
        self.options = options
        self.sessions: dict[str, Session] = {}

    def capacity_error(self, public: bool) -> str | None:
        self.sweep()
        if len(self.sessions) >= LIMITS.temporary_sessions_total:
            return f"All {LIMITS.temporary_sessions_total} temporary chat slots are in use."
        if public and sum(s.public for s in self.sessions.values()) >= LIMITS.temporary_public_sessions_total:
            return "All public Temporary Chat slots are in use. Please try again later."
        return None

    def sweep(self) -> None:
        now = monotonic()
        for key, session in list(self.sessions.items()):
            if session.expires <= now:
                self.end(key)

    async def run(self) -> None:
        while True:
            await asyncio.sleep(LIMITS.temporary_sweep_s)
            self.sweep()

    def end(self, key: str) -> None:
        self.sessions.pop(key).close()

    def close(self) -> None:
        for key in list(self.sessions):
            self.end(key)

    def find(self, owner: str, key: str) -> Session | None:
        self.sweep()
        session = self.sessions.get(key)
        if session and session.owner == owner:
            return session
        return None

    def start(self, owner: str, replace_key: str | None, *, public: bool = False) -> dict:
        # No awaits between checking ownership, capacity and removing a confirmed idle session.
        self.sweep()
        owned = {key: s for key, s in self.sessions.items() if s.owner == owner}
        if replace_key is not None:
            candidate = next((key for key, s in owned.items()
                              if s.public == public and s.replacement == replace_key and not s.writing), None)
            if candidate is None or len(owned) < LIMITS.temporary_sessions_per_guest:
                return {"error": "The selected session changed. Try again."}
            self.end(candidate)
        elif len(owned) >= LIMITS.temporary_sessions_per_guest:
            return {"error": f"You have {LIMITS.temporary_sessions_per_guest} temporary chats open.",
                    "choices": [{"replacement": s.replacement, "started": s.started, "last": s.last}
                                for s in owned.values() if s.public == public and not s.writing]}
        elif error := self.capacity_error(public):
            return {"error": error}
        key = token_urlsafe(32)
        self.sessions[key] = Session(owner, public=public)
        return {"key": key, "idle_s": LIMITS.temporary_idle_s}
