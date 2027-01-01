import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from app.agent.temporary import TemporaryChats
from app.api.access import GUEST_COOKIE, PAIR_COOKIE
from app.api.pairing import Pairing, SESSION_SECONDS
from app.api.replies import INSTANCE_ID
from app.config import LIMITS, TemporaryChatOptions
from app.main import app
from app.upstreams.sandbox.client import ProgramResult
from app.voice.session import VoiceSession
from test_chat_tools import LOCAL, PUBLIC
from test_tool_history import BASH, response
from test_view_image import ImageFixture, pixels, view


SITE = {"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}


class PairingTests(ImageFixture):
    def setUp(self):
        super().setUp()
        self.pairing = app.state.pairing = Pairing()
        app.state.public_files = app.state.html_preview = app.state.view_image = True
        app.state.web_fetch = object()
        app.state.model_switch = SimpleNamespace(locked_model="local", load=AsyncMock())

    def issue(self):
        page = self.client.post("/pair")
        self.assertEqual(page.headers["cache-control"], "no-store")
        groups = re.search(r"<output>([0-9]{4})<span>([0-9]{4})</span>([0-9]{4})</output>", page.text)
        return "".join(groups.groups())

    def redeem(self, code, **headers):
        return self.client.post("/pair", headers=SITE | headers, data={"code": code}, follow_redirects=False)

    def pair(self, **headers):
        result = self.redeem(self.issue(), **headers)
        self.assertEqual(result.status_code, 303)
        self.assertEqual(result.headers["location"], "/?dev")
        for field in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
            self.assertIn(field, result.headers["set-cookie"])
        return SITE | {"Cookie": f"{PAIR_COOKIE}={result.cookies[PAIR_COOKIE]}"}

    def test_code_and_session_are_bound_to_their_respective_origins(self):
        for proxy in ({"Via": "proxy"}, {"CF-Ray": "id"}, {"X-Forwarded-For": "127.0.0.1"}):
            self.assertEqual(self.client.post("/pair", headers=proxy).status_code, 404)
        self.assertEqual(self.client.post("/pair", headers={"Origin": PUBLIC}).status_code, 403)
        code = self.issue()
        self.assertNotIn("<output>", self.client.get("/pair", headers=SITE).text)
        self.assertEqual(self.redeem(code, Origin=LOCAL).status_code, 403)
        self.assertEqual(self.redeem(code + "0").status_code, 413)
        self.assertEqual(self.redeem(code, **{"X-Forwarded-Proto": "http"}).status_code, 404)
        self.assertEqual(self.client.post("/pair?code=test", headers=SITE).status_code, 404)
        self.assertEqual(self.redeem(code).status_code, 303)
        self.assertEqual(self.redeem(code).status_code, 403)
        headers = self.pair()
        for bad in ({"Host": "elsewhere.test"}, {"X-Forwarded-Proto": "http"}, {"Cookie": "unrelated=123"}):
            self.assertEqual(self.client.get("/api/models?dev", headers=headers | bad).json()["models"], ["local"])
        app.state.pairing = None
        self.assertEqual(self.client.get("/pair", headers=headers).status_code, 404)
        self.assertEqual(self.client.get("/api/models", headers=headers).json()["models"], ["local"])

    def test_expiry_retry_limit_and_revocation(self):
        with patch("app.api.pairing.monotonic", return_value=100) as now:
            code = self.issue()
            now.return_value += 300
            self.assertEqual(self.redeem(code).status_code, 403)
            code = self.issue()
            for _ in range(5):
                self.assertEqual(self.redeem("wrong").status_code, 403)
            self.assertEqual(self.redeem(code).status_code, 403)
            first, second = self.pair(), self.pair()
            self.issue()
            self.assertEqual(self.redeem("wrong", **first).status_code, 403)
            self.assertEqual(self.client.post("/pair/revoke", headers=first | {"Origin": LOCAL}).status_code, 403)
            self.assertIn("loadable_models", self.client.get("/api/models", headers=first).json())
            self.client.post("/pair/revoke", headers=first, follow_redirects=False)
            self.assertNotIn("loadable_models", self.client.get("/api/models", headers=first).json())
            self.assertIn("loadable_models", self.client.get("/api/models", headers=second).json())
            now.return_value += SESSION_SECONDS
            self.assertNotIn("loadable_models", self.client.get("/api/models", headers=second).json())
            headers = self.pair()
            pending = self.issue()
            self.client.post("/pair/revoke")
            self.assertEqual(self.redeem(pending).status_code, 403)
            self.assertNotIn("loadable_models", self.client.get("/api/models", headers=headers).json())

    def test_paired_model_controls_tools_and_chat_ownership(self):
        chat = self.chat()
        local_cookie = self.client.headers.pop("Cookie")
        headers = self.pair()
        self.assertEqual(self.client.get(chat, headers=headers).status_code, 404)
        self.assertNotIn("data-preview=", self.client.get("/", headers=headers).text)
        self.assertEqual(self.client.get("/api/models", headers=headers).json()["models"], ["local", "remote"])
        load = "/api/models/load"
        self.assertEqual(self.client.post(load, headers=SITE, json={"model": "cold"}).status_code, 403)
        self.assertEqual(self.client.post(load, headers=headers, json={"model": "cold"}).status_code, 204)
        app.state.model_switch.load.assert_awaited_once_with("cold")
        headers["Cookie"] += "; " + local_cookie
        for model in ("local", "remote"):
            self.assertEqual(self.client.put(chat + "/model", headers=headers, json={"model": model}).status_code, 204)
            self.replies.append(response("OK"))
            self.client.post(chat + "/messages", headers=headers, json={"text": "Test"})
            sent = self.requests[-1]
            self.assertEqual(sent["allow_remote"], model == "remote")
            tools = {t["function"]["name"] for t in sent["tools"]}
            self.assertEqual(tools, {"bash", "web_fetch", "view_image"} if model == "local" else {"bash"})

        async def revoke_during_lookup(*args, **kwargs):
            self.pairing.sessions.clear()
            return {"allow_remote": True}

        with patch("app.api.replies.reply_controls", revoke_during_lookup):
            reply = self.client.post(chat + "/messages", headers=headers, json={"text": "Test"})
            self.assertIn("pairing expired", reply.text)
        self.assertEqual(self.client.post(chat + "/messages", headers=headers, json={"text": "Test"}).status_code, 409)
        self.assertEqual(len(self.requests), 2)

    def test_pairing_keeps_public_storage_limits(self):
        chat, headers = self.chat(), self.pair()
        headers["Cookie"] += "; " + self.client.headers["Cookie"]
        key = str(uuid4())
        self.replies.extend([response("OK"), response("OK")])
        with patch("app.chats.store.LIMITS", LIMITS.model_copy(update={"public_guest_turn_bytes": 1})):
            status = self.client.post(f"{chat}/replies/{key}/status", headers=headers | {"X-Chat-Instance": INSTANCE_ID})
            self.assertEqual(status.json()["state"], "unconfirmed")
            for body in ({"text": "Test", "request_id": key}, {"text": "Test"}):
                self.assertIn("storage is full", self.client.post(chat + "/messages", headers=headers, json=body).text)
            [event] = self.voice_replies(chat, headers=headers)
            self.assertIn("storage is full", event["message"])
        self.assertEqual(len(self.requests), 2)

    def test_paired_tools_use_public_queue_and_file_quota(self):
        chat, headers = self.chat(), self.pair()
        headers["Cookie"] += "; " + self.client.headers["Cookie"]
        self.assertEqual(self.client.put(chat + "/input/key.png", content=b"original", headers=headers).status_code, 200)
        self.runner.run.side_effect = [pixels(), ProgramResult("ok")]
        self.replies.extend([response(tool_calls=[view("c")]), response(tool_calls=[BASH]), response("Done")])
        with patch.object(self.store, "files_for", wraps=self.store.files_for) as files:
            reply = self.client.post(chat + "/messages", headers=headers, json={"text": "Test"})
            self.assertIn('"type": "done"', reply.text)
        self.assertTrue(files.call_args.kwargs["public"])
        self.assertEqual([call.kwargs.get("public") for call in self.runner.run.await_args_list], [True, True])

    def test_paired_temporary_chat_keeps_public_queue_and_local_models(self):
        app.state.temporary = TemporaryChats(TemporaryChatOptions(
            enabled=True, bash_python=True, public_origin=PUBLIC, verified_models=["local", "remote"],
        ))
        self.addCleanup(app.state.temporary.close)
        headers = self.pair() | {"X-Temporary-Disclosure": "accepted"}
        start = self.client.post("/api/temporary/start", headers=headers)
        headers["X-Temporary-Key"] = start.json()["key"]
        headers["Cookie"] += f"; {GUEST_COOKIE}={start.cookies[GUEST_COOKIE]}"
        self.offer_calls(BASH)
        for model, status in (("remote", 403), ("local", 200)):
            body = {"text": "Test", "model": model, "request_id": str(uuid4())}
            self.assertEqual(self.client.post("/api/temporary/messages", headers=headers, json=body).status_code, status)
        self.assertTrue(self.runner.run.await_args.kwargs["public"])

    def test_voice_rechecks_pairing_before_the_next_turn(self):
        chat = self.chat()
        headers, other = self.pair(), self.pair()
        headers["Cookie"] += "; " + self.client.headers["Cookie"]
        self.replies.append(response("OK"))
        self.assertEqual(self.client.put(chat + "/model", headers=headers, json={"model": "remote"}).status_code, 204)
        original = VoiceSession._reply

        async def revoke_after_reply(session, *args):
            result = await original(session, *args)
            replacement = self.pair(Cookie=headers["Cookie"])
            self.client.post("/pair/revoke", headers=replacement, follow_redirects=False)
            return result

        with patch.object(VoiceSession, "_reply", revoke_after_reply):
            first, second = self.voice_replies(chat, turns=2, headers=headers)
        self.assertEqual(first["type"], "done")
        self.assertEqual(second, {"type": "voice_error", "message": "Browser pairing expired. Reload OmniChat."})
        self.assertIn("loadable_models", self.client.get("/api/models", headers=other).json())
        self.assertEqual(len(self.requests), 1)
