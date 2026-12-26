"""Opt-in Chromium checks. Mock all API traffic and use the candidate's static assets."""

from argparse import ArgumentParser
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def exercise(browser, url, mobile, screenshots, *, public=False):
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
            models = ["local"] if public else ["cloud", "local"]
            return route.fulfill(json={
                "models": models, "default_model": models[0],
                "model_display": {}, "model_controls": {name: controls for name in models},
                "temporary_chat": {"models": ["local"], "default_model": "local", "idle_s": 1800},
            })
        if path == "/api/conversations" and request.method == "GET":
            return route.fulfill(json=[{"id": "saved", "title": "Saved chat"}])
        if path == "/api/conversations/saved":
            return route.fulfill(json={"id": "saved", "model": "local", "turns": []})
        if path == "/api/temporary/start":
            assert request.headers.get("x-temporary-disclosure") == ("accepted" if public else None)
            enabled = calls.count(("POST", path)) > 1
            return route.fulfill(status=201, json={"key": "tab-credential", "idle_s": 1800, "files": enabled})
        if path == "/api/temporary/input":
            assert request.method == "PUT" and request.headers.get("x-temporary-key") == "tab-credential"
            assert request.headers["x-file-path"] == "caf%C3%A9%20%2B.bin"
            assert request.post_data_buffer == b"private bytes"
            if "x-replace-file" not in request.headers:
                return route.fulfill(status=409, json={"detail": "Already exists."})
            assert request.headers["x-replace-file"] == "true"
            return route.fulfill(json={"name": "café +.bin"})
        assert request.method == "POST" and request.headers.get("x-temporary-key") == "tab-credential"
        if expired:
            return route.fulfill(status=404, json={"detail": "Temporary Chat ended."})
        if path == "/api/temporary/status":
            if "x-reply-id" in request.headers:
                if unconfirmed:
                    unconfirmed = False
                    return route.fulfill(status=503, json={"detail": "Connection lost"})
                return route.fulfill(json={"busy": False, "state": "stopped", "turns": []})
            return route.fulfill(json={"busy": False, "idle_s": 1800})
        if path == "/api/temporary/end":
            return route.fulfill(status=204)
        if path == "/api/temporary/output":
            assert request.headers["x-file-path"] == "nested/caf%C3%A9%20%2B.bin"
            return route.fulfill(body=b"private result", content_type="application/octet-stream")
        assert path == "/api/temporary/messages"
        assert request.post_data_json["model"] == "local"
        if lost:
            lost = False
            return route.fulfill(body="", content_type="application/x-ndjson")
        text = "Test answer"
        if not public:
            assert request.post_data_json["uploads"] == ["café +.bin"]
            text = "[Test answer](<attachment:/output/nested/café +.bin>)"
        events = [{"type": "delta", "text": text}, {"type": "done"}]
        return route.fulfill(body="".join(json.dumps(event) + "\n" for event in events),
                             content_type="application/x-ndjson")

    page.route("**/api/**", handle)
    if public:
        exercise_public(page, url, mobile, calls)
        assert not errors, errors
        page.close()
        return
    page.goto(url + "?dev")
    page.evaluate("document.body.dataset.files = '1'")
    toggle = page.locator("#temporary-toggle")
    message = page.locator("#message")
    dialog = page.locator("#temporary-dialog")
    disclaimer = page.locator(".ai-disclaimer:visible")
    expect(disclaimer).to_have_count(0 if mobile else 1)
    if not mobile:
        # Measure both positions in the same frame while the sidebar opens.
        assert disclaimer.evaluate("""el => {
            const form = document.querySelector("#message-form");
            const radius = parseFloat(getComputedStyle(form).borderBottomLeftRadius);
            return Math.abs(el.getBoundingClientRect().x - form.getBoundingClientRect().x - radius) < 1;
        }""")
    expect(toggle).to_have_attribute("aria-pressed", "false")
    assert toggle.locator("svg").bounding_box()["width"] == 20
    assert min(toggle.bounding_box()[key] for key in ("width", "height")) >= 44
    expect(page.locator(".sidebar-brand-title")).to_have_text("Omni Chat")
    if mobile:
        sidebar = page.locator("#sidebar")
        dock = page.locator("#sidebar-toggle")
        chat = page.locator("#chat")
        expect(sidebar).to_have_css("background-color", chat.evaluate("el => getComputedStyle(el).backgroundColor"))
        expect(sidebar).to_have_css("border-bottom-width", "0px")
        dock.tap()
        expect(dock).to_have_css("background-color", "rgba(0, 0, 0, 0)")
        dock.tap()
        expect(dock).to_have_css("background-color", "rgba(0, 0, 0, 0)")

    def warns_on_reload():
        return page.evaluate("!window.dispatchEvent(new Event('beforeunload', { cancelable: true }))")

    assert not warns_on_reload()
    if mobile:
        toggle.tap()
    else:
        toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    if mobile:
        expect(toggle).to_have_css("background-color", "rgba(0, 0, 0, 0)")
        expect(sidebar).to_have_css("background-color", chat.evaluate("el => getComputedStyle(el).backgroundColor"))
    assert not warns_on_reload()
    welcome = page.locator("#temporary-welcome")
    expect(welcome).to_be_in_viewport()
    expect(welcome.locator("p")).to_have_text(
        "This chat won’t appear in your history and your messages won’t be saved.")
    expect(welcome.locator("h1")).to_have_css("font-size", "20px")
    expect(welcome.locator("svg")).to_have_css("width", "32px")
    expect(welcome.locator("use")).to_have_attribute("href", "#temporary-bubble")
    expect(page.locator("#temporary-bubble .temporary-check")).to_be_visible()
    expect(page.locator("#files-toggle")).to_be_hidden()
    expect(page.locator("#chat-files")).to_be_hidden()
    expect(page.locator("#voice-language")).to_be_hidden()
    expect(page.locator("#add-files")).to_be_hidden()
    expect(page.locator("#chat-model")).to_contain_text("local")
    expect(disclaimer).to_have_count(0 if mobile else 1)
    if not mobile:
        expect(page.locator("#sidebar")).to_be_hidden()
    if screenshots:
        page.screenshot(path=screenshots / ("mobile.png" if mobile else "desktop.png"))
    learn = welcome.get_by_text("Learn more")
    box = learn.bounding_box()
    paragraph = welcome.locator("p").bounding_box()
    assert box["height"] >= 44 and box["y"] >= paragraph["y"] + paragraph["height"]
    learn.click()
    privacy = page.get_by_role("dialog", name="Privacy & data")
    expect(privacy).to_be_visible()
    expect(privacy.get_by_text("Your connection")).to_have_count(0)
    expect(privacy.locator("#privacy-dismiss")).to_be_hidden()
    expect(privacy.locator("#privacy-continue")).to_be_hidden()
    privacy.get_by_role("button", name="Close", exact=True).click()
    expect(welcome).to_be_visible()
    if mobile:
        message.tap()
        expect(welcome).to_be_hidden()
        message.blur()
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(welcome).to_be_visible()
        message.tap()
        page.set_viewport_size({**size, "height": size["height"] - 300})
        page.wait_for_function("visualViewport.height < 600")
        expect(welcome).to_be_hidden()
        page.set_viewport_size(size)
        expect(welcome).to_be_visible()
        expect(message).to_be_focused()
        message.tap()
        expect(welcome).to_be_hidden()
    else:
        message.click()
        expect(welcome).to_be_visible()
    assert not warns_on_reload()
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "false")
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    expect(welcome).to_be_visible()
    message.fill("private draft")
    assert warns_on_reload()
    message.fill("")
    assert not warns_on_reload()
    if mobile:
        expect(welcome).to_be_hidden()
    message.fill("private draft")
    if mobile:
        message.blur()
        expect(welcome).to_be_hidden()
    toggle.click()
    expect(dialog).to_be_visible()
    expect(dialog.get_by_text("Cancel")).to_be_focused()
    page.keyboard.press("Enter")
    expect(dialog).to_be_hidden()
    expect(message).to_have_value("private draft")
    with page.expect_file_chooser() as picker:
        page.locator("#add-files").click()
    picker.value.set_files({"name": "café +.bin", "buffer": b"private bytes", "mimeType": "application/octet-stream"})
    expect(page.locator("#uploads li")).to_have_count(1)
    assert ("PUT", "/api/temporary/input") not in calls
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#composer-action").click()
    link = page.get_by_role("link", name="Test answer")
    expect(link).to_have_attribute("href", "#")
    expect(page.locator("#uploads li")).to_have_count(0)
    with page.expect_download() as downloaded:
        link.click()
    assert downloaded.value.suggested_filename == "café +.bin"
    assert downloaded.value.path().read_bytes() == b"private result"
    downloaded.value.delete()
    assert calls.count(("PUT", "/api/temporary/input")) == 2
    assert calls.count(("POST", "/api/temporary/output")) == 1
    expect(disclaimer).to_have_text("OmniChat is AI and can make mistakes.")
    expect(disclaimer).to_be_in_viewport()
    if mobile:
        expect(disclaimer).to_have_css("font-size", "11px")
        expect(disclaimer).to_have_css("font-weight", "300")
        expect(page.locator(".composer .ai-disclaimer")).to_be_hidden()
    if screenshots:
        page.screenshot(path=screenshots / ("mobile-reply.png" if mobile else "desktop-reply.png"))
    assert warns_on_reload()
    expect(page.locator("#temporary-welcome")).to_be_hidden()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    assert not any("private" in entry or "tab-credential" in entry for entry in
                   page.evaluate("[JSON.stringify(localStorage),JSON.stringify(sessionStorage),location.href]"))
    lost = unconfirmed = True
    message.fill("reply interrupted")
    page.locator("#composer-action").click()
    expect(page.locator(".temporary-retry")).to_be_visible()
    assert message.evaluate("element => element.readOnly")
    page.locator(".temporary-retry").click()
    expect(message).to_have_value("reply interrupted")
    expect(page.get_by_text("Test answer")).to_be_visible()
    toggle.click()
    expect(dialog).to_contain_text("End Temporary Chat?")
    expect(dialog.get_by_text("Cancel")).to_be_focused()
    if screenshots:
        page.screenshot(path=screenshots / ("mobile-end.png" if mobile else "desktop-end.png"))
    dialog.get_by_text("End chat").click()
    expect(toggle).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#messages")).to_be_empty()
    expect(disclaimer).to_have_count(0 if mobile else 1)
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
    page.locator("#upload-picker").set_input_files({"name": "pending", "buffer": b"x", "mimeType": "text/plain"})
    expect(page.locator("#uploads li")).to_have_count(1)
    expired = True
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.locator("#chat-status")).to_contain_text("Temporary Chat ended")
    expect(page.locator("#uploads li")).to_have_count(0)
    assert not warns_on_reload()
    expect(message).to_have_value("")
    assert message.evaluate("element => element.readOnly")
    page.locator(".temporary-new").click()
    expect(toggle).to_be_visible()
    expect(page.locator("#uploads li")).to_have_count(0)
    assert calls.count(("POST", "/api/temporary/end")) == 2
    assert calls.count(("POST", "/api/temporary/messages")) == 2
    assert ("POST", "/api/conversations") not in calls
    assert not errors, errors
    page.close()


def exercise_public(page, url, mobile, calls):
    # Serve the local shell as a public page without contacting a public host.
    html = page.request.get(url).text().replace('data-public-chat="0"', 'data-public-chat="1"')
    html = html.replace('data-files="0"', 'data-files="1"')
    html = html.replace('id="chat-json-access" hidden', 'id="chat-json-access"')
    page.route(url, lambda route: route.fulfill(content_type="text/html", body=html))
    start = ("POST", "/api/temporary/start")
    page.add_init_script("""if (!localStorage.getItem('omni-chat.hide-privacy-notice'))
        localStorage.setItem('omni-chat.hide-privacy-notice', '5');""")
    page.goto(url)
    privacy = page.locator("#privacy-notice")
    toggle = page.locator("#temporary-toggle")
    details = privacy.locator(".privacy-detail").first
    expect(privacy).to_be_visible()
    expect(privacy.locator("#chat-json-access")).to_be_visible()
    expect(privacy.locator("#privacy-idle")).to_contain_text("30 minutes")
    expect(privacy.get_by_text("After 365 days of inactivity", exact=False)).to_be_visible()
    expect(privacy.get_by_text("Your connection")).to_have_count(0)
    expect(privacy.get_by_text("external search provider", exact=False)).to_be_visible()
    expect(details).to_be_hidden()
    expect(privacy.locator("#privacy-continue")).to_be_in_viewport()
    privacy.locator("#privacy-more").click()
    expect(details).to_be_visible()
    expect(details).to_contain_text("Temporary Chat leaves this period unchanged")
    expect(privacy.get_by_text("64 KiB of the model’s reasoning", exact=False)).to_be_visible()
    expect(privacy.locator("#privacy-dismiss")).to_be_visible()
    expect(privacy.locator("#privacy-continue")).to_be_visible()
    expect(privacy.locator("#privacy-close")).to_be_hidden()
    page.keyboard.press("Escape")
    if mobile:
        page.locator("#sidebar-toggle").click()
    page.locator("#open-privacy").click()
    expect(privacy.locator("#privacy-dismiss")).to_be_hidden()
    expect(privacy.locator("#privacy-continue")).to_be_hidden()
    privacy.get_by_role("button", name="Close", exact=True).click()
    toggle.click()
    expect(privacy).to_be_visible()
    expect(details).to_be_hidden()
    expect(privacy.locator("#privacy-continue")).to_be_visible()
    assert start not in calls
    page.keyboard.press("Escape")
    expect(toggle).to_be_enabled()
    assert start not in calls
    page.reload()
    page.locator("#privacy-dismiss").check()
    page.locator("#privacy-continue").click()
    if mobile:
        page.locator("#sidebar-toggle").click()
    page.locator("#open-privacy").click()
    expect(details).to_be_visible()
    expect(privacy.locator("#privacy-title")).to_be_in_viewport()
    expect(privacy.locator("#privacy-dismiss")).to_be_hidden()
    expect(privacy.locator("#privacy-continue")).to_be_hidden()
    privacy.get_by_role("button", name="Close", exact=True).click()
    for count in (1, 2):
        expect(privacy).to_be_hidden()
        toggle.click()
        expect(toggle).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#temporary-dialog")).to_be_hidden()
        assert calls.count(start) == count
        expect(page.locator("#add-files")).to_be_visible(visible=count == 2)
        if count == 1:
            page.locator("#temporary-welcome button").click()
            expect(privacy).to_be_visible()
            expect(details).to_be_visible()
            expect(privacy.locator("#privacy-close")).to_be_visible()
            expect(privacy.locator("#privacy-continue")).to_be_hidden()
            expect(privacy.locator("#privacy-dismiss")).to_be_hidden()
            expect(page.locator("#temporary-dialog")).to_be_hidden()
            page.keyboard.press("Escape")
            toggle.click()
            expect(toggle).to_have_attribute("aria-pressed", "false")
            page.reload()
    for count in (1, 2):
        page.locator("#message").fill(f"Question {count}")
        page.locator("#composer-action").click()
        copies = page.locator(".assistant > .message-copy")
        expect(copies).to_have_count(count)
        disclaimer = page.locator(".ai-disclaimer:visible")
        expect(disclaimer).to_have_count(1)
        if mobile:
            last = copies.last.bounding_box()
            assert last["y"] + last["height"] <= disclaimer.bounding_box()["y"]


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--chromium")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(dir=Path.cwd()) as downloads, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=args.chromium, chromium_sandbox=True, downloads_path=downloads) as browser:
            for mobile in (False, True):
                exercise(browser, args.url, mobile, args.screenshots)
                exercise(browser, args.url, mobile, args.screenshots, public=True)
                print("Mobile" if mobile else "Desktop", "Temporary Chat passed")
