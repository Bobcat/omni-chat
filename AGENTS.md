# OmniChat working agreements

## Sandbox safety

Run all executables invoked by tools inside a sandbox. Isolate untrusted code
and file parsing even when the program and arguments are fixed, as with
`ffprobe` inspecting an upload. Do not parse untrusted files in the OmniChat
process. If the required isolation is unavailable, leave the operation
disabled. Never run it directly on the OmniChat host as a fallback.

## Backend architecture

- `app/` runs FastAPI. Sandbox Pool is a separately installed service.
  OmniChat talks to it through `app/upstreams/sandbox/` over an
  authenticated Unix socket. Do not import the service package into OmniChat.
- `app/main.py` wires routes and services. Keep origin and ownership checks
  at the API boundary. Check ownership before exposing a file to a turn or
  publishing an output to a chat.
- `app/conversation/model.py` holds stored chat types. The controller runs
  the turn with the `ReplyTool` contract. `tool_selection.py` assembles the
  handlers available to text and voice turns.
- `app/upstreams/` handles transport and upstream protocol details.
  Compose model instructions in the conversation layer and keep the prompt
  text in `app/prompts.py`.
- `app/attachments/` owns CSV inspection, storage and publication.
  `app/conversation/transcription.py` coordinates MP3 inspection and transcription.
  Keep sandbox and file errors in their own layers. Translate them into
  the existing tool results and HTTP responses at their call sites.
- File tools use the attachment service. The service uses the conversation
  model and store for file records and turn links.
- Restrict sandbox tools and CSV and MP3 uploads to the direct local
  listener. Python and Bash can read one authorized CSV as `/input.csv`.
- Use the server-side guest ID as the queue key. Send file bytes only
  after admission. Close the socket on cancellation so the pool can
  release the slot.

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
