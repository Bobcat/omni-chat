"""Opt-in Chromium checks for Files. Simulate all API responses, including delayed listings."""

from argparse import ArgumentParser
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

from playwright.sync_api import expect, sync_playwright

from composer_actions import RECORD_CSP_VIOLATIONS
from inspector_trace import exchange


def exercise(browser, url, *, dev=False, mobile=False, enabled=True, screenshots=None):
    page = browser.new_page(viewport={"width": 375 if mobile else 1320, "height": 800},
                            is_mobile=mobile, has_touch=mobile)
    page.set_default_timeout(5000)
    page.add_init_script(RECORD_CSP_VIOLATIONS)
    errors, requests, waiting = [], [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    target = url + ("?dev" if dev else "")
    chat = "/api/conversations/chat"
    nested = "reports/café + Q&A.csv"
    listing = {"input": [], "output": []}
    hold = delay_download = False
    downloads = []

    def shell(route):
        html = route.fetch()
        body = html.text().replace(f'data-files="{int(not enabled)}"', f'data-files="{int(enabled)}"')
        if mobile:
            body = body.replace('data-public-chat="0"', 'data-public-chat="1"')
        route.fulfill(response=html, body=body)

    def serve(route):
        request = route.request
        path = unquote(urlsplit(request.url).path)
        if path == "/api/models":
            return route.fulfill(json={"models": ["local"], "default_model": "local", "model_controls": {},
                                       "model_display": {}})
        if path == "/api/conversations" and request.method == "GET":
            return route.fulfill(json=[])
        requests.append(request.url)
        if path == "/api/conversations":
            return route.fulfill(json={"id": "chat", "model": "local"})
        if path == chat + "/input/chat.json" and request.method == "PUT":
            listing["input"] = [{"path": "chat.json", "size": 6}]
            return route.fulfill(json={"name": "chat.json"})
        if path == chat + "/messages":
            events = [exchange(1, []), exchange(2, [])] if dev and not mobile else []
            create = request.post_data_json["text"] == "Create"
            if create:
                listing["output"] = [{"path": "chat.json", "size": 4}, {"path": nested, "size": 3}]
            else:
                listing["output"] = []
            events.extend([{"type": "delta", "text": "Done."},
                           {"type": "done", "turn_id": 1, "files": "changed" if create else "unknown"}])
            return route.fulfill(body="".join(json.dumps(event) + "\n" for event in events))
        if path == chat + "/files":
            if hold:
                waiting.append(route)
                return
            return route.fulfill(json=listing)
        if path == chat + "/output/chat.json":
            listing["output"].pop(0)
            return route.fulfill(status=404, json={"detail": "File not found."})
        if path in (chat + "/input/chat.json", chat + "/output/" + nested):
            if delay_download:
                downloads.append(route)
                return
            return route.fulfill(content_type="application/octet-stream", body=b"upload" if "input/" in path else b"csv")
        errors.append(path)
        route.abort()

    page.route(target, shell)
    page.route("**/api/**", serve)
    page.goto(target)
    if mobile:
        page.locator("#privacy-continue").click()
    toggle = page.locator("#files-toggle")
    panel = page.locator("#chat-files")
    draft = page.locator("#message")
    rows = panel.locator("bdi")
    expect(toggle).to_be_visible(visible=enabled)
    if not enabled:
        page.close()
        return
    draft.fill("Create")
    expect(page.locator("#add-files")).to_be_visible()
    page.locator("#upload-picker").set_input_files({"name": "chat.json", "mimeType": "text/plain", "buffer": b"upload"})
    expect(page.locator("#uploads bdi")).to_have_text("chat.json")
    if screenshots:
        page.screenshot(path=screenshots / ("new-mobile.png" if mobile else "new-desktop.png"))
    toggle.click()
    expect(panel).to_contain_text("No files in this chat yet.")
    assert not requests
    if mobile:
        page.keyboard.press("Escape")
        expect(toggle).to_be_focused()
    page.locator("#composer-action").click()
    expect(draft).to_be_editable()
    assert any(r.endswith("/messages?dev" if dev and not mobile else "/messages") for r in requests)
    if mobile:
        toggle.click()
        assert panel.evaluate("el => el.matches(':modal') && el.offsetWidth === innerWidth && el.offsetHeight === innerHeight")
    else:
        assert sum(r.endswith("/files") for r in requests) == 2
    expect(rows).to_have_text(["chat.json", "chat.json", nested])
    expect(panel.locator("h3")).to_have_text(["Uploads", "Generated files"])
    if screenshots:
        page.mouse.move(1, 1)
        page.screenshot(path=screenshots / ("files-mobile.png" if mobile else "files-desktop.png"))
    upload = panel.get_by_role("button", name="Download /input/chat.json")
    delay_download = True
    upload.click()
    expect(upload).to_be_disabled()
    expect(upload).to_contain_text("Downloading…")
    listing["input"][0]["size"] = 9
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(upload).to_have_attribute("title", "/input/chat.json · 9 B")
    expect(upload).to_be_disabled()
    expect(upload).to_contain_text("Downloading…")
    expect(panel.get_by_role("button", name="Download /output/chat.json")).to_be_enabled()
    assert len(downloads) == 1
    downloads.pop().fulfill(status=503, json={"detail": "Unavailable."})
    expect(panel).to_contain_text("Could not download")
    expect(upload).to_be_enabled()
    expect(upload).to_contain_text("9 B")
    delay_download = False
    for path, data in [("input/chat.json", b"upload"), ("output/" + nested, b"csv")]:
        with page.expect_download() as downloaded:
            panel.get_by_role("button", name="Download /" + path).click()
        assert downloaded.value.suggested_filename == path.split("/")[-1]
        assert downloaded.value.path().read_bytes() == data
        expect(panel.get_by_role("status")).to_be_empty()
    panel.get_by_role("button", name="Download /output/chat.json").click()
    expect(panel).to_contain_text("no longer available")
    expect(rows).to_have_text(["chat.json", nested])
    if not dev or mobile:
        expect(page.locator(".inspect-turn")).to_be_hidden()
        expect(panel.locator(".switch-pane")).to_be_hidden()
    else:
        page.locator(".inspect-turn").click()
        inspector = page.locator("#inspector")
        inspector.get_by_role("button", name="Next round").click()
        inspector.get_by_role("button", name="Response").click()
        inspector.locator(".switch-pane").click()
        expect(rows).to_have_count(2)
        panel.locator(".switch-pane").click()
        expect(inspector).to_contain_text("Round 2 of 2")
        expect(inspector.locator("[value=response]")).to_have_attribute("aria-pressed", "true")
        hold = True
        inspector.locator(".switch-pane").click()
        expect(panel).to_contain_text("Loading files…")
        expect(rows).to_have_count(2)
        waiting.pop().fulfill(json=listing)
        expect(panel.get_by_role("status")).to_be_empty()
        page.keyboard.press("Escape")
        expect(page.locator(".inspect-turn")).to_be_focused()
        hold = False
        toggle.click()
        page.set_viewport_size({"width": 720, "height": 800})
        expect(page.locator("#chat-files:modal")).to_be_visible()
        expect(panel.locator(".switch-pane")).to_be_hidden()
        expect(page.locator(".inspect-turn")).to_be_hidden()
        page.set_viewport_size({"width": 1320, "height": 800})
        expect(page.locator("#chat-files:not(:modal)")).to_be_visible()
        expect(panel.get_by_role("status")).to_be_empty()
    if not mobile:
        hold = True
        draft.fill("Keep my draft")
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(panel).to_contain_text("Loading files…")
        expect(rows).to_have_count(2)
        waiting.pop().fulfill(status=503, json={"detail": "Unavailable."})
        expect(panel).to_contain_text("Could not load files")
        expect(rows).to_have_count(2)
        hold = False
        page.locator("#open-settings").click()
        expect(panel).to_be_hidden()
        page.go_back()
        expect(panel.get_by_role("status")).to_be_empty()
        expect(draft).to_have_value("Keep my draft")
        page.locator("#composer-action").click()
        expect(rows).to_have_text(["chat.json"])
        delay_download = True
        upload.click()
        expect(upload).to_be_disabled()
        hold = True
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(panel).to_contain_text("Loading files…")
        page.locator("#new-chat").click()
        expect(panel).to_be_hidden()
        toggle.click()
        waiting.pop().fulfill(json=listing)
        with page.expect_download() as downloaded:
            downloads.pop().fulfill(content_type="application/octet-stream", body=b"upload")
        assert downloaded.value.path().read_bytes() == b"upload"
        expect(panel).to_contain_text("No files in this chat yet.")
        expect(rows).to_have_count(0)
    page.keyboard.press("Escape")
    expect(toggle).to_be_focused()
    assert not errors, errors
    assert not page.evaluate("window.cspViolations")
    page.close()


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8016/")
    parser.add_argument("--chromium")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(dir=Path.cwd()) as temp, sync_playwright() as pw:
        with pw.chromium.launch(executable_path=args.chromium, chromium_sandbox=True, downloads_path=temp) as browser:
            exercise(browser, args.url, enabled=False)
            for mobile in (False, True):
                for dev in (False, True):
                    exercise(browser, args.url, mobile=mobile, dev=dev, screenshots=args.screenshots)
                    print("PASS Files", "public touch" if mobile else "desktop", "dev" if dev else "ordinary")
