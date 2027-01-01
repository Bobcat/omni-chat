import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from starlette.websockets import WebSocketDisconnect

from app.api.access import PAIR_COOKIE
from app.api.pairing import Pairing, SESSION_SECONDS
from app.main import app
from app.voice.session import VoiceSession
from test_chat_tools import ChatFixture, LOCAL, PUBLIC


SITE = {"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}


class PairingTests(ChatFixture):
    def setUp(self):
        super().setUp()
        self.pairing = app.state.pairing = Pairing()
        app.state.public_files = app.state.html_preview = app.state.view_image = True
        app.state.web_fetch = object()
        app.state.model_switch = SimpleNamespace(locked_model="local", load=AsyncMock())

    def pool(self, request):
        result = super().pool(request)
        if request.url.path == "/v1/admin/models":
            data = result.json()
            local = data["models"][0]
            local["context_limit_tokens"] = 32768
            local["capabilities"]["tool_image_tokens"] = 576
            return httpx.Response(200, json=data)
        return result

    def issue(self):
        page = self.client.post("/pair")
        self.assertEqual(page.headers["cache-control"], "no-store")
        return re.search(r"<output>([0-9 ]+)</output>", page.text)[1].replace(" ", "")

    def redeem(self, code, **headers):
        return self.client.post("/pair", headers=SITE | headers, data={"code": code}, follow_redirects=False)

    def pair(self):
        response = self.redeem(self.issue())
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/?dev")
        for field in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
            self.assertIn(field, response.headers["set-cookie"])
        return SITE | {"Cookie": f"{PAIR_COOKIE}={response.cookies[PAIR_COOKIE]}"}

    def test_code_and_session_are_bound_to_their_respective_origins(self):
        for proxy in ({"Via": "proxy"}, {"CF-Ray": "id"}, {"X-Forwarded-For": "127.0.0.1"}):
            self.assertEqual(self.client.post("/pair", headers=proxy).status_code, 404)
        self.assertEqual(self.client.post("/pair", headers={"Origin": PUBLIC}).status_code, 403)
        code = self.issue()
        self.assertNotIn("<output>", self.client.get("/pair", headers=SITE).text)
        self.assertEqual(self.redeem(code, Origin=LOCAL).status_code, 403)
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
            self.replies.append('event: response.output_text.delta\ndata: {"delta":"OK"}\n'
                                'event: response.completed\ndata: {}\n')
            self.client.post(chat + "/messages", headers=headers, json={"text": "Test"})
            sent = self.requests[-1]
            self.assertEqual(sent["allow_remote"], model == "remote")
            tools = {t["function"]["name"] for t in sent["tools"]}
            self.assertEqual(tools, {"bash", "web_fetch", "view_image"} if model == "local" else {"bash"})
        self.client.post("/pair/revoke")
        self.assertNotEqual(self.client.post(chat + "/messages", headers=headers, json={"text": "Test"}).status_code, 200)
        self.assertEqual(len(self.requests), 2)

    def test_voice_rechecks_pairing_before_the_next_turn(self):
        chat = self.chat()
        headers = self.pair()
        headers["Cookie"] += "; " + self.client.headers["Cookie"]
        self.replies.append('event: response.output_text.delta\ndata: {"delta":"OK"}\n'
                            'event: response.completed\ndata: {}\n')
        self.assertEqual(self.client.put(chat + "/model", headers=headers, json={"model": "remote"}).status_code, 204)
        original = VoiceSession._reply

        async def revoke_after_reply(session, *args):
            result = await original(session, *args)
            self.pairing.sessions.clear()
            return result

        with patch.object(VoiceSession, "_reply", revoke_after_reply), self.assertLogs("app.api.voice") as log:
            events = self.voice_replies(chat, turns=2, headers=headers)
            self.assertEqual(next(events)["type"], "done")
            with self.assertRaises(WebSocketDisconnect):
                next(events)
        self.assertIn("Browser pairing expired", log.output[-1])
        self.assertEqual(len(self.requests), 1)
