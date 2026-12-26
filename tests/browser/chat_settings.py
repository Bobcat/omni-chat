"""Check both settings editors and two tabs in Chromium with a synthetic API."""

from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from composer_actions import RECORD_CSP_VIOLATIONS


ON = {"tool_history_mode": "none", "transcript_access": True}
OFF = {"tool_history_mode": "minimal", "transcript_access": False}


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

    def serve(route):
        request = route.request
        path = urlsplit(request.url).path
        if path == "/api/models":
            return route.fulfill(json={"models": ["local"], "default_model": "local", "model_display": {},
                                       "model_controls": {"local": {"thinking_modes": [], "reasoning_efforts": []}},
                                       "chat_defaults": ON, "transcript_blocked": blocked})
        if path == "/api/conversations":
            if request.method == "POST":
                chats["second"] = request.post_data_json["settings"]
                return route.fulfill(status=201, json={"id": "second", "model": "local", "settings": chats["second"]})
            return route.fulfill(json=[{"id": key, "title": title} for key, title in
                                       (("first", "January totals"), ("second", "February")) if key in chats])
        if path == "/api/conversations/second/messages":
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

    def load(tab):
        tab.goto(url)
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
    expect(defaults.get_by_role("radio", name="None")).to_be_checked()
    expect(access).to_be_checked()
    expect(access).to_have_accessible_description("Allow Python and Bash to read this chat’s /chat.json. "
                                                  "It can include earlier tool results and reasoning missing from the model request.")
    defaults.get_by_role("radio", name="Minimal").check()
    access.click()
    if mobile:
        page.locator("#settings-back").click()
        page.locator("#open-new-chats").click()
    else:
        defaults.get_by_role("button", name="Cancel").click()
    expect(defaults.get_by_role("radio", name="None")).to_be_checked()
    expect(access).to_be_checked()
    defaults.get_by_role("radio", name="None").focus()
    page.keyboard.press("ArrowDown")
    access.click()
    capture("new")
    defaults.get_by_role("button", name="Save").click()
    if mobile:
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
    page.bring_to_front()
    sidebar()
    options = page.get_by_role("button", name="Options for January totals")
    options.click()
    edit = page.get_by_role("button", name="Chat settings", exact=True)
    expect(edit).to_be_focused()
    capture("menu")
    page.keyboard.press("Escape")
    expect(options).to_be_focused()
    options.click()
    edit.click()
    dialog = page.locator("#chat-settings")
    expect(dialog).to_contain_text("January totals")
    expect(dialog.get_by_role("radio", name="None")).to_be_focused()
    dialog.get_by_role("switch").click()
    dialog.get_by_role("button", name="Cancel").click()
    expect(options).to_be_focused()
    assert not writes
    options.click()
    edit.click()
    expect(dialog.get_by_role("switch")).to_be_checked()
    dialog.get_by_role("radio", name="Full").check()
    capture("saved")
    dialog.get_by_role("button", name="Save").click()
    expect(dialog).to_be_hidden()
    assert writes == ["first"] and chats == {"first": {**ON, "tool_history_mode": "full"}, "second": OFF}
    expect(draft).to_have_value("Keep this draft.")
    blocked = "profile" if public else "server"
    load(page)
    sidebar()
    options.click()
    edit.click()
    expect(dialog.get_by_role("radio", name="Full")).to_be_checked()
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
    expect(defaults.get_by_role("radio", name="Minimal")).to_be_checked()
    expect(access).not_to_be_checked()
    expect(access).to_be_disabled()
    capture("blocked")
    page.route("**/api/models", lambda route: route.fulfill(status=503))
    load(page)
    sidebar()
    options.click()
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
