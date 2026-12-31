from contextlib import closing
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.api.preview import ORIGIN, OWNER
from app.main import app


class StaticAssetsTests(TestCase):
    def test_preview_is_opt_in_and_only_the_local_shell_can_embed_it(self):
        state = {"html_preview": True, "sandbox_pool": object(), "public_files": True,
                 "public_origin": "https://chat.example.test"}
        with patch.dict(app.state._state, state), closing(TestClient(
            app, base_url=OWNER, client=("127.0.0.1", 54321),
        )) as client:
            page = client.get("/")
            policy = page.headers["Content-Security-Policy"]
            self.assertIn(f'data-preview="{ORIGIN}"', page.text)
            self.assertIn(f"frame-src {ORIGIN}", policy)
            self.assertIn("script-src 'self';", policy)
            self.assertNotIn("frame-src", client.get("/assets/test/app.css").headers["Content-Security-Policy"])
            forwarded = client.get("/", headers={"Forwarded": "for=127.0.0.1"})
            self.assertNotIn("data-preview=", forwarded.text)
            self.assertNotIn("frame-src", forwarded.headers["Content-Security-Policy"])
            for url in ("/", "/?dev"):
                response = client.get(url, headers={"Host": "chat.example.test", "X-Forwarded-Proto": "https"})
                self.assertIn('data-public-chat="1"', response.text)
                self.assertIn('data-files="1"', response.text)
                self.assertNotIn("data-preview=", response.text)
                self.assertNotIn("frame-src", response.headers["Content-Security-Policy"])
            app.state.html_preview = False
            self.assertNotIn("data-preview=", client.get("/").text)
            host = ORIGIN.removeprefix("http://")
            self.assertEqual(client.get("/", headers={"Host": host, "Sec-Fetch-Dest": "iframe"}).status_code, 404)

    def test_preview_site_only_serves_the_isolated_wrapper(self):
        # TestClient derives the listening socket from the URL. Route the second site by Host.
        headers = {"Sec-Fetch-Dest": "iframe", "Host": ORIGIN.removeprefix("http://")}
        with patch.dict(app.state._state, {"html_preview": True, "sandbox_pool": object()}), closing(
            TestClient(app, base_url=OWNER, client=("127.0.0.1", 54321)),
        ) as client:
            frame = client.get("/", headers=headers)
            self.assertEqual(frame.status_code, 200)
            self.assertEqual(frame.headers["Connection-Allowlist"], "();report-to=omnichat-preview")
            self.assertNotIn("Reporting-Endpoints", frame.headers)
            self.assertNotIn("Report-To", frame.headers)
            self.assertNotIn("set-cookie", frame.headers)
            for rule in (f"frame-ancestors {OWNER}", "connect-src 'none'", "frame-src 'none'", "default-src 'none'"):
                self.assertIn(rule, frame.headers["Content-Security-Policy"])
            self.assertEqual(client.get("/", headers={"Host": headers["Host"]}).status_code, 404)
            self.assertEqual(client.get("/", headers={**headers, "Via": "proxy"}).status_code, 404)
            for path in ("/?dev", "/api/models", "/api/conversations", "/docs", "/assets/test/app.css"):
                self.assertEqual(client.get(path, headers=headers).status_code, 404)

    def test_public_notice_explains_chat_history_voice_cleanup_and_search(self):
        origin = "https://chat.example.test"
        with patch.dict(app.state._state, {"public_origin": origin}), closing(TestClient(app, base_url=origin)) as client:
            page = client.get("/")
        _, _, notice = page.text.partition('<dialog id="privacy-notice"')
        self.assertEqual(re.findall(r"<h3>(.*?)</h3>", notice),
                         ["Regular chats", "Temporary Chat", "Voice chat", "Web search"])
        self.assertIn("OmniChat deletes the audio after processing.", notice)
        self.assertIn("What you say is saved as text in your chat.", notice)
        self.assertIn("external search provider", notice)
        self.assertNotIn("DeepSeek", notice)

    def test_chat_shell_enforces_same_origin_resources(self):
        with closing(TestClient(app)) as client:
            page = client.get("/")
        policy = dict(directive.split(maxsplit=1) for directive in page.headers["Content-Security-Policy"].split("; "))
        self.assertEqual(policy["default-src"], "'none'")
        for directive in ("script-src", "style-src", "img-src", "font-src", "connect-src"):
            self.assertEqual(policy[directive], "'self'")
        for directive in ("base-uri", "form-action", "frame-ancestors"):
            self.assertEqual(policy[directive], "'none'")
        self.assertEqual(policy["style-src-attr"], "'unsafe-inline'")

    def test_shell_assets_and_relative_imports_share_one_version(self):
        with closing(TestClient(app)) as client:
            page = client.get("/")
            self.assertEqual(page.headers["Cache-Control"], "no-store")
            paths = re.findall(r'="(/assets/[^"]+)"', page.text)
            versions = {path.split("/")[2] for path in paths}
            self.assertEqual(len(versions), 1)
            self.assertGreater(len(paths), 1)
            for path in paths:
                self.assertEqual(client.get(path).status_code, 200)
            prefix = f"/assets/{versions.pop()}"
            for dependency in ("api-client.js", "workflows/chat/audio-capture.worklet.js"):
                self.assertEqual(client.get(f"{prefix}/src/{dependency}").status_code, 200)

    def test_worker_and_assets_use_the_page_policy(self):
        with closing(TestClient(app)) as client:
            page = client.get("/")
            policy = page.headers["Content-Security-Policy"]
            prefix = re.search(r'(/assets/[^/]+/)', page.text)[1]
            worker = prefix + "foundation/file-viewer/vendor/pdfjs/6.3.289/legacy/build/pdf.worker.min.mjs"
            asset = client.get(worker)
            self.assertEqual(asset.status_code, 200)
            self.assertIn("javascript", asset.headers["Content-Type"])
            cached = client.get(worker, headers={"If-None-Match": asset.headers["ETag"]})
            self.assertEqual(cached.status_code, 304)
            for response in (asset, cached, client.head(worker), client.get(prefix + "src/app.js"),
                             client.get(prefix + "missing"), client.post(worker)):
                self.assertEqual(response.headers["Content-Security-Policy"], policy)

    def test_leaf_asset_edit_changes_the_shell_asset_version(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "index.html").write_text('<script src="/static/app.js"></script>')
            module = root / "imported.js"
            module.write_text("export {};")
            with patch("app.main.STATIC_DIR", root), closing(TestClient(app)) as client:
                first = client.get("/").text
                self.assertEqual(client.get("/").text, first)
                module.write_text("export const changed = true;")
                self.assertNotEqual(client.get("/").text, first)
