# HTML preview, web fetch and image input

Ask a local model to read a public web page or save a file from a URL.
It can inspect an image and build an interactive page. Try each revision
alongside the conversation. The reference and the page survive compaction.

**Through phase 4 · 31 December 2026.** The owner can try HTML Preview
on the [direct local connection](#browser-isolation). The default is off.
Web Fetch has passed offline integration tests. Live access remains off
until the [dedicated gateway](#protecting-the-host-and-the-lan) is available.
The first acceptance test is a TI-57 calculator. The new features are
local only. Limits below are proposals unless marked as existing.

## Who can use it

Start with all three switches off. Each requires a direct local request
as defined by [`is_direct_local_request`](../app/api/access.py). Keep
the existing origin, ownership and file checks.

| Switch | Direct local access when enabled | All other requests |
| --- | --- | --- |
| HTML Preview | Run a file explicitly after the local isolation check | No Preview, wrapper origin or frame permission |
| Web fetch | Read a link, save a file with file access, search for images | No `web_fetch` or image search |
| Image input | Let a verified local model view a chat file | No `view_image` |

Derive permissions on the server for each request, including voice and
Temporary Chat. Only offer the new tools to local models. Require file
access for `save_as` and `view_image`. Enforce the same rules at dispatch,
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
| A URL reaches the host, a development machine, a router, a VPN peer or a metadata service | Independent outbound network rules plus the fetch client's destination checks |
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

The [web-fetch](https://github.com/Bobcat/web-fetch) service returns bounded text or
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
Check peer credentials at both ends. No public listener. Try one disposable
worker per connection with systemd socket activation (`Accept=yes`).
Verify which identity each peer sees and enforce a connection limit.
Reject unexpected peers before exchanging data. A small versioned
JSON header carries `url`, `mode` (`text` or `bytes`) and a fresh random
`fetch_id` generated by OmniChat for this one fetch. Prefix each
header with a four-byte network-order length, maximum 8 KiB. Reply with
the same ID, status, media type, byte count, a bounded list of hops
and optional title and truncation flag, then exactly that many bytes.
Reject bad versions, oversize lengths, short reads and malformed
replies. No filenames or client headers.

Run the service as a dedicated systemd user in a restricted filesystem
and network namespace. Expose only its runtime, CA roots, designated
resolver and inherited socket. Combine `RestrictAddressFamilies=AF_INET`
with `SystemCallArchitectures=native` to prevent new Unix sockets
through a second system call ABI. No home directories,
other service sockets, application secrets, proxy environment or
persistent response cache.
Bound CPU, tasks, memory, lifetime and simultaneous connections. Disable
core dumps. Close the socket on Stop. A disconnected job must release
its slot within a tested bound, including during DNS.

**Phase 0.** With systemd 255 and `Accept=yes` the client saw PID 1
and UID 0. The worker saw the connecting user's UID. Check the socket
path and permissions as well as these identities. The worker ran with
64 MiB, eight tasks, no effective capabilities and no new privileges.
One busy worker filled the test limit. A second connection closed
without a reply. Handle that as a service failure. During stalled DNS
and HTTP reads we observed worker exit within about 55 ms of disconnect.
The fully emulated VM polled every 25 ms. A fresh worker was admitted
after each cancellation.

### Protecting the host and the LAN

Give the router a separate network namespace with no services. Never
use the host's network namespace as that router. The worker cannot
change its rules. Reject unapproved traffic before Linux looks up
local destinations, even when the packet filter disappears.

- Use a dedicated IPv4 route. Give the namespace no IPv6 addresses
  or routes. A LAN device can have a public IPv6 address.
- Allow DNS over UDP and TCP 53 only to the designated public resolver.
  Allow TCP 80 and 443 to public destinations. The resolver must have no
  internal zone or search suffix. Use DNS alone in the client's private NSS configuration
  and `options no-aaaa` in its private glibc resolver configuration.
  AntiSSRF tries the first address only. The dual-stack fixture worked
  over IPv4 with no AAAA query. A truncated UDP reply triggered a TCP
  query to the same resolver. Never switch resolvers on refusal or failure.
- Deny local, special-use, private, link-local, multicast and metadata
  destinations, internal and VPN routes, host interfaces and our own
  public addresses. Check ingress aliases and the effective route after
  address translation. A public hostname can lead back to a local service.
- Require a verified, current set of local and public addresses. Keep
  the route closed if that set is unknown, stale or changing. Forward
  only packets explicitly allowed by the active filter. Losing the
  filter must remove connectivity. Test startup, reboot, a changed
  public IP, firewall reload and VPN changes in a disposable VM with
  its own rules. Never change the firewall or VPN of dc1 or dc2 to test
  these cases. If the deployment cannot enforce this, keep fetch off.

The destination sees the outbound IP even when the app sits behind an
inbound tunnel. A public rollout would need a separate decision about
an exit network isolated from the owner's machines.

### One HTTP client

Use the [OWASP guidance for arbitrary external destinations](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html#case-2-application-can-send-requests-to-any-external-ip-address-or-domain-name).
Separate transport validation from operating-system enforcement.

| Client reviewed | Integration | Wheel alone | Including dependencies |
| --- | --- | ---: | ---: |
| [safehttpx 0.2.3](https://pypi.org/project/safehttpx/0.2.3/) | Async HTTPX2, validated transport, `max_bytes` | 12,054 B | 508,430 B · 8 packages |
| [Microsoft AntiSSRF 1.0.0](https://github.com/microsoft/AntiSSRF/tree/e284679ad7fe2019ba2e34cb34b6141373e35910/python) | Synchronous Requests session, address ranges and header policies | 16,591 B | 682,743 B · 6 packages |

Measured with pip 25.0.1 on Linux x86-64, Python 3.12.12. Used
`--dry-run --ignore-installed --only-binary=:all:` and summed the
selected PyPI wheel sizes. These are download sizes.

The offline tests used Microsoft AntiSSRF only.
[safehttpx 0.2.3](https://github.com/gradio-app/safehttpx/blob/d36367740b46c98c08137399e85c4e7fa36079fd/safehttpx/__init__.py)
can accept mixed address sets and retry resolution through Google DNS.
Both conflict with this policy.

Pin AntiSSRF. Disable `add_xff_header`, Requests' `trust_env` and
automatic redirects. Apply `add_denied_addresses` to our own addresses.
Enable `allow_plain_text_http` only for HTTP on port 80. Request
`Accept-Encoding: identity`. Reject other content encodings before
reading the body. Stream bytes with automatic decompression disabled.
Use the mounted AntiSSRF adapter for one hop at a time. Requests 2.34.2
can read a redirect body to prepare the next request even with
`allow_redirects=False`. Close each redirect response without reading it.

| OWASP guidance and local requirements | Proposed control | Phase 0 evidence |
| --- | --- | --- |
| Constrain protocols and destinations | HTTP on 80 or HTTPS on 443. No userinfo, IP literals or caller headers | The fixture rejected an unsupported scheme and userinfo. Its `.test` restriction rejected the explicit port and IP literal |
| Validate every resolved address | Reject mixed answers. Pin a checked IPv4 address and verify the hostname | Private, mixed and own addresses refused. Changed DNS answer refused on the second request. Wrong-name certificate rejected |
| Control redirects | Recheck every hop, at most three. No HTTPS downgrade | Second site worked without a cookie. Private target, downgrade and loop refused |
| Restrict network routes | Independent filter, including host and LAN addresses | Removing the filter cut off both sites. Both router addresses stayed unreachable with a test listener. Adding one site to the own-address set blocked only that site |
| Limit untrusted data and work | Bound headers, body, time, memory and concurrency | Refused non-identity encoding and more than 1 KiB. A silent server hit a one-second read timeout. Tested cancellation separately |

The [offline tests](https://github.com/Bobcat/web-fetch/tree/2cb83f087705ac4446940ba764e1fee80b1367c2/tests/isolated)
used fixed destinations, an HTML snippet and synthetic PDF and JPEG
signatures. The VM had no uplink. Never probe real LAN devices or cloud
metadata.

**Phase 3.** The [combined service tests](https://github.com/Bobcat/web-fetch/tree/6a190761a2ba95a255b953793903c5b6867dd493/tests/service)
verified peer identities, URL and header limits, resolver isolation,
cancellation and journal redaction in an offline VM. A response that
sent data every half second hit the 10 s deadline. Direct socket tests
confirmed that losing the filter or letting the address list expire
closed the route. The VM simulated public address and VPN route changes.

The VM supplied its own address list. Before enabling live access, verify
the [dedicated gateway](https://github.com/Bobcat/web-fetch/blob/6a190761a2ba95a255b953793903c5b6867dd493/deploy/README.md#dedicated-gateway)
and its inventory of all public addresses and inbound aliases. The
gateway must withdraw access before addresses or routes change.

## What the model can request

The `web_fetch` server setting defaults to `false`. Enabling it lets
sites see the uplink's public IP and the requested URL. Check the
[deployment requirements](https://github.com/Bobcat/web-fetch/blob/9b705237ca79d0e7c9afcd13dc1bb3651bc06faa/deploy/README.md)
before enabling it. This switch also controls image search. It has no
effect on ordinary text search.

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

Verify the source **before DNS**. Accept exactly two forms.

- `url` must match a whole URL in an original user message still in
  context. Exclude added instructions and surrounding prose punctuation.
  Reject ambiguous boundaries, partial matches and model-added parameters.
  `https://example.com` does not match `https://example.community/a`.
  Voice needs a literal URL in the transcript or a search result.
- `source` must refer to a registered result from a completed
  `web_search` round in this reply. Resolve it from the server's map.
  A citation number alone grants no permission.

Never follow links merely because they occur in a fetched page, snippet,
image, file, Bash result or assistant message. A malicious page could
otherwise direct the model to disclose information through its choice
of links. Even an allowed URL may contain a secret. Messages and tool
arguments can persist in history after a failed request.

- Use GET only. No account sessions, cookies, forwarded headers, proxy
  credentials, request bodies or referrer. Strip fragments. Preserve the
  path and query. Mark plain HTTP as unencrypted. Revalidate each
  redirect. Never grant a new tool permission from a redirect.
- In text mode extract text and headings from HTML in isolation with
  scripting and subresource loading disabled. Accept plain text, CSV
  and JSON. For binary or unsupported content, suggest `save_as`.
  Distinguish an empty page from a successful read.
- In file mode save the response body as opaque bytes. Ignore
  server filenames. Never auto-open, execute or unpack downloads.
- Start with a 10 s deadline across hops, 8 MiB for the body
  and 8,000 characters for returned text. Mark shortened
  text. Reject oversize downloads in full. Allow four fetches per reply,
  separate from the four searches. Bound jobs per guest and across the
  service. OmniChat admits two concurrent fetches per guest and four
  in total. Count rejected calls against the budget. Give recoverable
  errors without internal addresses, raw exceptions, upstream headers
  or error bodies.

### Tracing a fetch

OmniChat records the verified origin with the tool call. For a literal
URL, reference the latest eligible user turn containing it. For a search
result, reference the source number and the search call that produced
it. The Inspector can show **User message · Turn 12** or **Web search ·
Source 3 · TI-57 front keypad** using the effective query already stored
with that search. There is no trusted-site exception for model guesses.
Record a refusal before DNS in OmniChat alone.

Return the normalized host and, if connected, the peer IP for each hop.
Keep this diagnostic data with the chat's tool activity for the Inspector.
Exclude it from model messages. Filter saved and active turns in
[`ChatJSON`](../app/chats/turns.py) when building `/chat.json`.
Storage and the Inspector still need the full record. Delete it with the chat.
Keep Temporary Chat activity in memory only.

Correlate the Inspector and service journal by `fetch_id`. Never reuse
the browser's `request_id`. Log only this new ID, hop number, GET, status
or refusal code, bytes and elapsed time. No destinations, chat or owner
IDs, URLs, queries, headers, bodies or credentials. Use firewall counters
without packet logging. Catch exceptions at the worker boundary and emit
only a fixed code. Even stderr can reach the journal. Test redirects,
Stop and a forced failure with a secret in the query. Verify that neither
the secret nor the destination appears in service or kernel logs.

### A link from search

Keep text search as the default. For local image search add `type="image"` to
[`web_search`](../app/agent/tools/web_search.py). Reject the `type` field
in `prepare()` whenever image search is unavailable. Map image search to
[DeepSeek's `text_to_image`](https://api-docs.deepseek.com/guides/search/).
Keep the existing result count. Leave `need_content` off. DeepSeek
receives the search query and search options. Our own service handles
all fetches, including images. Never pass it the search key.

Give the model the source page, title, description and whether the
result supplies an original image URL. Keep the page URL and optional
`image.originurl` in the per-reply map. Read the page in text mode.
For an image save use only `image.originurl` and apply every destination
check. If missing, blocked or unreachable, report that the image cannot
be saved. Never use DeepSeek's `image.url`, thumbnail or content service.
Never load remote results automatically in the browser.

Share one source counter across search and fetch. Assign numbers in
request order when the batch finishes. Reuse a search result's number
for that page or image. Give a direct link its own citation number.
Keep citation numbering separate from fetch permission. Expose only
number, title and public page URL to the browser's source list.
Update live events and replay in [turns.py](../app/chats/turns.py)
and [tool-activity.js](../static/src/workflows/chat/tool-activity.js)
so direct sources survive reopen and advance the next number. Preserve
labels and spoken source names. Treat all returned content as data.

### File ownership and cancellation

Use the [reply tool contract](../app/agent/tools/contract.py) in
`app/agent/tools/`, the socket client in `app/upstreams/` and model-facing
text in [prompts.py](../app/agent/prompts.py). Keep tool definitions
stable within a reply. Only Bash receives the eligible `/chat.json`
snapshot. Separate that permission from working with individual files.

Fetch before taking the file lock. Recheck ownership under the lock
after the await and before publishing. Validate paths under `/output/`
with the [existing file rules](../app/upstreams/sandbox/files.py).
Use a new filename in an existing directory. A collision asks for another path. Apply entry,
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
   [`read_exact`](../app/upstreams/ipc.py) allocates the buffer.
   The ordinary 64 MiB limit is too high here.
   Encode a fresh RGB PNG from the pixels with fixed headers and no
   optional chunks. Limit it to 8 MiB before base64 encoding. Measure
   peak memory including transport copies. vLLM runs under the service
   user's account. It must never decode the source file or a compressed
   file supplied by the sandbox.
5. Save a text receipt with path, size, dimensions and outcome. For
   live requests, send the same tool call ID with that text and one
   inline image part. LLM Pool must reject remote URLs, file URLs,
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
- [x] **3. Web Fetch service.** Deliver the socket service, isolation,
  deployment rules, bounded text and byte modes, tests and standalone
  README. Verify startup refusal, peer rejection, resource recovery,
  cancellation, journal redaction and independent network enforcement
  after restart, filter reload, VPN changes and public address changes.
- [x] **4. Web tools.** Integrate direct links, saving, image search
  and citations. Test a user URL without search, a public redirect,
  missing content, a CSV used by Bash, missing or broken original image
  URLs, quotas, parallel calls and deletion. Reject partial URLs,
  page-supplied links and stale source numbers before DNS. Verify
  that no fetch uses a search provider's content or image proxy.
  Check both Inspector source references and the service `fetch_id`.
- [ ] **5. LLM Pool.** Add the narrow tool-image contract and capability.
  Update README and admin API docs. On Glimmer and Gemma compare the
  same card as user input and tool output. Check emitted tokens, the
  next tool call, text-only requests, models without vision and bad
  inputs. Enable only verified combinations.
- [ ] **6. Image viewing.** Verify the pinned decoder and raw RGB transfer
  in Sandbox Pool. Reject oversized dimensions and wrong byte counts.
  Inspect the fresh PNG at LLM Pool. Test both directories, replacement,
  duplicate calls, cancellation, model switch, retries, reopening,
  trace redaction, memory limits and no file publication.
- [ ] **7. Long chat.** Run the acceptance test below. Record the
  results here. Leave the new features disabled outside local access.

### Phase 4 verification

The OmniChat client connected to the socket-activated worker in a
disposable VM without a network adapter. A test site redirected once.
The client received both hops and the worker echoed the fetch ID.
It read CSV bytes, accepted 8 MiB, marked a cut at 8,000 Unicode
characters and distinguished a PDF from an empty page. The journal
contained neither the destination nor the test query.

Separate tests used synthetic search results and downloads. Bash read
the saved CSV in gVisor. Chromium restored the direct citation and
showed the source, query and fetch ID in the Inspector. No live search
key or public destination was needed. Model image input starts in phase 5.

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

## Lines of code by phase

Use the [OmniChat counting rules](chat-inspector.md#lines-of-code-by-phase).
Count backend Python and frontend JS, CSS and HTML separately. Count
non-empty lines in Foundation's own `file-viewer/` JS, CSS and HTML,
including the wrapper, once. For LLM Pool count Python under `app/`
and for Sandbox Pool under `sandbox_pool/`. For web-fetch include
production Python, runtime scripts, service units and network rules.
Exclude blanks and comment-only lines except for Foundation's convention.
Exclude tests, demos, generated code, third-party code and vendored copies.
Report dependencies and unrelated changes separately. Phase 0 uses
fixtures. Count any wrapper or network rules retained for production
in phases 1 and 3 respectively.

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
| 5. Tool images | | | | | | | | |
| 6. View image | | | | | | | | |
| 7. Acceptance | | | | | | | | |
