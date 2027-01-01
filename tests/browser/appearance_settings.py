"""Opt-in Chromium check for Appearance and the Settings history stack."""

from argparse import ArgumentParser

from playwright.sync_api import expect, sync_playwright

from composer_actions import MOCK_MESSAGES, RECORD_CSP_VIOLATIONS


def check_desktop(browser, url):
    page = browser.new_page(viewport={"width": 1440, "height": 850}, permissions=["microphone"])
    sample = "Saved **reply**. *Italic*, `code` and $x^2$."
    page.add_init_script(RECORD_CSP_VIOLATIONS + MOCK_MESSAGES.replace("Saved **reply**.", sample))
    page.route_web_socket("**/voice?*", lambda socket: socket.send('{"type":"voice_ready"}'))
    page.goto(url)
    title = page.locator(".sidebar-brand-title")
    expect(title).to_have_css("font-size", "23.2px")
    expect(title.locator("strong")).to_have_css("font-weight", "600")
    assert title.evaluate("""async (title) => {
        const fonts = await document.fonts.load('500 23.2px "Cormorant Garamond"', title.textContent);
        return fonts.length === 1 && fonts[0].status === 'loaded';
    }""")
    page.get_by_role("button", name="Saved copy", exact=True).click()
    expect(page.get_by_text("Saved prompt")).to_be_visible()
    answer = page.locator(".assistant > .message-text")
    expect(answer).to_have_css("font-size", "15px")
    expect(page.locator(".user > .message-text")).to_have_css("font-size", "15px")
    font = "el => getComputedStyle(el).fontFamily"
    original = [answer, page.locator(".user > .message-text"), answer.locator("code"), answer.locator(".katex")]
    fonts = [el.evaluate(font) for el in original]
    assert fonts[0].startswith('"Source Serif 4"')
    assert fonts[1].startswith("Inter")
    assert page.evaluate("""async () => {
        await document.fonts.ready;
        return [...document.fonts].filter(f => f.family.includes('Source Serif 4') && f.status === 'loaded').length;
    }""") == 2
    draft = page.locator("#message")
    settings = page.get_by_role("button", name="Settings", exact=True)
    action = page.locator("#composer-action")
    action.click()
    expect(action).to_have_accessible_name("Stop listening")
    settings.click()
    card = page.get_by_role("region", name="Appearance")
    expect(card).to_be_visible()
    theme_label = card.get_by_text("Theme", exact=True).bounding_box()
    theme_controls = card.get_by_role("radiogroup", name="Theme").bounding_box()
    assert theme_label["x"] + theme_label["width"] < theme_controls["x"]
    page.go_back()
    expect(action).to_have_accessible_name("Start voice chat")
    draft.fill("Keep this draft")
    settings.click()
    expect(card).to_be_visible()
    expect(page.locator("#chat")).to_be_hidden()
    assert page.url.endswith("#settings")
    expect(card.get_by_role("radio", name="Light")).to_be_checked()
    expect(card.get_by_role("radio", name="Warm")).to_be_checked()
    expect(card.get_by_role("radio", name="Source Serif 4")).to_be_checked()
    send_background = "getComputedStyle(document.querySelector('#composer-action')).backgroundColor"
    assert page.evaluate(send_background) == "rgb(182, 228, 190)"

    card.get_by_text("Dark", exact=True).click()
    card.get_by_text("Cool", exact=True).click()
    card.get_by_text("Inter", exact=True).click()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(card).to_have_css("background-color", "rgb(32, 39, 51)")
    page.get_by_role("button", name="Saved copy", exact=True).click()
    expect(page.locator("#chat")).to_be_visible()
    expect(draft).to_have_value("Keep this draft")
    expect(page.get_by_text("Saved prompt")).to_be_visible()
    assert answer.evaluate(font).startswith("Inter")
    expect(answer).to_have_css("font-size", "15px")
    assert [el.evaluate(font) for el in original[1:]] == fonts[1:]
    assert page.evaluate(send_background) == "rgb(196, 214, 250)"

    settings.click()
    page.reload()
    expect(card.get_by_role("radio", name="Dark")).to_be_checked()
    expect(card.get_by_role("radio", name="Cool")).to_be_checked()
    expect(card.get_by_role("radio", name="Inter")).to_be_checked()
    card.get_by_text("Source Serif 4").click()
    expect(page.locator("html")).to_have_attribute("data-response-font", "serif")
    card.get_by_text("System", exact=True).click()
    page.emulate_media(color_scheme="light")
    expect(card).to_have_css("background-color", "rgb(255, 255, 255)")
    page.emulate_media(color_scheme="dark")
    expect(card).to_have_css("background-color", "rgb(32, 39, 51)")
    palette = card.get_by_role("radio", name="Cool")
    palette.focus()
    page.keyboard.press("ArrowLeft")
    expect(card.get_by_role("radio", name="Neutral")).to_be_checked()
    expect(card).to_have_css("background-color", "rgb(41, 41, 41)")
    page.emulate_media(color_scheme="light")
    expect(card).to_have_css("background-color", "rgb(255, 255, 255)")
    page.emulate_media(color_scheme="dark")
    page.keyboard.press("ArrowLeft")
    expect(card.get_by_role("radio", name="Warm")).to_be_checked()
    expect(card).to_have_css("background-color", "rgb(37, 35, 31)")
    assert page.evaluate("window.cspViolations") == []
    page.close()


def check_mobile(browser, url):
    page = browser.new_page(viewport={"width": 360, "height": 800}, is_mobile=True, has_touch=True)
    page.add_init_script(RECORD_CSP_VIOLATIONS + MOCK_MESSAGES)
    page.goto(url + "?dev")
    draft = page.locator("#message")
    draft.fill("Keep this draft too")
    sidebar = page.locator("#sidebar-toggle")
    settings = page.get_by_role("button", name="Settings", exact=True)
    home = page.get_by_role("dialog", name="Settings")
    appearance = page.get_by_role("dialog", name="Appearance")

    sidebar.click()
    settings.click()
    expect(home).to_be_visible()
    expect(home.get_by_role("button", name="Close settings")).to_be_focused()
    expect(sidebar).to_have_attribute("aria-expanded", "false")
    open_appearance = home.get_by_role("button", name="Appearance", exact=True)
    title_box = open_appearance.get_by_text("Appearance", exact=True).bounding_box()
    subtitle_box = open_appearance.get_by_text("Theme, palette and font").bounding_box()
    summary_box = open_appearance.get_by_text("Warm · Light").bounding_box()
    assert title_box["x"] == subtitle_box["x"] < summary_box["x"]
    assert title_box["y"] < summary_box["y"] < subtitle_box["y"]
    expect(home.locator(".settings-sheet-header")).to_have_css("height", "48px")
    open_appearance.click()
    expect(appearance).to_be_visible()
    expect(appearance.get_by_role("button", name="Back to settings")).to_be_focused()
    rows = appearance.locator(".appearance-row").evaluate_all("rows => rows.map(row => row.getBoundingClientRect())")
    assert len(rows) == 3 and all(a["bottom"] < b["top"] for a, b in zip(rows, rows[1:]))
    for group in ("Theme", "Palette", "Response font"):
        label = appearance.get_by_text(group, exact=True).bounding_box()
        controls = appearance.get_by_role("radiogroup", name=group).bounding_box()
        assert controls["y"] > label["y"] + label["height"]
        assert controls["x"] == label["x"] and controls["width"] == label["width"]
    appearance.get_by_text("Dark", exact=True).click()
    appearance.get_by_text("Neutral", exact=True).click()
    appearance.get_by_text("Source Serif 4").tap()
    expect(appearance).to_have_css("transform", "none")
    box = appearance.bounding_box()
    assert abs(box["y"] + box["height"] - 800) <= 1

    page.go_back()
    expect(open_appearance).to_have_accessible_description("Theme, palette and font Neutral · Dark")
    page.go_back()
    expect(page.locator("#settings-sheet")).to_be_hidden()
    expect(draft).to_have_value("Keep this draft too")
    assert page.url.endswith("?dev")

    page.go_forward()
    expect(home).to_be_visible()
    page.go_forward()
    expect(appearance).to_be_visible()
    appearance.get_by_role("button", name="Back to settings").click()
    expect(home).to_be_visible()
    home.get_by_role("button", name="Appearance").click()
    expect(appearance).to_be_visible()
    page.mouse.click(180, 32)
    expect(page.locator("#settings-sheet")).to_be_hidden()
    assert page.url.endswith("?dev")
    expect(draft).to_have_value("Keep this draft too")

    page.goto(url + "?dev#settings")
    home.get_by_role("button", name="Appearance").click()
    expect(appearance.get_by_role("radio", name="Dark")).to_be_checked()
    expect(appearance.get_by_role("radio", name="Neutral")).to_be_checked()
    expect(appearance.get_by_role("radio", name="Source Serif 4")).to_be_checked()
    appearance.get_by_role("button", name="Back to settings").click()
    home.get_by_role("button", name="Close settings").click()
    expect(page.locator("#settings-sheet")).to_be_hidden()
    assert page.url.endswith("?dev")
    assert page.evaluate("window.cspViolations") == []
    page.close()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8016/")
    parser.add_argument("--chromium")
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, chromium_sandbox=True, args=[
            "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
        ])
        check_desktop(browser, args.url)
        print("Desktop: Appearance, persisted preferences, system theme and retained chat")
        check_mobile(browser, args.url)
        print("Mobile: stacked Settings, Back, Forward, backdrop and direct link")
        browser.close()
