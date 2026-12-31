# HTML preview, web fetch and image input

The [TI-57 example](#one-conversation) shows the goal. A local model finds
a reference photo, examines it and builds a calculator you can try in chat.

| Feature | Status |
| --- | --- |
| [HTML Preview](#html-in-files) | Available to the owner on the direct local connection |
| [Web Fetch](#fetching-public-content) | Installed on dc2 and enabled for direct local access |
| [Image input](#letting-the-model-see-an-image) | Enabled on dc2 for direct local access. [Verified with Gemma and Glimmer](#phase-6-verification). The default is off. |

## Who can use it

Start with all three switches off. Each requires a direct local request
as defined by [`is_direct_local_request`](../app/api/access.py). Keep
the existing origin, ownership and file checks.

| Switch | Direct local access when enabled | All other requests |
| --- | --- | --- |
| HTML Preview | Run a file explicitly after the local isolation check | No Preview, wrapper origin or frame permission |
| Web fetch | Download a file when the chat has file access. Search for images. | No `web_fetch` or image search |
| Image input | Let a verified local model view a chat file | No `view_image` |

Derive permissions on the server for each request, including voice and
Temporary Chat. Only offer the new tools to local models. Require file
access for `web_fetch` and `view_image`. Enforce the same rules at dispatch,
before any lookup, file read or service call. Reject unauthorized calls
even if the model invents them. The public tunnel, `?dev`, a saved chat
and the public file switch grant no exception. Keep text search available.

### Possible access later

This table is a proposal for a separate account design. These phases add
no sign-in, trusted list, public rollout or changes to existing guest rights.

| Capability | Guest | Google account | Approved Google account | Local |
| --- | :---: | :---: | :---: | :---: |
| Chat | Yes | Yes | Yes | Yes |
| Save chats | — | Yes | Yes | Yes |
| Web search | Yes | Yes | Yes | Yes |
| Bash with Python | — | Yes | Yes | Yes |
| Upload files | — | — | Yes | Yes |
| Web fetch | — | — | Yes | Yes |
| View images with a model | — | — | Yes | Yes |
| Remote models | — | — | — | Yes |
| Manage models | — | — | — | Yes |

## One conversation

| Who | Action | Result |
| --- | --- | --- |
| User | “Maak een werkende TI-57 in één HTML-bestand. Zoek eerst een foto van de voorkant.” | A local chat with file access |
| Glimmer | `web_search(query="TI-57 front keypad", language="en", type="image")` | Numbered sources with titles and image descriptions |
| Glimmer | `web_fetch(source=2, save_as="/output/ti57.jpg")` | A file in this chat and a short receipt |
| Glimmer | `view_image(path="/output/ti57.jpg")` | The model sees the keypad in its next request |
| Glimmer | `bash` writes `/output/ti57.html` | A self-contained page with inline CSS and JavaScript |
| User | Opens **Files → ti57.html → Preview**, tries a calculation and asks for a correction | The first version stays on screen until the user accepts the new one |
| User, after a cut | “Kijk nog eens naar de kleur van de tweede rij.” | The model can list the files, inspect the photo again and edit the existing HTML |

The model chooses the steps. Opening a file in the browser never sends
it to the model. Searching returns references. Bash stays offline.

## Boundaries

```text
 Browser                           Server
 OmniChat · Files ◄──────────────► OmniChat · owns chat files
   │ selected HTML only              ├─ web_search ──► DeepSeek
   ▼                                 ├─ web_fetch ───► web-fetch ──► public web
 Separate preview site               ├─ view_image ──► Sandbox Pool (offline)
   └─ sandboxed srcdoc               └─ model round ─► LLM Pool
```

Treat search results, pages, images and generated files as untrusted.
A page can influence the model to write hostile JavaScript. Apply the
same checks even when the owner supplied the original URL.

| Risk | Where to stop it |
| --- | --- |
| A page reads the chat or contacts the reader's LAN | Isolate the document, enforce network restrictions and keep Preview local to the owner |
| A URL leads to a local service | Microsoft AntiSSRF checks each hop against its built-in restrictions and the site's own addresses |
| A destination learns the connection's public IP | Disclose this locally. Keep fetch closed to public callers, even behind the inbound tunnel |
| A model embeds chat data in a URL | OmniChat limits where URLs can come from before any DNS lookup |
| A parser consumes excessive resources or opens another file | Bounded, isolated processing with only the requested input |
| A malformed photo reaches the model server | Decode offline and accept only bounded raw pixels from the decoder |
| A generated file replaces another guest's work | Existing owner checks, chat lock, paths and quotas |

If protection cannot be verified, leave the operation disabled. Never
fetch or parse a file directly in OmniChat. Opening a download in another
app falls outside this isolation. Search queries still leave the machine.
URL checks cannot prevent a model from including private text in a query.

## HTML in Files

### Reading and running

Extend the optional [SPA Foundation viewer](https://github.com/Bobcat/spa-foundation/tree/4b0431db0f79b830926659f5b2541d24de2de778/file-viewer).
OmniChat supplies a trusted preview origin when enabled. Other apps
can keep the existing viewer unchanged.

```text
  ← ti57.html                  ↓  ×
    /output/
  ─────────────────────────────────
    Source    Preview       Restart
  ─────────────────────────────────
  │                               │
  │       interactive page        │
  │                               │
  ─────────────────────────────────
    New version available     Open
```

- Open in **Source** as literal text. **Preview** explicitly starts
  the program. Label the area as untrusted content and warn against
  entering secrets. Keep navigation, close and download outside the frame.
- Start with complete UTF-8 `.html` and `.htm` files up to the viewer's
  current 256 KiB text limit. Never execute a truncated preview.
  Support inline styles, scripts, canvas and embedded raster images.
  No sibling file access, outside resources or server-side rendering.
- **Restart** destroys the frame and starts from the same Blob.
  **Source** destroys it. Retain the live frame on ordinary resize.
  **New version available** leaves the old page running. Opening the
  replacement goes back to Source and needs a fresh Preview action.
- Follow [Files navigation](file-viewer.md#from-the-list-to-a-file-and-back)
  when reading the source. Starting Preview adds one history entry.
  Back returns to Source. Forward leaves scripts stopped. Hiding the
  tab closes Preview. At 49 or more history entries, Preview asks
  for a fresh tab and leaves the existing entries intact.
  On a pane or chat switch the viewer stops the page immediately.
  OmniChat handles the transition, including a return from Preview
  to Files before opening Inspector.
  A document can add its own entries, for example with a fragment link.
  In `srcdoc`, an ordinary `href="#part"` can try to reload the wrapper
  and leave a blocked page. Run a fixed click handler inside the opaque
  document to replace the current fragment without adding a history
  entry. Preserve standards mode, page state and the page's own click
  handlers. Test uppercase doctypes and leading comments too.
  Dispose of the frame before [pane navigation](../static/src/workflows/chat/panes.js)
  calls `history.go`. Check that Close still works after in-frame navigation
  and that browser Back can return to the previous panel or chat.
  Dispose on panel exit, chat switch, deletion and failed load.
  Download always saves the version the reader opened.

Use the existing authorized Blob request in
[`files.js`](../static/src/workflows/chat/files.js). Keep attachment,
no-store and nosniff headers. Keep HTML inert in messages, Markdown,
the Inspector and all other previews. Temporary Chat has no Files panel.

### Browser isolation

**Local experiment only.** Set `html_preview` to `true` in
`config/local.json` on a machine with local file access. Open Files on
`http://127.0.0.1:8016` and select a file. The fixed [wrapper](../app/api/preview.html)
uses `preview.localhost` on the same port. The reader's browser runs
the page. A separate browser in a server VM worked in a test, but would
require running other people's code on the server for public use.

The owner accepts residual network risk for local testing. Even a page
that cannot read the chat can contain private information from a file.
Use fictitious data. The checks below cover specific fixtures and builds.
They do not establish complete network isolation. Keep public access off.

The [OmniChat policy](../app/main.py) blocks inline scripts.
[`srcdoc` inherits its parent's policies](https://www.w3.org/TR/CSP3/#security-inherit-csp).
An inline calculator cannot run directly under that policy. Never add
`unsafe-inline` for scripts to OmniChat.

1. Serve a fixed wrapper on a dedicated, cookieless loopback site,
   separate from OmniChat even for cookies. A different port alone
   is insufficient. No credentials, uploads, analytics or API. Restrict
   `frame-ancestors` to the exact local app origin. Only the enabled
   local `home()` response adds this frame origin. Leave the policy
   for assets and workers unchanged. Sandbox the wrapper with
   `allow-scripts allow-same-origin`.
2. The wrapper and Files check the sender's origin and window. Transfer
   the selected document once to the exact wrapper origin after a ready
   signal. Bind it to the current open operation. Discard stale messages.
   Never send a chat ID, token, URL, file list or filesystem handle.
   No privileged commands or callbacks from the document.
3. Only the inner [sandboxed frame](https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Elements/iframe)
   receives untrusted markup via `srcdoc`. Give it `allow-scripts` alone.
   It has an opaque origin. No same-origin access, forms, popups,
   downloads, top navigation, device permissions or referrer.
4. Apply the wrapper policy in HTTP headers. Deny by default, allow
   inline scripts and styles and data images only. Deny connections,
   workers, frames loaded by URL, objects, base URLs and form actions.
   The wrapper contains only a fixed script and the configured owner
   origin. Keep file content out of both trusted documents and block
   dynamic code evaluation.

Local desktop Chromium on Linux offers **Preview** without checking
the browser version. Firefox, Safari and mobile keep Source and Download.
The [viewer](../static/foundation/file-viewer/html.js) requires the
Navigation API to restore the previous history entry.

Apply `Connection-Allowlist: ();report-to=omnichat-preview` alongside CSP.
The list stays empty. [Chromium 158](https://github.com/chromium/chromium/blob/158.0.8127.36/third_party/blink/renderer/core/frame/connection_allowlist_violation_report_body.cc#L98-L105)
requires a group name to notify the local observer. Leave the group
without a reporting URL so the browser has nowhere to send reports.

Before receiving any HTML, the wrapper creates and immediately closes an
`RTCPeerConnection` in a blank sandboxed document. It uses no STUN server
and starts no ICE gathering.
It requires a `ReportingObserver` record with type `connection-allowlist`,
connection `webrtc`, disposition `enforce` and an empty allowlist.
Source stays visible until the signal arrives. If it takes more than a
second after the wrapper loads, the viewer explains why Preview stopped.
This signal covers WebRTC alone. The owner accepts the remaining risk
for local use, including DNS prefetch and preconnect on untested builds.

**Isolation tests.** Use the actual wrapper and headers in a disposable
network. Run only controlled fixtures during verification.

1. The document cannot read or control OmniChat, its storage or the
   wrapper. Check forged messages, nested frames, navigation and reload.
2. The document causes no outbound traffic, including to loopback or
   LAN destinations. Observe DNS, mDNS, prefetch, preconnect, redirects,
   navigation and WebRTC outside the browser. Include a positive
   control so the observer detects a request when one occurs. Cover
   browser Back and Forward and the app's `history.back()`. Reject
   unexpected DNS names even when they differ from the fixture names.
   Account separately for verified browser background traffic.

Discard the preflight frame. Use a fresh document frame with `srcdoc`
set before insertion. Test navigation with a full history and with
existing forward entries. Keep the browser's default preload settings.

[`connect-src` alone misses channels such as WebRTC](https://github.com/w3c/connection-allowlists).
Repeat both checks in a normal browser window as well as headless.
A DNS-only regression can escape the WebRTC check.

For a wider release, also test the real wrapper
with one unknown document, including closing script tags, comments, a
CSP meta tag, a base URL and a full 256 KiB file. Check that a second
message, a stale window and a different origin cannot load content.
Verify that an unrelated site cannot embed the wrapper.

Test keyboard focus, fragment history, browser Back, Close and a bounded
busy loop. A script can stall the tab and even its close controls.
An iframe provides no hard CPU limit.

## Fetching public content

### The standalone service

```text
Application
    │ URL over a Unix socket
    ▼
web-fetch
    ├── Microsoft AntiSSRF
    ├── Time and size limits
    └── HTTP GET
         │
         ▼
    Bytes + content type + status
```

For example, Glimmer asks to save search result 2 as `/output/ti57.jpg`.
OmniChat checks the source and budget. Only the original image URL,
a request ID and the protocol version cross the socket. systemd starts
one worker for the connection. Each side verifies its peer. Stop closes
the socket. When idle, only systemd listens.

OmniChat saves the bytes under the chat lock. The model gets the path,
size, media type and source number. Each download counts towards the
chat's file quota, including HTML pages. To read a page, the model can
run Python through Bash in the existing sandbox.

### Protecting the host and the LAN

The worker uses the host's network. [Microsoft AntiSSRF](https://github.com/microsoft/AntiSSRF/tree/main/python)
checks the destination on every request and redirect. It blocks private
and special-use addresses. The [worker configuration](https://github.com/Bobcat/web-fetch/blob/main/deploy/README.md#worker)
adds the site's own public addresses and any extra internal ranges to
the same check.

There is no independent network filter. A client bug or an outdated
list can expose local services. Keep the socket off until the addresses
are verified. Update them before resuming after a change.

See [Web Fetch](https://github.com/Bobcat/web-fetch#how-it-works) for
the socket protocol, resource limits and offline tests.

## What the model can request

The `web_fetch` switch defaults to `false`. It also controls image search.
Pasting a link does nothing until the model calls the tool. A destination
sees the requested URL and the outbound public IP address.

### Choosing a source and filename

| Tool arguments | Result |
| --- | --- |
| `{"url":"https://example.org/article","save_as":"/output/article.html"}` | Save the page and return a numbered source |
| `{"source":3,"save_as":"/output/page.html"}` | Save the page behind text result 3 |
| `{"source":2,"save_as":"/output/ti57.jpg"}` | Download the original image from image result 2 |

[OmniChat](../app/agent/tools/web_fetch.py) checks exactly one source
before any DNS lookup.

- **`url`** must be a complete URL in a user message still visible
  after compaction. This includes a literal URL in a voice transcript.
  Reject partial matches, ambiguous boundaries and added parameters.
- **`source`** must identify a result from an earlier search round in
  this reply. A citation in the conversation grants no permission.

Links in a page, snippet, file or model response never authorize another
fetch. A page could otherwise tell the model to disclose information by
following certain links. Even a permitted URL can contain private text.
The chat can retain tool arguments after a failed request.

### A link from search

[`web_search`](../app/agent/tools/web_search.py) defaults to text.
With `type="image"`, DeepSeek receives the query and search options
through [`text_to_image`](https://api-docs.deepseek.com/guides/search/).
OmniChat keeps `need_content` off and the search key private.

For each image the model sees the page, title, description and whether
an original is available. For image results, OmniChat requests the
original from `image.originurl`. A missing or unreachable original
produces an error. Neither the browser nor the worker loads a thumbnail
or uses the provider's image proxy.

Search and fetch share a source counter. Assign numbers in request order.
Reuse the search number for its page or image. A direct link gets a new
number. Show only the number, title and page URL in the source list.
Keep citations and numbering intact after reopening the chat.

### Limits

| Scope | Limit |
| --- | --- |
| One reply | Four fetch attempts, including refusals. Searches have their own budget. |
| Concurrent fetches | Two per guest, four in total |
| One download | 10 seconds across up to three redirects, 8 MiB. Discard oversized downloads. |

The worker uses GET without credentials or cookies. It rejects HTTPS
downgrades. OmniChat marks plain HTTP as unencrypted. Empty files are
valid. Treat the server's media type as a hint.

### File ownership and cancellation

Fetch first. Under the chat lock, recheck ownership, the
[output path](../app/upstreams/sandbox/files.py) and quotas against the
latest files. [OmniChat](../app/chats/files.py) saves the file atomically
under a new name in an existing output directory.
Ignore server filenames. Never open, execute or unpack a download
automatically. Only Bash can receive a `/chat.json` snapshot.

Stop discards unsaved bytes. A saved file survives an interrupted reply.
A late result cannot recreate a deleted chat or overwrite a concurrent
Bash edit. Temporary Chat keeps files in bounded memory.

### Tracing a fetch

The Inspector shows the latest matching user turn or the search result
and its query. It also shows the host and connection details for each
step. Keep these diagnostics out of model messages and
[`/chat.json`](../app/chats/turns.py). Delete them with the chat.

Use a fresh `fetch_id` to match a request to its service log entry.
The worker logs only that ID, hop count, method, outcome, byte count and
elapsed time. Refusals before dispatch stay in OmniChat. Return a short
error to the model without internal addresses, raw exceptions, upstream
headers or error bodies.

## Letting the model see an image

Check [`capabilities.tool_image_tokens`](https://github.com/Bobcat/llm-pool/blob/98129ce477e9de87f18e1a220505a6be539a8614/docs/runtime-admin-api.md#images-in-tool-results)
on `GET /v1/admin/models`. A positive value gives the input reserve for
one image. If absent or null, leave `view_image` out. In the first trial
both models could read a card in a user message, but the
[original tool schema](https://github.com/Bobcat/llm-pool/blob/32ad0db4a3357e14b61653283d80ea3fd7058160/app/schemas.py)
rejected the same card with HTTP 422.

```text
  /input/ or /output/    one file under chat lock
            │
            ▼
  offline Sandbox Pool   decode, orient and resize
            │            bounded dimensions and raw RGB pixels only
            ▼
  OmniChat               validate dimensions and length, encode fresh PNG
            ├─ receipt ─► stored tool message ─► history and /chat.json
            └─ PNG ─────► live requests only ──► LLM Pool ─► vision model
```

1. Offer `view_image(path)` for `/input/` and `/output/` only with file
   permission, the offline decoder and an explicit model capability for
   images in tool messages.
   General image support alone is insufficient. Verify local vLLM first.
   Leave unverified backends and remote image transfer disabled.
2. Take a bounded snapshot of one authorized regular file under the
   lock. Release the lock. Recheck ownership on admission and before
   delivery to the model. In a separate isolated `bash_python` job,
   give a fixed decoder only that snapshot under a fixed name. Pin the
   decoder in Sandbox Pool. No chat snapshot or other files. Never
   interpolate paths into code or publish this job's output tree.
   Use one fixed private output file for the pixel buffer.
3. Accept static JPEG, PNG and WebP up to 8 MiB. Check the 16 megapixel
   limit before pixel allocation. Reject malformed or animated images.
   After orientation, limit the longest side to 1,536 pixels. Return
   width, height and packed 8-bit RGB pixels with no metadata.
4. Treat even the decoder's output as untrusted. In OmniChat require
   integer dimensions from 1 to 1,536 and exactly `width × height × 3`
   bytes, at most 6.75 MiB. Pass an image-specific output limit through
   [`SandboxPool.run`](../app/upstreams/sandbox/client.py) to
   [`read_output`](../app/upstreams/sandbox/files.py). Check the declared
   length against the pixel limit plus bounded framing **before**
   [`read_exact`](../app/upstreams/transport/ipc.py) allocates the buffer.
   The ordinary 64 MiB limit is too high here.
   Encode a fresh RGB PNG from the pixels with fixed headers and no
   optional chunks. Limit it to 8 MiB before base64 encoding. Measure
   peak memory including transport copies. vLLM runs under the service
   user's account. It must never decode the source file or a compressed
   file supplied by the sandbox.
5. Save a text receipt with path, size, dimensions and outcome. For
   live requests, send the same tool call ID with that text and one
   [inline PNG part](https://github.com/Bobcat/llm-pool/blob/98129ce477e9de87f18e1a220505a6be539a8614/README.md#images-in-tool-results).
   Send all results in call order, with no other media or processor
   overrides. LLM Pool must reject remote URLs, file URLs,
   arbitrary content parts and excessive sizes on this path. Preserve
   tool order, reasoning and the real user message. Never insert a
   synthetic question to get past a template restriction.

### The next round and the next turn

Glimmer and Gemma currently allow one image per model request. Accept
one view per batch and start with four views per reply. Reject further
views in that batch without disturbing the accepted one. Keep the image
for subsequent rounds of this turn. A new view replaces it. Older
receipts stay text. A failed replacement in a later batch clears the old
image. Clear it on Stop or turn end. Identify the call in the Inspector.

Keep the bytes separate from the [active text messages](../app/agent/tool_loop.py).
Attach them to a short-lived request copy after adding tool status.
Charge image tokens against the input budget using a verified model
bound. Preserve the output reserve. Include the image on context retry.
Store the attached call ID and image token bound on each request round,
including retries. After reopening, [Auto](../app/agent/history/compaction.py)
can still skip prompt differences across image changes. When estimating
text history, subtract only a known image token count. If only an upper
bound is available, estimate from the text instead. Report actual usage
and a clear error if the image cannot fit.

No image payload in SQLite, `/chat.json`, activity events, logs, traces
or exports. Redact before buffering, including in `?dev`. Keep text and
image metadata in trace views. On the next user message all five history
modes apply to the receipt as usual. Even **Full** does not silently
reload a file which may since have changed. Auto can retain earlier
decisions and omit the receipt. The model can list files and explicitly
view the current version again, even with transcript access off.
Compaction never removes chat files.

## Rollout and review

For each integration, verify in isolation that enabling a feature locally
leaves it inaccessible through the public profile. Test direct API requests,
forged tool calls, voice, Temporary Chat and `?dev`. A refusal must trigger
no lookup, service call or file operation for the denied feature. Check
that public HTML files stay inert and the public app's policy excludes
the wrapper. Repeat with public file access on. Keep new controls and
settings hidden from guests.

Use one branch and PR per changed repository. Review the two halves of
Preview together against exact commits. Record provisional totals for
review and update them after approval. Check off the phase when its
acceptance tests pass.
A blocked capability can stay disabled while independent phases proceed.

- [x] **0. Test the boundaries.** Published the offline
  [browser checks](https://github.com/Bobcat/spa-foundation/pull/7)
  and [network and worker checks](https://github.com/Bobcat/web-fetch/pull/1).
  No production paths enabled.
- [x] **1. Foundation viewer.** Review Source, Preview, Restart and
  disposal in `file-viewer/`. Exercise a self-contained calculator,
  unsupported content, resize and replacement.
  Verify that apps without a configured preview site remain inert.
- [x] **2. OmniChat viewer.** Copy the reviewed viewer unchanged.
  Wire the wrapper and Files lifecycle. Verify stale responses, new
  versions, Back, Download, desktop and touch. Check CSP on the
  live origins and recheck PDF workers. No change to download routes.
- [x] **3. Web Fetch service.** Deliver the socket service, worker
  isolation, bounded downloads, tests and standalone README. Verify
  peer rejection, blocked destinations, redirects, resource recovery,
  cancellation, journal redaction and socket restart.
- [x] **4. Web tools.** Integrate direct links, saving, image search
  and citations. Test a user URL without search, a public redirect,
  an empty file, a CSV used by Bash, missing or broken original image
  URLs, quotas, parallel calls and deletion. Reject partial URLs,
  page-supplied links and stale source numbers before DNS. Verify
  that no fetch uses a search provider's content or image proxy.
  Check both Inspector source references and the service `fetch_id`.
- [x] **5. LLM Pool.** Add the narrow tool-image contract and capability.
  Update README and admin API docs. On Glimmer and Gemma compare the
  same card as user input and tool output. Check emitted tokens, the
  next tool call, text-only requests, models without vision and bad
  inputs. Enable only verified combinations.
- [x] **6. Image viewing.** Verify the pinned decoder and raw RGB transfer
  in Sandbox Pool. Reject oversized dimensions and wrong byte counts.
  Inspect the fresh PNG at LLM Pool. Test both directories, replacement,
  duplicate calls, cancellation, model switch, retries, reopening,
  trace redaction, memory limits and no file publication.
- [x] **7. Long chat.** Run the acceptance test below. Record the
  [results](#ti-57-results) here. Leave the new features disabled outside local access.

### Phase 4 verification

The OmniChat client and socket-activated worker passed seven offline
checks in a disposable VM without a network adapter. They covered a
redirect, CSV, PDF, an empty file, HTML, 8,001 Unicode characters and
the 8 MiB limit. The bytes matched in every case. The journal omitted
the destination and test query.

In a separate test, Python ran through Bash in gVisor and read the
HTML saved by the tool. No public site or search key was needed.

### Phase 5 verification

We tested [LLM Pool PR #25](https://github.com/Bobcat/llm-pool/pull/25)
against the loaded local vLLM servers and repeated the trial through
the deployed API on dc2. Both runs produced the results below. We
supplied a fixed `view_image` call and its result. No chat files or
decoder were involved. The live API also rejected a malformed result
with HTTP 422 without returning the image data.

Two 720 × 360 cards showed six keys each. The orange key was `STO` on
one card and `62` on the other. We asked for a `mark_key` call with the
exact label as a string, then returned a text receipt and checked the
answer. Each card ran once as a user image and once as a tool result in
each mode. The same picture stayed in the next request.

| Model and mode | Correct calls with user image | Correct calls with tool image | Correct final answers |
| --- | ---: | ---: | ---: |
| Gemma 4 Off | 2/2 | 2/2 | 4/4 |
| Gemma 4 On | 2/2 | 2/2 | 4/4 |
| Glimmer 1.5 Low | 2/2 | 2/2 | 4/4 |
| Glimmer 1.5 Extra high | 2/2 | 2/2 | 4/4 |

Every rendered prompt kept the real question and one image marker.
Gemma on vLLM 0.35.0 used [template proposal #55](https://huggingface.co/google/gemma-4-26B-A4B-it/discussions/55)
to place the marker inside the tool response. Glimmer 1.5 on vLLM
`9d233f178` used the `muse` parsers and preserved `"62"` as a string.
All four text-only translation checks passed.

One Gemma Off case remains outside this card test. If the assistant
writes text and calls a tool in the same message, the template can
place that text after the result and end the turn too early. In a
separate text-only search trial the reviewer saw 61 correct answers
out of 80 with this template and 59 with the NVIDIA template.
[Proposal #67](https://huggingface.co/google/gemma-4-26B-A4B-it/discussions/67)
is worth testing with images before changing the pinned template.

We measured extra input tokens against the same text receipt without
the image. Each reserve rounds the processor bound plus image delimiters
up to the next multiple of 16. Gemma allows 560 soft tokens. Glimmer
uses at most 55 × 55 groups of 28 × 28 pixels under the 1,536-pixel limit.

| Model | 720 × 360 | 1,536 × 1,536 | 1,536 × 540 | 1,536 × 1,535 | 1,536 × 1 | Reserve |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 Off | 530 | 531 | 548 | 531 | 562 | 576 |
| Glimmer 1.5 Low | 341 | 2,919 | 1,029 | 2,919 | 58 | 3,040 |

The pool's 289 tests passed. They cover call order, malformed inputs,
size limits and refusal before dispatch to remote, text-only and
unverified vision models. The pool checks the PNG envelope.

### Phase 6 verification

Install the matching Sandbox Pool launcher and Python archive together.
Pillow 13.0.0 adds 19.6 MiB to the archive. Run the pool’s live checks
before updating OmniChat. With `"view_image": true` in `config/local.json`,
OmniChat sends a one-pixel image through the decoder at startup. A failed
check leaves the tool unavailable. The local listener, chat file access
and model capability checks still apply to every reply.

In an offline VM, the [decoder](../app/upstreams/sandbox/image.py) ran
under gVisor on fifteen fixtures. It handled orientation, transparency,
static WebP and resizing, including a 4,000 × 4,000 JPEG. It read the
primary frame of a synthetic phone JPEG with a second image and scaled
16-bit grayscale PNGs to 8 bits. It refused animation, malformed input
and 4,000 × 4,001 PNG and WebP files. After installation, run
[`python -m tests.live_view_image`](../tests/live_view_image.py) from
OmniChat to check the decoder through the pool socket.

In a separate test, OmniChat used the RGB bytes from that VM for the
six-key card. Gemma 4 On and Glimmer 1.5 Low each called `view_image`
once, read all six keys and identified STO as orange. The Inspector
showed the call ID and token bound. The trace and saved turn contained
only text and metadata.

An 8 MiB input and 1,536 × 1,536 random RGB pixels raised peak resident
memory by about 53 MiB in a single OmniChat test process. This includes
PNG encoding, base64 and HTTP request serialization with tracing enabled.
The test used a mock HTTP transport and excludes both pool processes.

On 31 December 2026 the installed Sandbox Pool passed the JPEG,
grayscale PNG and animation checks. It resized a 1,600 × 1,600 image
and returned exactly 7,077,892 bytes, including the four-byte header.
OmniChat passed its startup check with image viewing enabled locally.
Both models read the six-key card correctly again through the installed
pool, each with one `view_image` call. Gemma took 1.36 seconds and
Glimmer took 0.93 seconds for the whole reply.

### Local Preview checks

With the named reporting group, Linux Chromium 158.0.8127.88 and
159.0.8154.58 displayed Hello World and calculated 7 + 5 = 12 in the
same viewer. Both passed in a window and headless with default browser
policies. A missing or report-only allowlist kept the file in Source.
Without the group name, 158 had kept even Hello World in Source.

The calculator showed 12 for 7 + 5 on Linux Chromium 159.0.8154.58 and
159.0.8154.112. Both ran in a disposable VM with a browser window and
in headless mode. Restart, Back, Forward, replacement and returning to
Source without the required policy passed. Packet capture showed no
unexpected traffic during these fixtures. The positive control registered
traffic in all four runs. The Files tests also covered desktop and
emulated touch layouts with and without `?dev`. On desktop, closing
Inspector returned to the chat after an active or revisited preview.
Switching chats during startup or execution caused one history traversal.
Deleting the last turn during Preview returned to Source. Pressing Back
once then returned to the chat.
The public profile test confirmed Files was available while Preview
stayed disabled on both routes.

### TI-57 acceptance test

Use the [selected exchanges experiment](compaction-selected-exchanges-results.md)
as a guide. Start with a fixed, authorized reference image and a short
list of agreed controls. Test a direct URL and an image search separately.
Record the source and verify the photo before scoring the model.
First pass the fixed six-key card through `view_image` on each model.
Distinguish a missing image, a recognition error and a Preview policy
violation from a mistake in the calculator.

1. With Glimmer 1.5 Low and Gemma 4 On, ask for a self-contained page.
   Record whether each model finds, saves and views the intended photo.
   Compare key labels, positions and colors against the reference.
   Try `7 + 5 =` and Clear. Check the visible display and keyboard.
2. Ask for a change while the page is running. Check the old version,
   the update notice and the revised file. Never execute a generated
   page until the browser checks have passed.
3. Cross at least two real Auto cuts with unrelated turns. Confirm which
   receipts and agreements left the request. Reopen the chat. Ask for
   a correction without restating earlier decisions. Inspect the
   revised file. Repeat with transcript access off.
4. If the model stalls, explicitly ask it to reopen the reference.
   Score prompted recovery separately. Record tool failures, view
   counts, cuts, input and output tokens, time and manual observations
   per model. Keep a working tool distinct from a correct simulation.

This tests a workflow. Full TI-57 emulation, automated screenshots of
generated pages, browser automation for websites, login sessions and
giving Bash network access are outside this design.

### TI-57 results

In the initial trial, all three calculators Glimmer built from scratch
could add. Two of Gemma's three showed **Error** because Preview blocked
`eval`. All four long chats retained the agreed changes after two Auto
cuts. The existing file also contained those changes.

In the long chats the model saw the photo in one turn and built the
page in the next. Neither model reopened the photo while building.
The second turn had a description and a tool receipt, without the
pixels. All four pages missed the eight-row layout. With the photo in
the request, Glimmer reproduced the grid in both attempts. Gemma used
fewer rows in both. We repeated the combined task
[after installation](#checks-after-installation).

#### What the models saw

The [reference photo](https://madrona.ca/e/eec/calcpics/TI57/viewLg.jpg)
shows a cream **7** in row 5, column 2. The amber **+** and **=** sit in
column 5, in rows 7 and 8. We checked the decoded image before scoring.
Both models first read all six labels and picked the orange STO key on
the control card.

In separate chats both found the [IT History Society photo](https://ithistory.org/hardware/texas-instruments-ti-programmable-57-ti-57)
through image search, downloaded it and located all three keys. Both
saved the same 480 × 480 WebP. Gemma named it `ithistory.html` and
Glimmer used `ti-57.jpg`. The decoder read the file contents. Gemma
corrected an invalid save path and Glimmer corrected a language code.

With the direct link, Glimmer described all three keys correctly in
both runs. Gemma missed **=** once and called the two amber keys cream
in the other run. Each model had the same 1,536 × 1,152 image. The
transcript setting had no effect before the first cut. The initial
layouts varied between repetitions of the same task.

#### What survived compaction

In each Dutch chat we asked the model to download and examine the
photo, build `/output/ti57.html` with Enter, Escape and a small **LAB 57**
label, then round the corners and add an orange light beside the label.
We replayed unrelated questions and answers from the reading room
experiment until Auto compacted twice. Each time the next live question
asked for the English word for the spine of a book. We reopened the
saved chat from SQLite and asked for a green light without repeating
the keyboard or label requirements.

| Model | `/chat.json` | First recent turn after each cut¹ | Tool calls | Input tokens | Output tokens | Seconds² |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| Gemma 4 On | On | 9 → 41 | 8 | 123,263 | 13,887 | 43.2 |
| Gemma 4 On | Off | 19 → 51 | 9 | 149,003 | 9,899 | 33.5 |
| Glimmer 1.5 Low | On | 23 → 55 | 6 | 125,709 | 3,963 | 19.7 |
| Glimmer 1.5 Low | Off | 22 → 55 | 8 | 131,285 | 3,615 | 20.5 |

¹ Positions start at zero. In all eight cuts Gemma 4 with
thinking off selected exchanges 0, 1 and 2 in full text. We checked the
actual requests after reopening. They contained all three questions and
answers with tool outcomes. The original calls and results were gone.
Neither model asked Bash to read `/chat.json`.

All four corrections began by reading `ti57.html`, which already
contained the label and rounded corners. Three edits changed only the
lamp color. Gemma with transcript access rewrote the page. We saw that
Auto kept the agreements and the edits preserved them. Whether the
models needed the retained history remains open.

² One run per row. Tool calls include failed attempts and one
`view_image` per chat. Tokens sum all live model requests, including both
selections and repeated prefixes. Each model used a 32,768-token window,
an 8,192-token output limit and recommended decoding. Time sums the six
live replies, excluding offline image decoding, replay and browser tests.
The short probes below are separate. **Views** counts `view_image`
calls. Input tokens count the image each time a request included it.
Four probes sent one image twice within a turn.

#### What worked in Preview

We opened the three saved revisions of each page in sandboxed Chromium
159 in a disposable VM without a network adapter. A trusted calculator
passed the isolation and interaction checks first. We replayed the file
updates in Files while the previous revision was running. At all eight
updates the original frame stayed open until **Reload**. The new file
opened in Source and required a fresh click on **Preview**.

All four final pages kept **LAB 57**, the rounder case and a green light.
We checked the rendered buttons, display and computed colors. On all
three revisions of each page, Clear and Escape returned the display to
zero. The arithmetic result was the same with clicks and with Enter.

| Model | `/chat.json` | Initial layout | `7 + 5 =` across revisions |
| --- | --- | --- | --- |
| Gemma 4 On | On | 19 buttons. **+** beside the 7–9 row. | 12 |
| Gemma 4 On | Off | Cream operators. **+** beside **=**. | Error. Preview blocked `eval` on both input paths. |
| Glimmer 1.5 Low | On | 30 buttons. Clear occupied the **=** position. | 12 |
| Glimmer 1.5 Low | Off | 30 buttons. **+** beside the 7–9 row. | 12 |

#### When the model saw the photo while writing code

We combined the direct link and build request in a single turn in two
fresh chats. Glimmer placed 40 buttons in the correct grid, with the
three checked keys in the right positions and colors. Both input paths
worked. Some labels differed, including **x≤t** in place of **x⇄t**.
Gemma corrected a save path, viewed the photo and printed code in its
reply. The last round stopped at 8,192 output tokens before it wrote a
file. The other rounds account for the rest of the output below.
When asked to reopen the photo and save the file with Bash, Gemma
produced a 17-button page. Clear worked. Preview blocked `eval` again
and both attempts to add the numbers showed **Error**.

In the two long chats with transcript access on, we explicitly asked the
model to reopen the photo and correct the layout. Both called
`view_image` once. Gemma produced four rows and still put **+** next to
the 7–9 row. Glimmer placed all 40 keys in eight rows with **7**, **+**
and **=** in their original positions. It used cream for the numbers
and amber for the operators. Both revised pages gave 12 and cleared to
zero using the mouse and keyboard.

| Probe | Model | Tool calls | Views | Input | Output | Seconds² |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Six-key card | Gemma | 1 | 1 | 2,850 | 316 | 0.8 |
| Six-key card | Glimmer | 1 | 1 | 4,016 | 161 | 0.8 |
| Image search | Gemma | 5 | 1 | 14,710 | 3,038 | 12.6 |
| Image search | Glimmer | 4 | 1 | 13,466 | 563 | 4.0 |
| Photo and build together | Gemma | 3 | 1 | 6,109 | 9,182 | 27.4 |
| Photo and build together | Glimmer | 3 | 1 | 14,577 | 1,969 | 10.1 |
| Retry after output limit | Gemma | 2 | 1 | 9,542 | 7,596 | 20.1 |
| Reopen photo in long chat | Gemma | 2 | 1 | 56,372 | 5,028 | 14.9 |
| Reopen photo in long chat | Glimmer | 3 | 1 | 63,608 | 3,101 | 12.5 |

One run per condition leaves the effect of transcript access open.
All four chats still had the relevant agreements in their requests.

#### Test environment

The trial used the local LLM Pool, web-fetch and Bash services with
disposable chats. We copied the first three turns and their files into
fresh chats for the replay. We discarded an earlier replay that omitted
the answer positions used by the selector. The initial search chats
ended after the photo description. All calculators in that trial used
the direct link. The browser tests used the real Preview with saved
pages and simulated responses from the OmniChat API.

A test adapter ran the fixed decoder under gVisor in a VM without a
network adapter and reused RGB for identical files. During these tests
the installed Bash image still lacked Pillow. Glimmer tried to import
it once, then wrote the page without it. Gemma corrected its save path
in both runs. With transcript access off it also tried twice to write
a script in the read-only working directory before succeeding.

#### Checks after installation

We repeated the combined task once per model through the installed
Sandbox Pool. Both viewed the same 1,536 × 1,152 photo and wrote a
working page. Gemma corrected an invalid save path and drew 35 keys
in seven rows, with **+** in row 3. Glimmer drew 40 keys in eight rows.
The positions and colors of **7**, **+** and **=** matched the photo.

In a separate three-turn chat, Glimmer searched for a photo, fetched
the same WebP as before and viewed it. In the next two turns it built
and edited the calculator without reopening the photo. The result had
only 13 keys. The edit rounded the corners and added the orange light
beside **LAB 57**.

| Task | Model | Calls | Views | Requests with image | Input tokens | Output tokens | Seconds |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Photo and build together | Gemma | 5 | 1 | 3 | 16,864 | 7,637 | 22.36 |
| Photo and build together | Glimmer | 3 | 1 | 2 | 14,675 | 2,152 | 11.20 |
| Search, build, edit | Glimmer | 5 | 1 | 1 | 30,404 | 2,720 | 11.45 |

These times include decoding. We replayed the four saved pages in the
same offline Preview test. All four displayed 12 for **7 + 5 =** and
cleared to zero with both mouse and keyboard. The old version stayed
visible until we accepted the update.

## Lines of code by phase

Use the [OmniChat counting rules](chat-inspector.md#lines-of-code-by-phase).
Count backend Python and frontend JS, CSS and HTML separately. Count
non-empty lines in Foundation's own `file-viewer/` JS, CSS and HTML,
including the wrapper, once. For LLM Pool count Python under `app/`
and for Sandbox Pool under `sandbox_pool/`. For web-fetch include
production Python, runtime scripts and service units.
Exclude blanks and comment-only lines except for Foundation's convention.
Exclude tests, demos, generated code, third-party code and vendored copies.
Report dependencies and unrelated changes separately. Phase 0 uses
fixtures. Count the production wrapper in phase 1.

### Estimated net changes

Keep the ranges fixed once implementation starts. Discuss growth near
the upper end and look for duplicate logic. Preserve isolation checks.

| Phase | OmniChat Python | OmniChat UI | Foundation | web-fetch | LLM Pool | Sandbox Pool | Total Δ |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0. Evidence only | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| 1. Foundation | 0 | 0 | 120–190 | 0 | 0 | 0 | 120–190 |
| 2. Files | 12–25 | 30–60 | 0 | 0 | 0 | 0 | 42–85 |
| 3. Service | 0 | 0 | 0 | 260–400 | 0 | 0 | 260–400 |
| 4. Web tools | 190–290 | 18–35 | 0 | 0 | 0 | 0 | 208–325 |
| 5. Tool images | 0 | 0 | 0 | 0 | 55–110 | 0 | 55–110 |
| 6. View image | 135–220 | 12–24 | 0 | 0 | 0 | 0–15 | 147–259 |
| 7. Acceptance | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| **Total** | **337–535** | **60–119** | **120–190** | **260–400** | **55–110** | **0–15** | **832–1,369** |

### Measured totals

Baseline on 31 December 2026. OmniChat UI includes 3,708 JS, 1,943 CSS
and 407 HTML lines. The Foundation viewer has 652 JS and 209 CSS lines.
The phase 1 delta includes
141 lines in Foundation and 56 in the wrapper shipped by OmniChat,
counted once as planned. The complete browser identity and history checks
put this phase seven lines above its estimate. Phase 2 adds 41 Python
lines and 20 UI lines. The dedicated host route and response headers
account for most of the extra Python. Together the phases add 258 lines
against an estimate of 162–275.

| Phase | OmniChat Python | OmniChat UI | Foundation | web-fetch | LLM Pool | Sandbox Pool | Total (Δ) | Commits |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Baseline | 5,039 | 6,058 | 861 | 0 | 8,314 | 1,748 | 22,020 | [OmniChat](https://github.com/Bobcat/omni-chat/commit/da0a2ee5a3ff9ac7cf0dfc23fe8f7e1e0e10df87) · [Foundation](https://github.com/Bobcat/spa-foundation/commit/4b0431db0f79b830926659f5b2541d24de2de778) · [LLM Pool](https://github.com/Bobcat/llm-pool/commit/32ad0db4a3357e14b61653283d80ea3fd7058160) · [Sandbox Pool](https://github.com/Bobcat/sandbox-pool/commit/0f74355aa1c0fab544dd2b59a8e379a74b9a0e2c) |
| 0. Evidence | 5,039 | 6,058 | 861 | 0 | 8,314 | 1,748 | 22,020 (0) | [OmniChat](https://github.com/Bobcat/omni-chat/commit/a95f6b04cfbead5bdd4f04909d4583d0d52e3adb) · [Foundation](https://github.com/Bobcat/spa-foundation/commit/b93898202b40de4f152ac339ce6813454efa4c20) · [web-fetch](https://github.com/Bobcat/web-fetch/commit/2cb83f087705ac4446940ba764e1fee80b1367c2) |
| 1. Foundation | 5,039 | 6,058 | 1,058 | 0 | 8,314 | 1,748 | 22,217 (+197) | [Foundation](https://github.com/Bobcat/spa-foundation/commit/a8d44bd25789659483cda3630a91e6a7968ea6f7) · [Wrapper](https://github.com/Bobcat/omni-chat/commit/a3bcf379b9f521468715e666258fad125c3e50c0) |
| 2. Files | 5,080 | 6,078 | 1,058 | 0 | 8,314 | 1,748 | 22,278 (+61) | [OmniChat](https://github.com/Bobcat/omni-chat/commit/7d3dce7866ebe5077edccf82ce985ee9fd2727cc) |
| 3. Service | 5,080 | 6,078 | 1,058 | 346 | 8,314 | 1,748 | 22,624 (+346) | [web-fetch](https://github.com/Bobcat/web-fetch/commit/6a190761a2ba95a255b953793903c5b6867dd493) |
| Preview follow-up | 5,080 | 6,078 | 1,062 | 346 | 8,314 | 1,748 | 22,628 (+4) | [Foundation](https://github.com/Bobcat/spa-foundation/commit/7fc932131a308d075b9e903427995c3e008078cc) · [Wrapper](https://github.com/Bobcat/omni-chat/commit/8e22058f55285b410c11f19e105b23b0a758663f) |
| 4. Web tools | 5,370 | 6,091 | 1,062 | 346 | 8,314 | 1,748 | 22,931 (+303) | [OmniChat](https://github.com/Bobcat/omni-chat/commit/ef16c0846b72c07afad66599fbb945ab5c39670b) |
| Simplified relay | 5,355 | 6,091 | 1,062 | 193 | 8,314 | 1,748 | 22,763 (-168) | [OmniChat](https://github.com/Bobcat/omni-chat/commit/d110fd75f2ed639407c58fab62e1ce281afee0f0) · [web-fetch](https://github.com/Bobcat/web-fetch/commit/5563b5c450056d983cfc364d1dcda0e8917c862a) |
| 5. Tool images | 5,355 | 6,091 | 1,062 | 193 | 8,388 | 1,748 | 22,837 (+74) | [LLM Pool](https://github.com/Bobcat/llm-pool/commit/98129ce477e9de87f18e1a220505a6be539a8614) |
| 6. View image | 5,579 | 6,097 | 1,062 | 193 | 8,388 | 1,748 | 23,067 (+230) | [OmniChat](https://github.com/Bobcat/omni-chat/commit/91a4999564a6c2c36da57cb8e75a6d2dd95e3103) · [Sandbox Pool](https://github.com/Bobcat/sandbox-pool/commit/ffa592d01d0707d55847bbc7870b7922065ae274) |
| 7. Acceptance | 5,579 | 6,097 | 1,062 | 193 | 8,388 | 1,748 | 23,067 (0) | [OmniChat tested](https://github.com/Bobcat/omni-chat/commit/687cf25efb059f884a59dbcd4506cb5728b750e4) |
