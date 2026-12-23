import asyncio
import json
import unittest
from unittest.mock import patch

import httpx

from app.conversation.model_switch import ModelSwitch, ModelSwitchError
from app.main import app
from app.upstreams.llm.client import LLMPool


LOCAL = "http://127.0.0.1:8016"
PUBLIC = "https://chat.example.com"


def entry(name, state="loaded", vram=100, **fields):
    return {
        "name": name, "is_loaded": state == "loaded", "runtime_state": state,
        "resolved_backend": "vllm_serve", "inflight_requests": 0, "queue_depth": 0,
        "runtime_inflight": 0, "loaded_replicas": 1, "load_override": {},
        "vram_estimate_source": "observed_load_delta", "vram_estimate_mib": vram,
        "capabilities": {"modalities": ["text"], "multi_turn": True, "tool_calling": True,
                         "thinking_modes": ["default"], "reasoning_efforts": []},
        **fields,
    }


class ModelSwitchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.models = {model["name"]: model for model in (
            entry("locked", vram=1000), entry("small", vram=20),
            entry("large", vram=90, loaded_replicas=2, load_override={"target_inflight": 3}),
            entry("cold", "unloaded", vram=9000, vram_estimate_source="model_artifact_size"),
            entry("remote", "unloaded", resolved_backend="openai_remote"),
        )}
        self.actions = []
        self.fail_load = False
        self.reject_load = None
        self.pause_load = False
        self.load_started = asyncio.Event()
        self.finish_load = asyncio.Event()
        client = httpx.AsyncClient(base_url="http://pool.test", transport=httpx.MockTransport(self.pool_response))
        self.addAsyncCleanup(client.aclose)
        self.pool = LLMPool(client, "locked")
        self.switch = ModelSwitch(self.pool, "locked")

    async def pool_response(self, request):
        if request.method == "GET":
            return httpx.Response(200, json={"models": list(self.models.values())})
        name, action = request.url.path.split("/")[-2:]
        self.actions.append((name, action, json.loads(request.content) if request.content else None))
        model = self.models[name]
        if name == "cold" and self.pause_load:
            self.load_started.set()
            await self.finish_load.wait()
        if name == "cold" and self.reject_load is not None:
            return self.reject_load(request)
        if name == "cold" and self.fail_load:
            model.update(runtime_state="failed", is_loaded=False)
            return httpx.Response(500, json={"detail": {"code": "model_load_failed"}})
        model.update(runtime_state=action + "ed", is_loaded=action == "load")
        return httpx.Response(200, json=model)

    async def test_swaps_only_the_largest_measured_idle_model(self):
        self.models["estimated"] = entry("estimated", vram=2000, vram_estimate_source="model_artifact_size")
        self.models["busy"] = entry("busy", vram=900, queue_depth=1)
        await self.switch.load("cold")
        self.assertEqual(self.actions, [("large", "unload", None), ("cold", "load", None)])
        self.assertTrue(self.models["locked"]["is_loaded"])

    async def test_uses_empty_slot_and_rejects_overlapping_switch(self):
        del self.models["small"], self.models["large"]
        self.pause_load = True
        task = asyncio.create_task(self.switch.load("cold"))
        await asyncio.wait_for(self.load_started.wait(), timeout=1)
        try:
            with self.assertRaisesRegex(ModelSwitchError, "already in progress"):
                await self.switch.load("cold")
        finally:
            self.finish_load.set()
            await task
        self.assertEqual(self.actions, [("cold", "load", None)])

    async def test_refuses_remote_busy_pool_and_missing_lock(self):
        with self.assertRaisesRegex(ModelSwitchError, "cannot be loaded"):
            await self.switch.load("remote")
        self.models["small"]["runtime_inflight"] = 1
        self.models["large"]["inflight_requests"] = 1
        with self.assertRaisesRegex(ModelSwitchError, "models are busy"):
            await self.switch.load("cold")
        self.models["locked"]["is_loaded"] = False
        with self.assertRaisesRegex(ModelSwitchError, "cannot be loaded"):
            await self.switch.load("cold")
        self.assertEqual(self.actions, [])

    async def test_restores_prior_load_parameters_after_pool_failure(self):
        self.fail_load = True
        with self.assertRaisesRegex(ModelSwitchError, "previous model was restored"):
            await self.switch.load("cold")
        self.assertEqual(self.actions, [
            ("large", "unload", None), ("cold", "load", None),
            ("large", "load", {"replicas": 2, "target_inflight": 3}),
        ])

    async def test_restores_previous_model_after_refusal_leaves_target_unloaded(self):
        self.reject_load = lambda _: httpx.Response(409)
        with self.assertRaisesRegex(ModelSwitchError, "previous model was restored"):
            await self.switch.load("cold")
        self.assertTrue(self.models["large"]["is_loaded"])

    async def test_restores_previous_model_after_target_is_removed(self):
        def refuse(_):
            del self.models["cold"]
            return httpx.Response(404)

        self.reject_load = refuse
        with self.assertRaisesRegex(ModelSwitchError, "previous model was restored"):
            await self.switch.load("cold")
        self.assertTrue(self.models["large"]["is_loaded"])

    async def test_restores_previous_model_after_connection_fails(self):
        def refuse(request):
            raise httpx.ConnectError("Connection refused", request=request)

        self.reject_load = refuse
        with self.assertRaisesRegex(ModelSwitchError, "previous model was restored"):
            await self.switch.load("cold")
        self.assertTrue(self.models["large"]["is_loaded"])

    async def test_does_not_restore_after_an_unconfirmed_load_timeout(self):
        def wait(request):
            raise httpx.ReadTimeout("No response", request=request)

        self.reject_load = wait
        with self.assertRaisesRegex(ModelSwitchError, "has not confirmed"):
            await self.switch.load("cold")
        self.assertEqual(self.actions, [("large", "unload", None), ("cold", "load", None)])

    async def test_public_list_shows_unloaded_models_and_only_direct_local_can_load(self):
        self.models["locked"]["display"] = {"display_name": "Always loaded", "extra": "Internal"}
        self.models["cold"]["display"] = {"display_name": "Optional model", "short_description": "Load on demand"}
        with patch.dict(app.state._state, {
            "llm_pool": self.pool, "model_switch": self.switch, "public_origin": PUBLIC,
            "new_chat_models": ["cold", "small", "locked"],
        }):
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 49152))
            async with httpx.AsyncClient(transport=transport) as client:
                for base, headers in (
                    (PUBLIC, {"Origin": PUBLIC}),
                    (LOCAL, {"Origin": LOCAL, "X-Forwarded-Host": "chat.example.com"}),
                ):
                    result = await client.get(base + "/api/models", headers=headers)
                    self.assertEqual(result.json()["default_model"], "small")
                    self.assertEqual(result.json()["unloaded_models"], ["cold"])
                    self.assertNotIn("loadable_models", result.json())
                    self.assertNotIn("locked_model", result.json())
                    self.assertEqual(result.json()["model_display"], {
                        "locked": {"display_name": "Always loaded"},
                        "cold": self.models["cold"]["display"],
                    })
                    result = await client.post(base + "/api/models/load", headers=headers, json={"model": "cold"})
                    self.assertEqual(result.status_code, 403)
                result = await client.get(LOCAL + "/api/models")
                self.assertEqual(result.json()["unloaded_models"], ["cold"])
                self.assertEqual(result.json()["loadable_models"], ["cold"])
                self.assertEqual(result.json()["locked_model"], "locked")
                self.assertEqual(result.json()["model_display"]["cold"], self.models["cold"]["display"])
                result = await client.post(LOCAL + "/api/models/load", json={"model": "cold"})
                self.assertEqual(result.status_code, 403)
                self.assertEqual(self.actions, [])
                result = await client.post(LOCAL + "/api/models/load", headers={"Origin": LOCAL}, json={"model": "cold"})
                self.assertEqual(result.status_code, 204)
                self.assertEqual((await client.get(LOCAL + "/api/models")).json()["default_model"], "cold")
                self.assertEqual(self.actions, [("large", "unload", None), ("cold", "load", None)])
