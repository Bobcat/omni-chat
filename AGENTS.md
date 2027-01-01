# OmniChat working agreements

## Sandbox safety

Run all executables invoked by tools inside a sandbox. Isolate untrusted code
and file parsing even when the program and arguments are fixed. Do not parse
untrusted files in the OmniChat process. If the required isolation is
unavailable, leave the operation disabled. Never run it directly on the
OmniChat host as a fallback.

## Backend architecture

- `app/` runs FastAPI. Sandbox Pool is a separately installed service.
  OmniChat talks to it through `app/upstreams/sandbox/` over an
  authenticated Unix socket. Do not import the service package into OmniChat.
- `app/main.py` starts services and registers the routers in `app/api/`.
  Use `app/api/access.py` for shared origin, guest and ownership checks.
  Keep those checks at the API boundary, including after awaits where
  ownership can change. Model switching lives in `app/api/models.py`.
- `app/voice/session.py` handles speech and playback. Text and voice share
  `app/agent/tool_loop.py`, which uses the `ReplyTool` contract.
  `app/agent/tools/available.py` assembles the handlers for a reply.
  `app/agent/tool_batch.py` runs calls concurrently, records results in
  request order and cancels outstanding calls on Stop.
- `app/chats/turns.py` holds stored chat types. In `app/agent/history/`,
  `render.py` builds model messages from earlier turns. `compaction.py`
  budgets history using the same renderer and the estimates in `tokens.py`.
- `app/upstreams/` handles transport and upstream protocol details.
- Compose model instructions in the tool loop. Keep only text constants
  in `app/agent/prompts/`. Use `reply.py` for the current reply, `history.py`
  for earlier turns and selection, and `tools.py` for tool descriptions,
  parameter descriptions and budget notices.
- With `browser_pairing` enabled, issue one-time codes at `/pair` on the
  direct listener. A paired HTTPS browser can load models and use configured
  remote models in saved chats. It keeps its own guest identity, public
  storage limits and public sandbox queue. Restarting OmniChat revokes all pairings.
- Allow Bash with Python on the direct listener and through the configured
  HTTPS tunnel when public files are enabled. Unpaired HTTPS browsers and
  Temporary Chat can only use local models. Each call starts
  in a fresh sandbox with read-only `/input/`, writable `/output/` and
  per-call scratch space in `/tmp/`. The sandbox never receives a chat transcript.
  Enable `history_tools` on the server to allow `search_history` and
  `read_history` when the prompt omits turns or tool details. Respect the
  chat's `transcript_access` setting and check ownership before and after
  each lookup. Search only prior non-failed turns in this chat. For regular chats,
  check ownership before transfer and publication. Hold the chat lock from snapshot
  through save or discard. Keep Temporary Chat files off disk.
- Use the server-side guest ID as the queue key. Send the program and
  authorized files only after the authenticated pool confirms admission
  and volatile storage. The pool returns text, status and, on a valid
  exit, a complete output tree. An empty tree clears previous outputs.
  A missing tree leaves them intact.
  Close the socket on cancellation so the pool can release the slot.

The static import checks in `tests/test_architecture.py` enforce these
dependency directions. Declare the dependencies of a new backend package
when adding it.

## Feature branches and pull requests

- Use a dedicated feature branch based on `main` for each new PR. Use a
  descriptive name such as `feature/live-voice-and-web-search`.
- The maintainer grants standing approval to stage scoped changes, commit
  and push authorized work on OmniChat feature branches. Follow the global
  Git approval rules for other Git actions.
- Use `ssh dc1` for GitHub pushes and PR operations, including opening and
  editing PRs. When development is on dc2, make the approved branch available
  on dc1 before publishing it.
- Send external reviewers the GitHub PR link and the exact commit to review.

## Review files

Store review prompts and findings in `docs/reviews/`. Use the PR number,
branch name with slashes replaced by hyphens, and review round in the filename.

- Prompt file `pr-<number>-<branch-slug>-review-prompt-<round>.md`
- Findings file `pr-<number>-<branch-slug>-review-findings-<round>.md`

State the base, target commit, scope, and requested findings path in the
prompt. Prepare the next prompt when review fixes are pushed. For
architecture changes, ask how well the design serves OmniChat's
product goals. Ask the reviewer to record concrete findings by severity
and give architecture suggestions in a separate section.

After addressing a review, summarize the changes and tests, say whether
another review would help, and propose the next step.
