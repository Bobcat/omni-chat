# File viewer

Open a file in **Files** to read it alongside the conversation. A user
can check page 3 of a generated PDF, ask for a correction and keep the
page in view while the assistant works. **Download** saves a copy.

On desktop the viewer takes the place of the file list. Files, the
Inspector and the viewer share one resizable panel. On a phone the
viewer fills the screen.

```text
  Desktop                                       Mobile
  ┌─────────┬──────────────────┬─────────────┐  ┌─────────────────────┐
  │ Chats   │ Conversation     │← may.pdf ↓ ×│  │ ← may.pdf         ↓ │
  │         │                  │ ‹ 3/7 › − + │  │    ‹ 3/7 ›    −  +  │
  │         │ Is the total on  │ ┌─────────┐ │  │ ┌─────────────────┐ │
  │         │ page 3 correct?  ↔ │ Page 3  │ │  │ │ Page 3          │ │
  │         │                  │ │         │ │  │ │                 │ │
  │         │ [Message…      ] │ └─────────┘ │  │ └─────────────────┘ │
  └─────────┴──────────────────┴─────────────┘  └─────────────────────┘
```

## Design

### From the list to a file and back

- Click or tap a row to open the file. Keep a separate download
  button at the right edge. Use sibling buttons with distinct accessible
  names, including the tree and relative path. Enter activates the focused
  button.
- Show the name in the header. Make the full path available for long or
  repeated names. **Back** returns to Files. Escape or a dialog cancel
  goes back one level. The desktop close button closes the panel.
- On return, refresh the list first. After the rows are rebuilt, restore
  the scroll position and focus the original row by chat, tree and path
  if it still exists. Skip restoration if the user has since moved focus,
  scrolled or left the list.
- Keep the chat draft, scroll position and any Inspector selection.
  Changing the panel width or switching between docked and full-screen
  layout keeps the open file and reading position.
- Local and public users can preview their own saved chat files whenever
  Files is available, with or without `?dev`. Temporary Chat has no Files
  list. Links in answers and upload labels keep their current behavior.
  The reserved sandbox snapshot at `/chat.json` stays out of Files.

### One open file

The list contains names and sizes. Fetch bytes only on open or download.
Both use the existing authenticated download route.
The browser receives an attachment as `application/octet-stream` with
`nosniff` and `no-store`. Fetching a Blob does not save it to Downloads.

Opening a file restarts the retention period for all of the guest's
saved chats. The [download route](../app/main.py) renews the guest
cookie and expiry before streaming starts, even if rendering later
fails. Listing files, reading an open preview and saving its Blob
locally do not extend the period.

```text
  OmniChat · Files                      spa-foundation · file-viewer/
  chat ID + input/output + path
              │
      api-client.js ── authorized GET
              │
         original Blob ─── name + Blob ───► read-only preview
              │                                  │
          Download                         local rendering
```

Show **Loading file…** while waiting, including time on the chat lock.
The server opens the file under that lock and releases it before streaming.
Keep the existing ownership checks, timeouts, quotas and attachment headers.
The server never parses a file for display.

The preview shows the bytes fetched on open. Download in the viewer
saves those same bytes, even if a tool has since replaced the file.
A list refresh must never replace a page under the reader. Reopening the
path fetches the current version. If the file is gone, return to the
list with a message. Other fetch failures offer retry and Back. A
rendering failure leaves Download available.

Identify a row by chat, tree and path. Give each open its own abort
signal. Ignore late responses and renders, even for the same path.
On Back, close, chat change or deletion, abort the fetch and dispose of
the preview. Release workers, canvases, object URLs and Blob references.
Keep explicit downloads independent. Preserve the existing protection
against double downloads across list refreshes.

### What belongs where

| Owner | Responsibility |
| --- | --- |
| spa-foundation `core/` | The shared divider. The viewer adds no imports or styles here. |
| spa-foundation `file-viewer/` | Optional browser module and scoped styles. Select a renderer and release its resources. Load PDF.js only for PDFs. |
| spa-foundation `examples/feature-demo/` | Open local samples with the existing picker. Exercise the same viewer in a resizable panel. Show viewer LOC separately from core. |
| OmniChat [Files](../static/src/workflows/chat/files.js) | Own the list, header, navigation, focus, active request, original Blob and downloads. Vendor the optional module next to core. |
| OmniChat [API client](../static/src/api-client.js) | Pass the preview's abort signal through `downloadFile` to the existing request. |

Start with `createFileViewer(host)`, `open(name, blob)` and `clear()`.
The viewer cancels previous work on open or clear. Phase 3 adds the
optional `{ renderMarkdown }` argument. Chat IDs, credentials and file
URLs stay in the host app.

### Formats and limits

Treat uploads and generated files as untrusted. The extension selects a
reader. Never navigate to a file, run its code or embed it as an HTML
document.

| File | First useful view |
| --- | --- |
| Text, logs, source code, HTML, XML, SVG | Selectable UTF-8 text with preserved spacing. Show markup literally. |
| JSON | Indent valid, bounded input. Keep the original text available. |
| CSV, TSV | Scrollable table with quoted fields, embedded newlines and escaped quotes. Keep the first row and all values as text, including formulas and leading zeroes. |
| Markdown | Reuse OmniChat's markdown-it, DOMPurify and KaTeX. Offer source text as well. |
| PDF | PDF.js with page navigation, fit width and zoom. Add continuous scrolling and text selection in a separate phase. |
| PNG, JPEG, WebP | Fit the image to the panel, preserve its aspect ratio and offer actual size. |
| Unknown format | Show readable UTF-8 as text. For binary files show the name, size and Download. |

Start with a **256 KiB** text preview and at most **200 rows × 40 columns**
for a table. Mark omitted content. Decode a prefix without breaking a
UTF-8 character. Show incomplete JSON or Markdown as text. Never present
a partial CSV record as complete. These are proposed display limits.
The existing route still transfers the whole file. Download always saves
the original bytes.

Render plain text with `textContent`. Use a separate document mode in
OmniChat's [Markdown renderer](../static/src/workflows/chat/markdown.js).
Keep raw HTML disabled and sanitize the result. Show image descriptions
and link labels as text. Do not resolve citations, attachment links,
external resources or chat actions. Without a Markdown renderer the
viewer displays the source.

Check the image signature and dimensions before decoding to a canvas.
Reject oversized pixel counts.
Audio and video need a separate feasibility check. The current policy
blocks media URLs, including Blob URLs. Leave unsupported media available
for download.

### Sharp PDFs

Start from [Omni Translate's PDF viewer at `9edceb8`](https://github.com/Bobcat/omni-translate-app/blob/9edceb81a161292d7392cb74be24c395202ca58b/static/desktop/src/views/pdf/viewer/index.js)
and its [rendering tests](https://github.com/Bobcat/omni-translate-app/blob/9edceb81a161292d7392cb74be24c395202ca58b/tests/js/pdf-viewer.test.mjs).
Reuse the scale and rounding functions. Keep the smaller toolbar needed
for reading a single document.

- Use **96/72** CSS pixels per PDF point at 100%. Size the backing canvas
  for the device pixel ratio. Match its rounded dimensions to the render
  transform. Check fractional zoom as well as standard and high DPI.
- Start at fit width. During a drag, scale the current page visually.
  Render at the final resolution once the width settles. Preserve the
  page and scroll anchor. An explicit zoom stays fixed.
- Bound canvas pixels and concurrent work. In continuous view render
  visible pages and a small margin. Release distant canvases and text
  layers. Cancel obsolete renders before reusing a canvas.
- For encrypted, malformed or unsupported PDFs, explain the limitation
  and keep the file downloadable.

### PDF worker and browser policy

A worker loaded from a script URL takes its Content Security Policy
(CSP) from the script response. OmniChat currently sends the policy
only on the main page. Before enabling PDF previews, serve the same
`CHAT_CONTENT_SECURITY_POLICY` on all `/assets/{revision}/` responses,
including the worker. Keep external connections, dynamic code evaluation
and WebAssembly compilation blocked.

Pin a matching PDF.js library, worker and supporting assets locally.
Omni Translate uses 6.3.289. Check the version and license at import.
Include the `*_nowasm_fallback.js` decoders for JBIG2 and JPEG 2000.
Pass bytes to the worker. Disable document actions and external links.

### Outside this project

Editing, OCR, conversion, new model tools, automatic file inspection,
new file versions and changes to Temporary Chat are separate projects.
Omni Translate and Workbench keep their existing viewers for now.

## Implementation phases

- [x] **1. Files and text.** Build the optional module and demo. Wire
  both file trees into OmniChat. The maintainer will update the
  **Privacy & data** wording separately.
  Test renewal on open and no renewal on listing or a 404. Test keyboard
  and touch, Back during a slow refresh with and without intervening
  input, closing during a slow read, identical paths in two chats and
  replacing a file while its preview is open.
- [x] **2a. PDF reading.** Ship one sharp page at a time with previous,
  next, page number, fit width and zoom. Verify matching CSP headers on
  the page and worker. Check that the worker blocks dynamic evaluation
  and that neither page nor worker sends external requests. Test text, Japanese
  fonts, JBIG2 and JPEG 2000 scans and a corrupt PDF in Chromium, Firefox
  and Safari. Verify that a text preview loads no PDF assets.
- [x] **2b. PDF scrolling and selection.** Check the benefit and LOC
  after 2a. Test selection alignment, mixed page sizes, rapid dragging
  and memory use while scrolling a long document.
- [x] **3. Structured text.** Add JSON, CSV, TSV and Markdown. Test
  quoted newlines, incomplete input, math, hostile markup and a large
  file. Check that opening a preview triggers no external requests.
- [x] **4. Images.** Test orientation, invalid dimensions, disguised
  SVG and rapid switching. Check media playback feasibility separately.

### Pull requests and reviews

Review the design before implementation. For each phase, use a feature
branch from each affected repository's `main`. Open one PR per repository
and use one [review prompt](../AGENTS.md#review-files) with both commit
hashes. Verify the vendored files against the reviewed foundation source.
Test the demo and OmniChat on desktop and mobile, locally and publicly.
Include Chromium, Firefox and Safari evidence where available. Record
the profiles, devices and untested cases. After approval, fill the row
below and verify it against the merges.

## Lines of code by phase

Use the [Inspector counting rules](chat-inspector.md#lines-of-code-by-phase)
for OmniChat. Count the optional viewer's own JavaScript and CSS once in
spa-foundation. Follow the demo's non-empty line count there. Exclude
demo code, tests, third-party libraries, generated files and vendored
copies. Record third-party asset size separately in the review.

### Estimated changes

Net production changes from the previous phase. Keep the estimates fixed
once work starts. Discuss the diff near the upper end, especially copied
PDF controls, duplicate Markdown handling and extra state in Files.

| Phase | Viewer JS Δ | Viewer CSS Δ | OmniChat Δ | Total Δ |
| --- | ---: | ---: | ---: | ---: |
| 1. Files and text | +55 to +85 | +15 to +25 | +97 to +156 | +167 to +266 |
| 2a. PDF reading | +205 to +300 | +50 to +85 | 0 to +10 | +255 to +395 |
| 2b. PDF scrolling and selection | +135 to +215 | +45 to +75 | 0 to +5 | +180 to +295 |
| 3. Structured text | +95 to +150 | +30 to +50 | +18 to +45 | +143 to +245 |
| 4. Images | +45 to +80 | +12 to +22 | 0 to +4 | +57 to +106 |
| **Total** | **+535 to +830** | **+152 to +257** | **+115 to +220** | **+802 to +1,307** |

### Measured totals

The baseline on 28 December 2026 includes the mobile UI and divider.
OmniChat has 4,751 Python, 3,499 JS, 1,946 CSS and 397 HTML lines.
Foundation core has 514 JS and 540 CSS lines. The total below includes
OmniChat, core and the optional viewer.

Between phases 2b and 3, [OmniChat #90](https://github.com/Bobcat/omni-chat/pull/90)
removed one Python line from model recovery. Phase 3 starts at 12,279 LOC.

| Phase | OmniChat LOC | Core LOC | Viewer JS LOC | Viewer CSS LOC | Total LOC | Commit hashes |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Baseline | 10,593 | 1,054 | 0 | 0 | 11,647 | [OmniChat `54f5bf7`](https://github.com/Bobcat/omni-chat/commit/54f5bf755be88f9288769ee93d6d54459cff0013) · [Foundation `01e9713`](https://github.com/Bobcat/spa-foundation/commit/01e971320beb84fcb7f5e5c998a4ad417f1137ee) |
| 1. Files and text | 10,701 (+108) | 1,054 (0) | 43 (+43) | 20 (+20) | 11,818 (+171) | OmniChat [`7b90745`](https://github.com/Bobcat/omni-chat/commit/7b90745f9900efe91b801eba132f07e066416581) · [`e2eb1ab`](https://github.com/Bobcat/omni-chat/commit/e2eb1ab199c8063172388c694dda65b559da7914) · [`fe0b89b`](https://github.com/Bobcat/omni-chat/commit/fe0b89b55b1b8bd2d4cdc8e12f00e4bece42b75b) · Foundation [`c260f03`](https://github.com/Bobcat/spa-foundation/commit/c260f03bba5a566a89e2b73d8c52302343de8bb1) · [`6c3abc7`](https://github.com/Bobcat/spa-foundation/commit/6c3abc79f1c2091218bdad97a433973026216cdb) |
| 2a. PDF reading | 10,710 (+9) | 1,054 (0) | 265 (+222) | 79 (+59) | 12,108 (+290) | OmniChat [`f1566dd`](https://github.com/Bobcat/omni-chat/commit/f1566dd6a82050ec86e869168f3703b6940f8d02) · [`d776638`](https://github.com/Bobcat/omni-chat/commit/d776638874f4dd4b924dac9e2664c2aee4e7b629) · [`55e3cd7`](https://github.com/Bobcat/omni-chat/commit/55e3cd718482c07796a183c0b6c60da3dbc994a1) · Foundation [`9e4e505`](https://github.com/Bobcat/spa-foundation/commit/9e4e5055c7ee7783f9226f7eee77efebe5eae5ec) · [`37fc3d9`](https://github.com/Bobcat/spa-foundation/commit/37fc3d95140455c4dfd3ad093f41316f0227706f) · [`aec607f`](https://github.com/Bobcat/spa-foundation/commit/aec607f5b2ecabb0731a5e6c5eee6321b72b89da) |
| 2b. PDF scrolling and selection | 10,710 (0) | 1,054 (0) | 390 (+125) | 126 (+47) | 12,280 (+172) | OmniChat [`00ea38b`](https://github.com/Bobcat/omni-chat/commit/00ea38b1852037bbb2732fea83a6e2df75d9ecb9) · [`6a2d8d6`](https://github.com/Bobcat/omni-chat/commit/6a2d8d6ae3439a612181667fc0a77e4eb5a64c50) · [`bf86b13`](https://github.com/Bobcat/omni-chat/commit/bf86b131c2b72c24750d9e531838d3107224066c) · Foundation [`54ed389`](https://github.com/Bobcat/spa-foundation/commit/54ed389a87ea79db2a3bbf0e89efc562f4a4b062) · [`491ece3`](https://github.com/Bobcat/spa-foundation/commit/491ece3bb57d6811cc272e31d4fe9c7e97aca476) · [`c05c0fb`](https://github.com/Bobcat/spa-foundation/commit/c05c0fbec298c1bb156049f2b85af1b243934e3b) |
| 3. Structured text | 10,731 (+22) | 1,054 (0) | 487 (+97) | 154 (+28) | 12,426 (+147) | OmniChat [`20711c9`](https://github.com/Bobcat/omni-chat/commit/20711c953265dfd86705c1626cf9476be1dfe5d9) · [`970118d`](https://github.com/Bobcat/omni-chat/commit/970118ddf8f6906d5c32d9936f55f2e16f025e4c) · Foundation [`89a61a9`](https://github.com/Bobcat/spa-foundation/commit/89a61a9774832ad15521f1938a98d95eef9bc806) · [`dc0541d`](https://github.com/Bobcat/spa-foundation/commit/dc0541dad7167ba8520ad5537d65ef56763975c3) |
| 4. Images | 10,731 (0) | 1,054 (0) | 604 (+117) | 166 (+12) | 12,555 (+129) | OmniChat [`e7a84a4`](https://github.com/Bobcat/omni-chat/commit/e7a84a425412fbe97a1feb2ac37a4a93fa571cda) · [`f6d2965`](https://github.com/Bobcat/omni-chat/commit/f6d2965aa39de75f2c7d9442151fbe05dded3ad9) · [`ea0c463`](https://github.com/Bobcat/omni-chat/commit/ea0c463538951a311dd809ed917658023a9bdee7) · Foundation [`aded951`](https://github.com/Bobcat/spa-foundation/commit/aded95194b8295f5973642d08b544ba9e2379e96) · [`30cc02f`](https://github.com/Bobcat/spa-foundation/commit/30cc02ffed45dd01c85a3a91fdcdf59feb2b5075) · [`b9c679f`](https://github.com/Bobcat/spa-foundation/commit/b9c679f545f3058e95c62d89931785ca91a7dbd4) |
