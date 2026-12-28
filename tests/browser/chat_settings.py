"""Check both settings editors and two tabs in Chromium with a synthetic API."""

from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from composer_actions import RECORD_CSP_VIOLATIONS


ON = {"tool_history_mode": "none", "transcript_access": True}
OFF = {"tool_history_mode": "full", "transcript_access": False}
AUTO = {"tool_history_mode": "auto", "transcript_access": True}


def exercise(browser, url, *, public, mobile, screenshots):
    context = browser.new_context(viewport={"width": 360 if mobile else 1280, "height": 760},
                                  is_mobile=mobile, has_touch=mobile)
    context.set_default_timeout(5000)
    context.add_init_script(RECORD_CSP_VIOLATIONS)
    page = context.new_page()
    errors, writes = [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    chats = {"first": ON}
    blocked = None
    if public:
        def public_shell(route):
            shell = route.fetch()
            route.fulfill(response=shell, body=shell.text().replace('data-public-chat="0"', 'data-public-chat="1"'))
        context.route(url, public_shell)
        context.route(url + "?dev", public_shell)

    def serve(route):
        request = route.request
        path = urlsplit(request.url).path
        if path == "/api/models":
            return route.fulfill(json={"models": ["local"], "default_model": "local", "model_display": {},
                                       "model_controls": {"local": {"thinking_modes": [], "reasoning_efforts": []}},
                                       "chat_defaults": AUTO, "transcript_blocked": blocked})
        if path == "/api/conversations":
            if request.method == "POST":
                if "settings" not in request.post_data_json:
                    return route.fulfill(status=201, json={"id": "ordinary", "model": "local", "settings": AUTO})
                chats["second"] = request.post_data_json["settings"]
                return route.fulfill(status=201, json={"id": "second", "model": "local", "settings": chats["second"]})
            return route.fulfill(json=[{"id": key, "title": title} for key, title in
                                       (("first", "January totals"), ("second", "February")) if key in chats])
        if path in ("/api/conversations/second/messages", "/api/conversations/ordinary/messages"):
            return route.fulfill(body='{"type":"delta","text":"Done"}\n{"type":"done","turn_id":1}\n')
        if path.endswith("/settings"):
            chat = path.split("/")[-2]
            if request.method == "GET":
                return route.fulfill(json=chats[chat])
            writes.append(chat)
            chats[chat] = request.post_data_json
            return route.fulfill(status=204)
        errors.append(path)
        route.abort()

    def capture(name):
        if screenshots:
            page.screenshot(path=screenshots / f"{'public' if public else 'local'}-{'mobile' if mobile else 'desktop'}-{name}.png")

    def sidebar():
        if mobile:
            page.locator("#sidebar-toggle").click()

    def load(tab, dev=True):
        tab.goto(url + ("?dev" if dev else ""))
        if public:
            tab.locator("#privacy-continue").click()

    context.route("**/api/**", serve)
    load(page)
    other = context.new_page()
    load(other)
    page.bring_to_front()
    draft = page.locator("#message")
    draft.fill("Keep this draft.")
    sidebar()
    page.locator("#open-settings").click()
    if mobile:
        page.locator("#open-new-chats").click()
    defaults = page.locator("#new-chats-options")
    access = defaults.get_by_role("switch")
    expect(defaults.get_by_role("radio", name="Auto (compaction)")).to_be_checked()
    expect(access).to_be_checked()
    expect(access).to_have_accessible_description(
        "Let the model look up earlier conversation details that are missing from its context.")
    expect(defaults.get_by_role("button")).to_have_count(0)
    full = defaults.get_by_role("radio", name="Full")
    full.check()
    expect(full).to_be_checked()
    if mobile:
        page.set_viewport_size({"width": 360, "height": 640})
        expect(access).to_be_in_viewport(ratio=1)
    capture("full")
    assert other.evaluate("JSON.parse(localStorage.getItem('omni-chat.new-chats'))") == {**ON, "tool_history_mode": "full"}
    access.click()
    if mobile:
        page.locator("#settings-back").click()
        page.locator("#open-new-chats").click()
    else:
        page.go_back()
        page.locator("#open-settings").click()
    expect(full).to_be_checked()
    expect(access).not_to_be_checked()
    full.focus()
    page.keyboard.press("ArrowUp")
    expect(defaults.get_by_role("radio", name="Auto (compaction)")).to_be_checked()
    page.keyboard.press("ArrowDown")
    expect(full).to_be_checked()
    capture("new")
    if mobile:
        page.locator("#settings-back").click()
        expect(page.locator("#open-new-chats")).to_be_visible()
        page.locator("#settings-back").click()
    else:
        page.go_back()
    expect(draft).to_have_value("Keep this draft.")
    other.bring_to_front()
    other.locator("#message").fill("February")
    other.locator("#composer-action").click()
    expect(other.locator(".assistant")).to_contain_text("Done")
    assert chats == {"first": ON, "second": OFF}
    load(other, dev=False)
    other.locator("#message").fill("Ordinary")
    with other.expect_request("**/ordinary/messages"):
        other.locator("#composer-action").click()
    expect(other.locator(".assistant")).to_contain_text("Done")
    assert other.evaluate("JSON.parse(localStorage.getItem('omni-chat.new-chats'))") == OFF
    if mobile:
        other.locator("#sidebar-toggle").click()
    other.locator("#open-settings").click()
    expect(other.locator("#open-appearance" if mobile else "#appearance-options")).to_be_visible()
    expect(other.locator("#open-new-chats")).to_be_hidden()
    expect(other.locator("#new-chats-options")).to_be_hidden()
    other.evaluate("location.hash = '#settings/new-chats'")
    expect(other.locator("#settings-sheet")).to_be_hidden()
    expect(other.locator("#settings-page")).to_be_hidden()
    page.bring_to_front()
    sidebar()
    title = page.get_by_role("button", name="January totals", exact=True)
    options = page.get_by_role("button", name="Options for January totals")
    edit = page.get_by_role("button", name="Chat settings", exact=True)
    expect(options).to_have_css("opacity", "0")
    if mobile:
        session = context.new_cdp_session(page)

        def touch(kind, dy=0):
            box = title.bounding_box()
            points = [{"x": box["x"] + 30, "y": box["y"] + 20 + dy}] if kind != "touchEnd" else []
            session.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})

        touch("touchStart")
        touch("touchMove", 40)
        page.wait_for_timeout(600)
        touch("touchEnd")
        expect(edit).to_be_hidden()
    else:
        title.focus()
        page.keyboard.press("Tab")
        expect(options).to_be_focused()
        expect(options).to_have_css("opacity", "1")

    def open_options(*, dismiss_on_release=False):
        if mobile:
            touch("touchStart")
            expect(edit).to_be_focused()
            if dismiss_on_release:
                # WebKit can dismiss the popover on pointerup, before touchend.
                page.locator("#chat-options").evaluate("menu => { menu.hidePopover(); document.activeElement.blur(); }")
            touch("touchEnd")
        else:
            title.hover()
            expect(options).to_have_css("opacity", "1")
            options.click()
        expect(edit).to_be_focused()

    open_options(dismiss_on_release=mobile)
    capture("menu")
    page.keyboard.press("Escape")
    expect(options).to_be_focused()
    open_options()
    page.set_viewport_size({"width": 320 if mobile else 1280, "height": 390})
    edit.click()
    dialog = page.locator("#chat-settings")
    expect(dialog).to_contain_text("January totals")
    expect(dialog.get_by_role("radio", name="None")).to_be_checked()
    expect(dialog.get_by_role("heading")).to_be_focused()
    expect(dialog.get_by_role("radio", name="Auto (compaction)")).to_be_in_viewport()
    for label in ("Cancel", "Save"):
        expect(dialog.get_by_role("button", name=label)).to_be_in_viewport(ratio=1)
    capture("short")
    page.set_viewport_size({"width": 360 if mobile else 1280, "height": 760})
    dialog.get_by_role("switch").click()
    dialog.get_by_role("button", name="Cancel").click()
    expect(options).to_be_focused()
    assert not writes
    open_options()
    edit.click()
    expect(dialog.get_by_role("switch")).to_be_checked()
    expect(dialog.get_by_role("radio", name="None")).to_be_focused()
    dialog.get_by_role("radio", name="Auto (compaction)").check()
    capture("saved")
    dialog.get_by_role("button", name="Save").click()
    expect(dialog).to_be_hidden()
    assert writes == ["first"] and chats == {"first": {**ON, "tool_history_mode": "auto"}, "second": OFF}
    expect(draft).to_have_value("Keep this draft.")
    blocked = "profile" if public else "server"
    load(page)
    sidebar()
    open_options()
    edit.click()
    expect(dialog.get_by_role("radio", name="Auto (compaction)")).to_be_checked()
    expect(dialog.get_by_role("switch")).to_be_disabled()
    expect(dialog.get_by_role("switch")).to_be_checked()
    expect(dialog).to_contain_text("Unavailable · " + blocked)
    dialog.get_by_role("radio", name="Placeholder").check()
    dialog.get_by_role("button", name="Save").click()
    expect(dialog).to_be_hidden()
    assert chats["first"] == {**ON, "tool_history_mode": "placeholder"}
    page.locator("#open-settings").click()
    if mobile:
        page.locator("#open-new-chats").click()
    expect(full).to_be_checked()
    expect(access).not_to_be_checked()
    expect(access).to_be_disabled()
    capture("blocked")
    other.evaluate("pair => localStorage.setItem('omni-chat.new-chats', JSON.stringify(pair))", ON)
    expect(defaults.get_by_role("radio", name="None")).to_be_checked()
    expect(access).to_be_checked()
    page.evaluate("""() => {
        const original = Storage.prototype.setItem;
        Storage.prototype.setItem = function(key, value) {
            if (key === 'omni-chat.new-chats') throw new DOMException('Storage full', 'QuotaExceededError');
            original.call(this, key, value);
        };
    }""")
    full.click()
    expect(defaults.get_by_role("status")).to_contain_text("Could not save")
    expect(defaults.get_by_role("radio", name="None")).to_be_checked()
    assert chats["second"] == OFF
    page.route("**/api/models", lambda route: route.fulfill(status=503))
    load(page)
    sidebar()
    open_options()
    edit.click()
    expect(dialog.get_by_role("switch")).to_be_checked()
    dialog.get_by_role("switch").click()
    dialog.get_by_role("button", name="Save").click()
    expect(dialog).to_be_hidden()
    assert chats["first"] == {**OFF, "tool_history_mode": "placeholder"}
    assert not errors, errors
    assert not page.evaluate("window.cspViolations")
    context.close()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8016/")
    parser.add_argument("--chromium")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(dir=Path.cwd()) as downloads, sync_playwright() as pw:
        with pw.chromium.launch(executable_path=args.chromium, chromium_sandbox=True, downloads_path=downloads) as browser:
            for public in (False, True):
                for mobile in (False, True):
                    exercise(browser, args.url, public=public, mobile=mobile, screenshots=args.screenshots)
                    print("PASS", "public" if public else "local", "mobile" if mobile else "desktop", "chat settings")
