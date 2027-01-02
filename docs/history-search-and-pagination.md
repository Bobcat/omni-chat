# Searching and reading chat history

**Design · 2 January 2027**

- [Part A](#part-a-one-chat) covers the current chat. Rank search results in
  Python, then limit each page by estimated token count.
- [Part B](#part-b-multiple-chats) explores search across saved chats.
  Start with SQLite FTS5. Later, test whether vectors improve retrieval.

## Part A. One chat

A model can use `search_history` to find a turn and `read_history` to
read it in parts. Each read can continue from the last character returned.
This covers the text stored in the turn. If Bash shortened its output
before saving it, the missing middle stays unavailable.

### Worked example

In a synthetic reading room chat the user proposes **Koperveer** as the name
of a bell. The assistant suggests **Zilverklank**. Both messages are at
position 23.

```json
{"queries": ["bel"]}
```

Search finds 55 snippets, including matches in *tabellen*, *belasting*
and *belichting*. Ranking whole words first puts the two messages about
the bell at the top. The model can ask for both in full.

```json
{"from_turn": 23, "to_turn": 23}
```

A search for `viewer` with `scope: "tools"` still finds
`atlasviewer: min=137 ms, gemiddeld=243 ms, max=386 ms` at position 75.
The substring alone earns no point.

Suppose a different tool result at position 90 contains a long table.
The model asks for the original calls and results.

```json
{"from_turn": 90, "to_turn": 90, "scope": "tools"}
```

If page one fits a 120-character call and the first 5,880 characters of
the result, OmniChat returns `truncated: true` and `next_offset: 6000`.
The next call uses that number.

```json
{"from_turn": 90, "to_turn": 90, "scope": "tools", "offset": 6000}
```

Page two starts at character 5,881 of the result. The turn position stays 90.

### Evidence

#### Ranking

Gemma 4 On, Glimmer 1.5 Low and Extra high, Qwen 4 High and DeepSeek Flash
High made 116 search attempts in 160 replies on two versions of a 148-turn
Dutch chat. We replayed the 111 valid searches, including repeats.
They covered 91 distinct combinations of chat and arguments. We could check
the required facts or quotation for 84 searches across nine questions.

| Order | All evidence in first 5 snippets | All evidence on first page | Matches before cut | Bytes returned |
| --- | ---: | ---: | ---: | ---: |
| Chronological, oldest first | 28/84 | 60/84 | 2,250 | 461,563 |
| Whole terms per turn, SQLite FTS5 | 59/84 | 60/84 | 2,250 | 460,999 |
| Whole terms per turn, Python | 59/84 | 60/84 | 2,250 | 460,999 |

The last two columns cover all 111 searches at the original 16 KiB limit.
FTS5 and Python returned identical results in all 111 searches
and 36 edge cases. The Python prototype added 12 production lines and
took about 4 ms per search on this chat.

The gain in the first five came from four questions. Three used passages
written for this test. We also moved the bell exchange to the end of
the chat. Chronological order then kept the evidence on page one in 14/20
cases. Ranking kept it there in 20/20.

Of 90 recorded answers to the nine questions, 80 passed a text check.
In seven misses the model never searched. In the other three the results
lacked the evidence in either order. Answer quality still needs a separate test.

#### Page size

Two sample `matches` arrays of exactly 16 KiB cost an estimated 4,096
tokens for repeated Dutch prose and 8,103 for repeated article numbers,
prices and quantities. The existing [`prose_tokens` estimator](../app/agent/history/tokens.py)
counts digits and punctuation and assumes at least one token per four bytes.

We replayed the same 111 searches in ranked order and 91 valid
`read_history` requests. Each row applies one limit to the entire set.
The middle columns count calls with more material after page one.

| Page limit | Searches with more | Reads with more | All search evidence on page one |
| --- | ---: | ---: | ---: |
| Original 16 KiB | 8/111 | 12/91 | 60/84 |
| 2,048 estimated tokens | 25/111 | 31/91 | 60/84 |
| 4,096 estimated tokens | 8/111 | 12/91 | 60/84 |
| 8,192 estimated tokens | 0/111 | 6/91 | 60/84 |

Increasing the search budget from 2,048 to 8,192 tokens brought back
every snippet without improving the evidence score. We therefore keep
search to one page in this chat. The replay used no new model calls.
Phase 3 checks how models respond to a shortened result.

### Design

#### Scope and access

Use the same [history tools](../app/agent/tools/history.py) for saved and
temporary chats, text and voice. Offer them when the prompt omits turns
or tool details and the server and chat both allow access. Use the snapshot
from before the current question. Check ownership before and after each
lookup, including continuations. Run the work off the event loop.

Count turn positions from zero. Skip failed turns without renumbering.
Keep interruption markers. Preserve all five scopes and the default
`conversation`. Exclude history lookups and their results, reasoning, traces,
attachment contents and internal metadata.

#### 1. Rank search results

1. Keep the literal filter. Match any of one to eight trimmed, case-folded
   queries of up to 200 characters. Keep JSON escaping for tool text.
   Return one snippet of up to 200 characters per matching entry.
2. For scoring, extract case-folded Unicode words with `\w+`. Treat JSON
   escapes in calls and results as separators so `\nKoperveer` starts a word.
   Preserve accents. Ignore empty word sequences and count each distinct
   sequence once per turn if it occurs within a single in-scope entry.
   A phrase can span punctuation or whitespace within that entry.
3. Put turns with more matching sequences first. Break ties by ascending
   position. Keep the original entry order within each turn. Literal hits
   with zero points remain available.

Keep `read_history` in chronological order with both endpoints inclusive.
Update the [tool descriptions](../app/agent/prompts/tools.py) to explain
search order and how to continue.

#### 2. Continue a read

`search_history` returns whole snippets in ranked order. When `truncated`
is true, the model can narrow the query or read a matching turn.
Search accepts no offset. Both tools report the total number of matching
entries in `total_matches` and share six calls per reply.

`read_history` accepts an optional integer `offset`, default 0. Count
Unicode code points across the ordered entries' original `text` fields
before encoding the outer JSON. Copy `next_offset` to `offset` for the
same range and scope. Start at zero if either changes. The server keeps
no cursor.

When more text remains, return `truncated: true` and an advancing
`next_offset`. If a page ends inside an entry, also mark that entry as
truncated. Repeat its position and role on the next page. Count it once
in `total_matches`. The final page omits `next_offset`.

An empty range at offset zero returns an empty page. A positive offset
at or past the end returns a tool error with the total character count.
Reject booleans, negative values and non-integers. Also report an error
if the page cannot fit even one snippet or read character.

#### Page size by estimated tokens

Set the page budget to `min(context_window // 16, 8192)` estimated
tokens per call. Use 4,096 when the window is unknown. The estimator
itself bounds the bytes in the serialized `matches` array.

| Context window | Estimated tokens per page | Implied maximum bytes |
| ---: | ---: | ---: |
| 32,768 | 2,048 | 8 KiB |
| 65,536 | 4,096 | 16 KiB |
| 262,144 | 8,192 | 32 KiB |

At one eighth per page, six full pages take up three quarters of the
window. In a simulated 32,768-token reply with thinking enabled, the
output reserve filled the remaining quarter. The next request failed.
At one sixteenth the same reply finished after further compaction.

The [reply loop](../app/agent/tool_loop.py) calls `limit_output` on Bash
and both history tools with the same [`result_budget` and `prose_tokens`](../app/agent/history/tokens.py).
For history, estimate the same JSON that
[the tool batch](../app/agent/tool_batch.py) sends, including roles,
positions, escaping, separators and partial-entry flags. Leave the small
response envelope and live call counter outside the estimate.

Bound the text considered before serializing a page. Split reads at the
last character that fits. Never skip an entry to make a later one fit.
Keep the existing context checks and output reserve. An estimate can
be wrong, and several calls can share a round.

Part A leaves storage, cross-chat access, the UI, Bash and compaction
unchanged.

### Phases for part A

Use a branch, PR and review per phase. Record LOC and commits after
approval. Decide on rollout after the model checks.

#### 1. Ranking and regression tests

Run the [offline replay](../tests/evals/eval_history_search.py) from the
repository root with `PYTHONPATH=. python tests/evals/eval_history_search.py`.

- [x] Keep synthetic fixtures, query arguments and evidence checks in
      `tests/evals/`. Reproduce the Python and chronological rows without
      private traces or model calls. Include late evidence and multiline tool output.
- [x] Implement the Python sort. Preserve all literal hits before the cut.
      Keep all 60 first-page evidence hits and at least 59 in the first five.
      Check the 20 late bell cases, phrases, duplicate terms, Unicode,
      accents, punctuation, JSON escapes and all scopes.

#### 2. Pagination and token budgets

- [x] Apply the shared budget to both tools. Add `offset` and `next_offset`
      to reads. Repeat the first-page replay.
- [x] Reassemble pages and compare with the full ordered result. Cover
      exact boundaries, a single long result, repeated roles, multibyte
      text, escaped JSON, invalid offsets, empty results and exhausted calls.
- [x] Simulate six full pages at 32,768 tokens with thinking enabled.
      Require a final answer with sequential reads and with one parallel
      batch. Check that the output reserve still fits.
- [x] Check saved and temporary chats, text and voice, access switches,
      concurrent calls, Stop, expiry and deletion between pages.
      Measure time and peak memory on long inputs.

The offline script reproduced the results for the 111 searches at all
three token budgets. The first five snippets kept 59/84 hits and the late
bell stayed on page one in 20/20 cases. The 91 reads in the table came
from the earlier experiment. Both six-page simulations finished with
8,192 tokens reserved for output.

In an offline QEMU VM, we read a 2,048-token page at the start and near
the end of synthetic 1 MiB and 8 MiB tool results made of digits. Median
lookup time ranged from 35 to 36 ms over 11 runs per case. Peak additional
Python allocation was 84 KiB in each case, measured separately with
`tracemalloc`. These measurements exclude the stored chat and model time.

#### 3. Check model answers

- [ ] Start with Gemma 4 On and Glimmer 1.5 Low. Compare chronological search,
      ranking alone and ranking with pagination on fresh copies of each chat.
      Include a 32,768-token window. Rotate order. Use the late bell, a fact
      near the end of a long tool result, a fact on page one and a question
      needing no lookup.
      One run per combination gives 24 replies.
- [ ] Score correctness, replies without a search, unnecessary continuations,
      reused offsets after range or scope changes, repeated pages, calls,
      measured prompt and output tokens,
      elapsed time and context errors.
      Compare estimates with actual usage where a single result can be
      isolated. Report by model. Repeat disagreements before deciding.
- [ ] Hold rollout for any isolation failure, lost text, repeatable quality
      regression or unexplained resource increase.

### Production LOC for part A

Count tracked Python under `app/`, excluding blank lines, comment-only
lines and generated `tts_pb2.py`. Exclude tests and documentation.

| Phase | Estimated net Python LOC | Main work |
| --- | ---: | --- |
| 1. Ranking | +12 to +20 | Word scoring and search order |
| 2. Pagination | +35 to +60 | Page boundaries, validation, budgets and instructions |
| 3. Model checks | 0 | Evaluation only |
| **Total** | **+47 to +80** | **6,022 to 6,055 Python LOC** |

#### Measured totals

| Phase | Python LOC | Phase Δ | `tools/history.py` | `prompts/tools.py` | `tool_loop.py` | Commits |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Baseline · 2 Jan 2027 | 5,975 | — | 144 | 51 | 491 | [`8ec960d`](https://github.com/Bobcat/omni-chat/commit/8ec960dd06154bafdbedfec767046ba3a6f33d23) |
| 1. Ranking | 5,993 | +18 | 161 | 52 | 491 | [`2482ab1`](https://github.com/Bobcat/omni-chat/commit/2482ab1b295ab11129e283a50bceda52dc27d727) |
| 2. Pagination | 6,079 | +23 | 180 | 55 | 496 | [`c513156`](https://github.com/Bobcat/omni-chat/commit/c5131564bfb8fcdb81c84b9a95b75aab96c76f0d) |
| 3. Model checks | | | | | | |

Between phases 1 and 2, [#125](https://github.com/Bobcat/omni-chat/pull/125)
and [#127](https://github.com/Bobcat/omni-chat/pull/127) added 63 lines.
Phase 2 starts from 6,056 lines and reuses the Bash budget from #127.

## Part B. Multiple chats

**Future work.** Decide access rules and measure retrieval across many
chats before estimating the work.

### Finding a passage in another chat

Suppose the user starts a new chat and asks “Hoe wilde ik de bel in de
leeszaal noemen?” A search for *bel* and *leeszaal* could return a snippet
from the older chat with **Koperveer**. Position 23 alone is ambiguous.
Every chat can have a turn at that position.

Return a reference to the source chat alongside the position and role.
The model could then read the original exchange and distinguish the user's
proposal from the assistant's **Zilverklank**. Keep database row IDs private.
Check access again when reading, including after a deletion or expiry.
A reference cannot grant access. Revisit search pagination here. Another
chat can change the ranking between pages.

### Start with FTS5

Within one chat we already scan the snapshot for literal matches inside
words. Python can score those turns directly. Across many chats,
[SQLite FTS5](https://www.sqlite.org/fts5.html) could find a small set of
passages before OmniChat reads the original turns.

- Compare a word index with literal search on names, IDs, filenames and
  Dutch compounds. Use `unicode61 remove_diacritics 0` to preserve accents.
  A word index alone misses `viewer` inside `atlasviewer`.
- Limit candidates to authorised chats before taking the top results.
  Test that adding another owner's chats cannot change either the results
  or their order. Built-in BM25 uses statistics from the whole FTS table.
- Measure search time, index size and the effect on concurrent writes.
  In a synthetic store, a contentless word index added 36.4% to space in
  use and trigrams added 221.4%. Expiring 10 chats with the prototype
  triggers held a write lock for 1.1 seconds. Another guest's save failed.

### Then test hybrid search

A user might ask “Welke naam bedacht ik voor het geluidssignaal?” without
using *bel* or *leeszaal*. Test whether a local embedding model and
[sqlite-vec](https://github.com/asg017/sqlite-vec) find the missing
passage. Use the same internal chat, turn and passage keys for both
indexes. Combine the two ranked lists, remove duplicates and read the
original text for the answer.

Compare FTS5 alone with the combination on exact terms and paraphrases.
Keep vectors only if they recover enough missed evidence to justify the
extra storage, latency and deletion work.

### Before enabling cross-chat search

- Decide which chats the user can include and which models may see their
  contents. Keep Temporary Chat outside persistent indexes. Check the owner,
  expiry and permissions of each source before returning any text.
- Build each index atomically. Version the conversion from turns to
  passages. Test interrupted builds, rebuilds and rollback, including
  removal of triggers that depend on the newer application.
- Remove indexed content when a turn is cleared, a chat is deleted or a
  guest expires. Test stale references, concurrent saves and residual data
  on disk. SQLite and FTS5 secure deletion cannot guarantee forensic erasure.
