"""Single-process temporary sessions. The guest and tab must both match."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing, contextmanager
from dataclasses import asdict, replace
import json
import logging
import os
import stat
from pathlib import Path
import resource
from secrets import token_urlsafe
from time import CLOCK_BOOTTIME, clock_gettime, monotonic, time
from uuid import UUID, uuid4

from app import prompts
from app.attachments.memory import SessionFiles
from app.attachments.service import Attachments
from app.config import LIMITS, TemporaryChatOptions
from app.conversation.controller import Conversation
from app.conversation.model import ChatTurn
from app.conversation.tool_selection import select_reply_tools, select_text_tools
from app.upstreams.llm.client import PoolError

logger = logging.getLogger(__name__)


def protected_memory() -> bool:
    """Check this process. The operator must also verify the inference services."""
    try:
        group, = (line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                  if line.startswith("0::/"))
        if ".." in Path(group).parts:
            return False
        swap = Path("/sys/fs/cgroup") / group.lstrip("/") / "memory.swap.max"
        return (swap.read_text().strip() == "0"
                and resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
                and int(Path("/proc/self/coredump_filter").read_text(), 16) == 0)
    except (OSError, ValueError):
        return False


ROUTE = Path("/run/omni-chat-route/ready")


def public_route(origin: str | None) -> str | None:
    """Only the protected tunnel service publishes this boot-local proof."""
    if not origin:
        return None
    try:
        info = ROUTE.lstat()
        if info.st_uid or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
            return None
        host, connection, issued = ROUTE.read_text().split()
        age = clock_gettime(CLOCK_BOOTTIME) - float(issued)
        if host == origin and 0 <= age < LIMITS.temporary_route_max_age_s:
            return connection
    except (OSError, ValueError):
        pass
    return None


def _protected_workers(group: Path) -> bool:
    live = False
    for pid in (group / "cgroup.procs").read_text().split():
        mask = Path("/proc", pid, "coredump_filter").read_text()
        # Linux returns zero bytes after a task drops its address space, even before state Z.
        if mask == "":
            continue
        if int(mask, 16) != 0 or resource.prlimit(int(pid), resource.RLIMIT_CORE) != (0, 0):
            return False
        live = True
    return live


def protected_inference() -> bool:
    """Require the local pool and its workers to inherit the same limits."""
    uid = os.getuid()
    group = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/llm-pool.service")
    try:
        for target in ("hibernate", "hybrid-sleep", "suspend-then-hibernate"):
            if os.readlink(f"/etc/systemd/system/{target}.target") != "/dev/null":
                return False
        if (group / "memory.swap.max").read_text().strip() != "0":
            return False
        try:
            return _protected_workers(group)
        except (FileNotFoundError, ProcessLookupError):
            # A worker may have exited after enumeration. Check the entire new snapshot once.
            return _protected_workers(group)
    except (OSError, ValueError):
        return False


class SessionFull(PoolError):
    code = "temporary_limit"


class Session:
    def __init__(self, owner: str, shared: Attachments, *, public: bool = False):
        self.owner = owner
        self.public = public
        self.id = str(uuid4())
        self.started = time()
        self.touch()
        self.chat = Conversation()
        self.files = SessionFiles(owner, self.id, shared)
        self.turns: dict[str, ChatTurn | None] = {}
        self.used = 0
        self.operations: set[asyncio.Task] = set()
        self.writing = False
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
            raise SessionFull(f"Temporary Chat reached its {LIMITS.temporary_content_bytes:,} byte limit. "
                              "Download any files you need before starting a new chat.")
        self.used += amount

    @contextmanager
    def operation(self, *, write: bool):
        if self.closed or (write and self.writing):
            raise RuntimeError("Temporary chat is unavailable.")
        task = asyncio.current_task()
        self.operations.add(task)
        if write:
            self.writing = True
        try:
            yield
        finally:
            self.operations.discard(task)
            if write:
                self.writing = False

    def close(self) -> None:
        self.closed = True
        for task in self.operations:
            if task is not asyncio.current_task():
                task.cancel()
        self.files.close()
        self.turns.clear()
        self.chat.messages.clear()

    async def reply(self, state, *, model: str, text: str, request_id: str, controls: dict,
                    csv_file: UUID | None, csv_input: bool, csv_output: bool,
                    options: TemporaryChatOptions) -> AsyncIterator[dict]:
        notes = []
        if csv_input and csv_file is None:
            uploads = [f for f in self.files.records.values() if f["kind"] == "upload"]
            if len(uploads) == 1:
                csv_file = UUID(uploads[0]["id"])
            elif len(uploads) > 1:
                notes.append(prompts.DEFAULT_CSV_SELECTION_REQUIRED)
        if csv_file is not None:
            notes.append(prompts.DEFAULT_CSV_ATTACHMENT)
        self.chat.model = model
        tools, creator = select_text_tools(
            state.sandbox_pool, self.files, owner=self.owner, chat_id=self.id,
            allow_python=not self.public and options.python,
            allow_bash=not self.public and options.bash and state.bash_enabled,
            allow_csv_output=csv_output, csv_file=csv_file, audio_id=None,
            accept_transcription=None, voice_connected=lambda: False,
        )
        handlers = select_reply_tools(state.web_search, follow_up=bool(self.chat.messages), other_tools=tools)
        output = None

        def save(turn: ChatTurn) -> None:
            nonlocal output
            if self.closed:
                raise asyncio.CancelledError
            turn_id = len(self.turns)
            self.turns[request_id] = replace(turn, id=turn_id, request_id=request_id)
            if creator and creator.output and not turn.interrupted:
                output = self.files.publish(creator.output.name, creator.output.data, turn_id=turn_id)

        try:
            if self.files.records:
                yield {"type": "csv_files"}
            async with aclosing(self.chat.reply(
                state.llm_pool, text, handlers=handlers, turn_notes="\n".join(notes),
                controls=controls, save_turn=save, file_ids=(str(csv_file),) if csv_file else (),
                close_tools=(lambda: creator.output is not None) if creator else None,
                charge=self.charge, extra_instructions=prompts.TEMPORARY_SEARCH if state.web_search else "",
            )) as events:
                async for event in events:
                    if self.closed:
                        return
                    if event["type"] == "done" and output is not None:
                        yield {"type": "reply_file", "file": output}
                    yield event
        finally:
            if creator:
                creator.close()

    def outcome(self, request_id: str) -> dict:
        # A status check can overtake a cancelled POST. Seal confirmed absences
        # before the browser restores the draft so a late POST cannot start it.
        if request_id not in self.turns:
            if self.used + len(request_id) <= LIMITS.temporary_content_bytes:
                self.charge(request_id)
                self.turns[request_id] = None
        turn = self.turns.get(request_id)
        files = [record for record in self.files.records.values()
                 if turn and record["origin_turn_id"] == turn.id]
        return {"turns": [asdict(turn)] if turn else [], "files": files}


class TemporaryChats:
    def __init__(self, options: TemporaryChatOptions, shared: Attachments):
        self.options = options
        self.shared = shared
        self.sessions: dict[str, Session] = {}
        self.route: str | None = None
        self.failure: str | None = None

    def protected(self) -> bool:
        failure = None
        if not protected_memory():
            failure = "OmniChat memory"
        elif not protected_inference():
            failure = "LLM Pool or hibernation"
        if self.failure != failure:
            self.failure = failure
            if failure:
                logger.warning("Temporary Chat disabled. Check %s protections.", failure)
            else:
                logger.info("Temporary Chat protections restored.")
        if failure:
            self.close()
            self.route = None
            return False
        route = public_route(self.options.cloudflare_origin)
        if route != self.route:
            if self.route is None:
                logger.info("Public Temporary Chat route verified.")
            elif route is None:
                logger.warning("Public Temporary Chat route unavailable.")
            else:
                logger.warning("Public Temporary Chat connection replaced.")
            for key, session in list(self.sessions.items()):
                if session.public:
                    self.end(key)
            self.route = route
        return True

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
        next_sweep = monotonic()
        while True:
            self.protected()
            if monotonic() >= next_sweep:
                self.sweep()
                next_sweep = monotonic() + LIMITS.temporary_sweep_s
            await asyncio.sleep(min(LIMITS.temporary_guard_s, LIMITS.temporary_sweep_s))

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
                              if s.public == public and s.replacement == replace_key and not s.operations), None)
            if candidate is None or len(owned) < LIMITS.temporary_sessions_per_guest:
                return {"error": "The selected session changed. Try again."}
            self.end(candidate)
        elif len(owned) >= LIMITS.temporary_sessions_per_guest:
            return {"error": f"You have {LIMITS.temporary_sessions_per_guest} temporary chats open.",
                    "choices": [{"replacement": s.replacement, "started": s.started, "last": s.last}
                                for s in owned.values() if s.public == public and not s.operations]}
        elif error := self.capacity_error(public):
            return {"error": error}
        key = token_urlsafe(32)
        self.sessions[key] = Session(owner, self.shared, public=public)
        return {"key": key, "idle_s": LIMITS.temporary_idle_s}
