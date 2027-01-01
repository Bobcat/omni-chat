"""Opt-in Chromium checks for deleting a saved turn. All API traffic is simulated."""

from argparse import ArgumentParser
import json
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from composer_actions import RECORD_CSP_VIOLATIONS
from inspector_trace import exchange


def exercise(browser, url, *, touch=False, dev=True, screenshots=None):
    page = browser.new_page(has_touch=touch, viewport={"width": 390 if touch else 1320, "height": 850})
    page.set_default_timeout(6000)
    page.add_init_script(RECORD_CSP_VIOLATIONS)
    errors, posts, puts, deletes, pending = [], [], [], [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    history = []
    target = url + ("?dev" if dev else "")
    chat = "/api/conversations/chat"

    def shell(route):
        html = route.fetch()
        body = html.text().replace('data-files="0"', 'data-files="1"')
        if touch:
            body = body.replace('data-public-chat="0"', 'data-public-chat="1"')
        route.fulfill(response=html, body=body)

    def serve(route):
        request = route.request
        path = urlsplit(request.url).path
        if path == "/api/models":
            return route.fulfill(json={"models": ["qwen"], "default_model": "qwen", "model_controls": {},
                                       "model_display": {}})
        if path == "/api/conversations":
            return route.fulfill(json={"id": "chat", "model": "qwen"} if request.method == "POST"
                                 else [{"id": "chat", "title": "Saved"}])
        if path == chat:
            return route.fulfill(json={"id": "chat", "model": "qwen", "turns": history})
        if path == chat + "/input/report.pdf":
            puts.append(request.post_data_buffer)
            return route.fulfill(json={"name": "report.pdf"})
        if path.startswith(chat + "/turns/"):
            if request.method == "GET":
                pending.append(route)
                return
            turn_id = int(path.rsplit("/", 1)[-1])
            deletes.append(turn_id)
            if turn_id != history[-1]["id"]:
                return route.fulfill(status=409, json={"detail": "The chat changed."})
            turn = history.pop()
            return route.fulfill(json={"user": turn["user"], "uploads": turn.get("uploads", [])})
        if path == chat + "/messages":
            data = request.post_data_json
            posts.append(data)
            if data["text"] == "Unsaved":
                return route.fulfill(body='{"type":"error","message":"Save failed.","unsaved":true}\n')
            if data["text"] == "Elsewhere":
                return route.fulfill(body="")
            turn = dict(id=len(posts) * 3, user=data["text"], assistant="Done.", tool_activity=[],
                        status="completed", request_id=data["request_id"], files="changed",
                        uploads=data.get("uploads", []))
            history.append(turn)
            if data["text"] == "Recover":
                turn.update(status="interrupted", files="unknown")
                return route.fulfill(body="")
            events = [exchange(1, []), {"type": "delta", "text": "Done."},
                      {"type": "done", "turn_id": turn["id"], "files": turn["files"]}]
            events[0]["exchange"]["prompt_text"] = "Rendered " + data["text"]
            return route.fulfill(body="".join(json.dumps(event) + "\n" for event in events))
        if path.endswith("/status"):
            if posts[-1]["text"] == "Recover":
                return route.fulfill(json={"state": "saved", "turns": history[-1:]})
            return route.fulfill(json={"state": "deleted", "turns": []})
        route.abort()

    page.route(target, shell)
    page.route("**/api/**", serve)
    page.goto(target)
    if touch:
        page.locator("#privacy-continue").click()
    draft = page.locator("#message")
    remove = page.locator("#delete-last-turn")
    dialog = page.locator("#delete-turn")
    inspect = page.locator(".inspect-turn")
    users = page.locator(".user .message-text")

    def send(text):
        draft.fill(text)
        page.locator("#composer-action").click()
        expect(draft).to_be_editable()

    def offer(warning, *, unsaved=False):
        expect(remove).to_have_count(1)
        question = page.locator(".user").nth(-2 if unsaved else -1)
        expect(question.locator("#delete-last-turn")).to_have_count(1)
        if touch:
            expect(remove).to_have_css("opacity", "1")
            expect(remove).to_have_css("place-items", "center")
            expect(remove).to_have_css("-webkit-tap-highlight-color", "rgba(0, 0, 0, 0)")
            remove.tap()
        else:
            question.hover()
            expect(remove).to_have_css("opacity", "1")
            remove.click()
        expect(dialog.get_by_role("button", name="Cancel")).to_be_focused()
        expect(dialog.locator(".file-warning")).to_have_text(warning)
        expect(dialog.locator(".unsaved-warning")).to_be_visible(visible=unsaved)

    def confirm():
        dialog.get_by_role("button", name="Delete", exact=True).click()
        expect(dialog).to_be_hidden()

    def attach(name):
        with page.expect_file_chooser() as picker:
            page.locator("#add-files").click()
        picker.value.set_files({"name": name, "mimeType": "application/pdf", "buffer": b"pdf"})

    send("First")
    assert not errors, (errors, page.locator("#chat-status").text_content())
    expect(users).to_have_text(["First"])
    if not dev:
        expect(remove).to_have_count(0)
        page.close()
        return
    if touch:
        page.evaluate("window.showOpenFilePicker = undefined")
    attach("report.pdf")
    send("Again")
    expect(users).to_have_text(["First", "Again"])
    expect(remove).to_have_css("opacity", "1")
    if touch:
        copy = page.locator(".assistant .message-copy").last
        for button in (copy, inspect.last, page.locator(".user .message-copy").last):
            expect(button).to_have_css("-webkit-tap-highlight-color", "rgba(0, 0, 0, 0)")
        text = page.locator(".assistant .message-text").last.bounding_box()
        icon = copy.locator("svg").first.bounding_box()
        assert abs(icon["x"] - text["x"]) <= 2
        assert 0 <= icon["y"] - text["y"] - text["height"] < 10
        assert inspect.last.bounding_box()["x"] - copy.bounding_box()["x"] == 32
        assert page.locator(".user .message-copy").last.bounding_box()["x"] - remove.bounding_box()["x"] == 32
        first = inspect.first.bounding_box()
        assert round(first["y"] + first["height"]) <= round(page.locator(".user").last.bounding_box()["y"])
    else:
        remove.focus()
        remove.press("Enter")
        expect(dialog).to_be_visible()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        inspect.last.click()
        page.locator('#inspector [value="prompt"]').click()
        expect(page.locator(".turn-prompt pre")).to_have_text("Rendered Again")
        page.locator("#inspector").get_by_role("button", name="Turn", exact=True).click()
        expect(page.locator(".turn-scroll")).to_contain_text("Loading turn")
    if screenshots:
        if not touch:
            page.locator(".user").last.hover()
        page.screenshot(path=screenshots / f"delete-{'touch' if touch else 'desktop'}.png")
    offer("This turn changed files.")
    if screenshots:
        page.screenshot(path=screenshots / f"confirm-{'touch' if touch else 'desktop'}.png")
    dialog.get_by_role("button", name="Cancel").click()
    assert not deletes
    offer("This turn changed files.")
    if not touch:
        refresh = []
        page.route("**/api/conversations/chat", lambda route: refresh.append(route), times=1)
    confirm()
    if not touch:
        expect(draft).to_have_value("Again")
        expect(page.locator("#inspector")).to_be_hidden()
        pending.pop().fulfill(json={"messages": []})
        expect(users).to_have_text(["First", "Again"])
        refresh.pop().fulfill(json={"id": "chat", "model": "qwen", "turns": history})
    expect(users).to_have_text(["First"])
    expect(draft).to_have_value("Again")
    expect(page.locator("#uploads [data-saved] bdi")).to_have_text("report.pdf")
    assert deletes == [6] and len(posts) == 2 and puts == [b"pdf"]
    if not touch:
        expect(page.locator("#inspector")).to_be_hidden()
        inspect.first.click()
        expect(page.locator("#inspector")).to_contain_text("Prompt 1")
        page.locator('#inspector [value="prompt"]').click()
        expect(page.locator(".turn-prompt pre")).to_have_text("Rendered First")
        expect(page.locator("#turn-number")).to_have_text("Turn 1")
    send("Again")
    expect(users).to_have_text(["First", "Again"])
    assert posts[-1]["request_id"] != posts[-2]["request_id"]
    assert posts[-1]["uploads"] == ["report.pdf"] and puts == [b"pdf"]
    draft.fill("Keep me")
    attach("pending.pdf")
    offer("This turn changed files.")
    history.append(dict(id=10, user="Other tab", assistant="", tool_activity=[], status="failed", files="unknown"))
    confirm()
    expect(users).to_have_text(["First", "Again", "Other tab"])
    expect(page.locator("#chat-status")).to_have_text("The chat changed.")
    assert deletes == [6, 9]
    offer("This turn may have changed files.")
    confirm()
    expect(users).to_have_text(["First", "Again"])
    offer("This turn changed files.")
    confirm()
    expect(users).to_have_text(["First"])
    expect(draft).to_have_value("Keep me")
    expect(page.locator("#uploads bdi")).to_have_text("pending.pdf")
    draft.fill("")
    offer("This turn changed files.")
    confirm()
    expect(users).to_have_count(0)
    expect(page.locator("#files-toggle")).to_be_visible()
    expect(draft).to_have_value("")
    expect(page.locator("#uploads bdi")).to_have_text("pending.pdf")
    expect(remove).to_have_count(0)
    page.locator("#uploads button").click()
    send("Recover")
    offer("This turn may have changed files.")
    confirm()
    expect(users).to_have_count(0)
    expect(draft).to_have_value("Recover")
    send("Elsewhere")
    expect(page.locator("#chat-status")).to_contain_text("deleted in another tab")
    expect(draft).to_have_value("")
    expect(users).to_have_count(0)
    send("Unsaved")
    expect(page.locator(".reply-notice")).to_contain_text("could not be saved")
    expect(remove).to_have_count(0)
    assert deletes == [6, 9, 10, 9, 3, 12] and puts == [b"pdf"]
    send("Keep this")
    send("Delete this")
    send("Unsaved")
    offer("This turn changed files.", unsaved=True)
    dialog.get_by_role("button", name="Cancel").click()
    expect(users).to_have_text(["Unsaved", "Keep this", "Delete this", "Unsaved"])
    expect(page.locator(".reply-notice")).to_have_count(2)
    offer("This turn changed files.", unsaved=True)
    page.route("**/api/conversations/chat", lambda route: route.fulfill(status=503), times=1)
    confirm()
    expect(page.locator("#chat-status")).to_contain_text("reload the page")
    expect(draft).to_have_value("Unsaved")
    assert [turn["user"] for turn in history] == ["Keep this"]
    page.reload()
    if touch:
        page.locator("#privacy-continue").click()
        page.locator("#sidebar-toggle").click()
    page.locator(".chat-history-open").click()
    expect(users).to_have_text(["Keep this"])
    offer("This turn changed files.")
    dialog.get_by_role("button", name="Cancel").click()
    assert not errors, errors
    assert not page.evaluate("window.cspViolations")
    page.close()


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8016/")
    parser.add_argument("--chromium")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with sync_playwright() as pw, pw.chromium.launch(executable_path=args.chromium, chromium_sandbox=True) as browser:
        exercise(browser, args.url, dev=False)
        for touch in (False, True):
            exercise(browser, args.url, touch=touch, screenshots=args.screenshots)
    print("PASS Delete last turn on desktop and public touch, disabled outside dev")
