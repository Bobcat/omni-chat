"""Inspector tests with synthetic exchanges and a disposable chat."""

from argparse import ArgumentParser
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from composer_actions import RECORD_CSP_VIOLATIONS
from saved_turn import CODE, HOSTILE, SAVED


CALL = SAVED["messages"][1]["tool_calls"][0]
TOOLS = [{"type": "function", "function": {"name": name, "description": HOSTILE}}
         for name in ("web_search", "bash")]
AVAILABLE = {"state": "available", "bytes": 184320}
CLOSED = {"state": "no_eligible_tools"}
QUESTION = "Calculate."
FIRST_PROMPT = "First\n" + ("x" * 130 + "\n") * 40
PROMPT = f"  <|system|> café ☃\n\t<|user|> {HOSTILE}\n<|tool|> hello\nworld\n" + ("é" * 130 + "\n") * 40
HISTORY = [
    {"role": "user", "content": "Earlier question"},
    SAVED["messages"][1], SAVED["messages"][2], SAVED["messages"][3],
]
BASE = [*HISTORY, {"role": "system", "content": "Time"}, {"role": "user", "content": QUESTION}]
MORE = [
    {**SAVED["messages"][1], "reasoning_content": "Returned reasoning"},
    {"role": "tool", "tool_call_id": "c1", "content": '{"stdout":"hello\\nworld"}'},
]
STORED = {**SAVED, "mode": "auto", "placeholder_from": 3, "full_from": 3, "transcript_access": True,
          "selection": {"positions": [0, 2], "shortened_before": 1}, "rounds": [
    {**SAVED["rounds"][0], "transcript": AVAILABLE},
    *[{**SAVED["rounds"][1], "number": i, "transcript": CLOSED,
       "image": {"call_id": "c1", "token_bound": 576}} for i in range(2, 6)],
]}
STORED["rounds"][1].update(finish_reason="length", discarded_tool="bash")


def exchange(n, messages, *, reuse=0):
    request = {"model": "qwen", "instructions": f"Prompt {n}", "messages": messages}
    reply = {"output_text": f"Output {n}", "reasoning_text": HOSTILE, "finish_reason": "stop",
             "metrics": {"engine_prompt_tokens": 72, "engine_cached_prompt_tokens": 0}}
    if n == 1:
        request["tools"] = TOOLS
        reply.update(tool_calls=[CALL], finish_reason="tool_calls")
    elif n == 2:
        reply.update(finish_reason="length", discarded_tool="bash")
    return {"type": "pool_trace", "round": n, **({"reuse": reuse} if reuse else {}), "exchange": {
        "round": n, "request": request, "response": reply,
        "metadata": {"mode": "auto", "history_messages": len(HISTORY), "state": "completed",
                     "transcript_access": True, "transcript": AVAILABLE if n == 1 else CLOSED},
    }}


def check_budget(page):
    states = page.evaluate("""async () => {
        const path = performance.getEntriesByType('resource').find(e => e.name.endsWith('/pool-trace.js')).name;
        const {poolTraces} = await import(path);
        const traces = poolTraces();
        const text = 'é'.repeat(850000);
        const send = (id, round, reuse) => traces.record(id, {
            round, reuse, exchange: {round, request: {messages: [{role: 'user', content: text}]}}
        }, 1);
        for (let id = 1; id <= 11; ++id) send(id, 1);
        const kept = [1, 2, 3, 4, 11].map(id => Boolean(traces.get(id)));
        traces.clear();
        const cleared = traces.get(1) === undefined;
        send(12, 1);
        send(12, 2, 2);
        send(12, 3, 1);
        send(12, 4);
        return [kept, cleared, traces.get(12).map(e => Boolean(e.request))];
    }""")
    assert states == [[True, False, False, True, True], True, [True, False, False, True]], states


def check_prompt_eviction(page):
    states = page.evaluate("""async () => {
        const path = performance.getEntriesByType('resource').find(e => e.name.endsWith('/inspector.js')).name;
        const {mountInspector} = await import(path);
        const root = document.createElement('div');
        const panel = document.querySelector('#inspector').cloneNode(true);
        root.append(panel);
        const inspector = mountInspector(root, {
            display: () => ({}), onInspect: turn => inspector.open(turn), showPane: pane => pane.show(),
            copyButton(label) {
                const button = document.createElement('button');
                button.textContent = label;
                return button;
            },
        });
        const send = (size, prompt) => {
            const message = document.createElement('div');
            root.append(message);
            inspector.record(message, {round: 1, exchange: {
                round: 1, request: {model: 'local', messages: [], instructions: 'x'.repeat(size)},
                response: {output_text: 'ok'}, metadata: {state: 'completed', mode: 'none'},
                prompt_text: prompt,
            }});
            inspector.add(message, 'test');
            return message.querySelector('button');
        };
        const first = send(1, 'é'.repeat(500000));
        first.click();
        panel.querySelector('[value=prompt]').click();
        const link = panel.querySelector('footer a');
        link.onclick();
        const before = [link.protocol, panel.querySelector('.turn-prompt pre').textContent.length];
        const other = send(2000000);
        for (let i = 0; i < 6; i++) send(2000000);
        send(2000000);
        const removed = [link.getAttribute('href'), panel.querySelector('.turn-scroll').textContent,
                         panel.querySelector('footer').textContent];
        const last = send(1, 'é'.repeat(500000));
        const kept = [first, other, last].map(button => {
            button.click();
            panel.querySelector('[value=response]').click();
            return panel.querySelector('.turn-scroll').textContent.includes('ok');
        });
        return [before, removed, kept];
    }""")
    before, (href, view, actions), kept = states
    assert before == ["blob:", 500000] and href == "#"
    assert "Rendered prompt unavailable" in view and "Copy prompt" not in actions
    assert kept == [True, True, True]


def exercise(browser, url, public, screenshots):
    page = browser.new_page(viewport={"width": 1290, "height": 790}, permissions=["clipboard-read", "clipboard-write"])
    page.set_default_timeout(6000)
    errors, requests, turn_reads = [], [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script(RECORD_CSP_VIOLATIONS)
    target = url + "?dev"
    if public:
        def public_shell(route):
            shell = route.fetch()
            route.fulfill(response=shell, body=shell.text().replace('data-public-chat="0"', 'data-public-chat="1"'))
        page.route(target, public_shell)

    def serve(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == "/api/models":
            return route.fulfill(json={"models": ["qwen"], "default_model": "qwen", "model_controls": {},
                                       "model_display": {"qwen": {"display_name": "Qwen 3.8 27B"}}})
        if path == "/api/conversations":
            return route.fulfill(json={"id": "test", "model": "qwen"} if req.method == "POST" else [])
        if path.endswith("/turns/19"):
            turn_reads.append(path)
            return route.fulfill(json=STORED)
        if path.endswith("/turns/21"):
            return route.fulfill(json={**SAVED, "mode": "auto", "placeholder_from": 0, "full_from": 0,
                                           "transcript_access": True, "status": "interrupted", "rounds": [
                {"number": 1, "status": "interrupted", "assistant_message": 1, "transcript": {"state": "nothing_omitted"}}
            ], "messages": [{"role": "user", "content": QUESTION}, {"role": "assistant", "content": "Partial"}]})
        if path.endswith("/status"):
            assert requests[-1][1] in path
            if len(requests) == 4:
                return route.fulfill(json={"state": "saved", "turns": [{
                    "id": 21, "request_id": requests[-1][1], "assistant": "Partial",
                    "status": "interrupted", "tool_activity": [],
                }]})
            return route.fulfill(json={"state": "stopped", "turns": []})
        if path.endswith("/messages"):
            requests.append((urlsplit(req.url).query, req.post_data_json["request_id"]))
            stream = []
            if len(requests) == 1:
                for n, capture in enumerate((exchange(1, BASE), exchange(2, MORE, reuse=len(BASE)),
                                             None, exchange(4, MORE, reuse=len(BASE + MORE)),
                                             exchange(5, BASE + MORE)), 1):
                    stream.append({"type": "model_round", "round": n})
                    if capture:
                        if n > 1:
                            capture["exchange"]["metadata"]["image"] = STORED["rounds"][n - 1]["image"]
                        if n in (1, 2):
                            capture["exchange"]["prompt_text"] = PROMPT if n == 2 else FIRST_PROMPT
                        stream.append(capture)
                stream += [{"type": "delta", "text": "Result."}, {"type": "done", "turn_id": 19}]
            elif len(requests) == 2:
                capture = exchange(1, BASE)
                capture["exchange"]["request"]["instructions"] = "Second reply"
                capture["exchange"]["metadata"].update(state="prepared", error_code="model_error")
                capture["exchange"]["metadata"]["transcript"] = {"state": "too_large"}
                del capture["exchange"]["response"]
                stream += [capture, {"type": "error", "unsaved": True, "message": "Save failed"}]
            elif len(requests) == 3:
                stream += [exchange(1, BASE), {"type": "model_round", "round": 2}]
            elif len(requests) == 4:
                stream += [{"type": "model_round", "round": 1}, {"type": "delta", "text": "Partial"}]
            elif len(requests) == 5:
                stream = [{"type": "done", "turn_id": 20, "tool_truncated": True}]
            else:
                stream = [{"type": "delta", "text": "OK."}, {"type": "done", "turn_id": 20}]
            return route.fulfill(content_type="application/x-ndjson", body="".join(json.dumps(e) + "\n" for e in stream))
        errors.append(path)
        route.abort()

    page.route("**/api/**", serve)
    page.goto(target)
    if public:
        page.locator("#privacy-continue").click()
    else:
        check_budget(page)
        check_prompt_eviction(page)
    panel = page.locator("#inspector")
    inspect = page.locator(".inspect-turn")
    btn = lambda label: panel.get_by_role("button", name=label, exact=True)

    def send():
        page.locator("#message").fill(QUESTION)
        page.locator("#composer-action").click()
        expect(page.locator("#message")).to_be_editable()

    send()
    page.locator(".assistant").first.hover()
    inspect.first.click()
    expect(btn("Request")).to_have_attribute("aria-pressed", "true")
    expect(btn("Previous round")).to_be_disabled()
    expect(panel).to_contain_text("Thinking · Default")
    expect(panel).to_contain_text("Cached 0 · Output Unknown")
    expect(panel.locator(".turn-context")).to_have_text("Context · system")
    expect(panel.get_by_text("Earlier question", exact=True)).to_be_hidden()
    available = "chat.json access · On · Available · " + page.evaluate("(184320).toLocaleString()") + " bytes"
    closed = "chat.json access · On · Unavailable · no eligible tools"
    expect(panel).to_contain_text(available)
    for title in ("System prompt", "Tools (2)"):
        panel.get_by_text(title, exact=True).click()
    expect(panel.locator("pre").filter(has_text="invalid.example")).to_be_visible()
    btn("Next round").click()
    expect(panel.get_by_text("Prompt 2", exact=True)).to_be_visible()
    expect(panel).to_contain_text("Image · c1 · up to 576 tokens")
    expect(panel).to_contain_text(closed)
    expect(panel.get_by_text("Tools (0)", exact=True)).to_be_visible()
    expect(panel.get_by_text("[]", exact=True)).to_be_visible()
    if screenshots:
        page.screenshot(path=screenshots / "tools-closed.png")
    expect(panel.locator(".turn-body > section .turn-reasoning pre")).to_have_text("Returned reasoning")
    expect(panel.locator(".turn-body > section .turn-tool pre").first).to_have_text(CODE)
    panel.get_by_text("Earlier turns (1)", exact=True).click()
    results = panel.get_by_text("Tool · c1", exact=True)
    expect(results).to_have_count(2)
    for result in results.all():
        result.click()
    assert [pre.text_content() for pre in panel.locator("section > .turn-tool:first-child pre").all()] == [
        '1000\n\n\n{\n  "exit_code": 0\n}', "hello\nworld",
    ]
    btn("Raw JSON").click()
    raw = panel.locator(".turn-scroll > pre").text_content()
    assert json.loads(raw)["messages"] == BASE + MORE
    assert "transcript" not in json.loads(raw)
    btn("Copy JSON").click()
    expect(panel.get_by_text("Copied", exact=True)).to_be_visible()
    assert page.evaluate("navigator.clipboard.readText()") == raw
    download = panel.get_by_role("link", name="Download trace.json")
    right = download.bounding_box()["x"]
    btn("Prompt").click()
    expect(panel).to_contain_text("Rendered prompt · vLLM")
    expect(panel).to_contain_text(closed)
    expect(panel).to_contain_text("Cached 0 · Output Unknown")
    expect(panel.locator("footer small")).to_have_count(0)
    assert download.bounding_box()["x"] == right
    expect(panel.locator("img, script")).to_have_count(0)
    expect(btn("Raw JSON")).to_be_hidden()
    expect(btn("Copy JSON")).to_be_hidden()
    rendered = panel.locator(".turn-prompt pre")
    assert rendered.text_content() == PROMPT
    expect(rendered).to_have_css("white-space", "pre-wrap")
    scroll = panel.locator(".turn-scroll")
    assert scroll.evaluate("el => el.scrollWidth === el.clientWidth")
    if screenshots:
        page.screenshot(path=screenshots / "rendered.png")
    panel.get_by_label("Wrap lines").uncheck()
    expect(rendered).to_have_css("white-space", "pre")
    assert scroll.evaluate("el => el.scrollHeight > el.clientHeight && el.scrollWidth > el.clientWidth")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    btn("Copy prompt").click()
    expect(panel.get_by_text("Copied", exact=True)).to_be_visible()
    assert page.evaluate("navigator.clipboard.readText()") == PROMPT
    btn("Previous round").click()
    assert rendered.text_content() == FIRST_PROMPT
    scroll.evaluate("el => el.scrollTo(400, 120)")
    assert scroll.evaluate("el => el.scrollLeft > 0 && el.scrollTop > 0")
    btn("Next round").click()
    assert scroll.evaluate("el => el.scrollLeft === 0 && el.scrollTop === 0")
    expect(rendered).to_have_css("white-space", "pre")
    btn("Next round").click()
    expect(panel).to_contain_text("Rendered prompt unavailable for this round")
    expect(btn("Copy prompt")).to_be_hidden()
    btn("Previous round").click()
    btn("Response").click()
    expect(panel).to_contain_text(closed)
    expect(panel).to_contain_text("bash discarded before execution")
    for _ in range(2):
        btn("Next round").click()
        expect(panel).to_contain_text("Trace gap")
        expect(btn("Raw JSON")).to_be_disabled()
    btn("Next round").click()
    expect(btn("Next round")).to_be_disabled()
    expect(panel).to_contain_text("Output 5")
    expect(panel.locator("img, script")).to_have_count(0)
    btn("Raw JSON").click()
    assert json.loads(panel.locator(".turn-scroll > pre").text_content()) == exchange(5, [])["exchange"]["response"]
    with page.expect_download() as downloaded:
        panel.get_by_role("link", name="Download trace.json").click()
    assert downloaded.value.suggested_filename == "trace.json"
    records = json.loads(downloaded.value.path().read_bytes())["exchanges"]
    assert records[1]["request"]["messages"] == BASE + MORE
    assert records[0]["metadata"]["transcript"] == AVAILABLE
    assert records[1]["metadata"]["transcript"] == CLOSED
    assert records[1]["metadata"]["image"] == {"call_id": "c1", "token_bound": 576}
    assert [r.get("prompt_text") for r in records] == [FIRST_PROMPT, PROMPT, None, None, None]
    assert downloaded.value.path().read_bytes().count(b'"prompt_text"') == 2
    assert [r["metadata"]["state"] for r in records] == ["completed", "completed", "gap", "gap", "completed"]
    assert not turn_reads
    btn("Turn").click()
    expect(panel.locator("[data-round='5']")).to_be_in_viewport()
    expect(panel).to_contain_text("Auto (compaction)")
    expect(panel).to_contain_text("History cut at turns[3]")
    expect(panel).to_contain_text("Kept turns[0, 2]")
    expect(panel).to_contain_text("Full from turns[3]")
    expect(panel.locator("[data-round='1']")).to_contain_text(available)
    expect(panel.locator("[data-round='2']")).to_contain_text("bash discarded before execution")
    expect(panel.locator("[data-round='5']")).to_contain_text(closed)
    expect(panel.locator("[data-round='5']")).to_contain_text("Image · c1 · up to 576 tokens")
    btn("Response").click()
    expect(panel).to_contain_text("Round 5/5")
    expect(panel).to_contain_text("Output 5")
    btn("Request").click()
    expect(panel.get_by_text("Prompt 5", exact=True)).to_be_visible()
    send()
    expect(inspect).to_have_count(2)
    expect(panel).to_contain_text("Round 5/5")
    inspect.last.click()
    expect(panel).to_contain_text("Not saved")
    expect(btn("Turn")).to_be_disabled()
    expect(panel).to_contain_text("Second reply")
    expect(panel.locator(".turn-rounds")).to_be_hidden()
    expect(panel).to_contain_text("chat.json access · On · Unavailable · over 8 MiB")
    btn("Prompt").click()
    expect(panel).to_contain_text("Rendered prompt unavailable for this round")
    btn("Response").click()
    expect(panel).to_contain_text("No model output received")
    expect(btn("Raw JSON")).to_be_disabled()
    page.locator(".assistant").first.hover()
    inspect.first.click()
    expect(panel).to_contain_text("Prompt 1")
    assert len(turn_reads) == 1
    assert not page.evaluate("window.cspViolations")
    page.set_viewport_size({"width": 1050, "height": 700})
    page.evaluate("""() => {
        document.documentElement.dataset.palette = 'cool';
        document.documentElement.dataset.theme = 'dark';
    }""")
    expect(panel).to_be_visible()
    assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert inspect.first.evaluate("el => el.offsetHeight < 28")
    if screenshots:
        page.screenshot(path=screenshots / "trace-dark.png")
    send()
    expect(inspect).to_have_count(3)
    inspect.last.click()
    expect(panel).to_contain_text("Not saved")
    expect(panel).to_contain_text("Round 1/2")
    btn("Next round").click()
    expect(panel).to_contain_text("Trace gap")
    send()
    expect(inspect).to_have_count(4)
    inspect.last.click()
    expect(btn("Turn")).to_have_attribute("aria-pressed", "true")
    expect(panel).to_contain_text("Partial")
    expect(panel).to_contain_text("On · Nothing omitted")
    expect(panel).to_contain_text("Full from turns[0]")
    expect(panel).not_to_contain_text("History cut at turns[")
    expect(panel).not_to_contain_text("Kept turns[")
    btn("Prompt").click()
    expect(panel).to_contain_text("Rendered prompt unavailable for this round")
    btn("Request").click()
    expect(panel).to_contain_text("Trace gap")
    page.set_viewport_size({"width": 390, "height": 760})
    expect(page.locator("#inspector:modal")).to_be_visible()
    expect(panel).to_contain_text("Trace gap")
    page.keyboard.press("Escape")
    expect(inspect.last).to_be_focused()
    send()
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(inspect).to_have_count(5)
    expect(page.locator(".assistant").last).to_contain_text("The last tool request did not run.")
    page.locator(".assistant").first.hover()
    inspect.first.click()
    expect(panel).to_contain_text("Prompt 1")
    page.locator("#new-chat").click()
    expect(panel).to_be_hidden()
    if public:
        page.route(url, public_shell)
    page.goto(url)
    if public:
        # The public disclosure may already have been accepted on this origin.
        if page.locator("#privacy-continue").is_visible():
            page.locator("#privacy-continue").click()
    send()
    assert [query for query, _ in requests] == ["dev"] * 5 + [""]
    assert len(set(key for _, key in requests)) == len(requests)
    assert not errors, errors
    assert not page.evaluate("window.cspViolations")
    page.close()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--chromium")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(dir=Path.cwd()) as downloads, sync_playwright() as pw:
        with pw.chromium.launch(executable_path=args.chromium, chromium_sandbox=True, downloads_path=downloads) as browser:
            for public in (False, True):
                exercise(browser, args.url, public, args.screenshots)
                print("PASS", "public" if public else "local", "request, prompt, response, gaps, recovery, export and sizing")
