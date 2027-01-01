"""Opt-in Chromium checks for Files. Simulate all API responses, including delayed listings."""

from argparse import ArgumentParser
from base64 import b64decode
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

from playwright.sync_api import expect, sync_playwright

from composer_actions import RECORD_CSP_VIOLATIONS
from inspector_trace import exchange
from pdf_samples import check_pdf, paragraph_pdf
from saved_turn import SAVED


def drag_divider(page, handle, dx):
    area = handle.bounding_box()
    x = area["x"] + area["width"] / 2
    page.mouse.move(x, 24)
    page.mouse.down()
    page.mouse.move(x + dx, 48, steps=4)
    page.mouse.up()


def check_images(page, panel, listing, mobile, screenshots):
    preview = panel.locator(".file-preview")
    back = panel.get_by_role("button", name="Back to Files")
    download = panel.get_by_role("button", name="Download", exact=True)
    data = b64decode(page.evaluate("""() => {
        const c = document.createElement('canvas');
        c.width = 1200;
        c.height = 800;
        const ctx = c.getContext('2d');
        ctx.fillStyle = '#b7d8f4';
        ctx.fillRect(0, 0, 1200, 800);
        ctx.fillStyle = '#15454f';
        ctx.font = '56px sans-serif';
        ctx.fillText('Texel', 60, 120);
        return c.toDataURL().split(',')[1];
    }"""))
    page.route("**/input/photo.png", lambda route: route.fulfill(content_type="application/octet-stream", body=data))
    listing["input"].append({"path": "photo.png", "size": len(data)})
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    view = panel.get_by_role("button", name="Open /input/photo.png")
    view.click()
    image = preview.get_by_role("img", name="photo.png")
    expect(image).to_be_visible()
    expect(preview).to_contain_text("1200 × 800")
    frame = preview.locator(".image-frame")
    assert frame.evaluate("f => f.scrollWidth === f.clientWidth && f.scrollHeight === f.clientHeight")
    assert abs(image.bounding_box()["width"] / image.bounding_box()["height"] - 1.5) < .02
    assert image.evaluate("c => Math.abs(c.width - Math.min(1200, c.clientWidth * devicePixelRatio)) <= 2")
    if screenshots:
        page.screenshot(path=screenshots / ("photo-mobile.png" if mobile else "photo-desktop.png"))
    actual = preview.get_by_role("button", name="Actual size")
    if mobile:
        actual.tap()
    else:
        actual.press("Enter")
    expect(actual).to_have_attribute("aria-pressed", "true")
    expect(image).to_have_css("width", "1200px")
    assert image.evaluate("c => c.width === 1200 && c.height === 800")
    frame.press("End")
    assert frame.evaluate("f => f.scrollWidth > f.clientWidth")
    preview.get_by_role("button", name="Fit", exact=True).click()
    expect(actual).to_have_attribute("aria-pressed", "false")
    expect(image).not_to_have_css("width", "1200px")
    assert frame.evaluate("f => !f.scrollLeft && !f.scrollTop")
    with page.expect_download() as downloaded:
        download.click()
    assert downloaded.value.path().read_bytes() == data
    back.click()
    expect(view).to_be_focused()
    data = b'<svg xmlns="http://www.w3.org/2000/svg"><image href="/never-load"/></svg>'
    view.click()
    expect(preview).to_contain_text("Could not display")
    expect(preview.locator("canvas, img, svg")).to_have_count(0)
    with page.expect_download() as downloaded:
        download.click()
    assert downloaded.value.path().read_bytes() == data
    listing["input"].pop()
    back.click()
    expect(panel.locator(".file-groups bdi")).to_have_count(2)


def check_documents(page, panel, listing, screenshots, mobile):
    preview = panel.locator(".file-preview")
    back = panel.get_by_role("button", name="Back to Files")
    raw = preview.get_by_role("button", name="Source")
    data = r"""# Observations

The area is $A = \pi r^2$.

$$
\frac{1}{2} \int_0^1 x\,dx
$$

[site](https://example.invalid/never) ![harbour](https://example.invalid/picture)
[file](attachment:/output/chat.json) [1] <img src="/never-load" onerror="alert(1)">

$$\href{https://example.invalid}{unsafe}$$
""".encode()
    attempted = []

    def reject(route):
        attempted.append(route.request.url)
        route.abort()

    page.route("https://example.invalid/**", reject)
    page.route("**/never-load", reject)
    page.route("**/output/notes.md", lambda route: route.fulfill(content_type="application/octet-stream", body=data))
    listing["output"].append({"path": "notes.md", "size": len(data)})
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    view = panel.get_by_role("button", name="Open /output/notes.md")
    view.click()
    article = preview.locator("article")
    expect(article.get_by_role("heading")).to_have_text("Observations")
    expect(article.locator("p .katex")).to_have_count(1)
    expect(article.locator(".katex-display .katex").first).to_be_visible()
    expect(article).to_contain_text('site harbour file [1] <img src="/never-load"')
    expect(article.locator("a, img, image, [href], [src], [data-download], [data-citation], script")).to_have_count(0)
    if screenshots:
        page.screenshot(path=screenshots / ("md-phone.png" if mobile else "md-desktop.png"))
    raw.click()
    expect(article).to_be_hidden()
    assert preview.locator("pre").text_content() == data.decode()
    preview.get_by_role("button", name="Preview").click()
    expect(article).to_be_visible()
    back.click()
    data = b"$x$ " * 900
    view.click()
    expect(article.locator(".katex")).to_have_count(900)
    back.click()
    for data in (b"$x$ " * 1200, (b"$" + b"x_1+" * 1000 + b"x$ ") * 9):
        view.click()
        expect(preview).to_contain_text("Showing the source")
        expect(preview.locator(".katex")).to_have_count(0)
        assert preview.locator("pre").text_content() == data.decode()
        back.click()
    data = b"# Too long\n\n" + b"x" * (256 * 1024)
    view.click()
    expect(preview).to_contain_text("256 KiB")
    expect(preview.locator("article, button")).to_have_count(0)
    listing["output"].pop()
    back.click()
    expect(panel.locator(".file-groups bdi")).to_have_count(2)
    assert not attempted


def check_html(page, panel, listing):
    preview = panel.locator(".file-preview")
    data = b'<!DOCTYPE html><button onclick="this.textContent=7+5">7 + 5</button>'
    page.route("**/output/example.html", lambda route: route.fulfill(content_type="application/octet-stream", body=data))
    listing["output"].append({"path": "example.html", "size": len(data)})
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    panel.get_by_role("button", name="Open /output/example.html").click()
    expect(preview.locator("pre")).to_have_text(data.decode())
    expect(preview.locator("iframe")).to_have_count(0)
    supported = page.evaluate("""async () => {
        if (!document.body.dataset.preview) return false;
        const css = document.querySelector('link[href$="/foundation/file-viewer/style.css"]');
        return (await import(new URL("html.js", css.href))).supportsPreview();
    }""")
    if supported:
        start = preview.get_by_role("button", name="Preview", exact=True)
        wrapper = page.evaluate("document.body.dataset.preview") + "/"
        page.route(wrapper, lambda r: r.fulfill(content_type="text/html", body="<!doctype html>"), times=1)
        entry = page.evaluate("navigation.currentEntry.key")
        start.click()
        expect(preview.get_by_role("status")).to_contain_text("Checking preview isolation")
        expect(preview.locator("pre")).to_be_visible()
        expect(preview.locator("iframe")).to_be_hidden()
        expect(preview.get_by_role("button", name="Source")).to_have_attribute("aria-pressed", "true")
        expect(preview.get_by_role("status")).to_contain_text("Could not verify preview isolation", timeout=2500)
        expect(preview.locator("iframe")).to_have_count(0)
        page.wait_for_function("key => navigation.currentEntry.key === key", arg=entry)
        start.click()
        inner = preview.frame_locator("iframe").frame_locator("iframe")
        key = inner.get_by_role("button")
        key.click()
        expect(key).to_have_text("12")
        preview.get_by_role("button", name="Restart").click()
        expect(key).to_have_text("7 + 5")
        page.go_back()
        expect(preview.locator("iframe")).to_have_count(0)
        expect(preview.locator("pre")).to_be_visible()
        page.go_forward()
        expect(preview.locator("iframe")).to_have_count(0)
        start.click()
        expect(key).to_have_text("7 + 5")
        panel.get_by_role("button", name="Close Files").click()
        expect(panel).to_be_hidden()
        expect(preview.locator("iframe")).to_have_count(0)
        toggle = page.locator("#files-toggle")
        for revisit in (False, True):
            toggle.click()
            panel.get_by_role("button", name="Open /output/example.html").click()
            start.click()
            expect(key).to_have_text("7 + 5")
            if revisit:
                page.go_back()
                page.go_forward()
                expect(preview.locator("iframe")).to_have_count(0)
            page.locator(".inspect-turn").click()
            inspector = page.locator("#inspector")
            inspector.get_by_role("button", name="Close Inspector").click()
            expect(inspector).to_be_hidden()
            expect(panel).to_be_hidden()
            assert page.evaluate("!history.state?.paneDepth")
            page.go_forward()
            expect(panel).to_be_visible()
            expect(preview.locator("iframe")).to_have_count(0)
            page.go_back()
            expect(panel).to_be_hidden()
        toggle.click()
    else:
        panel.get_by_role("button", name="Back to Files").click()
    listing["output"].pop()
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(panel.locator(".file-groups bdi")).to_have_count(2)
    return supported


def check_preview_reset(page, panel, listing):
    wrapper = page.evaluate("document.body.dataset.preview") + "/"
    preview = panel.locator(".file-preview")
    for state in ("active", "checking", "delete", "full"):
        if state != "active":
            page.locator("#message").fill("Create")
            page.locator("#composer-action").click()
            expect(page.locator("#message")).to_be_editable()
        entry = page.evaluate("navigation.currentEntry.key")
        listing["output"].append({"path": "example.html", "size": 70})
        page.locator("#files-toggle").click()
        panel.get_by_role("button", name="Open /output/example.html").click()
        start = preview.get_by_role("button", name="Preview", exact=True)
        if state == "full":
            expect(start).to_be_visible()
            page.evaluate("for (let i = 0; i < 50; i++) history.pushState(history.state, '')")
            entries = "navigation.entries().map(e => e.key)"
            before = page.evaluate(entries)
            start.click()
            expect(preview.get_by_role("status")).to_contain_text("history is full")
            expect(preview.locator("iframe")).to_have_count(0)
            assert page.evaluate(entries) == before
            return
        if state == "checking":
            pending = []
            page.route(wrapper, lambda route: pending.append(route), times=1)
            with page.expect_request(wrapper):
                start.click()
        else:
            start.click()
            expect(preview.frame_locator("iframe").frame_locator("iframe").get_by_role("button")).to_be_visible()
        if state == "delete":
            page.route("**/api/conversations/*/turns/1", lambda r: r.fulfill(
                json={"user": "Create", "uploads": []}), times=1)
            page.route("**/api/conversations/*", lambda r: r.fulfill(json={"turns": []}), times=1)
            remove = page.locator("#delete-last-turn")
            remove.locator("..").hover()
            remove.click()
            page.locator("#delete-turn button[value=delete]").click()
            expect(preview.locator("pre")).to_be_visible()
            page.wait_for_function("() => history.state?.paneDepth === 2 && !history.state.htmlPreview")
            page.go_back()
            expect(panel.locator(".file-groups")).to_be_visible()
            page.go_back()
            expect(panel).to_be_hidden()
            assert page.evaluate("navigation.currentEntry.key") == entry
            continue
        page.evaluate("""() => {
            window.traversals = 0;
            navigation.onnavigate = e => { if (e.navigationType === 'traverse') window.traversals++; };
        }""")
        page.locator("#new-chat").click()
        expect(panel).to_be_hidden()
        expect(preview.locator("iframe")).to_have_count(0)
        assert page.evaluate("navigation.currentEntry.key") != entry
        assert page.evaluate("traversals === 1 && !history.state?.paneDepth")
        if state == "checking":
            pending.pop().abort()


def check_reload(page, panel, listing, screenshots):
    path = "output/report.pdf"
    original, shorter = paragraph_pdf(3), paragraph_pdf(2)
    requests = []
    page.route("**/" + path, lambda route: requests.append(route))
    listing["output"].append({"path": "report.pdf", "size": len(original)})
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    with page.expect_request("**/" + path):
        panel.get_by_role("button", name="Open /" + path).click()

    def publish(at, paths):
        events = [{"type": "tool_call", "name": "bash", "id": "b", "status": "completed",
                   "file_changes": {"at": at, "paths": paths}},
                  {"type": "delta", "text": "Done."}, {"type": "done", "turn_id": at, "files": "changed"}]
        page.route("**/api/conversations/chat/messages", lambda route: route.fulfill(
            body="".join(json.dumps(event) + "\n" for event in events)), times=1)
        page.locator("#message").fill("Change the report")
        page.locator("#composer-action").click()
        expect(page.locator("#message")).to_be_editable()

    def check_download(data):
        with page.expect_download() as downloaded:
            panel.get_by_role("button", name="Download", exact=True).click()
        assert downloaded.value.path().read_bytes() == data

    status = panel.locator("p[role=status]")
    reload = status.get_by_role("button", name="Reload")
    number = panel.get_by_role("textbox", name="Page number")
    zoom = panel.get_by_role("textbox", name="Zoom percentage")
    publish(9, {path: "updated"})
    requests.pop().fulfill(body=original, headers={"X-File-Snapshot": "10"})
    expect(number).to_have_value("1")
    publish(11, {"input/report.pdf": "updated", "output/sub/report.pdf": "removed"})
    expect(status).to_be_empty()
    zoom.fill("150")
    zoom.press("Enter")
    number.fill("3")
    number.press("Enter")
    publish(12, {path: "updated"})
    expect(reload).to_be_visible()
    expect(number).to_have_value("3")
    assert not requests
    check_download(original)
    if screenshots:
        panel.screenshot(path=screenshots / "pdf-reload.png")
    with page.expect_request("**/" + path):
        reload.click()
    requests.pop().fulfill(status=503, json={"detail": "Unavailable."})
    retry = status.get_by_role("button", name="Retry")
    expect(retry).to_be_visible()
    check_download(original)
    with page.expect_request("**/" + path):
        retry.click()
    publish(15, {path: "removed"})
    requests.pop().fulfill(body=shorter, headers={"X-File-Snapshot": "14"})
    expect(number).to_have_value("2")
    expect(zoom).to_have_value("150%")
    expect(status).to_contain_text("This file was removed")
    expect(reload).to_be_hidden()
    check_download(shorter)
    publish(16, {path: "updated"})
    expect(reload).to_be_visible()
    listing["output"].pop()
    panel.locator(".file-back").click()
    expect(panel.locator(".file-groups bdi")).to_have_count(2)
    page.unroute("**/" + path)

    panel.get_by_role("button", name="Open /input/chat.json").click()
    expect(panel.locator(".file-save")).to_be_visible()
    with page.expect_file_chooser() as picker:
        page.locator("#add-files").click()
    picker.value.set_files({"name": "chat.json", "mimeType": "text/plain", "buffer": b"replaced"})
    page.route("**/input/chat.json", lambda route: route.fulfill(status=409, json={}), times=1)
    page.route("**/input/chat.json?replace=true", lambda route: route.fulfill(json={
        "name": "chat.json", "file_changes": {"at": 17, "paths": {"input/chat.json": "updated"}}}), times=1)
    page.once("dialog", lambda dialog: dialog.accept())
    publish(18, {path: "removed"})
    expect(reload).to_be_visible()
    check_download(b"upload")
    panel.locator(".file-back").click()
    expect(panel.locator(".file-groups bdi")).to_have_count(2)


def check_chat_navigation(browser, url, mobile):
    page = browser.new_page(viewport={"width": 375 if mobile else 1320, "height": 800},
                            is_mobile=mobile, has_touch=mobile)
    target = url + "?dev"
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    chats = [{"id": name, "title": "Chat " + name} for name in "ABC"]
    pdf = paragraph_pdf()

    def shell(route):
        response = route.fetch()
        route.fulfill(response=response, body=response.text().replace('data-files="0"', 'data-files="1"'))

    def saved(route):
        name = route.request.url.split("/")[-1]
        route.fulfill(json={"id": name, "model": "local", "turns": [
            {"id": 1, "user": "Question " + name, "assistant": "Answer " + name, "tool_activity": []},
        ]})

    page.route(target, shell)
    page.route("**/api/models", lambda r: r.fulfill(json={
        "default_model": "local", "models": ["local"], "model_controls": {}, "model_display": {},
    }))
    page.route("**/api/conversations", lambda r: r.fulfill(json=chats))
    page.route("**/api/conversations/*", saved)
    page.route("**/A/turns/1", lambda r: r.fulfill(json=SAVED))
    page.route("**/B/files", lambda r: r.fulfill(json={"input": [], "output": []}))
    page.route("**/A/files", lambda r: r.fulfill(json={"input": [], "output": [
        {"path": "report.pdf", "size": len(pdf)},
    ]}))
    page.route("**/A/output/report.pdf", lambda r: r.fulfill(body=pdf))
    page.goto(target)
    answer = page.locator(".message.assistant")

    def select(name):
        if mobile:
            page.locator("#sidebar-toggle").click()
        page.get_by_role("button", name="Chat " + name, exact=True).click()
        expect(answer).to_contain_text("Answer " + name)

    pending = []
    select("A")
    if not mobile:
        page.locator(".inspect-turn").click()
        page.locator("#files-toggle").click()
        panel = page.locator("#chat-files")
        view = panel.get_by_role("button", name="Open /output/report.pdf")
        number = panel.get_by_role("textbox", name="Page number")
        page.route("**/api/conversations/B", lambda r: pending.append(r), times=1)
        with page.expect_request("**/api/conversations/B"):
            page.get_by_role("button", name="Chat B", exact=True).click()
        view.click()
        expect(number).to_have_value("1")
        assert set(page.evaluate("history.state")) == {"chatStep", "paneDepth"}
        page.locator("#open-settings").click()
        expect(page.locator("#settings-page")).to_be_visible()
        saved(pending.pop())
        expect(page.locator("#settings-page")).to_be_hidden()
        expect(answer).to_contain_text("Answer B")
        page.locator("#files-toggle").click()
        expect(panel).to_be_visible()
        page.go_back()
        expect(panel).to_be_hidden()
    else:
        select("B")
    select("C")
    select("C")
    page.route("**/api/conversations/B", lambda r: pending.append(r), times=1)
    with page.expect_request("**/api/conversations/B"):
        page.go_back()
    page.locator("#files-toggle").click()
    expect(page.locator("#chat-files")).to_be_hidden()
    page.go_forward()
    saved(pending.pop())
    expect(answer).to_contain_text("Answer C")
    page.go_back()
    expect(answer).to_contain_text("Answer B")
    page.go_back()
    expect(answer).to_contain_text("Answer A")
    if not mobile:
        expect(number).to_have_value("1")
        page.go_back()
        expect(view).to_be_focused()
        page.go_back()
        expect(page.locator("#inspector")).to_contain_text("Trace unavailable")
        page.go_forward()
        expect(view).to_be_visible()
        page.go_forward()
        expect(number).to_have_value("1")
    page.go_forward()
    expect(answer).to_contain_text("Answer B")
    page.go_forward()
    expect(answer).to_contain_text("Answer C")
    page.route("**/api/conversations/B", lambda r: r.fulfill(status=404, json={}))
    page.route("**/A/output/report.pdf", lambda r: r.fulfill(status=404, json={}))
    page.go_back()
    expect(answer).to_contain_text("Answer A")
    if not mobile:
        expect(view).to_be_focused()
        expect(panel).to_contain_text("no longer available")
        page.go_forward()
        expect(answer).to_contain_text("Answer C")
        page.go_back()
        expect(view).to_be_focused()
    if mobile:
        page.locator("#sidebar-toggle").click()
    page.locator("#new-chat").click()
    expect(answer).to_have_count(0)
    if not mobile:
        # Another tab removed the inspected turn while we were away.
        page.route("**/api/conversations/A", lambda r: r.fulfill(json={
            "id": "A", "model": "local", "turns": [],
        }))
    page.go_back()
    if mobile:
        expect(answer).to_contain_text("Answer A")
    else:
        expect(view).to_be_visible()
        page.go_back()
        page.wait_for_function("() => history.state?.paneDepth === 0")
        expect(panel).to_be_hidden()
        page.go_forward()
        expect(view).to_be_visible()
    expect(page).to_have_url(target)
    assert not errors, errors
    page.close()


def exercise(browser, url, *, dev=False, mobile=False, enabled=True, screenshots=None):
    page = browser.new_page(viewport={"width": 375 if mobile else 1320, "height": 800},
                            is_mobile=mobile, has_touch=mobile, device_scale_factor=(2 if mobile else 1.25) if not dev else 1)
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
    content = b"csv"

    def shell(route):
        html = route.fetch()
        body = html.text().replace(f'data-files="{int(not enabled)}"', f'data-files="{int(enabled)}"')
        if mobile:
            body = body.replace('data-public-chat="0"', 'data-public-chat="1"')
        # A synthetic document loses its loopback address space in Chromium.
        if body == html.text():
            return route.continue_()
        route.fulfill(response=html, body=body)

    def serve(route):
        request = route.request
        path = unquote(urlsplit(request.url).path)
        if path == "/api/models":
            return route.fulfill(json={"models": ["local"], "default_model": "local", "model_controls": {},
                                       "model_display": {}})
        if path == "/api/conversations" and request.method == "GET":
            return route.fulfill(json=[] if enabled else [{"id": "chat", "title": "First"}])
        requests.append(request.url)
        if path == "/api/conversations":
            return route.fulfill(json={"id": chat.split("/")[-1], "model": "local"})
        if path == chat + "/input/chat.json" and request.method == "PUT":
            listing["input"] = [{"path": "chat.json", "size": 6}]
            return route.fulfill(json={"name": "chat.json"})
        if path == chat + "/turns/1":
            return route.fulfill(json=SAVED)
        if path == chat + "/messages":
            events = [exchange(1, []), exchange(2, [])] if dev else []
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
            return route.fulfill(content_type="application/octet-stream", body=b"upload" if "input/" in path else content)
        errors.append(path)
        route.abort()

    page.route(target, shell)
    page.route("**/api/**", serve)
    if dev or not enabled:
        page.goto("data:text/html,<title>Previous site</title>")
    page.goto(target)
    if mobile:
        page.locator("#privacy-continue").click()
    toggle = page.locator("#files-toggle")
    panel = page.locator("#chat-files")
    close = panel.get_by_role("button", name="Close Files")
    draft = page.locator("#message")
    rows = panel.locator("bdi")
    handle = page.get_by_role("separator", name="Chat width")
    expect(handle).to_be_hidden()
    expect(toggle).to_be_hidden()
    draft.fill("Create")
    if not enabled:
        page.locator("#composer-action").click()
        expect(page.locator(".assistant")).to_contain_text("Done.")
        expect(toggle).to_be_hidden()
        page.route("**/api/conversations/chat", lambda r: r.fulfill(status=404, json={}))
        page.route("**/api/conversations/chat", lambda r: r.fulfill(status=204), times=1)
        page.get_by_role("button", name="Options for First").click()
        page.locator("#chat-options button[value=delete]").click()
        page.locator("#delete-dialog button[value=delete]").click()
        expect(page.locator(".assistant")).to_have_count(0)
        with page.expect_response("**/api/conversations/chat"):
            page.go_back()
        page.go_back()
        expect(page).to_have_title("Previous site")
        page.close()
        return
    add = page.locator("#add-files")
    expect(add).to_be_visible()
    if mobile and not dev:
        page.evaluate("""() => {
            window.showOpenFilePicker = () => Promise.reject(new DOMException("Cancelled", "AbortError"));
        }""")
        add.tap()
        expect(page.locator("#chat-status")).to_be_empty()
        expect(draft).to_have_value("Create")
        page.evaluate("""() => {
            window.showOpenFilePicker = async () => [{ getFile: () => Promise.reject(Error("unreadable")) }];
        }""")
        add.tap()
        expect(page.locator("#chat-status")).to_contain_text("Couldn’t open")
        page.evaluate("""() => {
            window.showOpenFilePicker = () => new Promise(resolve => {
                window.finishPick = () => resolve([{getFile: () => new File([], "old.pdf")}]);
            });
        }""")
        add.tap()
        page.locator("#sidebar-toggle").tap()
        page.locator("#new-chat").tap()
        expect(draft).to_be_empty()
        page.evaluate("finishPick()")
        draft.fill("Create")
        expect(page.locator("#uploads li")).to_have_count(0)
    if mobile:
        page.evaluate("""() => {
            window.showOpenFilePicker = async ({multiple}) => {
                if (!multiple || !navigator.userActivation.isActive) throw Error("Bad picker options");
                return ["chat.json", "extra.zip"].map(name => ({getFile: async () => new File(["upload"], name)}));
            };
        }""")
        add.tap()
        expect(page.locator("#uploads bdi")).to_have_text(["chat.json", "extra.zip"])
        page.get_by_role("button", name="Remove extra.zip from this message").tap()
    else:
        with page.expect_file_chooser() as picker:
            add.click()
        picker.value.set_files({"name": "chat.json", "mimeType": "text/plain", "buffer": b"upload"})
    expect(page.locator("#uploads bdi")).to_have_text("chat.json")
    if screenshots:
        page.screenshot(path=screenshots / ("new-mobile.png" if mobile else "new-desktop.png"))
    expect(toggle).to_be_hidden()
    assert not requests
    page.locator("#composer-action").click()
    expect(draft).to_be_editable()
    expect(toggle).to_be_visible()
    expect(toggle).to_have_css("color", page.locator("#sidebar-toggle").evaluate("e => getComputedStyle(e).color"))
    assert any(r.endswith("/messages?dev" if dev else "/messages") for r in requests)
    if not dev:
        assert not any("/turns/" in r for r in requests)
        expect(page.locator(".inspect-turn")).to_have_count(0)
    draft.fill("Keep my draft")
    toggle.click()
    expect(rows).to_have_count(3)
    page.go_back()
    expect(page).to_have_url(target)
    expect(panel).to_be_hidden()
    expect(toggle).to_be_focused()
    expect(draft).to_have_value("Keep my draft")
    expect(page.locator(".assistant")).to_contain_text("Done.")
    page.go_forward()
    expect(panel).to_be_visible()
    expect(panel.get_by_role("status")).to_be_empty()
    if dev:
        close.evaluate("button => { button.click(); button.click(); }")
    else:
        page.keyboard.press("Escape")
    expect(toggle).to_be_focused()
    expect(draft).to_have_value("Keep my draft")
    draft.fill("")
    toggle.click()
    if mobile:
        expect(handle).to_be_hidden()
        assert panel.evaluate("el => el.matches(':modal') && el.offsetWidth === innerWidth && el.offsetHeight === innerHeight")
    elif dev:
        expect(handle).to_be_visible()
        original = panel.bounding_box()["width"]
        drag_divider(page, handle, -180)
        assert abs(panel.bounding_box()["width"] - original - 180) <= 1
        handle.press("ArrowRight")
        resized = round(panel.bounding_box()["width"])
        assert abs(resized - original - 164) <= 1
        assert page.evaluate("localStorage.getItem('omni-chat.panel-width')") == str(resized)
        expect(handle).to_have_attribute("aria-valuenow", str(round(page.locator(".chat-log").bounding_box()["width"])))
    expect(rows).to_have_text(["chat.json", "chat.json", nested])
    assert sum(r.endswith("/files") for r in requests) == 3
    expect(panel.locator("h3")).to_have_text(["Uploads", "Generated files"])
    if screenshots:
        page.mouse.move(1, 1)
        page.screenshot(path=screenshots / ("files-mobile.png" if mobile else "files-desktop.png"))
    view = panel.get_by_role("button", name="Open /output/" + nested)
    preview = panel.locator(".file-preview")
    go_back = panel.get_by_role("button", name="Back to Files")
    save = panel.get_by_role("button", name="Download", exact=True)
    before = len(requests)
    content = ("naam;bedrag\ncafé;3,50\n" + "op reis;20,00\n" * 100).encode()
    if mobile:
        view.tap()
    else:
        view.press("Enter")
    expect(preview.locator("tr").nth(1).locator("td")).to_have_text(["café", "3,50"])
    preview.get_by_role("button", name="Source").click()
    expect(preview.locator("pre")).to_be_visible()
    assert preview.locator("pre").text_content() == content.decode()
    preview.get_by_role("button", name="Table").click()
    expect(preview.locator("table")).to_be_visible()
    expect(panel.locator("h2")).to_contain_text("/output/reports/")
    assert close.is_visible() != mobile
    if screenshots:
        page.screenshot(path=screenshots / ("preview-mobile.png" if mobile else "preview-desktop.png"))
    preview.evaluate("e => e.scrollTop = 300")
    if not mobile:
        draft.fill("Keep my draft")
        if dev:
            drag_divider(page, handle, 64)
        page.set_viewport_size({"width": 720, "height": 800})
        expect(page.locator("#chat-files:modal")).to_be_visible()
        expect(close).to_be_hidden()
        page.set_viewport_size({"width": 1320, "height": 800})
        expect(close).to_be_visible()
        expect(draft).to_have_value("Keep my draft")
        if dev:
            drag_divider(page, handle, -64)
    assert preview.evaluate("e => e.scrollTop") == 300
    original_bytes, content = content, "naam;bedrag\r\ncafé;€ 3,50".encode("cp1252")
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    with page.expect_download() as downloaded:
        save.click()
    assert downloaded.value.path().read_bytes() == original_bytes
    assert downloaded.value.suggested_filename == nested.split("/")[-1]
    assert len(requests) == before + 1
    page.keyboard.press("Escape")
    expect(view).to_be_focused()
    expect(preview).to_be_empty()
    view.click()
    expect(preview).to_contain_text("Windows-1252")
    expect(preview.locator("tr").nth(1).locator("td")).to_have_text(["café", "€ 3,50"])
    with page.expect_download() as downloaded:
        save.click()
    assert downloaded.value.path().read_bytes() == content
    go_back.click()
    content = b"csv"
    if mobile:
        for _ in range(5):
            view.tap()
            expect(preview.locator("td")).to_have_text("csv")
            page.keyboard.press("Escape")
            expect(view).to_be_focused()
    view.click()
    expect(preview.locator("td")).to_have_text("csv")
    if mobile:
        go_back.tap()
    else:
        go_back.click()
    expect(view).to_be_focused()
    delay_download = True
    with page.expect_request("**/output/reports/**"):
        view.click()
    expect(panel.get_by_role("status")).to_have_text("Loading file…")
    expect(save).to_be_hidden()
    downloads.pop().fulfill(status=503, json={"detail": "Unavailable."})
    delay_download = False
    panel.get_by_role("button", name="Retry").click()
    expect(preview.locator("td")).to_have_text("csv")
    go_back.click()
    expect(view).to_be_focused()
    source = panel.get_by_role("button", name="Open /input/chat.json")
    delay_download = True
    with page.expect_request("**/input/chat.json"):
        source.click()
    markup = b'<img src="/never-load">' + b"x" * (256 * 1024)
    downloads.pop().fulfill(content_type="application/octet-stream", body=markup)
    expect(preview).to_contain_text("256 KiB")
    expect(preview.locator("img")).to_have_count(0)
    assert preview.locator("pre").text_content() == markup[:256 * 1024].decode()
    assert panel.evaluate("e => e.scrollWidth === e.clientWidth")
    with page.expect_download() as downloaded:
        save.click()
    assert downloaded.value.path().read_bytes() == markup
    go_back.click()
    expect(source).to_be_focused()
    upload = panel.get_by_role("button", name="Download /input/chat.json")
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
    with page.expect_request("**/output/reports/**"):
        view.click()
    downloads.pop().fulfill(status=503, json={"detail": "Unavailable."})
    retry = panel.get_by_role("button", name="Retry")
    expect(retry).to_be_visible()
    downloads.pop().fulfill(status=503, json={"detail": "Unavailable."})
    failure = panel.get_by_role("alert")
    expect(failure).to_contain_text("Could not download /input/chat.json")
    expect(retry).to_be_visible()
    delay_download = False
    retry.click()
    expect(preview.locator("td")).to_have_text("csv")
    expect(failure).to_be_visible()
    go_back.click()
    expect(view).to_be_focused()
    expect(failure).to_be_visible()
    expect(upload).to_be_enabled()
    expect(upload).to_contain_text("9 B")
    source.click()
    with page.expect_download() as downloaded:
        save.click()
    assert downloaded.value.path().read_bytes() == b"upload"
    expect(failure).to_be_empty()
    go_back.click()
    expect(source).to_be_focused()
    for path, data in [("input/chat.json", b"upload"), ("output/" + nested, b"csv")]:
        with page.expect_download() as downloaded:
            panel.get_by_role("button", name="Download /" + path).click()
        assert downloaded.value.suggested_filename == path.split("/")[-1]
        assert downloaded.value.path().read_bytes() == data
        expect(failure).to_be_empty()
        expect(panel.get_by_role("status")).to_be_empty()
    panel.get_by_role("button", name=("Download" if dev else "Open") + " /output/chat.json").click()
    expect(panel).to_contain_text("no longer available")
    expect(rows).to_have_text(["chat.json", nested])
    if not dev:
        expect(panel.locator(".switch-pane")).to_be_hidden()
    else:
        back = panel.get_by_role("button", name="Close Files")
        if mobile:
            assert back.bounding_box()["x"] < 20
            for button in (toggle, back, panel.locator(".file-back")):
                expect(button).to_have_css("-webkit-tap-highlight-color", "rgba(0, 0, 0, 0)")
            back.tap()
        else:
            page.locator(".inspect-turn").click()
            expect(page.locator("#inspector")).to_be_visible()
            page.go_back()
            expect(panel).to_be_visible()
            expect(page.locator("#inspector")).to_be_hidden()
            back.click()
        page.locator(".inspect-turn").click()
        inspector = page.locator("#inspector")
        files = inspector.get_by_role("button", name="Files") if mobile else toggle
        if mobile:
            expect(page.locator("#inspector:modal")).to_be_visible()
            expect(page.locator(".inspect-turn")).to_have_css("background-color", "rgba(0, 0, 0, 0)")
            expect(toggle).to_be_hidden()
            expect(files.locator("svg")).to_be_visible()
            page.set_viewport_size({"width": 320, "height": 568})
            download = inspector.get_by_role("link", name="Download trace.json")
            expect(download).to_be_in_viewport(ratio=1)
            right = download.bounding_box()["x"]
            assert inspector.evaluate("el => el.scrollWidth === innerWidth && el.scrollHeight === innerHeight")
            assert inspector.locator("header").bounding_box()["height"] <= 52
            assert inspector.locator("footer").bounding_box()["height"] <= 52
            inspector.get_by_role("button", name="Prompt", exact=True).tap()
            expect(inspector).to_contain_text("Rendered prompt unavailable")
            assert download.bounding_box()["x"] == right
            page.set_viewport_size({"width": 375, "height": 800})
        else:
            expect(inspector.locator(".switch-pane")).to_be_hidden()
            expect(inspector).to_have_css("width", f"{resized}px")
            area = files.bounding_box()
            assert 0 < inspector.bounding_box()["x"] - area["x"] - area["width"] < 25
        inspector.get_by_role("button", name="Next round").click()
        inspector.get_by_role("button", name="Response").click()
        files.click()
        expect(rows).to_have_count(2)
        page.go_back()
        expect(panel).to_be_hidden()
        expect(files).to_be_focused()
        expect(inspector).to_contain_text("Round 2/2")
        expect(inspector.locator("[value=response]")).to_have_attribute("aria-pressed", "true")
        page.go_back()
        expect(inspector).to_be_hidden()
        expect(page.locator(".inspect-turn")).to_be_focused()
        expect(page).to_have_url(target)
        page.go_forward()
        expect(inspector).to_be_visible()
        expect(inspector).to_contain_text("Round 2/2")
        expect(inspector.locator("[value=response]")).to_have_attribute("aria-pressed", "true")
        page.go_forward()
        expect(panel).to_be_visible()
        view.click()
        expect(preview.locator("td")).to_have_text("csv")
        page.go_back()
        expect(view).to_be_focused()
        expect(preview).to_be_hidden()
        page.go_back()
        expect(inspector).to_be_visible()
        expect(panel).to_be_hidden()
        page.go_forward()
        expect(panel).to_be_visible()
        expect(preview).to_be_hidden()
        page.go_forward()
        expect(preview.locator("td")).to_have_text("csv")
        expect(panel.locator(".switch-pane")).to_be_hidden()
        page.keyboard.press("Escape")
        expect(view).to_be_focused()
        if mobile:
            expect(panel.locator(".switch-pane")).to_be_hidden()
            back.tap()
        else:
            panel.locator(".switch-pane").click()
        expect(files).to_be_focused()
        expect(inspector).to_contain_text("Round 2/2")
        expect(inspector.locator("[value=response]")).to_have_attribute("aria-pressed", "true")
        hold = True
        files.click()
        expect(panel).to_contain_text("Loading files…")
        expect(rows).to_have_count(2)
        waiting.pop().fulfill(json=listing)
        expect(panel.get_by_role("status")).to_be_empty()
        page.keyboard.press("Escape")
        if mobile:
            expect(inspector).to_contain_text("Round 2/2")
            inspector.get_by_role("button", name="Close Inspector").tap()
            expect(page.locator(".inspect-turn")).to_have_css("background-color", "rgba(0, 0, 0, 0)")
        expect(page.locator(".inspect-turn")).to_be_focused()
        hold = False
        toggle.click()
    if not dev:
        check_images(page, panel, listing, mobile, screenshots)
        check_documents(page, panel, listing, screenshots, mobile)
        check_pdf(page, listing, mobile, screenshots, lambda dx: drag_divider(page, handle, dx))
        if not mobile:
            check_reload(page, panel, listing, screenshots)
    if dev and not mobile:
        # Use native scale for pointer input across sites.
        html_supported = check_html(page, panel, listing)
        page.set_viewport_size({"width": 1080, "height": 800})
        expect(page.locator(".chat-log")).to_have_css("width", "400px")
        page.set_viewport_size({"width": 720, "height": 800})
        expect(page.locator("#chat-files:modal")).to_be_visible()
        expect(handle).to_be_hidden()
        expect(panel.locator(".switch-pane")).to_be_hidden()
        expect(page.locator(".inspect-turn")).to_have_count(1)
        page.set_viewport_size({"width": 1320, "height": 800})
        expect(page.locator("#chat-files:not(:modal)")).to_be_visible()
        expect(panel).to_have_css("width", f"{resized}px")
        drag_divider(page, handle, 900)
        expect(panel).to_have_css("width", "352px")
        handle.dblclick()
        assert panel.bounding_box()["width"] == original
        assert page.evaluate("localStorage.getItem('omni-chat.panel-width')") is None
        expect(panel.get_by_role("status")).to_be_empty()
    if not mobile:
        groups = panel.locator(".file-groups")
        listing["input"].extend({"path": f"file-{i}", "size": i} for i in range(40))
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(rows).to_have_count(42)
        for action in ("return", "refresh", "scroll", "focus"):
            view.scroll_into_view_if_needed()
            top = groups.evaluate("e => e.scrollTop")
            assert top > 300
            view.click()
            expect(preview.locator("td")).to_have_text("csv")
            hold = True
            with page.expect_request("**/files"):
                go_back.click()
            expect(panel.get_by_role("status")).to_have_text("Loading files…")
            if action == "scroll":
                groups.evaluate("e => e.scrollTop = 180")
            if action == "focus":
                draft.focus()
            if action != "return":
                with page.expect_request("**/files"):
                    page.evaluate("window.dispatchEvent(new Event('focus'))")
                waiting.pop(0).fulfill(json={"input": [], "output": []})
            waiting.pop().fulfill(json=listing)
            expect(panel.get_by_role("status")).to_be_empty()
            hold = False
            if action in ("return", "refresh"):
                expect(view).to_be_focused()
                assert groups.evaluate("e => e.scrollTop") == top
            elif action == "scroll":
                expect(view).not_to_be_focused()
                assert groups.evaluate("e => e.scrollTop") == 180
            else:
                expect(draft).to_be_focused()
        del listing["input"][1:]
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(rows).to_have_count(2)
        delay_download = True
        with page.expect_request("**/output/reports/**"):
            view.click()
        close.click()
        expect(panel).to_be_hidden()
        toggle.click()
        expect(panel.get_by_role("status")).to_be_empty()
        downloads.pop().fulfill(body=b"late")
        expect(preview).to_be_hidden()
        delay_download = False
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
        if dev:
            page.locator("#open-settings").click()
            expect(page.locator("#settings-page")).to_be_visible()
        page.locator("#new-chat").click()
        expect(panel).to_be_hidden()
        expect(handle).to_be_hidden()
        expect(toggle).to_be_hidden()
        assert waiting
        while waiting:
            waiting.pop().fulfill(json=listing)
        with page.expect_download() as downloaded:
            downloads.pop().fulfill(content_type="application/octet-stream", body=b"upload")
        assert downloaded.value.path().read_bytes() == b"upload"
        expect(rows).to_have_count(0)
        if dev:
            expect(page).to_have_url(target)
            assert page.evaluate("!history.state?.paneDepth")
            page.go_forward()
            expect(panel).to_be_hidden()
        hold = False
        for number in (2, 3):
            chat = f"/api/conversations/chat{number}"
            draft.fill("Create")
            page.locator("#composer-action").click()
            expect(draft).to_be_editable()
            toggle.click()
            if dev and number == 2:
                close.click()
                expect(toggle).to_be_focused()
                toggle.click()
            with page.expect_request("**/output/reports/**"):
                view.click()
            if number == 2:
                page.locator("#new-chat").click()
                expect(panel).to_be_hidden()
                delay_download = False
                content = b"new chat"
        expect(preview.locator("pre")).to_have_text("new chat")
        downloads.pop().fulfill(body=b"other chat")
        expect(preview.locator("pre")).to_have_text("new chat")
    else:
        page.keyboard.press("Escape")
        expect(toggle).to_be_focused()
    if dev:
        if mobile:
            toggle.click()
        expect(panel).to_be_visible()
        assert not page.evaluate("window.cspViolations")
        page.reload()
        if mobile:
            page.locator("#privacy-continue").click()
        page.go_back()
        draft.fill("Create")
        page.locator("#composer-action").click()
        expect(draft).to_be_editable()
        toggle.click()
        close.click()
        expect(toggle).to_be_focused()
        if not mobile and html_supported:
            check_preview_reset(page, panel, listing)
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
                check_chat_navigation(browser, args.url, mobile)
                for dev in (False, True):
                    exercise(browser, args.url, mobile=mobile, dev=dev, screenshots=args.screenshots)
                    print("PASS Files", "public touch" if mobile else "desktop", "dev" if dev else "ordinary")
