"""Opt-in Chromium checks. Mock all API traffic and use the candidate's static assets."""

from argparse import ArgumentParser
import json
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def exercise(browser, url, mobile, screenshots):
    size = {"width": 390, "height": 844} if mobile else {"width": 1280, "height": 820}
    page = browser.new_page(viewport=size, is_mobile=mobile, has_touch=mobile)
    page.set_default_timeout(4000)
    errors = []
    calls = []
    expired = False
    lost = False
    unconfirmed = False
    page.on("pageerror", lambda error: errors.append(str(error)))

    def handle(route):
        nonlocal lost, unconfirmed
        request = route.request
        path = urlsplit(request.url).path
        calls.append((request.method, path))
        assert not urlsplit(request.url).query
        if path == "/api/models":
            controls = {"thinking_modes": ["default"], "reasoning_efforts": []}
            return route.fulfill(json={
                "models": ["cloud", "local"], "default_model": "cloud", "csv_attachments": True,
                "model_display": {}, "model_controls": {"local": controls, "cloud": controls},
                "temporary_chat": {"models": ["local"], "csv_upload": True, "idle_s": 1800},
            })
        if path == "/api/conversations" and request.method == "GET":
            return route.fulfill(json=[{"id": "saved", "title": "Saved chat"}])
        if path == "/api/conversations/saved":
            return route.fulfill(json={"id": "saved", "model": "local", "turns": [], "files": []})
        if path == "/api/temporary/start":
            return route.fulfill(status=201, json={"key": "tab-credential", "idle_s": 1800})
        assert request.method == "POST" and request.headers.get("x-temporary-key") == "tab-credential"
        if expired:
            return route.fulfill(status=404, json={"detail": "Temporary Chat ended."})
        if path == "/api/temporary/status":
            if "x-reply-id" in request.headers:
                if unconfirmed:
                    unconfirmed = False
                    return route.fulfill(status=503, json={"detail": "Connection lost"})
                return route.fulfill(json={"busy": False, "turns": [], "files": []})
            return route.fulfill(json={"busy": False, "idle_s": 1800})
        if path == "/api/temporary/end":
            return route.fulfill(status=204)
        if path == "/api/temporary/files":
            assert request.headers["x-upload-name"] == "private%20name.csv"
            return route.fulfill(status=201, json={"name": "private name.csv", "id": "upload", "format": "csv"})
        if path == "/api/temporary/download":
            assert request.headers["x-file-id"] == "result"
            return route.fulfill(body="a,b\n1,2\n", content_type="application/octet-stream")
        assert path == "/api/temporary/messages"
        assert request.post_data_json["model"] == "local"
        if lost:
            lost = False
            return route.fulfill(body="", content_type="application/x-ndjson")
        events = [{"type": "delta", "text": "Test answer"},
                  {"type": "reply_file", "file": {"id": "result", "name": "out.csv"}}, {"type": "done"}]
        return route.fulfill(body="".join(json.dumps(event) + "\n" for event in events),
                             content_type="application/x-ndjson")

    page.route("**/api/**", handle)
    page.goto(url + "?dev")
    toggle = page.locator("#temporary-toggle")
    message = page.locator("#message")
    dialog = page.locator("#temporary-dialog")
    disclaimer = page.locator(".ai-disclaimer")
    expect(disclaimer).to_have_text("OmniChat is AI and can make mistakes.")
    expect(disclaimer).to_be_in_viewport()
    expect(toggle).to_have_attribute("aria-pressed", "false")
    def warns_on_reload():
        return page.evaluate("!window.dispatchEvent(new Event('beforeunload', { cancelable: true }))")

    assert not warns_on_reload()
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    assert not warns_on_reload()
    expect(page.locator("#temporary-welcome")).to_be_in_viewport()
    expect(page.locator("#voice-language")).to_be_hidden()
    expect(page.locator("#chat-model")).to_contain_text("local")
    expect(disclaimer).to_be_in_viewport()
    if not mobile:
        expect(page.locator("#sidebar")).to_be_hidden()
    if screenshots:
        page.screenshot(path=screenshots / ("mobile.png" if mobile else "desktop.png"))
    learn = page.get_by_text("Learn more")
    box = learn.bounding_box()
    paragraph = page.locator("#temporary-welcome p").last.bounding_box()
    assert box["height"] >= 44 and box["y"] >= paragraph["y"] + paragraph["height"]
    learn.click()
    expect(dialog).to_contain_text("DeepSeek Search")
    page.keyboard.press("Escape")
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "false")
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    message.fill("private draft")
    assert warns_on_reload()
    message.fill("")
    assert not warns_on_reload()
    message.fill("private draft")
    toggle.click()
    expect(dialog).to_be_visible()
    expect(dialog.get_by_text("Cancel")).to_be_focused()
    page.keyboard.press("Enter")
    expect(dialog).to_be_hidden()
    expect(message).to_have_value("private draft")
    page.locator("#attachment-file").set_input_files({
        "name": "private name.csv", "mimeType": "text/csv", "buffer": b"a,b\n1,2\n",
    })
    page.locator("#composer-action").click()
    expect(page.get_by_text("Test answer")).to_be_visible()
    assert warns_on_reload()
    expect(page.locator("#temporary-welcome")).to_be_hidden()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    with page.expect_download() as downloaded:
        page.get_by_text("out.csv").click()
    assert downloaded.value.suggested_filename == "out.csv"
    assert downloaded.value.path().read_bytes() == b"a,b\n1,2\n"
    assert not any("private" in entry or "tab-credential" in entry for entry in
                   page.evaluate("[JSON.stringify(localStorage),JSON.stringify(sessionStorage),location.href]"))
    lost = unconfirmed = True
    message.fill("reply interrupted")
    page.locator("#composer-action").click()
    expect(page.locator(".temporary-retry")).to_be_visible()
    assert message.evaluate("element => element.readOnly")
    page.locator(".temporary-retry").click()
    expect(message).to_have_value("reply interrupted")
    expect(page.get_by_text("out.csv")).to_be_visible()
    toggle.click()
    expect(dialog).to_contain_text("End Temporary Chat?")
    expect(dialog.get_by_text("Cancel")).to_be_focused()
    if screenshots:
        page.screenshot(path=screenshots / ("mobile-end.png" if mobile else "desktop-end.png"))
    dialog.get_by_text("End chat").click()
    expect(toggle).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#messages")).to_be_empty()
    assert not warns_on_reload()
    expect(message).to_have_value("")
    if mobile:
        page.locator("#sidebar-toggle").click()
    page.get_by_role("button", name="Saved chat", exact=True).click()
    expect(toggle).to_be_hidden()
    if mobile:
        page.locator("#sidebar-toggle").click()
    page.locator("#new-chat").click()
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    message.fill("lost draft")
    expired = True
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.locator("#chat-status")).to_contain_text("Temporary Chat ended")
    assert not warns_on_reload()
    expect(message).to_have_value("")
    assert message.evaluate("element => element.readOnly")
    page.locator(".temporary-new").click()
    expect(toggle).to_be_visible()
    page.locator("#attachment-file").set_input_files({
        "name": "regular.csv", "mimeType": "text/csv", "buffer": b"a,b\n1,2\n",
    })
    expect(toggle).to_be_hidden()
    page.get_by_role("button", name="Remove attachment").click()
    expect(toggle).to_be_hidden()
    assert calls.count(("POST", "/api/temporary/end")) == 2
    assert calls.count(("POST", "/api/temporary/messages")) == 2
    assert ("POST", "/api/conversations") not in calls
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--chromium")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=args.chromium, chromium_sandbox=True) as browser:
            for mobile in (False, True):
                exercise(browser, args.url, mobile, args.screenshots)
                print("Mobile" if mobile else "Desktop", "Temporary Chat passed")
