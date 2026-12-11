"""Client for the fixed 385 fixture used by the sandbox smoke tests."""

from app.upstreams.runner.client import PythonRunnerClient


def _fixed_reply(run_id: str, result: object) -> str:
    if result != {"run_id": run_id, "status": "ok", "stdout": "385"}:
        raise ValueError("Unexpected fixed fixture reply")
    return "385"


class PythonFixtureClient(PythonRunnerClient):
    @classmethod
    def for_smoke_test(cls) -> "PythonFixtureClient | None":
        client = cls.configured("1")
        if client is not None:
            client.path = client.path.with_name("run.sock")
        return client

    async def run_fixture(self, deadline: float) -> str:
        return await self._exchange(deadline, {"profile": "python-fixture"},
                                    max_reply_bytes=1024, parse_reply=_fixed_reply)
