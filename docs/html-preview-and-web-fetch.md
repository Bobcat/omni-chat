# HTML preview, web fetch and image input

Ask the model to read a public web page or save a file from a URL.
It can inspect an image, build an interactive page and revise it as
the user tries each version alongside the conversation. The reference
and the page survive context compaction.

**Design for review · 31 December 2026.** The first acceptance test is
a TI-57 calculator. Limits and rollout choices below are proposals
unless marked as existing.

## One conversation

| Who | Action | Result |
| --- | --- | --- |
| User | “Maak een werkende TI-57 in één HTML-bestand. Zoek eerst een foto van de voorkant.” | A new chat with file access |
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

Protect the user's machine and the machines hosting the services.
A public guest, a model, a website and a generated file can all supply
hostile input. A model instruction cannot enforce a security boundary.

| Risk | Where to stop it |
| --- | --- |
| A page reads the chat or contacts services on the reader's LAN | Browser isolation and the preview release checks |
| A URL reaches the host, a development machine, a router, a VPN peer or a metadata service | Independent outbound network rules plus the fetch client's destination checks |
| A model embeds chat data in a URL | OmniChat limits where URLs can come from before any DNS lookup |
| A parser consumes excessive resources or opens another file | Bounded, isolated processing with only the requested input |
| A generated file replaces another guest's work | Existing owner checks, chat lock, paths and quotas |

The three features can be enabled independently. Missing isolation
leaves the affected operation disabled. No direct host fetch, host
decoder, unrestricted iframe or browser proxy as a fallback.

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
  on desktop and mobile. Browser Back exits Files to the previous
  panel or chat. Source and Preview add no history entries.
  Dispose on Back, panel close, chat switch, deletion and failed load.
  Download always saves the version the reader opened.

Use the existing authorized Blob request in
[`files.js`](../static/src/workflows/chat/files.js). Keep attachment,
no-store and nosniff headers. Keep HTML inert in messages, Markdown,
the Inspector and all other previews. Temporary Chat has no Files panel.

### Browser isolation to prove in phase 0

The [OmniChat policy](../app/main.py) blocks inline scripts.
[`srcdoc` inherits its parent's policies](https://www.w3.org/TR/CSP3/#security-inherit-csp).
An inline calculator cannot run directly under that policy. Never add
`unsafe-inline` for scripts to OmniChat.

1. Use a fixed, trusted wrapper on a dedicated, cookieless site outside
   the application's cookie domain. It serves only static code, with
   no credentials, uploads, analytics or API. Configure the exact app
   origins allowed to embed it. Only the HTML feature adds this one
   frame origin to the app's policy. Keep the existing worker policy.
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
   Keep the wrapper free of interpolation and never inject markup into
   either trusted document. Check the effective policy in each browser.

**Observed so far.** A local Foundation fixture used a fixed script
approved by hash. Chromium and Firefox ran its counter and blocked
parent access, cookies, local storage, parent navigation, fetch and an
image request. A separate page under `frame-src 'self'` could navigate
within its frame. With `srcdoc` and `frame-src 'none'`, the target
received no request. The fixture did not exercise the proposed wrapper
or arbitrary programs. WebKit's process sandbox could not start here.

**Release condition.** Test the deployed headers and wrapper with
controlled endpoints in a disposable network. Observe traffic outside
the browser, including DNS, speculative loads, redirects and WebRTC.
Test forged messages, keyboard focus, browser Back, reload, a bounded
busy loop and closing the panel. An iframe gives no hard CPU limit.
CSP alone does not prove zero network access. If a browser cannot meet
the isolation requirements, keep Source and Download there. If reliable
enforcement across supported browsers proves infeasible, stop for a
design decision before shipping script execution.

## Fetching public content

### The standalone service

Create `web-fetch` after design approval. It returns bounded text or
bytes for a public web URL. OmniChat controls authorization, file paths,
publication and citations. Only OmniChat holds the search API key.

```text
  OmniChat                         web-fetch                         network
  check source and budget
       │ local socket              dedicated identity and sandbox
       ├── URL + text/bytes ─────► validate URL, resolve, pin address
       │                           │                         ┌─ deny LAN, host, VPN, metadata
       │                           └── HTTP(S) GET ─────────►│  independent outbound filter
       │                                                     └─ allow public destination
       ◄── metadata + body ─────── bounded read, optional text extraction
  publish under chat lock
```

Use a private Unix socket with restrictive directory and socket modes.
Check peer credentials at both ends. No public listener. Start with one
request per connection and a bounded number of workers. A small versioned
JSON header carries `url` and `mode` (`text` or `bytes`). Prefix each
header with a four-byte network-order length, maximum 8 KiB. Reply with
status, media type, byte count and optional title and truncation flag,
then exactly that many bytes. Reject bad versions, oversize lengths,
short reads and malformed replies. No filenames or client headers.

Run the service as a dedicated systemd user in a restricted filesystem
and network namespace. Expose only its runtime, CA roots, designated
resolver and socket. No home directories, other service sockets,
application secrets, proxy environment or persistent response cache.
Bound CPU, tasks, memory, lifetime and simultaneous connections. Disable
core dumps. Log only request ID, status, size and timing. Close the
socket on Stop. A disconnected job must release its slot within a
tested bound, including during DNS.

**Host protection comes first.** Enforce outbound rules outside the worker.
Use a dedicated route to the public internet. Permit only the designated
DNS path and public TCP 80 and 443. Deny local, special-use, private, link-local,
multicast and metadata destinations, internal and VPN routes, host
interfaces and our own public addresses. Cover IPv4 and IPv6 or disable
the unsupported family in this namespace. Check public hostnames and
ingress aliases as well. A public address can route back to a local
service through NAT. Verify the effective route after translation.
Keep the route closed until the policy is verified. Loss of the
filter must close the route. Test startup, reboot and changes to the
firewall or VPN. The worker cannot alter the policy.

### One HTTP client

Use the [OWASP guidance for arbitrary external destinations](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html#case-2-application-can-send-requests-to-any-external-ip-address-or-domain-name).
Separate transport validation from operating-system enforcement.

| Candidate | Integration | Wheel alone | Including dependencies |
| --- | --- | ---: | ---: |
| [safehttpx 0.2.3](https://pypi.org/project/safehttpx/0.2.3/) | Async HTTPX2, validated transport, `max_bytes` | 12,054 B | 508,430 B · 8 packages |
| [Microsoft AntiSSRF 1.0.0](https://github.com/microsoft/AntiSSRF/tree/e284679ad7fe2019ba2e34cb34b6141373e35910/python) | Synchronous Requests session, address ranges and header policies | 16,591 B | 682,743 B · 6 packages |

Measured with pip 25.0.1 on Linux x86-64, Python 3.12.12. Used
`--dry-run --ignore-installed --only-binary=:all:` and summed the
selected PyPI wheel sizes. These are download sizes. Neither package
has been installed or security-tested for this design.

Test both on identical fixtures. Require validated connections with TLS
hostname verification, bounded decompression and effective cancellation.
Check the resolver each uses against the namespace rules. A synchronous
client is viable in a disposable worker if Stop terminates the work.
Reject a client that fails any protection. Among those that pass,
compare a normal article, a manual and a photo download. Prefer the
least custom security code. Use package size only to break a tie.
Pin one client. If neither passes, stop.

| OWASP guidance and local requirements | Proposed control | Phase 0 evidence |
| --- | --- | --- |
| Constrain protocols and destinations | HTTP on 80 or HTTPS on 443. No userinfo, IP literals or caller headers | Invalid requests produce no outbound connection |
| Validate every resolved address | Reject mixed public/private answers. Connect only to a checked address and retain hostname verification | Controlled A/AAAA and DNS changes, verify actual destination |
| Control redirects | Disable automatic redirects. Recheck each hop, at most three. No HTTPS downgrade | Public redirect works. Internal target, downgrade and loop stop before a forbidden connection |
| Restrict network routes | Independent filter, including host and LAN addresses | Use a controlled test client in the same isolation with no library policy. All forbidden test endpoints remain unreachable |
| Limit untrusted data and work | Bound raw and decoded sizes, time, memory and concurrency | Slow, compressed, oversized and cancelled responses release resources |

Use synthetic destinations in a private test network. Never probe real
LAN devices or cloud metadata. Include the tested network policy,
threat model, deployment diagram, example request, limitations and this
control-to-test mapping in the new repository's README. Report what
was actually verified.

## What the model can request

### A link from the user

“Vat `https://example.org/article` samen” can go straight to
`web_fetch`. No search, search key or image support is required.
The same tool can save a manual, CSV, archive, image or other file.
Use exactly one of `url` and `source`, with optional `save_as`.
Only a model tool call starts a fetch. Pasting a link does nothing by itself.

| Example arguments | Result |
| --- | --- |
| `{"url":"https://example.org/article"}` | Readable text with title, source number, URL and truncation flag |
| `{"url":"https://example.org/data.csv","save_as":"/output/data.csv"}` | Original file in the chat and a receipt with path, byte count and source |
| `{"source":3}` | Read the page behind search result 3 |
| `{"source":2,"save_as":"/output/front.jpg"}` | For an image result, save the image. For a regular result, save the resource at its URL |

Accept a public web URL copied exactly from a user message in the current
context or a numbered search result returned in this reply. Verify
provenance **before DNS**. Use original user text, excluding any added
instructions. A URL in an answer, file or page body grants no permission.
Reject model-added query parameters. This limits disclosure of chat data
to arbitrary sites. A URL can itself contain a secret. Messages and tool
arguments may persist in history even on failure. Explain this before
public rollout.

- Use GET only. No account sessions, cookies, forwarded headers, proxy
  credentials, request bodies or referrer. Strip fragments. Preserve the
  path and query. Mark plain HTTP as unencrypted. Revalidate each
  redirect. Never grant a new tool permission from a redirect.
- In text mode extract text and headings from HTML in isolation with
  scripting and subresource loading disabled. Accept plain text, CSV
  and JSON. For binary or unsupported content, suggest `save_as`.
  Distinguish an empty page from a successful read.
- In file mode save the decoded HTTP entity as opaque bytes. Ignore
  server filenames. Never auto-open, execute or unpack downloads.
- Start with a 10 s deadline across hops, 8 MiB each for wire and
  decoded body and 8,000 characters for returned text. Mark shortened
  text. Reject oversize downloads in full. Allow four fetches per reply,
  separate from the four searches. Bound jobs per guest and across the
  service. Count rejected calls against the budget. Give recoverable
  errors without internal addresses, raw exceptions, upstream headers
  or error bodies.

### A link from search

Keep text search as the default. Add `type="image"` to
[`web_search`](../app/agent/tools/web_search.py). Map it to
[DeepSeek's `text_to_image`](https://api-docs.deepseek.com/guides/search/).
Send the query and filters only. Keep the existing result count.

Give the model the source page, title, description and whether an
image can be saved. Hold temporary image URLs in a per-reply map
outside the stored turn and Inspector. They currently expire after
seven days. Save the selected image through the same protected service
without sending the search API key. An absent or expired link needs
another search. A saved photo remains usable without the link.

Share one source counter across search and fetch. Assign numbers in
request order when the batch finishes. Reuse a search result's number
for that page or image. Give a direct link its own number. Only accept
numbers from earlier completed rounds of this reply. Preserve citation
labels and spoken source names. Expose only number, title and public
page URL to the browser's source list. Update
[`tool_event`](../app/chats/turns.py) so a direct fetch also survives
reopen and advances the next number. Treat all returned content as data.

### File ownership and cancellation

Use the [reply tool contract](../app/agent/tools/contract.py) in
`app/agent/tools/`, the socket client in `app/upstreams/` and model-facing
text in [prompts.py](../app/agent/prompts.py). Keep tool definitions
stable within a reply. Only Bash receives the eligible `/chat.json`
snapshot. Separate that permission from working with individual files.

Fetch before taking the file lock. Recheck ownership under the lock
after the await and before publishing. Validate paths under `/output/`
with the [existing file rules](../app/upstreams/sandbox/files.py).
Use a new filename. A collision asks for another path. Apply entry,
memory, guest and global quotas to the latest tree. Publish atomically
through [chat storage](../app/chats/files.py) and report changes like
Bash. Preserve concurrent edits. Calls in one batch cannot depend on
one another. Wait for a save receipt before viewing a new file.

Stop before publication discards pending bytes. After publication the
file stays, even if the answer fails. Test Stop during transfer, lock
wait and commit, including a parallel Bash call. A deleted chat must
never be recreated by a late result. Temporary Chat needs bounded,
volatile staging through every service and log path.

## Letting the model see an image

Both loaded models advertised image input. With a fixed six-key card
and an explicit two-row answer format, Glimmer 1.5 Low and Gemma 4 Off
identified the orange key and both read `STO` as `ST0`. LLM Pool returned
HTTP 422 for the same card as a tool result. Its
[message schema](https://github.com/Bobcat/llm-pool/blob/32ad0db4a3357e14b61653283d80ea3fd7058160/app/schemas.py)
requires text for that role. The Glimmer template renders image parts.
The vLLM route still needs an end-to-end test.

```text
  /input/ or /output/    one file under chat lock
            │
            ▼
  offline Sandbox Pool   fixed decoder, bounded pixels, normalized image
            │
            ├─ receipt ─► stored tool message ─► history and /chat.json
            └─ pixels ──► live requests only ──► LLM Pool ─► vision model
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
3. Accept static JPEG, PNG and WebP up to 8 MiB. Check the 16 megapixel
   limit before pixel allocation. After orientation, limit the longest
   side to 1,536 pixels and the normalized JPEG or PNG to 2 MiB.
   Strip metadata. Reject malformed or animated images. Measure peak
   memory. Keep bytes opaque in
   OmniChat. The runtime still decodes them. Verify its isolation too.
4. Save a text receipt with path, size, dimensions and outcome. For
   live requests, send the same tool call ID with that text and one
   inline image part. LLM Pool must reject remote URLs, file URLs,
   arbitrary content parts and excessive sizes on this path. Preserve
   tool order, reasoning and the real user message. Never insert a
   synthetic question to get past a template restriction.

### The next round and the next turn

Glimmer and Gemma currently allow one image per model request. Accept
one view per batch and start with four views per reply. Keep the image
for subsequent rounds of this turn. A new view replaces it. Older
receipts stay text. Clear the active image on a failed replacement,
Stop or turn end. Identify the attached call in the Inspector.

Keep the bytes separate from the [active text messages](../app/agent/tool_loop.py).
Attach them to a short-lived request copy after adding tool status.
Charge image tokens against the input budget using a verified model
bound. Preserve the output reserve. Include the image on context retry.
Skip prompt-difference estimates across image changes and avoid charging
the previous turn's pixels to text history. Report actual usage and a
clear error if the image cannot fit.

No image payload in SQLite, `/chat.json`, activity events, logs, traces
or exports. Redact before buffering, including in `?dev`. Keep text and
image metadata in trace views. On the next user message all five history
modes apply to the receipt as usual. Even **Full** does not silently
reload a file which may since have changed. Auto can retain earlier
decisions and omit the receipt. The model can list files and explicitly
view the current version again, even with transcript access off.
Compaction never removes chat files.

## Rollout and review

Use separate switches for the trusted preview site, fetch service
and image input. Start disabled. Verify each on the local listener
before enabling it on the public profile. Apply existing model, file
and ownership rules to text and voice. Only offer `save_as` and
`view_image` with file access. Keep plain text search working without
the new services. A failed operation must never switch to a less
restricted implementation.

Use one branch and PR per changed repository per phase. Review related
PRs together against exact commits. Record tests and limitations, update
the measured row after approval and verify the installed combination
before enabling it. Check off the phase when its acceptance tests pass.
A blocked capability can stay disabled while independent phases proceed.

- [ ] **0. Prove the boundaries.** In SPA Foundation, repeat the
  browser checks with the cross-site wrapper in Chromium, Firefox
  and Safari. Cover desktop, Android and iOS. In the new service repository,
  compare the clients against the same controlled URLs, network rules
  and worker limits. Publish the evidence and choose a client. Keep
  unverified paths closed.
- [ ] **1. Foundation viewer.** Add Source, Preview, Restart and
  disposal in `file-viewer/`. Exercise a self-contained calculator,
  unsupported content, resize and replacement in the feature demo.
  Verify that apps without a configured preview site remain inert.
- [ ] **2. OmniChat viewer.** Copy the reviewed viewer unchanged.
  Wire the wrapper and Files lifecycle. Verify stale responses, new
  versions, Back, Download, desktop and touch. Check CSP on the
  live origins and recheck PDF workers. No change to download routes.
- [ ] **3. Web Fetch service.** Deliver the socket service, isolation,
  deployment rules, bounded text and byte modes, tests and standalone
  README. Verify startup refusal, peer rejection, resource recovery,
  cancellation and independent network enforcement after restart.
- [ ] **4. Web tools.** Integrate direct links, saving, image search
  and citations. Test a user URL without search, a public redirect,
  missing content, a CSV used by Bash, an expired image link, quotas,
  parallel calls and deletion. Check public and temporary restrictions.
- [ ] **5. LLM Pool.** Add the narrow tool-image contract and capability.
  Update README and admin API docs. On Glimmer and Gemma compare the
  same card as user input and tool output. Check emitted tokens, the
  next tool call, text-only requests, models without vision and bad
  inputs. Enable only verified combinations.
- [ ] **6. Image viewing.** Verify the pinned decoder in Sandbox Pool.
  Integrate `view_image` in OmniChat. Test both directories, an image
  changed after opening, replacement, cancellation, model switch,
  retries, trace redaction, memory limits and no file publication.
- [ ] **7. Long chat.** Run the acceptance test below. Record the
  results here and review the public deployment decision separately.

### TI-57 acceptance test

Use the [selected exchanges experiment](compaction-selected-exchanges-results.md)
as a guide. Start with a fixed, authorized reference image and a short
list of agreed controls. Test a direct URL and an image search separately.
Record the source and verify the photo before scoring the model.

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

## Lines of code by phase

Use the [OmniChat counting rules](chat-inspector.md#lines-of-code-by-phase).
Count backend Python and frontend JS, CSS and HTML separately. Count
non-empty lines in Foundation's own `file-viewer/` JS, CSS and HTML,
including the wrapper, once. For LLM Pool count Python under `app/`
and for Sandbox Pool under `sandbox_pool/`. For web-fetch include
production Python, runtime scripts, service units and network rules.
Exclude blanks and comment-only lines except for Foundation's convention.
Exclude tests, demos, generated code, third-party code and vendored copies.
Report dependencies and unrelated changes separately.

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
Record totals, phase deltas and reviewed implementation commits.

| Phase | OmniChat Python | OmniChat UI | Foundation | web-fetch | LLM Pool | Sandbox Pool | Total (Δ) | Commits |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Baseline | 5,039 | 6,058 | 861 | 0 | 8,314 | 1,748 | 22,020 | [OmniChat](https://github.com/Bobcat/omni-chat/commit/da0a2ee5a3ff9ac7cf0dfc23fe8f7e1e0e10df87) · [Foundation](https://github.com/Bobcat/spa-foundation/commit/4b0431db0f79b830926659f5b2541d24de2de778) · [LLM Pool](https://github.com/Bobcat/llm-pool/commit/32ad0db4a3357e14b61653283d80ea3fd7058160) · [Sandbox Pool](https://github.com/Bobcat/sandbox-pool/commit/0f74355aa1c0fab544dd2b59a8e379a74b9a0e2c) |
| 0. Evidence | | | | | | | | |
| 1. Foundation | | | | | | | | |
| 2. Files | | | | | | | | |
| 3. Service | | | | | | | | |
| 4. Web tools | | | | | | | | |
| 5. Tool images | | | | | | | | |
| 6. View image | | | | | | | | |
| 7. Acceptance | | | | | | | | |
