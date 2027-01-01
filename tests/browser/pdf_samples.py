"""Synthetic PDF pages for the opt-in browser checks."""

from base64 import b64decode
from struct import pack


def stream(data, attrs=b""):
    return b"<< /Length %d %s >>\nstream\n" % (len(data), attrs) + data + b"\nendstream"


def document(objects):
    body = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(body))
        body.extend(b"%d 0 obj\n%s\nendobj\n" % (number, obj))
    xref = len(body)
    body.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        body.extend(b"%010d 00000 n \n" % offset)
    body.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return bytes(body)


def scans():
    # 8x8, blue left half and red right half. Encoded with OpenJPEG.
    jp2 = b64decode(
        "/0//UQAvAAAAAAAIAAAACAAAAAAAAAAAAAAACAAAAAgAAAAAAAAAAAADBwEBBwEBBwEB/1IADAAAAAEAAwQEAAH/XAANQEBI"
        "SFBISFBISFD/ZAAlAAFDcmVhdGVkIGJ5IE9wZW5KUEVHIHZlcnNpb24gMi41LjD/kAAKAAAAAABgAAH/k8fUAgXD5wQFv8fU"
        "BAM/z8AIAcHH2gQACHnPwAgIh8faCgAJFVStB8PqBAACXUCsx9oKAAJdQKu/x9oMABcr0G53p8PqBQAX19Juf8faBgAX19P/2Q=="
    )
    # JBIG2 page and immediate generic region. MMR paints four black columns in eight rows.
    def segment(number, kind, payload):
        return pack(">IBBBI", number, kind, 0, 1, len(payload)) + payload

    bits = "001001101010111" + "111" * 7 + "000000000001" * 2 + "0000"
    jb2 = (segment(1, 48, pack(">IIIIBH", 8, 8, 0, 0, 0, 0)) +
           segment(2, 38, pack(">IIIIBB", 8, 8, 0, 0, 0, 1) + int(bits, 2).to_bytes(8, "big")) +
           segment(3, 49, b""))
    image = b"/Type /XObject /Subtype /Image /Width 8 /Height 8 "
    return (stream(jp2, image + b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /JPXDecode"),
            stream(jb2, image + b"/ColorSpace /DeviceGray /BitsPerComponent 1 /Filter /JBIG2Decode"))


def sample_pdf():
    page = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R /Resources << %s >> >>"
    return document([
        b"<< /Type /Catalog /Pages 2 0 R /OpenAction << /S /URI /URI (https://example.invalid/open) >> >>",
        b"<< /Type /Pages /Count 4 /Kids [3 0 R 4 0 R 5 0 R 6 0 R] >>",
        page % (7, b"/Font << /F 10 0 R >>"),
        page % (8, b"/Font << /F 11 0 R >>"),
        page % (9, b"/XObject << /Scan 13 0 R >>"),
        page % (9, b"/XObject << /Scan 14 0 R >>"),
        stream(b"BT /F 42 Tf 70 396 Td (Viewer test) Tj ET"),
        stream(b"BT /F 48 Tf 70 396 Td <65e5672c8a9e> Tj ET"),
        stream(b"q 612 0 0 792 0 0 cm /Scan Do Q"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /HeiseiMin-W3 /Encoding /UniJIS-UTF16-H /DescendantFonts [12 0 R] >>",
        b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /HeiseiMin-W3 "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Japan1) /Supplement 6 >> >>",
        *scans(),
    ])


def form_pdf():
    # A missing XObject must not hide the page text or the two annotation appearances.
    form = b"/Type /XObject /Subtype /Form /BBox [0 0 220 50] /Resources << /Font << /F 5 0 R >> >>"
    return document([
        b"<< /Type /Catalog /Pages 2 0 R /AcroForm << /Fields [6 0 R] >> >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Contents 4 0 R /Annots [6 0 R 7 0 R] "
        b"/Resources << /Font << /F 5 0 R >> /XObject << >> >> >>",
        stream(b"/Missing Do BT /F 24 Tf 40 235 Td (Amount) Tj ET"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (Amount) /V (1.234,56) /Rect [40 125 260 175] "
        b"/AP << /N 8 0 R >> >>",
        b"<< /Type /Annot /Subtype /Stamp /Rect [40 25 260 75] /AP << /N 9 0 R >> >>",
        stream(b"BT /F 24 Tf 0 10 Td (1.234,56) Tj ET", form),
        stream(b"BT /F 24 Tf 0 10 Td (PAID) Tj ET", form),
    ])


def mixed_pdf(count=200):
    kids = b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(count))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count %d /Kids [%s] /Resources << /Font << /F 3 0 R >> >> >>" % (count, kids),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i in range(count):
        w, h, angle = [(360, 540, 0), (360, 540, 90), (640, 400, 180), (400, 640, 270)][i % 4]
        objects.extend([
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Rotate %d /Contents %d 0 R >>"
            % (w, h, angle, 5 + i * 2),
            stream(b"BT /F 26 Tf 40 %d Td (Sheet %d) Tj ET" % (h // 2, i + 1)),
        ])
    return document(objects)


def paragraph_pdf(count=3, *, columns=False):
    if columns:
        # Leave a blank line after R08 opposite an occupied line in the left column.
        left = b" T* ".join(b"(L%02d) Tj" % n for n in range(1, 23))
        right = b" T* ".join(b"(R%02d) Tj" % n if n != 9 else b"" for n in range(1, 15))
        text = b"BT /F 12 Tf 18 TL 30 485 Td " + left + b" ET BT 200 485 Td " + right + b" ET"
    else:
        lines = b" T* ".join(b"(Line %d of the paragraph) Tj" % n for n in range(1, 13))
        text = b"BT /F 15 Tf 32 TL 30 485 Td " + lines + b" ET"
    return document([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count %d /Kids [%s] >>" % (count, b"3 0 R " * count),
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 360 540] /Contents 4 0 R "
        b"/Resources << /Font << /F 5 0 R >> >> >>",
        stream(text),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ])


def check_selection(page, scroll):
    from playwright.sync_api import expect

    def line(n, row):
        return scroll.locator(f'[data-page="{n}"] .pdf-text span').nth(row - 1).evaluate("""el => {
          const range = document.createRange();
          range.selectNodeContents(el);
          return range.getBoundingClientRect().toJSON();
        }""")

    def past_end(rect, *, below=False):
        y = rect["y"] + rect["height"] / 2
        page.mouse.move(rect["x"] + rect["width"] - 1, y, steps=20)
        if below:
            y = rect["bottom"] + 4
        page.mouse.move(rect["x"] + rect["width"] + 15, y, steps=5)

    def check_lines(*numbers):
        selected = page.evaluate("getSelection().toString()")
        expected = " ".join(f"Line {n} of the paragraph" for n in numbers)
        assert " ".join(selected.split()) == expected, selected

    start = line(1, 2)
    canvas = scroll.locator('[data-page="1"] canvas').element_handle()
    page.mouse.move(start["x"] + 1, start["y"] + start["height"] / 2)
    page.mouse.down()
    past_end(start)
    check_lines(2)
    past_end(line(1, 5))
    check_lines(2, 3, 4, 5)
    # Scroll the first page well beyond the render margin while still dragging.
    scroll.evaluate("el => el.scrollTop = el.querySelector('.pdf-page').offsetHeight + 220")
    past_end(line(2, 8), below=True)
    page.mouse.up()
    check_lines(*range(2, 13), *range(1, 9))
    assert canvas.evaluate("c => c.isConnected && !c.width && !c.height")
    page.evaluate("getSelection().removeAllRanges()")
    scroll.evaluate("el => el.scrollTop += 30")
    expect(scroll.locator('[data-page="1"]')).to_have_count(0)


def check_columns(page, scroll):
    for first, last in ((5, 8), (10, 14)):
        start = scroll.get_by_text(f"R{first:02}", exact=True).bounding_box()
        end = scroll.get_by_text(f"R{last:02}", exact=True).bounding_box()
        x = end["x"] + end["width"] - 1
        y = end["y"] + end["height"] / 2
        page.mouse.move(start["x"] + 1, start["y"] + start["height"] / 2)
        page.mouse.down()
        page.mouse.move(x, y, steps=20)
        page.mouse.move(x, y + 1.5 * end["height"], steps=10)
        page.mouse.up()
        selected = page.evaluate("getSelection().toString()").split()
        assert selected == [f"R{n:02}" for n in range(first, last + 1)], selected


def check_scroll(page, panel):
    from playwright.sync_api import expect

    scroll = panel.locator(".pdf-scroll")
    field = panel.get_by_role("textbox", name="Page number")
    first = scroll.locator('[data-page="1"]')
    text = first.locator(".pdf-text span")
    expect(text).to_have_text("Sheet 1")
    old_canvas = first.locator("canvas").element_handle()
    second = scroll.locator('[data-page="2"]')
    expect(second.locator(".pdf-text")).to_have_text("Sheet 2")
    field.fill("8")
    second.evaluate("el => el.scrollIntoView({block: 'center'})")
    expect(field).to_have_value("2")
    position = scroll.evaluate("el => el.scrollTop")
    field.blur()
    assert scroll.evaluate("el => el.scrollTop") == position
    for n in (2, 3, 4):
        field.fill(str(n))
        field.press("Enter")
        box = scroll.locator(f'[data-page="{n}"]')
        expect(box.locator(".pdf-text")).to_have_text(f"Sheet {n}")
        # Check the ink against the selectable span, including on rotated pages.
        assert box.evaluate("""box => {
          const c = box.querySelector("canvas"), rect = c.getBoundingClientRect();
          const text = box.querySelector(".pdf-text span").getBoundingClientRect();
          const pixels = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
          let total = 0, inside = 0;
          for (let i = 0; i < pixels.length; i += 4) {
            if (pixels[i] > 100 || !pixels[i+3]) continue;
            const x = rect.x + (i/4 % c.width) * rect.width / c.width;
            const y = rect.y + Math.floor(i/4 / c.width) * rect.height / c.height;
            total++;
            if (x >= text.left - 2 && x <= text.right + 2 && y >= text.top - 2 && y <= text.bottom + 2) inside++;
          }
          return total > 0 && inside > total * .95;
        }"""), n
    field.evaluate("""el => {
      for (const n of [100, 8, 177, 19, 151, 200]) {
        el.value = n;
        el.dispatchEvent(new Event('change'));
      }
    }""")
    expect(scroll.locator('[data-page="200"] .pdf-text')).to_have_text("Sheet 200")
    expect(field).to_have_value("200")
    assert old_canvas.evaluate("c => !c.isConnected && !c.width && !c.height")
    assert scroll.locator("canvas").count() <= 6
    scroll.evaluate("el => el.scrollTop = 0")
    expect(field).to_have_value("1")
    expect(text).to_have_text("Sheet 1")
    expect(scroll.locator('[data-page="200"]')).to_have_count(0)


def check_pdf(page, listing, mobile, screenshots, drag):
    from playwright.sync_api import expect

    panel = page.locator("#chat-files")
    assert not page.evaluate("""performance.getEntriesByType('resource').some(({name}) =>
        name.includes('/pdfjs/') || name.endsWith('/file-viewer/pdf.js'))""")
    requests = []
    external = []

    def watch(route):
        url = route.request.url
        if not url.startswith(origin + "/"):
            external.append(url)
            return route.abort()
        requests.append(url)
        route.continue_()

    origin = page.evaluate("location.origin")
    page.context.route("**/*", watch)
    data = sample_pdf()
    page.route("**/output/test.PDF", lambda route: route.fulfill(body=data, content_type="application/octet-stream"))
    listing["output"].append({"path": "test.PDF", "size": len(data)})
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    view = panel.get_by_role("button", name="Open /output/test.PDF")
    view.click()
    canvas = panel.locator('[data-page="3"] canvas')
    number = panel.get_by_role("textbox", name="Page number")
    back = panel.get_by_role("button", name="Back to Files")
    scroll = panel.locator(".pdf-scroll")

    def painted(number):
        page.wait_for_function("""n => {
          const c = document.querySelector(`[data-page="${n}"] canvas`);
          if (!c?.width || document.querySelector('.pdf-toolbar input').value !== String(n)) return false;
          const ctx = c.getContext('2d', { willReadFrequently: true });
          if (n <= 2) {
            const pixels = ctx.getImageData(0, c.height * .4, c.width, Math.ceil(c.height * .11)).data;
            return pixels.some((v, i) => i % 4 === 0 && v < 100 && pixels[i+3] === 255);
          }
          const pixel = x => ctx.getImageData(c.width*x, c.height/2, 1, 1).data;
          const left = pixel(.2), right = pixel(.8);
          return n === 3 ? left[2] > 180 && left[0] < 60 && right[0] > 200 && right[2] < 80
                         : left[0] === 0 && left[3] === 255 && right[0] === 255;
        }""", arg=number)

    painted(1)
    assert len(page.workers) == 1
    worker = page.workers[0]
    assert worker.url.startswith(origin + "/assets/") and worker.url.endswith("pdf.worker.min.mjs")
    assert scroll.evaluate("el => el.scrollWidth === el.clientWidth")
    assert panel.locator(".file-preview").evaluate("el => el.tabIndex === -1")
    assert scroll.evaluate("el => el.tabIndex === 0")
    expect(panel.get_by_title("Previous page")).to_be_disabled()
    if screenshots:
        page.screenshot(path=screenshots / ("pdf-phone.png" if mobile else "pdf-desktop.png"))
    next_page = panel.get_by_title("Next page")
    (next_page.tap if mobile else next_page.click)()
    if mobile:
        page.wait_for_function("el => el.matches(':hover') && getComputedStyle(el).backgroundColor === 'rgba(0, 0, 0, 0)'",
                               arg=next_page.element_handle())
        assert next_page.bounding_box()["height"] >= 44
        assert panel.locator(".pdf-toolbar").bounding_box()["height"] <= 52
    painted(2)
    panel.get_by_title("Previous page").press("Enter")
    painted(1)
    expect(number).to_be_focused()
    if not mobile:
        page.mouse.move(0, 0)
        idle = next_page.evaluate("el => getComputedStyle(el).backgroundColor")
        number.press("Tab")
        expect(next_page).to_be_focused()
        expect(next_page).not_to_have_css("background-color", idle)
    number.fill("3")
    number.press("Enter")
    painted(3)
    panel.get_by_title("Next page").press("Enter")
    painted(4)
    expect(panel.get_by_title("Next page")).to_be_disabled()
    expect(number).to_be_focused()
    panel.get_by_title("Previous page").click()
    painted(3)
    number.fill("99")
    number.press("Enter")
    expect(number).to_have_value("3")
    for name in ("openjpeg_nowasm_fallback.js", "jbig2_nowasm_fallback.js", "UniJIS-UTF16-H.bcmap"):
        assert any(url.endswith(name) for url in requests), (name, requests)
    assert not any(url.endswith(".wasm") for url in requests)
    zoom = panel.get_by_role("textbox", name="Zoom percentage")
    fit_width = panel.get_by_title("Fit page width", exact=True)
    viewport = page.viewport_size
    if not mobile:
        zoom.hover()
        expect(zoom).not_to_have_css("border-top-color", "rgba(0, 0, 0, 0)")
        page.set_viewport_size({**viewport, "height": 420})
        page.wait_for_function("""() => {
          const el = document.querySelector('.pdf-scroll');
          return el.clientHeight > 0 && el.clientHeight < 420;
        }""")
        scroll.evaluate("e => e.scrollTop = (e.scrollHeight - e.clientHeight) * .6")
        center = "e => (e.scrollTop + e.clientHeight / 2) / e.scrollHeight"
        anchor = scroll.evaluate(center)
        before = canvas.evaluate("c => c.width")
        drag(-110)
        page.wait_for_function("""w => document.querySelector('[data-page="3"] canvas').width > w""", arg=before)
        painted(3)
        assert abs(scroll.evaluate(center) - anchor) < .02, (anchor, scroll.evaluate(center))
        drag(110)
        page.wait_for_function("""w => document.querySelector('[data-page="3"] canvas').width === w""", arg=before)
        painted(3)
    panel.get_by_title("Fit page", exact=True).click()
    painted(3)
    assert canvas.evaluate("""c => {
        const page = c.getBoundingClientRect(), view = c.closest('.pdf-scroll').getBoundingClientRect();
        return page.top >= view.top && page.bottom <= view.bottom && page.width <= view.width;
    }""")
    fit_width.click()
    painted(3)
    zoom.fill("87,5")
    zoom.press("Enter")
    expect(zoom).to_have_value("87.5%")
    painted(3)
    # At DPR 1.25 the viewer rounds down to the nearest four CSS pixels.
    assert 712 <= canvas.evaluate("c => c.offsetWidth") <= 714
    zoom.fill("125%")
    zoom.press("Escape")
    expect(zoom).to_have_value("87.5%")
    zoom.fill("125%")
    zoom.press("Tab")
    expect(zoom).to_have_value("125%")
    panel.get_by_title("Zoom in").click()
    expect(zoom).to_have_value("137.5%")
    width = canvas.evaluate("e => e.offsetWidth")
    page.set_viewport_size({"width": 320 if mobile else 720, "height": 600})
    toolbar = panel.locator(".pdf-toolbar")
    expect(toolbar).to_be_in_viewport()
    assert toolbar.evaluate("bar => bar.scrollWidth <= bar.clientWidth")
    assert canvas.evaluate("e => e.offsetWidth") == width
    fit_width.click()
    expect(panel.get_by_title("Fit page", exact=True)).to_be_visible()
    page.set_viewport_size(viewport)
    page.wait_for_function("""() => {
      const c = document.querySelector('[data-page="3"] canvas');
      if (!c?.width) return false;
      return Math.abs(c.width - c.offsetWidth * devicePixelRatio) < 6
        && Math.abs(c.height - c.offsetHeight * devicePixelRatio) < 6;
    }""")
    painted(3)
    assert not external, external

    # Schedule outside the debugger's evaluation so the worker enforces its own CSP.
    result = worker.evaluate("""() => new Promise(resolve => setTimeout(async () => {
      const blocked = [];
      self.addEventListener("securitypolicyviolation", e => blocked.push(e.effectiveDirective));
      try { new Function("return 1")(); } catch {}
      try { await WebAssembly.compile(new Uint8Array([0,97,115,109,1,0,0,0])); } catch {}
      try { await fetch("https://example.invalid/blocked"); } catch {}
      setTimeout(() => resolve(blocked), 100);
    }, 0))""")
    assert result.count("script-src") >= 2 and "connect-src" in result, result
    assert not external, external
    with worker.expect_event("close"):
        back.click()
    expect(view).to_be_focused()
    expect(panel.locator(".file-preview")).to_have_attribute("tabindex", "0")
    data = mixed_pdf()
    view.click()
    check_scroll(page, panel)
    back.click()
    if not mobile:
        data = paragraph_pdf()
        view.click()
        check_selection(page, scroll)
        back.click()
        data = paragraph_pdf(1, columns=True)
        view.click()
        check_columns(page, scroll)
        back.click()
    data = paragraph_pdf(20_001)
    view.click()
    expect(panel.locator(".file-preview")).to_contain_text("20,000 pages")
    expect(panel.locator("canvas")).to_have_count(0)
    expect(panel.get_by_role("button", name="Download", exact=True)).to_be_enabled()
    back.click()
    data = form_pdf()
    view.click()
    expect(panel.get_by_title("Previous page")).to_be_disabled()
    expect(panel.get_by_title("Next page")).to_be_disabled()
    # Test the label, filled widget and stamp independently, one in each third.
    page.wait_for_function("""() => {
      const c = document.querySelector('.pdf-scroll canvas');
      if (!c?.width) return false;
      return [0, 1, 2].every(i => {
        const pixels = c.getContext('2d').getImageData(0, i*c.height/3, c.width, c.height/3).data;
        return pixels.some((v, j) => j % 4 === 0 && v < 100 && pixels[j+3] === 255);
      });
    }""")
    expect(scroll.locator("a, input, button")).to_have_count(0)
    assert not external, external
    if not mobile:
        # A narrow panel temporarily fits the whole page and clamps scrollTop to zero.
        page.set_viewport_size({**viewport, "height": 500})
        drag(-160)
        page.wait_for_function("document.querySelector('.pdf-scroll').scrollHeight > 540")
        scroll.evaluate("el => el.scrollTop = 151")
        page.wait_for_function("document.querySelector('.pdf-scroll').scrollTop > 145")
        drag(240)
        page.wait_for_function("document.querySelector('.pdf-scroll').scrollTop === 0")
        drag(-240)
        page.wait_for_function("Math.abs(document.querySelector('.pdf-scroll').scrollTop - 151) <= 1")
        drag(160)
        page.set_viewport_size(viewport)
    back.click()
    data = b"broken PDF"
    view.click()
    expect(panel.locator(".file-preview")).to_contain_text("Could not display this PDF")
    with page.expect_download() as downloaded:
        panel.get_by_role("button", name="Download", exact=True).click()
    assert downloaded.value.path().read_bytes() == data
    back.click()
    data = sample_pdf()
    page.route("**/pdf.worker.min.mjs", lambda route: route.abort(), times=1)
    view.click()
    expect(panel.locator(".file-preview")).to_contain_text("Could not display this PDF")
    expect(panel.locator("canvas")).to_have_count(0)
    listing["output"].pop()
    back.click()
    expect(panel.locator(".file-groups bdi")).to_have_count(2)
    page.context.unroute("**/*", watch)
