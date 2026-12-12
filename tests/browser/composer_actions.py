"""Opt-in Chromium check with simulated streams and microphone input.

Run with Playwright installed: python tests/browser/composer_actions.py
"""

from argparse import ArgumentParser
import json

from playwright.sync_api import expect, sync_playwright


LOCAL_MARKDOWN = (
    "**Records** [1]\n\n- 23 rows\n- 17 columns\n\n"
    "[Details](https://example.invalid) ![Preview](https://example.invalid/chart.png)"
)


MOCK_MESSAGES = """
const searchActivity = [
  {type: 'tool_call', id: 'search-test', name: 'web_search', status: 'started', arguments: {query: 'Records'}},
  {type: 'tool_call', id: 'search-test', name: 'web_search', status: 'completed',
    sources: [{title: 'Records source', url: 'https://sources.example.invalid/records'}]},
];
const csvOutput = {id: 'csv-test', name: 'test.csv', format: 'csv', kind: 'output', origin_turn_id: 1};
const fetchFromApp = window.fetch;
window.fetch = (input, options) => {
  const path = new URL(input, location.href).pathname;
  if (path === '/api/models') {
    return Promise.resolve(Response.json({
      default_model: 'test-gemma',
      models: ['test-gemma', 'test-qwen', 'test-plain'],
      model_controls: {
        'test-gemma': {thinking_modes: ['default', 'enabled', 'disabled'], reasoning_efforts: []},
        'test-qwen': {thinking_modes: ['default'], reasoning_efforts: ['none', 'low', 'high', 'xhigh']},
        'test-plain': {thinking_modes: ['default'], reasoning_efforts: []},
      },
    }));
  }
  if (path === '/api/conversations') {
    return Promise.resolve(Response.json(options.method === 'POST'
      ? {id: 'composer-test'} : [{id: 'saved-copy', title: 'Saved copy'}, {id: 'saved-local', title: 'Saved local'}]));
  }
  if (path === '/api/conversations/saved-copy') {
    return Promise.resolve(Response.json({
      id: 'saved-copy', model: 'test-gemma',
      turns: [{id: 1, user: 'Saved prompt', assistant: 'Saved **reply**.', tool_activity: []}],
    }));
  }
  if (path === '/api/conversations/saved-local') {
    return Promise.resolve(Response.json({
      id: 'saved-local', model: 'test-gemma', private: true,
      turns: [{id: 1, user: 'Saved search and export', assistant: window.localMarkdown, tool_activity: searchActivity}],
      files: [csvOutput],
    }));
  }
  if (path === '/api/conversations/saved-local/messages') {
    const stream = new ReadableStream({start(controller) {
      const push = (event) => controller.enqueue(new TextEncoder().encode(JSON.stringify(event) + '\\n'));
      push({type: 'local_reply', saved: true});
      push({type: 'delta', text: window.localMarkdown});
      window.completeLocalReply = () => {
        push({type: 'done'});
        controller.close();
      };
    }});
    return Promise.resolve(new Response(stream));
  }
  if (path === '/api/conversations/composer-test/messages') {
    window.lastMessage = JSON.parse(options.body);
    const stream = new ReadableStream({start(controller) {
      const push = (event) => controller.enqueue(new TextEncoder().encode(JSON.stringify(event) + '\\n'));
      if (window.lastMessage.text === 'Search and export') {
        searchActivity.forEach(push);
        push({type: 'local_reply', saved: false});
        push({type: 'delta', text: window.localMarkdown});
        push({type: 'reply_file', file: csvOutput});
        push({type: 'done'});
        controller.close();
        return;
      }
      push({type: 'delta', text: 'Partial reply'});
      window.completeReply = () => {
        push({type: 'delta', text: ' **Done**.'});
        push({type: 'context_usage', used: 8192, limit: 32768, model: document.querySelector('#chat-model').value});
        push({type: 'done'});
        controller.close();
      };
      options.signal.addEventListener('abort', () => {
        window.replyAborted = true;
        controller.error(options.signal.reason);
      }, {once: true});
    }});
    return Promise.resolve(new Response(stream));
  }
  if (path === '/api/conversations/composer-test/model') {
    return Promise.resolve(new Response(null, {status: 204}));
  }
  return fetchFromApp(input, options);
};
"""


def check_export_sources(reply):
    expect(reply.locator("a.message-file")).to_have_attribute("download", "")
    sources = reply.get_by_role("list", name="Sources", exact=True)
    expect(sources.get_by_role("link", name="Records source")).to_have_attribute(
        "href", "https://sources.example.invalid/records",
    )
    expect(reply.locator(".message-text")).to_contain_text("[1]")
    expect(reply.locator(".message-text").locator("a, img")).to_have_count(0)


def check_composer(browser, url, mobile):
    page = browser.new_page(
        viewport={"width": 360 if mobile else 1440, "height": 850},
        is_mobile=mobile, has_touch=mobile,
        permissions=["microphone", "clipboard-read", "clipboard-write"],
    )
    errors = []
    sockets = []

    def connect_voice(socket):
        sockets.append(socket)

        def receive(payload):
            if not isinstance(payload, str):
                return
            event = json.loads(payload)
            if event["type"] == "cancel_reply":
                socket.send(json.dumps({"type": "interrupted", "response_id": event["response_id"]}))

        socket.on_message(receive)
        socket.send(json.dumps({"type": "voice_ready"}))

    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route_web_socket("**/voice?*", connect_voice)
    page.add_init_script(f"window.localMarkdown = {json.dumps(LOCAL_MARKDOWN)};\n{MOCK_MESSAGES}")
    page.goto(url, wait_until="domcontentloaded")
    expect(page.locator(".composer-actions button")).to_have_count(1)
    action = page.locator("#composer-action")
    draft = page.locator("#message")
    model = page.locator("#chat-model")
    reasoning = page.locator("#chat-reasoning")
    context = page.locator("#context-meter")
    expect(context).to_be_hidden()
    expect(action).to_have_accessible_name("Turn on voice mode")
    expect(reasoning.locator("option")).to_have_text(["Default", "On", "Off"])
    model.select_option("test-qwen")
    expect(reasoning.locator("option")).to_have_text(["Default", "Off", "Low", "High", "Extra high"])
    assert page.locator(".composer-controls").evaluate("(row) => row.scrollWidth <= row.clientWidth")
    reasoning.select_option("high")

    draft.fill("Typed prompt")
    expect(action).to_have_accessible_name("Send message")
    action.click()
    expect(page.get_by_text("Partial reply")).to_be_visible()
    assert page.evaluate("window.lastMessage.reasoning_effort") == "high"
    expect(reasoning).to_be_disabled()
    expect(draft).to_have_value("")
    expect(action).to_have_accessible_name("Stop reply")
    assert action.locator(".stop-icon").is_visible()
    action.click()
    page.wait_for_function("window.replyAborted === true")
    expect(draft).to_have_value("Typed prompt")
    expect(action).to_have_accessible_name("Send message")
    action.click()
    expect(page.get_by_text("Partial reply")).to_be_visible()
    expect(page.locator(".message.assistant > .message-copy")).to_have_count(0)
    page.evaluate("window.completeReply()")
    expect(action).to_have_accessible_name("Turn on voice mode")
    expect(context).to_be_visible()
    context.locator("summary").click()
    expect(context.locator("span")).to_contain_text("25%")
    assert page.locator(".composer-controls").evaluate("(row) => row.scrollWidth <= row.clientWidth")
    context.locator("summary").click()

    user = page.locator(".message.user")
    assistant = page.locator(".message.assistant")
    user_copy = user.locator(".message-copy")
    assistant_copy = assistant.locator(".message-copy")
    expect(user_copy).to_have_css("opacity", "0")
    expect(assistant_copy).to_have_css("opacity", "0")
    if not mobile:
        for message, button, other, value, right_aligned in (
            (user, user_copy, assistant_copy, "Typed prompt", True),
            (assistant, assistant_copy, user_copy, "Partial reply **Done**.", False),
        ):
            message.hover()
            expect(button).to_have_css("opacity", "1")
            expect(other).to_have_css("opacity", "0")
            box, icon = message.bounding_box(), button.bounding_box()
            assert abs(icon["y"] - (box["y"] + box["height"])) < 1
            x_offset = box["x"] - icon["x"]
            if right_aligned:
                x_offset += box["width"] - icon["width"]
            assert abs(x_offset) < 1
            button.click()
            expect(button).to_have_accessible_name("Copied")
            assert page.evaluate("navigator.clipboard.readText()") == value

    action.click()
    expect(page.get_by_text("Listening…")).to_be_visible()
    expect(action).to_have_accessible_name("Turn off voice mode")
    expect(action.locator(".voice-wave")).to_be_visible()
    expect(action.locator(".stop-icon")).to_be_hidden()
    draft.fill("Type while listening")
    expect(action).to_have_accessible_name("Send message")
    draft.clear()
    expect(action).to_have_accessible_name("Turn off voice mode")

    socket = sockets[0]
    assert "reasoning_effort=high" in socket.url
    socket.send(json.dumps({"type": "spoken_turn", "response_id": "voice-1", "text": "Spoken prompt", "audio": False}))
    expect(action).to_have_accessible_name("Stop reply")
    expect(context).to_be_hidden()
    action.click()
    expect(action).to_have_accessible_name("Turn off voice mode")
    expect(page.get_by_text("Listening…")).to_be_visible()

    socket.send(json.dumps({"type": "spoken_turn", "response_id": "voice-2", "text": "Spoken again", "audio": True}))
    expect(action).to_have_accessible_name("Stop reply")
    socket.send(json.dumps({"type": "done"}))
    expect(action).to_have_accessible_name("Stop reply")
    socket.send(json.dumps({"type": "audio_end", "response_id": "voice-2"}))
    expect(action).to_have_accessible_name("Turn off voice mode")
    socket.send(json.dumps({"type": "playback_committed", "response_id": "voice-2", "interrupted": False, "text": ""}))
    action.click()
    expect(action).to_have_accessible_name("Turn on voice mode")
    model.select_option("test-gemma")
    expect(reasoning.locator("option")).to_have_text(["Default", "On", "Off"])
    expect(reasoning).to_have_value("")
    model.select_option("test-plain")
    expect(reasoning).to_be_hidden()
    if not mobile:
        page.get_by_role("button", name="Saved copy", exact=True).click()
        expect(page.get_by_text("Saved prompt", exact=True)).to_be_visible()
        assistant.hover()
        assistant_copy.click()
        expect(assistant_copy).to_have_accessible_name("Copied")
        assert page.evaluate("navigator.clipboard.readText()") == "Saved **reply**."
        page.locator("#new-chat").click()
        draft.fill("Search and export")
        action.click()
        check_export_sources(assistant)
        page.get_by_role("button", name="Saved local", exact=True).click()
        expect(page.get_by_text("Saved search and export", exact=True)).to_be_visible()
        check_export_sources(assistant)
        expect(assistant.locator("strong")).to_have_text("Records")
        expect(assistant.locator(".message-text li")).to_have_text(["23 rows", "17 columns"])
        expect(assistant.locator(".message-text")).to_contain_text("Details Preview")
        draft.fill("Count the records again")
        action.click()
        streaming = assistant.last
        expect(streaming.locator("strong")).to_have_text("Records")
        expect(streaming.locator("li")).to_have_text(["23 rows", "17 columns"])
        expect(streaming.locator("a, img")).to_have_count(0)
        expect(streaming.get_by_role("list", name="Sources", exact=True)).to_have_count(0)
        page.evaluate("window.completeLocalReply()")
        expect(action).to_have_accessible_name("Send message")
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8016/")
    parser.add_argument("--chromium")
    args = parser.parse_args()
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch(
            executable_path=args.chromium,
            args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"],
        )
        for mobile in (False, True):
            check_composer(chromium, args.url, mobile)
            print(f"{'Mobile' if mobile else 'Desktop'}: composer controls and message copy")
        chromium.close()
