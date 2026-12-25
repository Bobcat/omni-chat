"""Compare actual guest reads with each round's bytes through an installed v2 pool."""

import asyncio
import json
import secrets
from unittest.mock import patch

from app import prompts
from app.conversation import controller
from app.conversation.tool_selection import select_reply_tools
from app.files import TemporaryFiles
from app.upstreams.sandbox.client import SandboxPool
from eval_chat_json import fixture


class TwoBatches:
    async def stream_reply(self, messages, *, instructions, round_details, **kwargs):
        assert prompts.CHAT_JSON_INSTRUCTIONS in instructions
        number = round_details["number"]
        if number == 3:
            yield "OK"
            return
        if number == 1 and controller.TOOL_HISTORY_MODE == "none":
            assert "a6fd38c2" not in str(messages)
        yield {"type": "reasoning_delta", "text": "synthetic note"}
        yield [
            {"id": f"{number}-{name}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}
            for name, args in (
                ("run_python", {"code": "print(open('/chat.json', encoding='utf-8').read(), end='')"}),
                ("bash", {"command": "cat /chat.json"}),
            )
        ]


async def check(pool, mode):
    history, question, _ = fixture(0, "test")
    snapshots = []
    run = pool.run

    async def compare(*args, **kwargs):
        result = await run(*args, **kwargs)
        data = kwargs["chat_json"]
        assert result.exit_code == 0 and result.stdout.encode() == data
        snapshots.append(data)
        return result

    tools = select_reply_tools(None, owner=secrets.token_hex(16), runner=pool, allow_bash=True,
                               files=TemporaryFiles({}, lambda: True))
    chat = controller.Conversation(history, model="test")
    with (patch.object(controller, "TOOL_HISTORY_MODE", mode),
          patch.object(controller, "SANDBOX_CHAT_JSON", True), patch.object(pool, "run", compare)):
        async for event in chat.reply(TwoBatches(), question, handlers=tools):
            pass
    assert event["type"] == "done" and len(snapshots) == 4
    first, other, second, last = snapshots
    assert first == other and second == last and b"a6fd38c2" in first
    assert not json.loads(first)["turns"][-1]["rounds"]
    previous, = json.loads(second)["turns"][-1]["rounds"]
    assert previous["reasoning"]["head"] == "synthetic note" and len(previous["tools"]) == 2
    print(f"PASS {mode}, two batches, identical Python and Bash reads")


async def main():
    pool = SandboxPool.configured()
    if not pool or not pool.available:
        raise RuntimeError("Sandbox Pool required")
    for mode in ("none", "minimal", "placeholder", "full"):
        await check(pool, mode)


if __name__ == "__main__":
    asyncio.run(main())
