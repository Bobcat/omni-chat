"""Tool descriptions, parameter descriptions and call limits."""

BASH_DESCRIPTION = """Run Bash without network access. Available commands include awk, basename, cat, cmp, cp, cut, date, diff, dirname, du, find, grep, head, jq, ls, mkdir, mv, paste, python3, realpath, rm, rmdir, sed, sleep, sort, stat, tail, tee, touch, tr, uniq, wc and xargs.
Python 3.12 includes the standard library, NumPy, pandas, pypdf and Pillow. No additional packages can be installed.
Use a quoted heredoc to keep Python code literal.
python3 <<'PY'
print(sum(range(10)))
PY
The entire Bash command MUST NOT exceed {max_bytes} UTF-8 bytes per call. Longer commands are rejected without execution.
Use shopt -s globstar for recursive ** patterns. Each call starts a fresh shell. Scratch files under /tmp/ (256 KiB total) are discarded after each call.
Print only the needed result. Long output keeps its start and end, with the omitted part marked."""
OUTPUT_GAP = "\n[... output shortened, {omitted} bytes omitted ...]\n"
OUTPUT_GAP_AT_LEAST = "\n[... output shortened, at least {omitted} bytes omitted ...]\n"
CODE_EXHAUSTED = "No more Bash calls are available for this reply."

WEB_SEARCH_DESCRIPTION = (
    "Search the web for information that may have changed, or when the user asks you to look something up or verify it."
    " Write short queries that make sense on their own, with the subject, place and period from the chat"
    " but without personal details. Use separate calls for separate questions. Stop when you have enough to answer."
)
WEB_SEARCH_QUERY_DESCRIPTION = "Focused search terms. A site: restriction is allowed."
WEB_SEARCH_LANGUAGE_DESCRIPTION = "One or two source language codes, such as en or nl."
WEB_SEARCH_RECENT_DAYS_DESCRIPTION = (
    "Publication window counted back from today. Use a short window for fast-changing facts."
)
IMAGE_SEARCH_TYPE = "Use image to find pictures. Omit for text search."
SEARCH_EXHAUSTED = "No more web searches are available for this reply."
SEARCH_BUDGET_REACHED = "The search budget for this reply was reached."

WEB_FETCH_DESCRIPTION = (
    "Download a public page or file to a new path under /output/. Use the exact URL from a user message."
    " Inspect the file in a later round after the download succeeds."
)
WEB_FETCH_SOURCE = (
    " Instead of url, pass a web_search result number from this reply as source."
    " Image results download the original image."
)
FETCH_BUDGET_REACHED = "The fetch budget for this reply was reached."

VIEW_IMAGE_DESCRIPTION = (
    "Look at a static JPEG, PNG or WebP under /input/ or /output/ (up to 8 MiB and 16 megapixels)."
    " View one image per round. Each view replaces the previous image for this reply."
)
IMAGE_BUDGET_REACHED = "The image budget for this reply was reached."

SEARCH_HISTORY_DESCRIPTION = (
    "Search earlier turns in this chat, including omitted history. Returns matching snippets "
    "with role and turn position. Turns matching more distinct whole words or phrases come first. "
    "Positions start at zero. If truncated, narrow the search or read a matching turn."
)
READ_HISTORY_DESCRIPTION = (
    "Read earlier turns in this chat by position, including omitted history. "
    "Give from_turn and to_turn for the first page. Positions start at zero. "
    "Results are chronological. To continue, pass only next_cursor as cursor."
)
HISTORY_QUERIES = "Match any of these literal words or phrases, case-insensitive."
HISTORY_FROM = "First position, inclusive."
HISTORY_TO = "Last position, inclusive."
HISTORY_CURSOR = "Copy next_cursor exactly. It overrides the turn range and scope."
HISTORY_SCOPE = "Default conversation (user and assistant text). tools means tool calls and results. all includes both."
HISTORY_EXHAUSTED = "No more history calls available."
