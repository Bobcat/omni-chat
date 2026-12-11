"""Repeat the MP3 upload check against the two temporary runner services."""

import asyncio
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import httpx

from app.conversation.store import ChatStore
from app.conversation.transcription import Transcriptions
from app.main import app
from app.upstreams.asr_worker import ASRWorker
from app.upstreams.runner.client import MAX_AUDIO_BYTES, Mp3InspectionClient
from tests.sandbox.python_fixture_client import PythonFixtureClient


_FRAME = bytes.fromhex("fff324c4") + bytes(44)


async def chunks(size: int):
    while size >= len(_FRAME):
        count = min(size // len(_FRAME), 4096)
        yield _FRAME * count
        size -= count * len(_FRAME)
    if size:
        yield bytes(size)


async def exercise(directory: Path, probe: Mp3InspectionClient, python: PythonFixtureClient, journal: list[str]) -> None:
    store = ChatStore(directory / "chats.sqlite")
    app.state.chat_store = store
    app.state.llm_pool = SimpleNamespace(model="fixture-only")
    app.state.conversations = {}
    app.state.web_search = None
    service = Transcriptions(store, ASRWorker(directory / "asr"), app.state.llm_pool, mp3_probe=probe)
    app.state.transcription = service

    def readiness():
        return subprocess.check_output(journal, text=True, timeout=2).splitlines().count("Fixed guest ready")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://omni.test",
        headers={"Origin": "https://omni.test"},
    ) as client:
        chat_id = (await client.post("/api/conversations")).json()["id"]
        upload = f"/api/conversations/{chat_id}/attachments?name=audio.mp3"
        baseline = await asyncio.to_thread(readiness)
        running = asyncio.create_task(python.run_fixture(asyncio.get_running_loop().time() + 16))
        try:
            for attempt in range(100):
                if await asyncio.to_thread(readiness) > baseline:
                    break
                assert not running.done(), "Fixed Python failed before readiness"
                await asyncio.sleep(.05)
            else:
                raise AssertionError("Fixed Python never reached readiness")
            good = await client.post(upload, content=_FRAME * 100)
            assert good.status_code == 201, good.text
            assert not running.done(), "MP3 did not complete during the independent Python job"
            print("PASS upload returned 201 while the fixed Python guest was still active", flush=True)
            assert await running == "385"
            print("PASS settling MP3 did not stop the fixed Python guest", flush=True)
        finally:
            if not running.done():
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)

        bad = await client.post(upload, content=b"Not an MP3")
        assert bad.status_code == 422 and "not a readable MP3" in bad.text, bad.text
        print("PASS malformed MP3 returned 422", flush=True)
        for size in (300001 * len(_FRAME), MAX_AUDIO_BYTES):
            rejected = await client.post(upload, content=chunks(size), headers={"Content-Length": str(size)})
            assert rejected.status_code == 422 and "up to 2 hours" in rejected.text, rejected.text
            print(f"PASS {size}-byte MP3 reached the parser and the duration limit returned 422", flush=True)

        uploads = [asyncio.create_task(client.post(upload, content=_FRAME * 100)) for _ in range(2)]
        try:
            for attempt in range(100):
                if probe._in_flight == 2:
                    break
                assert not any(task.done() for task in uploads), "Uploads did not overlap"
                await asyncio.sleep(.01)
            else:
                raise AssertionError("The second upload did not reach the waiting slot")
            queued = await asyncio.gather(*uploads)
            assert all(response.status_code == 201 for response in queued), [response.text for response in queued]
            print("PASS two concurrent uploads completed with one MP3 inspection slot", flush=True)
        finally:
            for task in uploads:
                task.cancel()
            await asyncio.gather(*uploads, return_exceptions=True)

        service.mp3_probe = Mp3InspectionClient(probe.path.with_name("absent.sock"), probe.runner_uid)
        unavailable = await client.post(upload, content=_FRAME * 100)
        assert unavailable.status_code == 503, unavailable.text
        print("PASS missing socket returned 503", flush=True)
        attached = {response.json()["id"] for response in (good, *queued)}
        assert len(attached) == 3 and set(store.audio_ids(chat_id)) == attached
        assert set(service.audio_root.iterdir()) == {service.audio_path(item) for item in attached}
        print("PASS rejected uploads were removed", flush=True)


async def main(directory: Path, since: str):
    probe, python = Mp3InspectionClient.configured(), PythonFixtureClient.for_smoke_test()
    assert probe is not None and python is not None
    for attempt in range(100):
        if probe.available and python.available:
            break
        await asyncio.sleep(.05)
    else:
        raise RuntimeError("The temporary runner sockets did not become ready")
    await exercise(directory, probe, python, ["/usr/bin/journalctl", "-u", "omnichat-launcher.service",
                                              "--since", f"@{since}", "--no-pager", "-o", "cat"])


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2]))
