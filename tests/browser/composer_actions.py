"""Opt-in Chromium check with simulated streams and microphone input.

Run with Playwright installed: python tests/browser/composer_actions.py
"""

from argparse import ArgumentParser
import json

from playwright.sync_api import expect, sync_playwright


RECORD_CSP_VIOLATIONS = """
window.cspViolations = [];
document.addEventListener('securitypolicyviolation', ({ effectiveDirective }) => {
  window.cspViolations.push(effectiveDirective);
});
"""


LOCAL_MARKDOWN = (
    "**Records** [7]\n\n- 23 rows\n- 17 columns\n\n"
    "[Details](https://example.invalid) ![Preview](https://example.invalid/chart.png)\n\n"
    "https://bare.example.invalid/records"
)
MATH_DELTA = r"""1. **Euler's product formula**
   $$ \prod_{p \text{ prime}} \frac{1}{1 - p^{-s}} = \sum_{n=1}^{\infty} \frac{1}{n^s} = \zeta(s) $"""
MATH_REPLY = MATH_DELTA + r"""$
2. **Wilson's theorem**
   $$ (p-1)! \equiv -1 \pmod{p} $$
3. **Fermat's little theorem**
   $$ a^{p-1} \equiv 1 \pmod{p} $$
4. **Goldbach's conjecture**
   $$ 2n = p_1 + p_2 \quad \text{for all } n > 1 $$
5. **Prime number theorem**
   $$ \pi(x) \sim \frac{x}{\ln x} $$

Dezelfde vraag aan Gemma.

1. **Fundamentele stelling van de rekenkunde**
   $n = p_1^{a_1} p_2^{a_2} \cdots p_k^{a_k}$
2. **De priemgetalstelling**
   $\pi(x) \sim \frac{x}{\ln(x)}$
3. **Euler productformule**
   $\sum_{n=1}^{\infty} \frac{1}{n^s} = \prod_{p \in \mathbb{P}} \frac{1}{1 - p^{-s}}$
4. **Riemann zeta-functie**
   $\zeta(s) = \sum_{n=1}^{\infty} n^{-s}$
5. **Wilson's stelling**
   $(p-1)! \equiv -1 \pmod{p}$

Inline \(x_1 + x_2\).

\[
\begin{aligned}
x &= \sqrt{d_k} \\
y &= \frac{1}{x}
\end{aligned}
\]

Het kost $10 of $20. De tekst \$5 is letterlijk.
Zie bron \[1\] en arr\[0\]. Het commando is echo $HOME/$USER.
`$x^2$` blijft code.

```tex
$$x^2$$
```

Ongeldig $\notAFormula{x}$.

$$ x_1 + x_2 + x_3 + x_4 + x_5 + x_6 + x_7 + x_8 + x_9 + x_{10} + x_{11} + x_{12} $$
"""


MOCK_MESSAGES = """
const searchActivity = [
  {type: 'tool_call', id: 'search-test', name: 'web_search', status: 'started', arguments: {query: 'Records'}},
  {type: 'tool_call', id: 'search-test', name: 'web_search', status: 'completed',
    sources: [{number: 7, title: 'Records source', url: 'https://www.sources.example.invalid/records'}]},
];
let currentModel = 'test-gemma';
let coldLoaded = false;
const savedTurns = [];
window.deletedChats = [];
const fetchFromApp = window.fetch;
window.fetch = (input, options) => {
  const path = new URL(input, location.href).pathname;
  if (path === '/api/models') {
    return Promise.resolve(Response.json({
      chat_defaults: {tool_history_mode: 'none', transcript_access: true}, transcript_blocked: null,
      default_model: window.preferredModel ?? 'test-gemma',
      models: ['test-gemma', 'test-qwen', 'test-plain', ...(coldLoaded ? ['test-cold'] : [])],
      locked_model: 'test-gemma',
      unloaded_models: coldLoaded ? ['test-view-only'] : ['test-cold', 'test-view-only'],
      loadable_models: coldLoaded ? [] : ['test-cold'],
      model_display: {'test-qwen': {display_name: 'Test Qwen', short_description: 'Reasoning and tool use'}},
      model_controls: {
        'test-gemma': {reasoning_default: 'disabled', thinking_modes: ['default', 'enabled', 'disabled'], reasoning_efforts: []},
        'test-qwen': {reasoning_default: 'xhigh', thinking_modes: ['default'], reasoning_efforts: ['none', 'low', 'high', 'xhigh']},
        'test-plain': {thinking_modes: ['default'], reasoning_efforts: []},
      },
    }));
  }
  if (path === '/api/models/load') {
    window.lastLoad = JSON.parse(options.body).model;
    return new Promise((resolve) => {
      window.completeLoad = (ok) => {
        coldLoaded = ok;
        resolve(ok ? new Response(null, {status: 204})
          : Response.json({detail: 'All switchable models are busy.'}, {status: 409}));
      };
    });
  }
  if (path === '/api/conversations') {
    if (options.method === 'GET' && window.holdList) return new Promise(() => {});
    if (options.method === 'POST') {
      currentModel = JSON.parse(options.body ?? '{}').model ?? window.preferredModel ?? 'test-gemma';
      savedTurns.length = 0;
    }
    const saved = [{id: 'saved-copy', title: window.chatName ?? 'Saved copy'}, {id: 'saved-local', title: 'Saved local'}];
    if (window.longTitle) saved.push({id: 'long', title: window.longTitle, updated_at: '2026-12-17T23:30:00+00:00'});
    if (window.mathSent) saved.unshift({id: 'composer-test', title: 'Show formulas'});
    return Promise.resolve(Response.json(options.method === 'POST'
      ? {id: 'composer-test', model: currentModel} : saved.filter(chat => !window.deletedChats.includes(chat.id))));
  }
  if (path === '/api/conversations/saved-copy/title' && options.method === 'PUT') {
    if (window.renameError) return Promise.resolve(Response.json({detail: 'Try again.'}, {status: 503}));
    window.chatName = JSON.parse(options.body).title;
    return Promise.resolve(new Response(null, {status: 204}));
  }
  if (options?.method === 'DELETE') {
    window.deletedChats.push(path.split('/').pop());
    return Promise.resolve(new Response(null, {status: 204}));
  }
  if (path === '/api/conversations/saved-copy') {
    return Promise.resolve(Response.json({
      id: 'saved-copy', model: 'test-gemma',
      turns: [{id: 1, user: 'Saved prompt', assistant: 'Saved **reply**.', tool_activity: []}],
    }));
  }
  if (path === '/api/conversations/saved-local') {
    return Promise.resolve(Response.json({
      id: 'saved-local', model: 'test-gemma',
      turns: window.savedSearchTurns ?? [{id: 1, user: 'Saved search', assistant: window.localMarkdown, tool_activity: [{...searchActivity[0], ...searchActivity[1]}, ...searchActivity.slice(2)]}],
    }));
  }
  if (path === '/api/conversations/composer-test' && window.mathReply) {
    return Promise.resolve(Response.json({
      id: 'composer-test', model: 'test-gemma',
      turns: [{id: 1, user: 'Show formulas\\n```js\\nconst x = 1;\\n```', assistant: window.mathReply, tool_activity: []}],
    }));
  }
  if (path.endsWith('/status') && path.includes('/replies/')) {
    if (window.failWait) return Promise.resolve(new Response(null, {status: 409}));
    if (options.method !== 'POST' || !options.headers['X-Chat-Instance']) throw Error('Missing recovery state');
    const turns = savedTurns.filter(t => t.request_id === path.split('/').at(-2));
    return Promise.resolve(Response.json({state: window.recoveryState ?? (turns.length ? 'saved' : 'stopped'), turns}));
  }
  if (path === '/api/conversations/saved-copy/messages' && JSON.parse(options.body).text === 'Count the records again') {
    const stream = new ReadableStream({start(controller) {
      const push = (event) => controller.enqueue(new TextEncoder().encode(JSON.stringify(event) + '\\n'));
      push({type: 'delta', text: window.localMarkdown});
      window.completeLocalReply = () => {
        push({type: 'done'});
        controller.close();
      };
    }});
    return Promise.resolve(new Response(stream));
  }
  if (path === '/api/conversations/composer-test/messages' || path === '/api/conversations/saved-copy/messages') {
    window.lastMessage = JSON.parse(options.body);
    const {text: user, request_id} = window.lastMessage;
    window.saveReply = (assistant, interrupted = true, tool_activity = []) => {
      savedTurns.push({id: savedTurns.length + 1, request_id, user, assistant,
        status: interrupted ? 'interrupted' : 'completed', tool_activity});
    };
    const stream = new ReadableStream({start(controller) {
      const push = (event) => controller.enqueue(new TextEncoder().encode(JSON.stringify(event) + '\\n'));
      if (user === 'Cut short' || user === 'Recover cut short') {
        const turn = {id: savedTurns.length + 1, request_id, user, assistant: 'An unfinished sentence',
                      tool_activity: [], status: 'completed', answer_truncated: true};
        savedTurns.push(turn);
        window.savedSearchTurns = [turn];
        push({type: 'delta', text: turn.assistant});
        if (user === 'Cut short') push({type: 'done', turn_id: turn.id, answer_truncated: true});
        controller.close();
        return;
      }
      if (window.lastMessage.text === 'Test reasoning') {
        push({type: 'model_round', round: 1});
        window.pushActivity = push;
        window.dropReply = () => controller.close();
        window.completeActivity = () => {
          window.saveReply('Verified result.', false);
          push({type: 'delta', text: 'Verified result.'});
          push({type: 'done'});
          controller.close();
        };
        options.signal.addEventListener('abort', () => controller.error(options.signal.reason), {once: true});
        return;
      }
      if (window.lastMessage.text === 'Show formulas') {
        push({type: 'delta', text: window.mathDelta});
        window.completeReply = () => {
          window.mathSent = true;
          push({type: 'delta', text: window.mathReply.slice(window.mathDelta.length)});
          push({type: 'done'});
          controller.close();
        };
        return;
      }
      if (window.lastMessage.text === 'Search') {
        searchActivity.forEach(push);
        push({type: 'delta', text: window.localMarkdown});
        window.completeSearch = () => {
          push({type: 'done'});
          controller.close();
        };
        return;
      }
      if (user === 'Test repeated ID') {
        const call = {type: 'tool_call', id: 'a', name: 'bash'};
        window.repeatedActivity = [
          {...call, round: 1, status: 'started'},
          {...call, round: 1, status: 'completed'},
          {...call, round: 2, status: 'interrupted'},
        ];
        window.repeatedActivity.forEach(push);
        push({type: 'error', turn_id: 85, turn_status: 'interrupted', code: 'model_error',
          message: 'llm-pool repeated a tool call ID.'});
        controller.close();
        return;
      }
      if (['Test a failed tool', 'Test context limit'].includes(window.lastMessage.text)) {
        push({type: 'delta', text: 'The first calculation worked.'});
        push({type: 'tool_call', id: 'python-test', name: 'bash', status: 'failed'});
        push(window.lastMessage.text === 'Test context limit'
          ? {
            type: 'error', turn_id: 83, turn_status: 'failed', code: 'context_limit_exceeded',
            message: 'This request exceeds the model’s context limit. Try sending less text or starting a new chat.',
          }
          : {type: 'error', turn_id: 82, turn_status: 'interrupted', code: 'model_error', files: 'changed',
             message: 'llm-pool requested an unavailable tool.'});
        controller.close();
        return;
      }
      push({type: 'delta', text: 'Partial reply'});
      window.failReply = (error) => {
        push({type: 'error', turn_status: 'failed', message: 'Save failed.', ...error});
        controller.close();
      };
      window.completeReply = () => {
        push({type: 'delta', text: ' **Done**.'});
        push({type: 'context_usage', used: 8192, limit: 32768, model: currentModel});
        push({type: 'done'});
        controller.close();
      };
      options.signal.addEventListener('abort', () => {
        window.saveReply('Partial reply');
        window.replyAborted = true;
        controller.error(options.signal.reason);
      }, {once: true});
    }});
    return Promise.resolve(new Response(stream));
  }
  if (path === '/api/conversations/composer-test/voice/cookie' && options.method === 'POST') {
    window.voiceCookies = (window.voiceCookies || 0) + 1;
    return Promise.resolve(new Response(null, {status: 204}));
  }
  if (path === '/api/conversations/composer-test/model') {
    currentModel = JSON.parse(options.body).model;
    return Promise.resolve(new Response(null, {status: 204}));
  }
  return fetchFromApp(input, options);
};
"""


def check_search_sources(reply):
    url = "https://www.sources.example.invalid/records"
    expect(reply.locator(":scope > .message-sources")).to_have_count(0)
    reply.locator(".tool-activity > summary").click()
    reply.locator("tbody details > summary").click()
    sources = reply.get_by_role("list", name="Search results", exact=True)
    expect(sources.get_by_role("link", name="Records source")).to_have_attribute("href", url)
    citation = reply.locator(".message-text a[data-citation]")
    expect(citation).to_have_text("sources.example.invalid")
    expect(citation).to_have_attribute("href", url)
    expect(citation).to_have_attribute("title", "Records source")
    expect(citation).to_have_attribute("target", "_blank")
    expect(citation).to_have_attribute("rel", "noopener noreferrer")
    expect(reply.locator(".message-text")).not_to_contain_text("[7]")
    expect(reply.locator(".message-text a")).to_have_count(4)
    expect(reply.locator(".message-text img")).to_have_count(0)


def check_composer(browser, url, mobile):
    page = browser.new_page(
        locale="en-US",
        viewport={"width": 360 if mobile else 1440, "height": 850},
        is_mobile=mobile, has_touch=mobile,
        permissions=["microphone", "clipboard-read", "clipboard-write"],
    )
    errors = []
    sockets = []
    language_updates = []

    def connect_voice(socket):
        sockets.append(socket)

        def receive(payload):
            if not isinstance(payload, str):
                return
            event = json.loads(payload)
            if event["type"] == "cancel_reply":
                socket.send(json.dumps({"type": "interrupted", "response_id": event["response_id"]}))
            if event["type"] == "set_language":
                language_updates.append(event["language"])

        socket.on_message(receive)
        socket.send(json.dumps({"type": "voice_ready"}))

    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route_web_socket("**/voice?*", connect_voice)
    page.add_init_script(
        f"{RECORD_CSP_VIOLATIONS}\nwindow.localMarkdown = {json.dumps(LOCAL_MARKDOWN)};\n{MOCK_MESSAGES}"
    )
    page.goto(url, wait_until="domcontentloaded")
    expect(page.locator(".composer-actions .composer-button")).to_have_count(1)
    action = page.locator("#composer-action")
    draft = page.locator("#message")
    model = page.locator("#chat-model")
    language = page.locator("#voice-language")
    menu = page.get_by_role("dialog", name="Select a model")
    effort = page.locator(".model-menu-options section").filter(has=page.get_by_role("heading", name="Reasoning effort"))
    context = page.locator("#context-meter")
    expect(context).to_be_hidden()
    expect(action).to_have_accessible_name("Start voice chat")
    expect(action).to_have_attribute("title", "Start voice chat")
    expect(language).to_have_js_property("hidden", mobile)
    for pill in (model,) if mobile else (model, language):
        assert abs(pill.bounding_box()["height"] - action.bounding_box()["height"]) < 1
    model.click()
    expect(menu).to_be_visible()
    expect(menu.get_by_role("button", name="test-gemma (locked)")).to_have_attribute("aria-pressed", "true")
    expect(menu.get_by_role("button", name="On", exact=True)).to_be_visible()
    expect(menu.get_by_role("button", name="test-view-only", exact=True)).to_be_disabled()
    expect(menu.locator(".model-menu-description")).to_have_text("Reasoning and tool use")
    sheet, composer = menu.bounding_box(), page.locator("#message-form").bounding_box()
    if mobile:
        close = menu.get_by_role("button", name="Close model selector")
        expect(close).to_be_focused()
        expect(menu).to_have_css("transform", "none")
        sheet = menu.bounding_box()
        assert abs(sheet["width"] - 360) < 1 and abs(sheet["y"] + sheet["height"] - 850) < 1
        close.click()
        expect(menu).to_be_hidden()
        expect(model).to_be_focused()
    else:
        assert abs(sheet["width"] - composer["width"]) <= 2 and sheet["y"] + sheet["height"] < composer["y"]
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(model).to_be_focused()
    model.click()
    menu.get_by_role("button", name="Test Qwen").click()
    expect(model).to_have_text("Test Qwen · Extra high")
    expect(menu).to_be_hidden()
    expect(model).to_be_focused()
    expect(model).to_have_attribute("aria-expanded", "false")
    model.click()
    expect(menu.get_by_role("button", name="Test Qwen")).to_have_attribute("aria-pressed", "true")
    expect(effort.locator("button > span:first-child")).to_have_text(["Off", "Low", "High", "Extra high"])
    assert page.locator(".composer-controls").evaluate("(row) => row.scrollWidth <= row.clientWidth")
    expect(effort.get_by_role("button", name="Extra high")).to_have_attribute("aria-pressed", "true")
    high = effort.get_by_role("button", name="High", exact=True)
    high.focus()
    page.keyboard.press("Enter")
    expect(model).to_have_text("Test Qwen · High")
    expect(menu).to_be_hidden()
    expect(model).to_be_focused()
    model.click()
    expect(high).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()

    draft.fill("Typed prompt")
    expect(action).to_have_accessible_name("Send message")
    expect(language).to_be_hidden()
    expect(action).to_have_css("border-radius", "50%")
    expect(action).to_have_css("background-color", "rgb(182, 228, 190)")
    expect(action.locator(".send-icon")).to_have_css("stroke-width", "2.8px")
    action.click()
    expect(page.get_by_text("Partial reply")).to_be_visible()
    assert page.evaluate("window.lastMessage.reasoning_effort") == "high"
    expect(model).to_be_disabled()
    expect(draft).to_have_value("")
    expect(action).to_have_accessible_name("Stop reply")
    expect(language).to_be_hidden()
    assert action.locator(".stop-icon").is_visible()
    action.click()
    page.wait_for_function("window.replyAborted === true")
    expect(draft).to_have_value("")
    expect(action).to_have_accessible_name("Start voice chat")
    expect(page.locator(".message.assistant .tool-activity > summary")).to_contain_text("Interrupted")
    expect(page.get_by_text("Partial reply", exact=True)).to_be_visible()
    if mobile:
        page.locator("#sidebar-toggle").click()
    page.locator("#new-chat").click()
    model.click()
    menu.get_by_role("button", name="Test Qwen").click()
    expect(menu).to_be_hidden()
    model.click()
    menu.get_by_role("button", name="High", exact=True).click()
    expect(menu).to_be_hidden()
    prompt = "Check `<img>` and **keep** [this](https://example.invalid)\n\ndef f():\n    x = 1\n\n\n    y = 2"
    draft.fill(prompt)
    if mobile:
        action.tap()
    else:
        action.click()
    expect(page.get_by_text("Partial reply")).to_be_visible()
    expect(page.locator(".message.assistant > .message-copy")).to_have_count(0)
    page.evaluate("window.completeReply()")
    expect(action).to_have_accessible_name("Start voice chat")
    expect(language).to_have_js_property("hidden", mobile)
    if mobile:
        expect(action).to_have_css("background-color", "rgba(0, 0, 0, 0)")
    expect(context).to_be_visible()
    context.locator("summary").click()
    expect(context.locator("span")).to_contain_text("25%")
    assert page.locator(".composer-controls").evaluate("(row) => row.scrollWidth <= row.clientWidth")
    context.locator("span").click()
    expect(context).to_have_js_property("open", True)
    page.mouse.click(page.viewport_size["width"] // 2, 12)
    expect(context).to_have_js_property("open", False)

    user = page.locator(".message.user")
    expect(user.locator("code")).to_have_text("<img>")
    assert user.locator(".message-text p").text_content() == prompt.replace("`", "")
    expect(user.locator("img, a, strong")).to_have_count(0)
    assert page.evaluate("window.lastMessage.text") == prompt
    assistant = page.locator(".message.assistant")
    user_copy = user.locator(".message-copy")
    assistant_copy = assistant.locator(".message-copy")
    expect(user_copy).to_have_css("opacity", "1")
    expect(assistant_copy).to_have_css("opacity", "1")
    if mobile:
        for button, value in ((user_copy, prompt), (assistant_copy, "Partial reply **Done**.")):
            target = button.bounding_box()
            assert target["width"] >= 32 and target["height"] >= 32
            page.touchscreen.tap(target["x"] + target["width"] / 2, target["y"] + target["height"] - 4)
            expect(button).to_have_accessible_name("Copied")
            assert page.evaluate("navigator.clipboard.readText()") == value
    else:
        for message, button, other, value, right_aligned in (
            (user, user_copy, assistant_copy, prompt, True),
            (assistant, assistant_copy, user_copy, "Partial reply **Done**.", False),
        ):
            message.hover()
            expect(button).to_have_css("opacity", "1")
            expect(other).to_have_css("opacity", "1")
            box, icon = message.bounding_box(), button.bounding_box()
            assert abs(icon["y"] - (box["y"] + box["height"])) < 1
            assert icon["height"] < 30
            x_offset = box["x"] - icon["x"]
            if right_aligned:
                x_offset += box["width"] - icon["width"]
            assert abs(x_offset) < 1
            button.click()
            expect(button).to_have_accessible_name("Copied")
            assert page.evaluate("navigator.clipboard.readText()") == value

        draft.fill("Follow-up prompt")
        action.click()
        expect(assistant).to_have_count(2)
        expect(assistant.last.locator(".message-text")).to_have_text("Partial reply")
        expect(assistant.last.locator(".message-copy")).to_have_count(0)
        expect(assistant_copy.first).to_have_css("opacity", "1")
        page.evaluate("window.completeReply()")
        expect(assistant_copy).to_have_count(2)
        for messages, copies, side in ((user, user_copy, .15), (assistant, assistant_copy, .85)):
            expect(copies.first).to_have_css("opacity", "0")
            expect(copies.last).to_have_css("opacity", "1")
            messages.first.hover()
            box, icon = messages.first.bounding_box(), copies.first.bounding_box()
            under_message = icon["y"] + icon["height"] - 2
            page.mouse.move(box["x"] + box["width"] * side, under_message, steps=6)
            expect(copies.first).to_have_css("opacity", "1")
            page.mouse.move(icon["x"] + icon["width"] / 2, under_message, steps=6)
            expect(copies.first).to_have_css("opacity", "1")
            expect(copies.last).to_have_css("opacity", "1")
            page.mouse.move(0, 0)
            expect(copies.first).to_have_css("opacity", "0")

    if mobile:
        action.click()
        expect(page.get_by_text("Listening…")).to_be_visible()
    language.click()
    language_menu = page.get_by_role("dialog", name="Spoken language")
    expect(language_menu).to_be_visible()
    search = language_menu.get_by_role("searchbox", name="Search languages")
    close_language = language_menu.get_by_role("button", name="Close language selector")
    title_box = language_menu.get_by_role("heading", name="Spoken language").bounding_box()
    if mobile:
        expect(close_language).to_be_focused()
        expect(language_menu.locator(".language-close-sheet")).to_be_visible()
        assert close_language.bounding_box()["x"] < title_box["x"]
    else:
        expect(search).to_be_focused()
        expect(language_menu.locator(".language-close-popover")).to_be_visible()
        menu_box = language_menu.bounding_box()
        trigger_box = language.bounding_box()
        search_box = search.bounding_box()
        viewport = page.viewport_size
        assert abs(menu_box["y"] + menu_box["height"] - (trigger_box["y"] - 6)) <= 1
        assert abs(menu_box["x"] - min(trigger_box["x"], viewport["width"] - 440 - 16)) <= 1
        assert menu_box["y"] >= 16 and menu_box["width"] == 440
        assert close_language.bounding_box()["x"] > title_box["x"]
        assert search_box["y"] > title_box["y"] + title_box["height"]
        assert search_box["y"] + search_box["height"] < menu_box["y"] + menu_box["height"]
        expect(language_menu.locator(".language-search")).to_have_css(
            "background-color", language_menu.evaluate("(el) => getComputedStyle(el).backgroundColor"),
        )
        expect(language_menu).to_have_css("background-color", "rgb(255, 253, 250)")
    expect(language_menu.get_by_role("button", name="English")).to_have_attribute("aria-pressed", "true")
    search.fill("unknown language")
    expect(language_menu.get_by_text("No languages found")).to_be_visible()
    search.fill("Dutch")
    expect(language_menu.get_by_role("button", name="Dutch")).to_be_visible()
    search.press("Enter")
    expect(language_menu).to_be_hidden()
    expect(language).to_have_accessible_name("Spoken language: Dutch")
    expect(language).to_have_text("NL")
    assert page.evaluate("localStorage.getItem('omni-chat.voice-language')") == "nl"
    language.click()
    expect(language_menu.get_by_role("heading", name="Recent")).to_be_visible()
    expect(language_menu.get_by_role("button", name="Dutch").first).to_have_attribute("aria-pressed", "true")
    close_language.click()
    expect(language_menu).to_be_hidden()
    expect(language).to_be_focused()
    if not mobile:
        language.click()
        page.keyboard.press("Escape")
        expect(language_menu).to_be_hidden()
        expect(language).to_be_focused()
        language.click()
        page.mouse.click(page.viewport_size["width"] - 12, 12)
        expect(language_menu).to_be_hidden()
        expect(language).to_be_focused()

    if not mobile:
        action.click()
    expect(page.get_by_text("Listening…")).to_be_visible()
    expect(action).to_have_accessible_name("Stop listening")
    expect(action.locator(".voice-wave")).to_be_hidden()
    expect(action.locator(".stop-icon")).to_have_css("background-color", "rgb(160, 49, 49)")
    expect(language).to_be_enabled()
    language.click()
    search.fill("French")
    search.press("Enter")
    expect(language).to_have_text("FR")
    draft.fill("Type while listening")
    expect(action).to_have_accessible_name("Send message")
    expect(language).to_be_hidden()
    draft.clear()
    expect(action).to_have_accessible_name("Stop listening")

    socket = sockets[0]
    assert f"language={'en' if mobile else 'nl'}" in socket.url
    assert language_updates == (["nl", "fr"] if mobile else ["fr"])
    assert "reasoning_effort=high" in socket.url
    socket.send(json.dumps({"type": "spoken_turn", "response_id": "voice-1", "text": "Spoken prompt", "audio": False}))
    expect(action).to_have_accessible_name("Stop reply")
    expect(context).to_be_hidden()
    socket.send(json.dumps({"type": "model_round", "round": 1}))
    socket.send(json.dumps({"type": "reasoning_delta", "round": 1, "text": "Consider the spoken question."}))
    expect(assistant.last.locator(".reply-reasoning")).to_have_text("Consider the spoken question.")
    expect(assistant.last.locator("summary")).not_to_contain_text("Consider the spoken question.")
    expect(assistant.last.locator(".message-text")).to_be_empty()
    action.click()
    expect(action).to_have_accessible_name("Stop listening")
    expect(assistant.last.locator(".tool-activity > summary")).to_contain_text("Interrupted")
    expect(page.get_by_text("Listening…")).to_be_visible()

    socket.send(json.dumps({"type": "spoken_turn", "response_id": "voice-2", "text": "Spoken again", "audio": True}))
    expect(action).to_have_accessible_name("Stop reply")
    page.evaluate("document.body.dataset.files = '1'")
    lookup = {"type": "tool_call", "round": 1, "id": "s", "name": "web_search"}
    query = {"query": "news lang:en", "arguments": {"query": "news", "language": "en"}}
    results = {"sources": [{"number": 1, "title": "News", "url": "https://news.example/"}]}
    socket.send(json.dumps({**lookup, "status": "started", **query}))
    socket.send(json.dumps({**lookup, "status": "completed", **results}))
    socket.send(json.dumps({"type": "delta", "text": "[Download](<attachment:/output/voice.txt>)"}))
    socket.send(json.dumps({"type": "done"}))
    expect(action).to_have_accessible_name("Stop reply")
    page.wait_for_function("window.voiceCookies === 2")
    expect(assistant.last.locator(":scope > .message-sources")).to_have_count(0)
    assistant.last.locator(".tool-activity > summary").click()
    assistant.last.locator("tbody details > summary").click()
    expect(assistant.last.get_by_role("link", name="News")).to_be_visible()
    expect(assistant.last.locator("tbody details")).to_have_js_property("open", True)
    socket.send(json.dumps({"type": "audio_end", "response_id": "voice-2"}))
    expect(action).to_have_accessible_name("Stop listening")
    expect(assistant.last.locator(".reply-notice")).to_have_count(0)
    search_row = {**lookup, **query, **results, "status": "completed"}
    socket.send(json.dumps({"type": "playback_committed", "response_id": "voice-2", "turn": {
        "id": 41, "status": "completed", "answer_truncated": True, "tool_activity": [search_row],
        "assistant": "[Download](<attachment:/output/voice.txt>)",
    }}))
    expect(assistant.last.locator(".reply-notice")).to_have_text(
        "The answer was cut short because the model reached its output limit."
    )
    expect(assistant.last).to_have_attribute("data-turn-id", "41")
    expect(assistant.last.locator("tbody details")).to_have_js_property("open", True)
    expect(assistant.last.locator(".message-sources a")).to_have_count(1)
    expect(assistant.last.locator(".message-text a")).to_have_attribute(
        "href", "/api/conversations/composer-test/output/voice.txt")

    socket.send(json.dumps({"type": "spoken_turn", "response_id": "mixed", "text": "Run tools", "audio": True}))
    program = {"type": "tool_call", "round": 1, "id": "p", "name": "bash"}
    socket.send(json.dumps({**lookup, "status": "started"}))
    socket.send(json.dumps({**program, "status": "waiting"}))
    rows = assistant.last.locator("tbody tr td:last-child")
    expect(rows).to_have_text(["Running…", "Waiting for sandbox…"])
    socket.send(json.dumps({"type": "interrupted", "response_id": "mixed"}))
    turn = {"id": 42, "status": "interrupted", "assistant": "", "files": "changed",
            "tool_activity": [{**lookup, "status": "interrupted"}, {**program, "status": "completed"}]}
    socket.send(json.dumps({"type": "playback_committed", "response_id": "mixed", "turn": turn}))
    expect(rows).to_have_text(["Interrupted", "Done"])
    expect(assistant.last.locator(".reply-notice")).to_have_text("File changes were saved.")

    for saved in (True, False):
        response_id = f"no-tts-{saved}"
        socket.send(json.dumps({"type": "spoken_turn", "response_id": response_id, "text": "No audio", "audio": False}))
        socket.send(json.dumps({**lookup, "status": "started", **query}))
        socket.send(json.dumps({**program, "status": "waiting"}))
        expect(rows).to_have_text(["Running…", "Waiting for sandbox…"])
        final = {**turn, "id": 43 if saved else 44, "files": "changed" if saved else "unknown",
                 "tool_activity": [search_row, {**program, "status": "completed" if saved else "cancelled"}]}
        socket.send(json.dumps({"type": "interrupted", "response_id": response_id, "turn": final}))
        expect(action).to_have_accessible_name("Stop listening")
        expect(rows).to_have_text(["1 result", "Done" if saved else "Cancelled"])
        expect(assistant.last).to_have_attribute("data-turn-id", str(final["id"]))
        expect(assistant.last.locator(".tool-activity .message-sources a")).to_have_text(["News"])
        expect(assistant.last.locator(".reply-notice")).to_have_text(
            "File changes were saved." if saved else "Files may have changed."
        )

    socket.send(json.dumps({"type": "spoken_turn", "response_id": "full", "text": "Storage test", "audio": False}))
    socket.send(json.dumps({"type": "error", "response_id": "full", "unsaved": True, "files": "changed"}))
    expect(assistant.last.locator(".reply-notice")).to_have_text("This reply could not be saved. File changes were saved.")
    expect(draft).to_have_value("Storage test")
    draft.clear()

    socket.send(json.dumps({"type": "spoken_turn", "response_id": "voice-3", "text": "Spoken", "audio": True}))
    socket.send(json.dumps({"type": "delta", "text": "Spoken answer."}))
    socket.send(json.dumps({"type": "audio_format", "response_id": "voice-3", "segment": 1,
                            "rate": 16000, "channels": 1}))
    socket.send(bytes(3200))  # 100 ms of silent PCM16 through the browser's audio queue
    socket.send(json.dumps({"type": "audio_segment_end", "response_id": "voice-3", "segment": 1}))
    expect(page.locator("#chat-status")).to_have_text("Speaking · mic on")
    socket.send(json.dumps({"type": "done"}))
    socket.send(json.dumps({"type": "audio_end", "response_id": "voice-3"}))
    expect(action).to_have_accessible_name("Stop listening")
    failed_reply = assistant.filter(has_text="Spoken answer.")
    if mobile:
        # A typed send can already be waiting for playback to settle.
        draft.fill("Type after playback")
        action.click()
        expect(draft).not_to_be_editable()
    socket.send(json.dumps({"type": "error", "response_id": "voice-3", "message": "Storage full.",
                            "unsaved": True, "files": "changed", "text": "Spoken answer."}))
    expect(failed_reply.locator(".reply-notice")).to_have_text(
        "This reply could not be saved. Storage full. File changes were saved."
    )
    if not mobile:
        expect(page.locator("#chat-status")).to_have_text("Listening…")
        draft.fill("Type after playback")
        action.click()
    expect(assistant.last.locator(".message-text")).to_have_text("Partial reply")
    assert page.evaluate("window.lastMessage.text") == "Type after playback"
    page.evaluate("window.completeReply()")
    expect(draft).to_be_editable()
    expect(action).to_have_accessible_name("Stop listening")
    action.click()
    expect(action).to_have_accessible_name("Start voice chat")
    expect(language).to_have_js_property("hidden", mobile)
    model.click()
    menu.get_by_role("button", name="test-gemma (locked)").click()
    expect(model).to_have_text("test-gemma · Off")
    expect(menu).to_be_hidden()
    model.click()
    expect(menu.get_by_role("button", name="Default")).to_have_count(0)
    expect(menu.get_by_role("button", name="Off", exact=True)).to_have_attribute("aria-pressed", "true")
    menu.get_by_role("button", name="On", exact=True).click()
    expect(menu).to_be_hidden()
    expect(model).to_have_text("test-gemma · On")
    model.click()
    menu.get_by_role("button", name="test-plain").click()
    expect(model).to_have_text("test-plain")
    expect(menu).to_be_hidden()
    model.click()
    expect(menu.get_by_role("heading", name="Thinking")).to_have_count(0)
    page.mouse.click(page.viewport_size["width"] - 12, 12)
    expect(menu).to_be_hidden()
    draft.fill("Keep my draft")
    model.click()
    page.mouse.click(page.viewport_size["width"] - 12, 12)
    expect(menu).to_be_hidden()
    expect(draft).to_have_value("Keep my draft")
    status = page.locator("#model-status")
    for ok in (False, True):
        model.click()
        expect(menu.get_by_role("heading", name="Not loaded")).to_be_visible()
        menu.get_by_role("button", name="test-cold").click()
        expect(menu).to_be_hidden()
        expect(status).to_have_text("Loading test-cold…")
        expect(status).to_be_visible()
        model.click()
        expect(menu.get_by_role("button", name="test-cold")).to_have_attribute("aria-disabled", "true")
        page.keyboard.press("Escape")
        expect(action).to_be_disabled()
        assert page.evaluate("window.lastLoad") == "test-cold"
        page.evaluate("ok => window.completeLoad(ok)", ok)
        expect(model).to_have_text("test-cold" if ok else "test-plain")
        expect(action).to_be_enabled()
        expect(menu).to_be_hidden()
        expect(draft).to_have_value("Keep my draft")
        if not ok:
            expect(status).to_have_text("All switchable models are busy.")
            expect(status).to_be_visible()
    draft.clear()
    if not mobile:
        page.get_by_role("button", name="Saved copy", exact=True).click()
        expect(page.get_by_text("Saved prompt", exact=True)).to_be_visible()
        assistant.hover()
        assistant_copy.click()
        expect(assistant_copy).to_have_accessible_name("Copied")
        assert page.evaluate("navigator.clipboard.readText()") == "Saved **reply**."
        page.locator("#new-chat").click()
        draft.fill("Search")
        action.click()
        expect(assistant.locator(".message-text")).to_contain_text("Details Preview")
        expect(assistant.locator(".message-text a[data-citation]")).to_have_text("sources.example.invalid")
        page.evaluate("window.completeSearch()")
        check_search_sources(assistant)
        page.get_by_role("button", name="Saved local", exact=True).click()
        expect(page.get_by_text("Saved search", exact=True)).to_be_visible()
        check_search_sources(assistant)
        expect(assistant.locator("strong")).to_have_text("Records")
        expect(assistant.locator(".message-text li")).to_have_text(["23 rows", "17 columns"])
        expect(assistant.locator(".message-text")).to_contain_text("Details Preview")
        page.get_by_role("button", name="Saved copy", exact=True).click()
        expect(page.get_by_text("Saved prompt", exact=True)).to_be_visible()
        draft.fill("Count the records again")
        action.click()
        streaming = assistant.last
        expect(streaming.locator("strong")).to_have_text("Records")
        expect(streaming.locator("li")).to_have_text(["23 rows", "17 columns"])
        expect(streaming.locator(".message-text a")).to_have_count(3)
        expect(streaming.locator(".message-text")).to_contain_text("[7]")
        expect(streaming.locator(":scope > .message-sources")).to_have_count(0)
        page.evaluate("window.completeLocalReply()")
        expect(action).to_have_accessible_name("Start voice chat")
    assert not errors, errors
    assert page.evaluate("window.cspViolations") == []
    page.close()


def check_saved_search_with_invalid_url(browser, url, mobile):
    page = browser.new_page(viewport={"width": 360 if mobile else 1280, "height": 720},
                            is_mobile=mobile, has_touch=mobile)
    page.add_init_script(MOCK_MESSAGES + """
        delete URL.parse;
        window.localMarkdown = 'Records [1][2][3][4]';
        searchActivity[1].sources = [
            {number: 1, title: 'One', url: 'https://one.invalid/article'},
            {number: 2, title: 'Two', url: 'https://two.invalid/article'},
        ];
        searchActivity.push({id: 'next', name: 'web_search', status: 'completed', sources: [
            {number: 3, title: 'Invalid', url: 'bad URL'},
            {number: 4, title: 'Four', url: 'https://four.invalid/article'},
            {number: 5, title: 'Uncited', url: 'https://five.invalid/article'},
        ]});
    """)
    page.goto(url)
    if mobile:
        page.locator("#sidebar-toggle").click()
    page.get_by_role("button", name="Saved local", exact=True).click()
    reply = page.locator(".message.assistant")
    expect(reply.locator(":scope > .message-sources")).to_have_count(0)
    expect(reply.locator(".tool-activity .message-sources a")).to_have_text(["One", "Two", "Four", "Uncited"])
    expect(reply.locator("a[data-citation]")).to_have_text(["one.invalid", "two.invalid", "four.invalid"])
    expect(reply.locator(".message-text")).to_contain_text("[3]")
    page.close()


def check_delete_chat(browser, url, mobile):
    page = browser.new_page(viewport={"width": 360 if mobile else 1280, "height": 720},
                            is_mobile=mobile, has_touch=mobile, locale="nl-NL", timezone_id="Europe/Amsterdam")
    page.add_init_script(MOCK_MESSAGES)
    long_title = "A longer title for a saved chat with <b>literal</b> markup in it"
    page.add_init_script(f"window.longTitle = {json.dumps(long_title)}")
    page.goto(url)
    title = page.get_by_role("button", name="Saved copy", exact=True)
    if mobile:
        page.locator("#sidebar-toggle").tap()
        title.tap()
        expect(page.locator(".hover-tip")).to_be_hidden()
    else:
        long_chat = page.get_by_role("button", name=long_title, exact=True)
        long_chat.hover()
        tip = page.locator(".hover-tip")
        expect(tip).to_be_visible(timeout=1000)
        expect(tip).to_have_text(long_title)
        expect(tip).to_have_attribute("data-date", "18 dec 2026")
        sidebar = page.locator("#sidebar").bounding_box()
        row, box = long_chat.bounding_box(), tip.bounding_box()
        assert sidebar["x"] + sidebar["width"] <= box["x"] < 1280 - box["width"]
        assert abs(row["y"] + row["height"] / 2 - box["y"] - box["height"] / 2) <= 1
        page.keyboard.press("Escape")
        expect(tip).to_be_hidden()
        expect(long_chat).to_have_attribute("title", long_title)
        page.locator("#new-chat").hover()
        expect(tip).to_have_text("New conversation")
        assert tip.get_attribute("data-date") is None
        page.locator("#sidebar-toggle").click()
        expect(page.locator("#chat-history")).to_be_hidden()
        expect(page.locator("#new-chat")).to_be_visible()
        expect(page.locator("#open-settings")).to_be_visible()
        page.locator("#sidebar-toggle").click()
        title.hover()
        expect(tip).to_be_visible()
        title.click()
        expect(page.get_by_text("Saved prompt")).to_be_visible()
        page.wait_for_timeout(350)
        expect(tip).to_be_hidden()
    expect(page.get_by_text("Saved prompt")).to_be_visible()
    if mobile:
        page.locator("#sidebar-toggle").click()
    options = page.get_by_role("button", name="Options for Saved copy", exact=True)
    page.mouse.move(1, 1)
    expect(options).to_have_css("opacity", "1")
    assert options.evaluate("e => getComputedStyle(e, '::before').content") == ('"⋮"' if mobile else '"⋯"')
    expect(page.get_by_role("button", name="Options for Saved local")).to_have_css("opacity", "0")
    options.click()
    expect(page.locator("#chat-options button")).to_have_text(["Rename", "Delete chat"])
    rename = page.get_by_role("button", name="Rename", exact=True)
    rename.click()
    editor = page.get_by_role("dialog", name="Rename chat")
    name = editor.get_by_role("textbox", name="Chat name")
    expect(name).to_be_focused()
    expect(name).to_have_value("Saved copy")
    name.fill("Cancelled")
    page.keyboard.press("Escape")
    expect(options).to_be_focused()
    options.click()
    rename.click()
    expect(name).to_have_value("Saved copy")
    name.fill("   ")
    assert not name.evaluate("el => el.checkValidity()")
    name.fill("  My <b>chat</b>  ")
    page.evaluate("window.renameError = true")
    name.press("Enter")
    expect(editor.get_by_role("alert")).to_have_text("Try again.")
    page.evaluate("window.renameError = false; window.holdList = true")
    editor.get_by_role("button", name="Save").click()
    expect(editor).to_be_hidden()
    title = page.get_by_role("button", name="My <b>chat</b>", exact=True)
    expect(title).to_have_attribute("aria-current", "true")
    expect(title).to_have_attribute("title", "My <b>chat</b>")
    expect(title.locator("b")).to_have_count(0)
    expect(page.get_by_text("Saved prompt")).to_be_visible()
    options = page.get_by_role("button", name="Options for My <b>chat</b>", exact=True)
    expect(options).to_be_focused()
    remove = page.get_by_role("button", name="Delete chat", exact=True)
    dialog = page.get_by_role("dialog", name="Delete chat?")
    for key in ("Enter", "Escape"):
        options.click()
        remove.click()
        expect(dialog).to_have_accessible_description("You can’t undo this.")
        expect(dialog).not_to_contain_text("My <b>chat</b>")
        expect(dialog.get_by_role("button", name="Cancel")).to_be_focused()
        page.keyboard.press(key)
        expect(dialog).to_be_hidden()
        expect(options).to_be_focused()
        assert page.evaluate("window.deletedChats") == []
    options.click()
    remove.click()
    dialog.get_by_role("button", name="Delete", exact=True).click()
    expect(options).to_have_count(0)
    expect(page.get_by_text("Saved prompt")).to_have_count(0)
    expect(page.get_by_role("button", name="Saved local", exact=True)).to_be_visible()
    assert page.evaluate("window.deletedChats") == ["saved-copy"]
    page.close()


def check_new_chat_model(browser, url):
    page = browser.new_page(viewport={"width": 1440, "height": 850})
    page.add_init_script(MOCK_MESSAGES)
    page.goto(url, wait_until="domcontentloaded")
    model = page.locator("#chat-model")
    expect(model).to_have_text("test-gemma · Off")
    # The loaded models can change between opening the page and sending.
    page.evaluate("window.preferredModel = 'test-qwen'")
    page.locator("#message").fill("First message")
    page.locator("#composer-action").click()
    expect(page.get_by_text("Partial reply", exact=True)).to_be_visible()
    expect(model).to_have_text("Test Qwen · Extra high")
    assert page.evaluate("window.lastMessage.reasoning_effort") == "xhigh"
    page.evaluate("window.completeReply()")
    expect(page.locator("#composer-action")).to_have_accessible_name("Start voice chat")
    page.evaluate("window.preferredModel = 'test-gemma'; window.dispatchEvent(new Event('focus'))")
    expect(model).to_have_text("Test Qwen · Extra high")
    page.locator("#new-chat").click()
    expect(model).to_have_text("test-gemma · Off")
    page.close()


def check_model_load_navigation(browser, url):
    page = browser.new_page(viewport={"width": 1440, "height": 850})
    page.add_init_script(f"window.localMarkdown = {json.dumps(LOCAL_MARKDOWN)};\n{MOCK_MESSAGES}")
    page.goto(url, wait_until="domcontentloaded")
    model = page.locator("#chat-model")
    action = page.locator("#composer-action")
    menu = page.get_by_role("dialog", name="Select a model")
    model.click()
    menu.get_by_role("button", name="test-cold").click()
    expect(menu).to_be_hidden()
    expect(page.locator("#model-status")).to_have_text("Loading test-cold…")
    expect(action).to_be_disabled()

    page.get_by_role("button", name="Saved copy", exact=True).click()
    expect(page.get_by_text("Saved prompt", exact=True)).to_be_visible()
    expect(page.locator("#model-status")).to_be_empty()
    page.locator("#message").fill("Continue while the model loads")
    expect(action).to_be_enabled()
    action.click()
    expect(page.get_by_text("Partial reply", exact=True)).to_be_visible()
    assert page.evaluate("window.lastMessage.thinking") == "disabled"
    page.evaluate("window.completeReply()")
    expect(action).to_have_accessible_name("Start voice chat")

    page.evaluate("window.completeLoad(true)")
    model.click()
    expect(menu.get_by_role("button", name="test-cold")).to_have_attribute("aria-pressed", "false")
    expect(model).to_have_text("test-gemma · Off")
    page.close()


def check_reply_activity(browser, url, mobile):
    page = browser.new_page(
        permissions=["clipboard-read", "clipboard-write"],
        viewport={"width": 360 if mobile else 1440, "height": 850},
        is_mobile=mobile, has_touch=mobile, reduced_motion="reduce" if mobile else "no-preference",
    )
    page.add_init_script(MOCK_MESSAGES)
    try:
        page.goto(url, wait_until="domcontentloaded")
        draft = page.locator("#message")
        action = page.locator("#composer-action")
        draft.fill("Test reasoning")
        action.click()
        activity = page.locator(".message.assistant").last.locator(".tool-activity")
        summary = activity.locator(":scope > summary")
        dots = summary.locator(".activity-dots")
        chevron = summary.locator(".activity-chevron")
        expect(summary).to_contain_text("Working…")
        expect(summary).to_have_attribute("aria-disabled", "true")
        expect(dots).to_have_css("animation-name", "none" if mobile else "activity-spin")
        spinner = dots.evaluate_handle("el => el.getAnimations()[0] ?? null")
        expect(chevron).to_be_hidden()
        page.evaluate("window.pushActivity({type: 'reasoning_delta', round: 1, text: 'Read it. <b>First step</b>'})")
        expect(summary).to_contain_text("Thinking…")
        if mobile:
            for control in (summary, action, page.locator("#add-files"), page.locator("#chat-model")):
                expect(control).to_have_css("-webkit-tap-highlight-color", "rgba(0, 0, 0, 0)")
        expect(activity.locator(".reply-reasoning")).to_have_text("Read it. <b>First step</b>")
        expect(summary).not_to_contain_text("First step")
        expect(chevron).to_be_visible()
        expect(chevron).to_have_css("transform", "matrix(0.707107, 0.707107, -0.707107, 0.707107, 0, 0)")
        assert chevron.bounding_box()["x"] >= summary.locator(".activity-elapsed").bounding_box()["x"]
        expect(activity).to_have_js_property("open", False)
        summary.click()
        expect(chevron).to_have_css("transform", "matrix(-0.707107, 0.707107, -0.707107, -0.707107, 0, 0)")
        expect(activity.locator(".reply-reasoning")).to_have_text("Read it. <b>First step</b>")
        expect(activity.locator(".reply-reasoning b")).to_have_count(0)
        page.evaluate("""window.pushActivity({
            type: 'tool_call', round: 1, id: 'check', name: 'bash', status: 'waiting',
        })""")
        expect(summary).to_contain_text("Waiting for sandbox…")
        expect(activity.locator("tbody tr")).to_have_count(1)
        page.evaluate("""window.pushActivity({
            type: 'tool_call', round: 1, id: 'check', name: 'bash', status: 'started',
        })""")
        expect(summary).to_contain_text("Running Bash…")
        expect(activity.locator("tbody tr")).to_have_count(1)
        assert dots.evaluate("(el, spinner) => (el.getAnimations()[0] ?? null) === spinner", spinner)
        page.evaluate("""[
            {type: 'tool_call', round: 1, id: 'check', name: 'bash', status: 'failed', error: 'Short diagnostic'},
            {type: 'model_round', round: 2},
        ].forEach(window.pushActivity)""")
        expect(summary).to_contain_text("Working…")
        assert dots.evaluate("(el, spinner) => (el.getAnimations()[0] ?? null) === spinner", spinner)
        page.evaluate("window.pushActivity({type: 'reasoning_delta', round: 2, text: 'Try a second approach.'})")
        expect(activity.locator(".reply-reasoning").last).to_have_text("Try a second approach.")
        copy = activity.locator(".reasoning-copy")
        expect(copy).to_have_count(0)
        page.evaluate("window.completeActivity()")
        expect(summary).to_contain_text("1 tool call · 1 failed")
        expect(activity).to_have_js_property("open", True)
        expect(activity.locator(".reply-round")).to_have_count(2)
        expect(copy).to_have_accessible_name("Copy reasoning")
        if mobile:
            left = activity.locator(".reply-reasoning").last.bounding_box()["x"]
            assert abs(copy.locator("svg").first.bounding_box()["x"] - left) < 1
        copy.click()
        assert page.evaluate("navigator.clipboard.readText()") == "Read it. <b>First step</b>\n\nTry a second approach."
        summary.click()
        expect(copy).to_be_hidden()
        expect(page.get_by_text("Verified result.", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")

        for thinking in (False, True):
            draft.fill("Test reasoning")
            action.click()
            expect(summary).to_contain_text("Working…")
            if thinking:
                page.evaluate("window.pushActivity({type: 'reasoning_delta', round: 1, text: 'Just thinking.'})")
                expect(summary).to_contain_text("Thinking…")
            action.click()
            expect(draft).to_have_value("Test reasoning")
            expect(page.locator(".message.user")).to_have_count(1)
            expect(page.locator(".message.assistant")).to_have_count(1)

        draft.fill("Test reasoning")
        action.click()
        expect(summary).to_contain_text("Working…")
        page.evaluate("window.pushActivity({type: 'reasoning_delta', round: 1, text: 'Keep my partial reasoning.'})")
        expect(activity.locator(".reply-reasoning")).to_have_text("Keep my partial reasoning.")
        page.evaluate("window.pushActivity({type: 'delta', text: 'First tip.'})")
        expect(page.get_by_text("First tip.", exact=True)).to_be_visible()
        page.evaluate("window.saveReply('First tip. Second tip.')")
        action.click()
        expect(summary).to_contain_text("Interrupted")
        expect(page.get_by_text("First tip. Second tip.", exact=True)).to_be_visible()
        expect(draft).to_have_value("")
        expect(activity).to_have_js_property("open", False)
        summary.click()
        expect(activity.locator(".reply-reasoning")).to_have_text("Keep my partial reasoning.")

        draft.fill("Test reasoning")
        action.click()
        expect(summary).to_contain_text("Working…")
        page.evaluate("window.pushActivity({type: 'delta', text: 'Checking the file.'})")
        page.evaluate("""window.pushActivity({
            type: 'tool_call', round: 1, id: 'queued', name: 'bash', status: 'waiting',
        })""")
        expect(summary).to_contain_text("Waiting for sandbox…")
        page.evaluate("""window.saveReply('Checking the file.', true, [
            {id: 'queued', round: 1, name: 'bash', status: 'interrupted'},
        ])""")
        action.click()
        expect(summary).to_contain_text("Interrupted")
        summary.click()
        expect(activity.locator("tbody tr")).to_contain_text("Interrupted")

        draft.fill("Test reasoning")
        action.click()
        expect(summary).to_contain_text("Working…")
        page.evaluate("window.saveReply('Saved before the first delta.')")
        action.click()
        expect(summary).to_contain_text("Interrupted")
        expect(page.get_by_text("Saved before the first delta.", exact=True)).to_be_visible()
        expect(draft).to_have_value("")

        draft.fill("Test reasoning")
        action.click()
        expect(summary).to_contain_text("Working…")
        page.evaluate("""() => {
            window.saveReply('Calculating.', true, [
                {type: 'tool_call', id: 'calculate', name: 'bash', status: 'interrupted'},
            ]);
            window.dropReply();
        }""")
        expect(summary).to_contain_text("Interrupted")
        expect(page.get_by_text("Calculating.", exact=True)).to_be_visible()
        expect(draft).to_have_value("")
        summary.click()
        expect(activity.locator("tbody tr")).to_contain_text("Interrupted")

        draft.fill("Test reasoning")
        action.click()
        expect(summary).to_contain_text("Working…")
        page.evaluate("window.saveReply('Completed before disconnect.', false); window.dropReply()")
        expect(page.get_by_text("Completed before disconnect.", exact=True)).to_be_visible()
        expect(draft).to_have_value("")
        expect(activity).to_be_hidden()

        for cut in range(8):
            draft.fill("Test reasoning")
            action.click()
            expect(summary).to_contain_text("Working…")
            page.evaluate("""cut => {
                const search = {type: 'tool_call', round: 1, id: 'one', name: 'web_search',
                                arguments: {query: 'News', language: 'nl'}, query: 'News lang:nl'};
                const results = {type: 'tool_call', round: 1, id: 'one', name: 'web_search', status: 'completed',
                                 sources: [{number: 7, url: 'https://www.nos.nl/article', title: 'News'}]};
                const failed = {type: 'tool_call', round: 1, id: 'bad', name: 'bash', status: 'failed',
                                error: 'Bash failed.'};
                const second = {type: 'tool_call', round: 1, id: 'two', name: 'web_search', status: 'completed',
                                sources: [
                    {number: 8, url: 'https://news.example.org/item', title: 'More news'},
                    {number: 9, url: 'javascript:alert(1)', title: 'Invalid'},
                ]};
                const python = {type: 'tool_call', round: 1, id: 'bad', name: 'bash'};
                const events = [
                    {...search, status: 'started'}, {...python, status: 'waiting'},
                    {type: 'tool_call', round: 1, id: 'two', name: 'web_search', status: 'started'},
                    results, {...python, status: 'started'}, failed, second,
                ];
                events.slice(0, cut).forEach(window.pushActivity);
                window.saveReply('News [7][8]. Old [1]. arr[7] `[7]` [7](https://other.invalid) [9]', false,
                                 [{...search, ...results}, failed, second]);
                window.dropReply();
            }""", cut)
            recovered = page.locator(".message.assistant").last
            content = recovered.locator(".message-text")
            expect(content.locator("a[data-citation]")).to_have_text(["nos.nl", "news.example.org"])
            expect(content).to_contain_text("Old [1]. arr[7] [7] 7 [9]")
            expect(content.locator("code")).to_have_text("[7]")
            expect(content.get_by_role("link", name="7", exact=True)).to_have_attribute("href", "https://other.invalid")
            expect(recovered.locator('a[href^="javascript:"]')).to_have_count(0)
            expect(recovered.locator("tbody tr")).to_have_count(3)
            expect(recovered.locator("tbody summary")).to_have_text(["News lang:nl"])
            expect(recovered.locator("tbody p")).to_have_text(["Bash failed."])
            expect(recovered.locator("tbody a")).to_have_text(["News", "More news"])
            expect(summary).to_contain_text("3 tool calls · 1 failed")

        draft.fill("Test reasoning")
        action.click()
        expect(summary).to_contain_text("Working…")
        page.evaluate("""() => {
            const rows = [
                {id: 'a', name: 'bash', status: 'completed', exit_code: 7},
                {id: 'b', name: 'bash', status: 'completed', truncated: true, stopped: false},
                {id: 'c', name: 'bash', status: 'failed', truncated: true, stopped: true},
                {id: 'd', name: 'bash', status: 'cancelled'},
            ];
            for (const row of rows) window.pushActivity({type: 'tool_call', ...row});
            window.saveReply('Four outcomes.', false, rows);
        }""")
        statuses = activity.locator("tbody tr td:last-child")
        labels = ["Done · exit 7", "Output shortened", "Failed · output limit", "Cancelled"]
        expect(statuses).to_have_text(labels)
        page.evaluate("window.dropReply()")
        expect(page.get_by_text("Four outcomes.", exact=True)).to_be_visible()
        expect(statuses).to_have_text(labels)
        expect(summary).to_contain_text("4 tool calls · 1 failed")
        expect(page.locator(".message.assistant").last.locator(".reply-notice")).to_have_count(0)

        notice = "The answer was cut short because the model reached its output limit."
        reply = page.locator(".message.assistant").last
        for prompt in ("Cut short", "Recover cut short"):
            draft.fill(prompt)
            action.click()
            expect(reply.locator(".reply-notice")).to_have_text(notice)
            expect(reply.locator(".message-text")).to_have_text("An unfinished sentence")
            expect(draft).to_have_value("")

        log = page.locator("#chat-log")
        assert log.evaluate("el => el.scrollHeight > el.clientHeight && el.getBoundingClientRect().bottom === innerHeight")
        log.evaluate("el => el.scrollTop = el.scrollHeight")
        draft.fill("A longer draft\n" * 10)
        page.wait_for_function("""() => document.querySelector('.assistant:last-child .reply-notice')
            .getBoundingClientRect().bottom <= document.querySelector('.composer').getBoundingClientRect().top""")
        position = draft.bounding_box()["y"]
        log.evaluate("el => el.scrollTop = 0")
        assert abs(draft.bounding_box()["y"] - position) < 1

        draft.fill("Test reasoning")
        action.click()
        expect(summary).to_contain_text("Working…")
        page.evaluate("window.recoveryState = 'unsaved'; window.dropReply()")
        expect(page.locator(".message.assistant").last.locator(".reply-notice")).to_contain_text(
            "This reply could not be saved. Files may have changed."
        )
        expect(draft).to_have_value("")
        draft.fill("Test reasoning")
        action.click()
        expect(summary).to_contain_text("Working…")
        page.evaluate("window.failWait = true; window.dropReply()")
        expect(summary).to_contain_text("Unconfirmed")
        expect(draft).to_have_value("")
        if mobile:
            page.locator("#sidebar-toggle").click()
        page.get_by_role("button", name="Saved local", exact=True).click()
        expect(page.locator(".message.assistant")).to_have_count(1)
        expect(reply.locator(".reply-notice")).to_have_text(notice)
        expect(reply.locator(".message-text")).to_have_text("An unfinished sentence")
    finally:
        page.close()


def check_failed_tool_reply(browser, url):
    for dev in (False, True):
        page = browser.new_page(viewport={"width": 1440, "height": 850})
        page.add_init_script(MOCK_MESSAGES)
        try:
            page.goto(url + ("?dev" if dev else ""), wait_until="domcontentloaded")
            page.locator("#message").fill("Test a failed tool")
            page.locator("#composer-action").click()
            reply = page.locator(".message.assistant").last
            expect(reply.locator(".message-text")).to_have_text("The first calculation worked.")
            expect(reply.locator(".reply-notice")).to_contain_text("OmniChat couldn’t finish this reply.")
            expect(page.locator("#chat-status")).to_be_empty()
            expect(reply).to_have_attribute("data-turn-id", "82")
            expect(reply.locator(".reply-notice")).to_contain_text("File changes were saved.")
            expect(reply.locator(".reply-notice")).to_contain_text("You can ask to continue.")
            expect(page.locator("#message")).to_have_value("")
            expect(reply).not_to_contain_text("llm-pool requested an unavailable tool.")
            expect(reply.locator(".inspect-turn")).to_have_count(int(dev))

            page.locator("#message").fill("Test context limit")
            page.locator("#composer-action").click()
            expect(reply.locator(".reply-notice")).to_have_text(
                "This request exceeds the model’s context limit. Try sending less text or starting a new chat. "
                "This turn will be left out of later messages."
            )
            expect(page.locator("#chat-status")).to_be_empty()
            expect(page.locator("#message")).to_have_value("Test context limit")

            page.locator("#message").fill("Test a partial timeout")
            page.locator("#composer-action").click()
            expect(reply.locator(".message-text")).to_have_text("Partial reply")
            page.evaluate("window.failReply({turn_id: 84, turn_status: 'interrupted', code: 'timeout'})")
            expect(reply.locator(".reply-notice")).to_have_text("The reply timed out. You can ask to continue.")
            expect(page.locator("#message")).to_have_value("")
            expect(reply).to_have_attribute("data-turn-id", "84")

            page.locator("#message").fill("Test repeated ID")
            page.locator("#composer-action").click()
            expect(reply).to_have_attribute("data-turn-id", "85")
            statuses = page.locator('[data-turn-id="85"] .reply-round tbody tr td:last-child')
            expect(statuses).to_have_text(["Done", "Interrupted"])

            page.evaluate("""window.savedSearchTurns = [{
              id: 85, status: 'interrupted', error_code: 'model_error', user: 'Test repeated ID',
              assistant: '', tool_activity: window.repeatedActivity.slice(1),
            }, {
              id: 83, status: 'failed', error_code: 'timeout', user: 'Unanswered question',
              assistant: '', tool_activity: [], files: 'unknown',
            }]""")
            page.get_by_role("button", name="Saved local", exact=True).click()
            expect(reply).to_have_attribute("data-turn-id", "83")
            expect(page.locator('[data-turn-id="85"] .reply-notice')).to_contain_text("You can ask to continue.")
            expect(statuses).to_have_text(["Done", "Interrupted"])
            expect(reply.locator(".reply-notice")).to_have_text(
                "The reply took too long. This turn will be left out of later messages. Files may have changed."
            )
            expect(reply.locator(".message-copy")).to_have_count(0)
        finally:
            page.close()


def check_math(browser, url, mobile):
    page = browser.new_page(
        viewport={"width": 360 if mobile else 1440, "height": 850},
        is_mobile=mobile, has_touch=mobile,
        permissions=["clipboard-read", "clipboard-write"],
    )
    errors = []
    external_requests = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("https://math.example.invalid/**", lambda route: (external_requests.append(route.request.url), route.abort()))
    page.add_init_script(
        f"{RECORD_CSP_VIOLATIONS}\nwindow.mathDelta = {json.dumps(MATH_DELTA)}; "
        f"window.mathReply = {json.dumps(MATH_REPLY)};\n{MOCK_MESSAGES}"
    )
    page.goto(url, wait_until="domcontentloaded")
    page.locator("#message").fill("Show formulas")
    page.locator("#composer-action").click()
    answer = page.locator(".message.assistant .message-markdown")
    expect(answer).to_contain_text("Euler's product formula")
    expect(answer.locator(".katex")).to_have_count(0)
    page.evaluate("window.completeReply()")
    expect(answer.locator(".katex")).to_have_count(13)
    expect(answer.locator("ol > li .katex")).to_have_count(10)
    expect(answer.locator("math annotation").first).to_contain_text(r"\prod_{p \text{ prime}}")
    expect(answer.locator("code")).to_have_text(["$x^2$", "$$x^2$$\n"])
    expect(answer).to_contain_text("Het kost $10 of $20. De tekst $5 is letterlijk.")
    expect(answer).to_contain_text("Zie bron [1] en arr[0]. Het commando is echo $HOME/$USER.")
    expect(answer).to_contain_text(r"$\notAFormula{x}$")
    assert page.evaluate("async () => (await document.fonts.load('16px KaTeX_Main')).length") > 0
    assert answer.evaluate("(el) => el.scrollWidth === el.clientWidth")
    if mobile:
        assert answer.locator(".katex-display").last.evaluate("(el) => el.scrollWidth > el.clientWidth")

    copy = page.locator(".message.assistant .message-copy")
    copy.click()
    expect(copy).to_have_accessible_name("Copied")
    assert page.evaluate("navigator.clipboard.readText()") == MATH_REPLY

    if mobile:
        page.locator("#sidebar-toggle").click()
    page.locator("#new-chat").click()
    if mobile:
        page.locator("#sidebar-toggle").click()
    page.get_by_role("button", name="Show formulas", exact=True).click()
    expect(page.locator(".message.user pre code")).to_have_text("const x = 1;")
    expect(answer.locator(".katex")).to_have_count(13)

    page.evaluate(r"""async () => {
        const path = new URL(document.querySelector('script[type="module"]').src);
        const { renderAssistantMarkdown } = await import(new URL('workflows/chat/markdown.js', path));
        const text = String.raw`$x^2$ $\href{https://math.example.invalid/link}{Link}$
            $\includegraphics{https://math.example.invalid/img}$ [link](https://math.example.invalid/markdown)`;
        const fragment = renderAssistantMarkdown(text);
        if (!fragment.querySelector('math') || fragment.querySelector('.katex a, img, image, .katex [href], [src]')) {
            throw new Error('Formula rendering exposed a link or image');
        }
        if (fragment.querySelector('a')?.getAttribute('href') !== 'https://math.example.invalid/markdown') {
            throw new Error('Ordinary Markdown link is missing');
        }
        document.querySelector('.message-markdown').append(fragment);
    }""")
    assert not errors, errors
    assert not external_requests, external_requests
    assert page.evaluate("window.cspViolations") == []
    page.close()


def check_uploads(browser, url, mobile):
    page = browser.new_page(viewport={"width": 360 if mobile else 1440, "height": 850},
                            is_mobile=mobile, has_touch=mobile)
    if mobile:
        page.add_init_script("window.showOpenFilePicker = undefined")
    page.add_init_script(MOCK_MESSAGES + """
        const chatFetch = window.fetch;
        window.writes = [];
        window.fetch = async (path, options) => {
          if (options?.method === 'PUT' && path.includes('/input/')) {
            writes.push([path, await options.body.text(), options.headers['Content-Type']]);
            if (path.endsWith('two.csv')) {
              if (writes.length === 4) return new Promise((resolve, reject) => {
                options.signal.addEventListener('abort', () => reject(options.signal.reason), {once: true});
                document.body.dataset.uploading = 'two.csv';
              });
              const status = writes.length === 3 ? 503 : 409;
              return Response.json({detail: 'Try again.'}, {status});
            }
            return Response.json({name: decodeURIComponent(path.split('/').pop().split('?')[0]).normalize('NFC')});
          }
          if (options?.method === 'POST') writes.push(path);
          return chatFetch(path, options);
        };
    """)
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.evaluate("document.body.dataset.files = '1'")
        draft = page.locator("#message")
        draft.fill("Total per product")
        with page.expect_file_chooser() as picker:
            page.get_by_role("button", name="Add files").click()
        assert picker.value.is_multiple()
        assert picker.value.element.evaluate("input => input.isConnected && input.hidden")
        picker.value.set_files([
            {"name": name, "mimeType": "text/plain", "buffer": data}
            for name, data in [("cafe\u0301 + A.csv", b"first"), ("two.csv", b"second"), ("remove.txt", b"skip")]
        ])
        rows = page.locator("#uploads li")
        expect(rows).to_have_count(3)
        assert not picker.value.element.evaluate("input => input.isConnected")
        with page.expect_file_chooser() as cancelled:
            page.get_by_role("button", name="Add files").click()
        cancelled.value.element.dispatch_event("cancel")
        assert not cancelled.value.element.evaluate("input => input.isConnected")
        expect(rows).to_have_count(3)
        rows.last.get_by_role("button").click()
        expect(rows).to_have_count(2)
        assert page.evaluate("writes") == []
        assert page.locator("#message-form").evaluate("(el) => el.scrollWidth <= el.clientWidth")
        send = page.locator("#composer-action")
        send.click()
        expect(page.locator("#chat-status")).to_have_text("“two.csv” — Try again.")
        expect(draft).to_have_value("Total per product")
        expect(page.locator("#uploads li[data-saved]")).to_have_count(1)
        expect(page.locator(".message.user")).to_have_count(0)
        send.click()
        expect(page.locator("body")).to_have_attribute("data-uploading", "two.csv")
        page.get_by_role("button", name="Stop reply").click()
        expect(draft).to_be_editable()
        expect(draft).to_have_value("Total per product")
        expect(rows).to_have_count(2)
        expect(page.locator("#uploads li[data-saved]")).to_have_count(1)
        page.once("dialog", lambda dialog: dialog.dismiss())
        send.click()
        expect(page.locator("#chat-status")).to_contain_text("existing file was kept")
        expect(draft).to_have_value("Total per product")
        page.once("dialog", lambda dialog: dialog.accept())
        send.click()
        expect(page.get_by_text("Partial reply")).to_be_visible()
        assert page.evaluate("window.lastMessage.uploads") == ["café + A.csv", "two.csv"]
        sent = page.locator(".message.user").last
        expect(rows).to_have_count(0)
        expect(sent.locator(".sent-files bdi")).to_have_text(["café + A.csv", "two.csv"])
        expect(sent.locator(".message-text")).to_have_text("Total per product")
        calls = page.evaluate("writes")
        assert calls[0] == "/api/conversations" and calls[-1] == "/api/conversations/composer-test/messages"
        assert len(calls) == 8 and [c[1] for c in calls[1:-1]] == ["first"] + ["second"] * 5
        assert all(c[2] == "application/octet-stream" for c in calls[1:-1])
        assert calls[-2][0].endswith("/input/two.csv?replace=true")
        assert all("replace" not in c[0] for c in calls[1:-2])
        for error in ({"turn_id": 25, "code": "timeout"}, {"unsaved": True, "files": "unchanged"}):
            previous = page.evaluate("window.lastMessage.request_id")
            page.evaluate("error => window.failReply(error)", error)
            expect(draft).to_have_value("Total per product")
            expect(page.locator("#uploads li[data-saved]")).to_have_count(2)
            if error.get("unsaved"):
                expect(page.locator(".reply-notice").last).to_have_text("This reply could not be saved. Save failed.")
            send.click()
            page.wait_for_function("id => window.lastMessage.request_id !== id", arg=previous)
            assert page.evaluate("window.lastMessage.uploads") == ["café + A.csv", "two.csv"]
            assert page.evaluate("writes.filter(Array.isArray).length") == 6
            expect(rows).to_have_count(0)
            expect(sent.locator(".sent-files bdi")).to_have_text(["café + A.csv", "two.csv"])
        page.evaluate("window.completeReply()")
        expect(rows).to_have_count(0)
        draft.fill("Follow-up")
        send.click()
        expect(page.locator(".message.assistant")).to_have_count(4)
        expect(page.locator(".message.assistant").last.locator(".message-text")).to_have_text("Partial reply")
        assert page.evaluate("window.lastMessage.text") == "Follow-up"
        assert "uploads" not in page.evaluate("window.lastMessage")
        expect(sent.locator(".sent-files")).to_have_count(0)
    finally:
        page.close()


def check_download_links(browser, url):
    page = browser.new_page()
    markdown = (
        "[CSV](<attachment:/output/maart 2026/café + Q&A.csv>) "
        "[Encoded](attachment:/output/maart%202026/caf%C3%A9%20%2B%20Q%26A.csv) "
        "[Web](https://example.invalid/) "
        "`[Code](attachment:/output/a)` ![Image](attachment:/output/a) "
        "[Input](attachment:/input/a) [Other](attachment://output/a) [Script](javascript:alert(1)) "
    )
    for path in ("", "a//b", "../a", "a/%2e%2e/b", "%252e%252e/a", "a%2fb", "a%5Cb", "a%00b",
                 "a%FF", "a?b", "a#b", "a%23b", "a%25b", "é" * 128, "a/" * 16 + "b", "/".join(["a" * 255] * 4)):
        markdown += f"[Invalid](<attachment:/output/{path}>) "
    page.add_init_script(f"window.localMarkdown = {json.dumps(markdown)};\n{MOCK_MESSAGES}")
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.evaluate("document.body.dataset.files = '1'")
        page.locator("#message").fill("Search")
        page.locator("#composer-action").click()
        links = page.locator(".message-markdown a[href]")

        def verify(chat):
            target = f"/api/conversations/{chat}/output/maart%202026/caf%C3%A9%20%2B%20Q%26A.csv"
            expect(links).to_have_count(3)
            expect(links.nth(0)).to_have_attribute("href", target)
            expect(links.nth(1)).to_have_attribute("href", target)
            expect(page.locator(".message-markdown a[download]:not([target])")).to_have_count(2)
            expect(links.nth(2)).to_have_attribute("href", "https://example.invalid/")
            expect(links.nth(2)).to_have_attribute("target", "_blank")
            assert links.nth(2).get_attribute("download") is None

        verify("composer-test")
        page.evaluate("window.completeSearch()")
        page.get_by_role("button", name="Saved local", exact=True).click()
        verify("saved-local")
        page.evaluate("""async () => {
            const path = new URL(document.querySelector('script[type="module"]').src);
            const { renderAssistantMarkdown } = await import(new URL('workflows/chat/markdown.js', path));
            const text = '[Download](attachment:/output/a)';
            if (renderAssistantMarkdown(text, null).querySelector('a[href]')) throw Error('Temporary chat link');
            document.body.dataset.files = '0';
            if (renderAssistantMarkdown(text, 'saved-local').querySelector('a[href]')) throw Error('Disabled link');
        }""")
    finally:
        page.close()


def check_content_policy(browser, url):
    page = browser.new_page()
    page.add_init_script(RECORD_CSP_VIOLATIONS)
    forwarded = []

    def record_request(route):
        forwarded.append(route.request.url)
        route.abort()

    page.route("https://csp-check.example.invalid/**", record_request)
    page.goto(url, wait_until="domcontentloaded")
    page.evaluate("""() => {
        const origin = 'https://csp-check.example.invalid';
        for (const tag of ['img', 'script', 'iframe']) {
            const element = document.createElement(tag);
            element.src = origin + '/' + tag;
            document.body.append(element);
        }
        fetch(origin + '/connection').catch(() => {});
    }""")
    page.wait_for_function("""() =>
        ['img-src', 'script-src-elem', 'frame-src', 'connect-src']
            .every((directive) => window.cspViolations.includes(directive))
    """)
    assert not forwarded, forwarded
    page.close()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8016/")
    parser.add_argument("--chromium")
    args = parser.parse_args()
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch(
            executable_path=args.chromium, chromium_sandbox=True,
            args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"],
        )
        for mobile in (False, True):
            check_uploads(chromium, args.url, mobile)
            print(f"{'Mobile' if mobile else 'Desktop'}: uploads, retry and replacement")
            check_composer(chromium, args.url, mobile)
            check_saved_search_with_invalid_url(chromium, args.url, mobile)
            check_delete_chat(chromium, args.url, mobile)
            print(f"{'Mobile' if mobile else 'Desktop'}: composer controls, saved citations and message copy")
            check_math(chromium, args.url, mobile)
            print(f"{'Mobile' if mobile else 'Desktop'}: streamed and saved LaTeX")
            check_reply_activity(chromium, args.url, mobile)
            print(f"{'Mobile' if mobile else 'Desktop'}: reasoning, tools and stop")
        check_new_chat_model(chromium, args.url)
        check_model_load_navigation(chromium, args.url)
        print("Desktop: another chat can send while a model is loading")
        check_failed_tool_reply(chromium, args.url)
        print("Browser retains partial replies and hides technical errors")
        check_download_links(chromium, args.url)
        print("Streamed and saved download links")
        check_content_policy(chromium, args.url)
        print("Browser blocked external images, scripts, frames and fetch")
        chromium.close()
