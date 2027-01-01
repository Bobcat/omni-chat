"""Opt-in Chromium checks for the Saved Turn inspector, using synthetic replies."""

from argparse import ArgumentParser
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from composer_actions import RECORD_CSP_VIOLATIONS


PROMPT = "Hoeveel rijen heeft het bestand?"
ANSWER = "Het bestand bevat 1.000 rijen."
CODE = "python3 <<'PY'\nimport csv\nwith open('/input/café.csv') as f:\n    print(sum(1 for row in csv.reader(f)) - 1)\nPY"
HOSTILE = '<img src="https://invalid.example/x" onerror="alert(1)">'
SAVED = {
    "model": "qwen", "thinking": "low", "mode": "none", "created_at": "2026-12-25T14:32:18+01:00",
    "uploads": ["café.csv"], "status": "completed", "reasoning_truncated": True,
    "messages": [
        {"role": "user", "content": PROMPT},
        {"role": "assistant", "content": "", "tool_calls": [
            {"type": "function", "id": "c1", "function": {"name": "bash", "arguments": json.dumps({"command": CODE})}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"stdout": "1000\n", "stderr": "", "exit_code": 0})},
        {"role": "assistant", "content": ANSWER},
    ],
    "rounds": [
        {"number": 1, "assistant_message": 1, "status": "completed", "finish_reason": "tool_calls",
         "metrics": {"engine_prompt_tokens": 721, "engine_cached_prompt_tokens": 0, "engine_output_tokens": 47,
                     "pool_total_wall_ms": 612.5, "gpu_time_to_first_token_ms": 35},
         "reasoning": {"original_bytes": 17, "head": "één", "tail": "ok"},
         "tools": [{"call_id": "c1", "name": "bash", "outcome": "succeeded", "truncated": False,
                    "files": "unchanged", "wait_ms": 0, "run_ms": 84}]},
        {"number": 2, "assistant_message": 3, "status": "completed", "finish_reason": "stop",
         "metrics": {"engine_prompt_tokens": 934, "engine_cached_prompt_tokens": 710, "engine_output_tokens": 15},
         "reasoning": {"original_bytes": len(HOSTILE), "head": HOSTILE, "tail": ""}},
    ],
}
FAILED = {
    **SAVED, "status": "failed", "error_code": "timeout", "uploads": [], "reasoning_truncated": False,
    "mode": "auto", "placeholder_from": 1, "full_from": 1, "transcript_access": False,
    "messages": [{"role": "user", "content": "Try again"}],
    "rounds": [{"number": 1, "status": "timeout", "transcript": {"state": "off"}, "selection_error": "selector_unavailable",
                "reasoning": {"original_bytes": 3, "head": "Try", "tail": ""}}],
}
HISTORY = [
    dict(id=19, user=PROMPT, uploads=SAVED["uploads"], assistant=ANSWER, tool_activity=[], status="completed"),
    dict(id=23, user="Try again", assistant="", tool_activity=[], status="failed", error_code="timeout"),
]


def check_fetch(browser, url):
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    link = {"number": 2, "url": "https://example.org/page", "title": "Original"}
    activity = [{"name": "web_fetch", "id": "d", "status": "completed", "sources": [link]}]
    saved = {**SAVED, "messages": [{"role": "user", "content": "Read"}], "rounds": []}
    for key, name, extra in [
        ("s", "web_search", {"query": "TI-57 lang:en"}),
        ("d", "web_fetch", {"fetch": {"user_turn": 1, "fetch_id": "a" * 32}}),
        ("f", "web_fetch", {"fetch": {"source": 1, "search_call_id": "s", "fetch_id": "b" * 32,
                                      "hops": [{"scheme": "https", "host": "site.test", "status": 200}]}}),
    ]:
        saved["rounds"].append({"number": len(saved["rounds"]) + 1, "status": "completed",
                                "assistant_message": len(saved["messages"]),
                                "tools": [{"call_id": key, "name": name, "outcome": "succeeded", **extra}]})
        saved["messages"].append({"role": "assistant", "tool_calls": [
            {"id": key, "function": {"name": name, "arguments": "{}"}}]})
    page.route("**/api/models", lambda r: r.fulfill(json={
        "models": ["local"], "default_model": "local", "model_controls": {}, "model_display": {},
    }))
    page.route("**/api/conversations", lambda r: r.fulfill(json=[{"id": "chat", "title": "Reader"}]))
    page.route("**/api/conversations/chat", lambda r: r.fulfill(json={
        "id": "chat", "model": "local", "turns": [{**HISTORY[0], "assistant": "Article [2]", "tool_activity": activity}],
    }))
    page.route("**/chat/turns/19", lambda r: r.fulfill(json=saved))
    page.goto(url + "?dev")
    page.get_by_role("button", name="Reader", exact=True).click()
    assert not errors, errors
    expect(page.locator("a[data-citation]")).to_have_attribute("href", link["url"])
    page.get_by_role("button", name="Inspect", exact=True).click()
    panel = page.locator("#inspector")
    for text in ("User message · Turn 1", "Web search · Source 1 · TI-57 lang:en", "b" * 32, "https://site.test"):
        expect(panel).to_contain_text(text)
    assert not errors, errors
    page.close()


def check_voice(browser, url):
    page = browser.new_page(permissions=["microphone"])
    sockets = []

    def connect(socket):
        sockets.append(socket)
        socket.send('{"type":"voice_ready"}')

    page.route_web_socket("**/voice?*", connect)
    page.route("**/api/models", lambda r: r.fulfill(json={
        "default_model": "local", "models": ["local"], "model_controls": {}, "model_display": {},
    }))
    page.route("**/api/conversations", lambda r: r.fulfill(
        json={"id": "test", "model": "local"} if r.request.method == "POST" else [],
    ))
    page.route("**/voice/cookie", lambda r: r.fulfill(status=204))
    outputs = []
    page.route("**/test/files", lambda r: r.fulfill(json={"input": [], "output": outputs}))
    page.route("**/test/turns/42", lambda r: r.fulfill(json={
        "model": "local", "mode": "none", "created_at": SAVED["created_at"], "uploads": [],
        "status": "interrupted", "reasoning_truncated": False,
        "messages": [{"role": "user", "content": "Spoken question"}, {"role": "assistant", "content": "Played."}],
        "rounds": [{"number": 1, "assistant_message": 1, "status": "completed"}],
    }))
    page.goto(url + "?dev")
    page.evaluate("document.body.dataset.files = '1'")
    page.locator("#composer-action").click()
    expect(page.locator("#chat-status")).to_have_text("Listening…")
    page.locator("#files-toggle").click()
    expect(page.locator("#chat-files")).to_contain_text("No files")
    socket = sockets[0]
    socket.send(json.dumps({"type": "spoken_turn", "response_id": "empty", "text": "Stop", "audio": True}))
    socket.send(json.dumps({"type": "delta", "text": "Never played."}))
    socket.send(json.dumps({"type": "done"}))
    expect(page.locator(".assistant .message-text")).to_have_text("Never played.")
    socket.send(json.dumps({"type": "playback_committed", "response_id": "empty", "turn": {
        "id": None, "status": "interrupted", "assistant": "", "tool_activity": [],
    }}))
    expect(page.locator(".assistant")).to_have_count(0)
    socket.send(json.dumps({"type": "spoken_turn", "response_id": "voice", "text": "Spoken question", "audio": True}))
    socket.send(json.dumps({"type": "delta", "text": "Played. Not heard."}))
    outputs.append({"path": "voice.txt", "size": 123})
    socket.send(json.dumps({"type": "done"}))
    expect(page.locator("#chat-files bdi")).to_have_text("voice.txt")
    expect(page.locator(".assistant .message-text")).to_have_text("Played. Not heard.")
    inspect = page.get_by_role("button", name="Inspect", exact=True)
    expect(inspect).to_have_count(0)
    socket.send(json.dumps({"type": "playback_committed", "response_id": "voice", "turn": {
        "id": 42, "status": "interrupted", "assistant": "Played.", "tool_activity": [],
    }}))
    inspect.click()
    expect(page.locator("#inspector")).to_contain_text("Played.")
    expect(page.locator("#inspector")).to_contain_text("Thinking · Default")
    expect(page.locator("#inspector")).not_to_contain_text("Not heard.")
    page.close()


def check_long_turn(page, panel, screenshots):
    long_code = "# " + "x" * 3000
    call = {"id": "c1", "type": "function",
            "function": {"name": "bash", "arguments": json.dumps({"command": long_code})}}
    tool = {"name": "bash", "call_id": "c1"}
    output = {"stdout": "1000\n2000\n", "stderr": "warning\nline 2", "exit_code": 0, "truncated": True}
    record = {
        **SAVED, "status": "failed", "error_code": "model_error", "reasoning_truncated": False,
        "messages": [SAVED["messages"][0], {"role": "assistant", "content": "", "tool_calls": [call]},
                     {"role": "tool", "tool_call_id": "c1", "content": json.dumps(output)},
                     {"role": "assistant", "content": "", "tool_calls": [call]}],
        "rounds": [
            {"number": 1, "assistant_message": 1, "status": "completed",
             "tools": [{**tool, "outcome": "succeeded", "truncated": True}]},
            {"number": 2, "assistant_message": 3, "status": "failed", "tools": [tool]},
        ],
    }
    page.route("**/chat/turns/19", lambda route: route.fulfill(json=record))
    page.evaluate("""() => {
        document.documentElement.dataset.theme = 'dark';
        document.documentElement.dataset.palette = 'cool';
    }""")
    page.set_viewport_size({"width": 1060, "height": 650})
    page.get_by_role("button", name="Inspect", exact=True).first.press("Enter")
    rows = panel.locator(".turn-tool")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("output shortened")
    expect(rows.last).to_contain_text("No result recorded")
    expect(rows.last).not_to_contain_text("1000")
    rows.first.locator("summary").first.click()
    rows.first.locator("details summary").click()
    result = rows.first.locator("details pre").text_content()
    assert result.startswith("1000\n2000\n") and "stderr\nwarning\nline 2" in result
    assert json.loads(result[result.index("{"):]) == {"exit_code": 0, "truncated": True}
    scroll = panel.locator(".turn-scroll")
    assert scroll.evaluate("el => el.scrollWidth <= el.clientWidth && el.scrollHeight > el.clientHeight")
    before = page.locator(".chat-log").evaluate("el => el.scrollTop")
    scroll.evaluate("el => el.scrollTop = el.scrollHeight")
    assert before == page.locator(".chat-log").evaluate("el => el.scrollTop")
    rows.first.locator("summary").first.click()
    if screenshots:
        page.screenshot(path=screenshots / "cool-dark.png")


def exercise(browser, url, *, public=False, dev=True, screenshots=None):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, permissions=["clipboard-read", "clipboard-write"])
    errors, requests, pending = [], [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script(RECORD_CSP_VIOLATIONS)
    target = url + ("?dev" if dev else "")
    if public:
        def public_shell(route):
            shell = route.fetch()
            route.fulfill(response=shell, body=shell.text().replace('data-public-chat="0"', 'data-public-chat="1"'))
        page.route(target, public_shell)

    def serve(route):
        path = urlsplit(route.request.url).path
        if path == "/api/models":
            return route.fulfill(json={"models": ["qwen"], "default_model": "qwen",
                                       "model_controls": {"qwen": {"thinking_modes": [], "reasoning_efforts": []}},
                                       "model_display": {"qwen": {"display_name": "Qwen 3.8 27B"}}})
        if path == "/api/conversations":
            return route.fulfill(json=[{"id": "chat", "title": "Row count"}])
        if path == "/api/conversations/chat":
            return route.fulfill(json={"id": "chat", "model": "qwen", "turns": HISTORY})
        if path.startswith("/api/conversations/chat/turns/"):
            requests.append(path.split("/")[-1])
            if len(requests) == 3:
                pending.append(route)
                return
            if len(requests) == 5:
                return route.fulfill(status=404, json={"detail": "Chat not found."})
            record = SAVED if requests[-1] == "19" else FAILED
            return route.fulfill(content_type="application/json", body=json.dumps(record, ensure_ascii=False, indent=1))
        errors.append(path)
        route.abort()

    page.route("**/api/**", serve)
    page.goto(target)
    if public:
        page.locator("#privacy-continue").click()
    page.get_by_role("button", name="Row count", exact=True).click()
    expect(page.locator(".assistant")).to_have_count(2)
    expect(page.locator(".user .sent-files bdi")).to_have_text("café.csv")
    inspect = page.get_by_role("button", name="Inspect", exact=True)
    assert not requests
    if not dev:
        expect(inspect).to_have_count(0)
        page.close()
        return
    panel = page.locator("#inspector")
    draft = page.locator("#message")
    draft.fill("Keep my draft")
    first = page.locator(".assistant").first
    page.mouse.move(2, 2)
    expect(inspect.first).to_have_css("opacity", "0")
    expect(first.locator(".message-copy")).to_have_css("opacity", "0")
    expect(inspect.last).to_have_css("opacity", "1")
    first.hover()
    expect(inspect.first).to_have_css("opacity", "1")
    expect(first.locator(".message-copy")).to_have_css("opacity", "1")
    inspect.first.click()
    expect(panel.get_by_role("button", name="Close Inspector")).to_be_focused()
    expect(panel).to_contain_text("café.csv")
    expect(panel.locator(".turn-transcript")).to_have_text(["chat.json access · Unknown"] * 2)
    expect(panel).to_contain_text("Cached 0")
    expect(panel).to_contain_text("10 bytes omitted")
    expect(panel.locator("img, script, a:not([download])")).to_have_count(0)
    expect(panel.get_by_text(HOSTILE, exact=True)).to_have_count(1)
    expect(panel).to_contain_text("Trace unavailable")
    expect(panel.get_by_role("button", name="Request", exact=True)).to_be_disabled()
    expect(panel.get_by_role("button", name="Prompt", exact=True)).to_be_disabled()
    expect(panel.locator(".turn-tool pre").first).to_have_text(CODE)
    panel.locator(".turn-tool > summary").click()
    panel.get_by_text("Tool result", exact=True).click()
    expect(panel.locator(".turn-tool details pre")).to_have_text('1000 { "exit_code": 0 }')
    expect(panel).to_contain_text("Wait 0 ms")
    expect(panel).to_contain_text(ANSWER)
    if screenshots:
        page.mouse.move(1, 1)
        page.screenshot(path=screenshots / ("public.png" if public else "local.png"))
    raw = panel.get_by_role("button", name="Raw JSON")
    raw.click()
    expected = json.dumps(SAVED, ensure_ascii=False, indent=1)
    assert panel.locator(".turn-scroll > pre").text_content() == expected
    panel.get_by_role("button", name="Copy JSON").click()
    expect(panel.get_by_text("Copied", exact=True)).to_be_visible()
    assert page.evaluate("navigator.clipboard.readText()") == expected
    with page.expect_download() as download:
        panel.get_by_role("link", name="Download JSON").click()
    assert download.value.suggested_filename == "turn.json"
    assert download.value.path().read_bytes() == expected.encode()
    raw.click()
    model = page.locator("#chat-model")
    model.click()
    expect(page.get_by_role("dialog", name="Select a model")).to_be_visible()
    page.keyboard.press("Escape")
    expect(model).to_be_focused()
    options = page.get_by_role("button", name="Options for Row count")
    options.click()
    expect(page.locator("#chat-options")).to_be_visible()
    page.keyboard.press("Escape")
    expect(options).to_be_focused()
    expect(panel).to_be_visible()
    draft.dispatch_event("keydown", {"key": "Escape", "isComposing": True, "bubbles": True})
    expect(panel).to_be_visible()
    page.locator("#open-settings").click()
    expect(panel).to_be_hidden()
    page.keyboard.press("Escape")
    page.go_back()
    expect(panel.locator(".turn-tool details pre")).to_be_visible()
    assert requests == ["19"]
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    expect(inspect.first).to_be_focused()
    expect(inspect.first).to_have_css("opacity", "1")
    expect(draft).to_have_value("Keep my draft")
    inspect.last.click()
    expect(panel).to_contain_text("timeout")
    expect(panel.locator(".turn-transcript")).to_have_text("chat.json access · Off")
    expect(panel).to_contain_text("History selection failed · selector unavailable")
    expect(panel).not_to_contain_text(ANSWER)
    first.hover()
    inspect.first.click()
    expect(panel).to_contain_text("Loading turn")
    inspect.last.click()
    expect(panel).to_contain_text("timeout")
    pending.pop().fulfill(json=SAVED)
    expect(panel).not_to_contain_text(ANSWER)
    first.hover()
    inspect.first.click()
    expect(panel).to_contain_text("no longer available")
    expect(panel.locator("footer")).to_be_hidden()
    first.hover()
    inspect.first.click()
    expect(panel).to_contain_text(ANSWER)
    page.set_viewport_size({"width": 390, "height": 820})
    expect(page.locator("#inspector:modal")).to_be_visible()
    expect(panel).to_contain_text(ANSWER)
    panel.get_by_role("button", name="Close Inspector").click()
    expect(inspect.first).to_be_focused()
    first.hover()
    inspect.first.click()
    expect(panel).to_contain_text(ANSWER)
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(page.locator("#inspector:not(:modal)")).to_be_visible()
    # Finish expanding the sidebar before the next resize can move focus to the modal.
    page.locator("#sidebar").evaluate("el => Promise.all(el.getAnimations().map(a => a.finished))")
    expect(draft).to_have_value("Keep my draft")
    check_long_turn(page, panel, screenshots)
    page.locator("#new-chat").click()
    expect(panel).to_be_hidden()
    expect(panel.locator(".turn-scroll")).to_be_empty()
    assert not errors, errors
    assert not page.evaluate("window.cspViolations")
    page.close()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8016/")
    parser.add_argument("--chromium")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(dir=Path.cwd()) as downloads, sync_playwright() as pw:
        with pw.chromium.launch(executable_path=args.chromium, chromium_sandbox=True, downloads_path=downloads, args=[
            "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
        ]) as browser:
            check_fetch(browser, args.url)
            print("PASS restored fetch citations and Inspector provenance")
            check_voice(browser, args.url)
            print("PASS committed voice playback")
            for public in (False, True):
                exercise(browser, args.url, public=public, dev=False)
                exercise(browser, args.url, public=public, screenshots=args.screenshots)
                print("PASS", "public" if public else "local", "saved turn, export, stale fetch, focus and narrow screen")
