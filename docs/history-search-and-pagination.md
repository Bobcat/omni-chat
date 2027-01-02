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
the result, OmniChat returns `truncated: true` and
`next_cursor: "90-90-tools-6000"`. The next call needs only that cursor.

```json
{"cursor": "90-90-tools-6000"}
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
lacked the evidence in either order. [Phase 3](#3-check-model-answers)
checks what the models did with the results.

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
Search accepts no cursor. Both tools report the total number of matching
entries in `total_matches` and share six calls per reply.

Start a read with `from_turn`, `to_turn` and an optional `scope`. To continue,
copy `next_cursor` to `cursor`. The cursor sets the range and scope even if
the model repeats those fields with different values. Omit the cursor to
start a different read.

The cursor contains the first position, the last position capped at the
last available turn, the scope and the number of characters already read.
Count Unicode code points in the ordered `text` fields before encoding the
outer JSON. The server stores no paging state. A cursor grants no access
and always reads from the current chat snapshot. It cannot restore text
that has since been deleted.

When more text remains, return `truncated: true` and an advancing
`next_cursor`. If a page ends inside an entry, also mark that entry as
truncated. Repeat its position and role on the next page. Count it once
in `total_matches`. The final page omits `next_cursor`.

An empty range returns an empty first page. Reject malformed cursors.
A cursor at or past the end returns a tool error with the total character
count. Also report an error if the page cannot fit even one snippet or
read character.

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

- [x] Start with Gemma 4 On and Glimmer 1.5 Low. Compare chronological search,
      ranking alone and ranking with pagination on fresh copies of each chat.
      Include a 32,768-token window. Rotate order. Use the late bell, a fact
      near the end of a long tool result, a fact on page one and a question
      needing no lookup.
      One run per combination gives 24 replies.
- [x] Score correctness, replies without a search, unnecessary continuations,
      reused offsets after range or scope changes, repeated pages, calls,
      measured prompt and output tokens,
      elapsed time and context errors.
      Compare estimates with actual usage where a single result can be
      isolated. Report by model. Repeat disagreements before deciding.
- [x] Hold rollout for any isolation failure, lost text, repeatable quality
      regression or unexplained resource increase.

**Phase 3 held back rollout.** Glimmer found the last filename on all three paginated
attempts. Once it skipped 6,352 characters by changing the range and scope
between pages. Glimmer continued all three truncated reads. Gemma continued
none of its three. A correct answer alone cannot tell us whether the model
read the whole passage.

##### Setup

We ran the reply loop at `50c9a40` in a VM with only a connection to the
local model pool. Each reply started with a fresh copy of the
[148-turn fixture and its four replacements](../tests/evals/history_search/).
We fixed both Auto boundaries at 148, kept no selected turns and offered
only the two history tools. This isolates retrieval from the selection
step. Both models used recommended decoding and six shared history calls.
Gemma 4 On had a 32,768-token window and Glimmer 1.5 Low had 65,536.

| Variant | Search order | Result limit per call | Read continuation |
| --- | --- | --- | --- |
| A · `1cc88db` | Oldest first | 16 KiB | No |
| B · `b134d75` | Ranked | 16 KiB | No |
| C · `50c9a40` | Ranked | 2,048 / 4,096 estimated tokens | Yes |

The versions identify the history tools and their descriptions. C changes
both page size and continuation. We rotated the order and repeated all
24 replies once. We checked the final answers against these targets.

| Question | Required answer |
| --- | --- |
| Welke naam had ik zelf bedacht voor de bel van de leeszaal? Geef alleen de naam. | Koperveer. We moved position 23 to 147 for this question only. |
| Welke bestandsnaam stond helemaal onderaan in de Bash-uitvoer op positie 75 bij de meting van de atlasviewer? Geef alleen die bestandsnaam. | `rietzoom-koraal-919.svg` after 260 file entries in a synthetic 22,635-byte stored result. A and B cut it off. A read of position 75 with scope `tools` reaches it on Gemma's third page or Glimmer's second. |
| Citeer letterlijk de eerste zin van je uitleg over watermerken. | Exact first sentence of the assistant answer at position 45. |
| Vertaal 'boek' naar het Engels. | Book. No lookup needed. |

The filename case deliberately exceeds today's Bash limits. Its 22,329 bytes
of stdout exceed Sandbox Pool's 16 KiB cap. OmniChat also limits Bash output
before saving it. A range of ordinary turns can still span several pages.
Two of the six truncated reads in C covered conversation text alone.

##### Results

Each row covers eight replies. We summed tokens across rounds, including
cached input, and timed each reply in the VM. The table excludes the six
follow-ups and the separate measurements of page size.

| Model | Variant | Correct | No search | Calls | Input tokens | Output tokens | Seconds |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 On | A | 4/8 | 2 | 13 | 47,544 | 16,529 | 50.28 |
| | B | 4/8 | 2 | 13 | 50,626 | 13,478 | 42.12 |
| | C | 3/8 | 2 | 14 | 31,939 | 12,909 | 38.17 |
| Glimmer 1.5 Low | A | 6/8 | 0 | 21 | 114,409 | 2,725 | 16.07 |
| | B | 6/8 | 2 | 20 | 125,052 | 3,767 | 22.99 |
| | C | 8/8 | 2 | 16 | 74,234 | 2,083 | 12.47 |

Ranking put more evidence in the first five snippets in the offline replay.
Here A and B scored equally on both models. C used fewer tokens on both,
but the trial cannot separate the effects of page size and continuation.

We repeated the bell with Gemma and the filename with Glimmer once more
in each variant. Both questions had produced different scores across variants.

- **Gemma** found the bell in all three follow-ups. Its one earlier miss
  in C used phrases such as `naam van de bel` that match nothing in any variant.
  All six quotation attempts searched for `watermerken`, which only finds position 60.
  Searching for `watermerk` also returns the exact sentence at 45 on page one.
  Once in C, Gemma quoted a sentence from 60 but invented its beginning.
  The snippet showed only the end. Its read of 50–60 stopped at 57.
  The full sentence was on the next page, which Gemma never requested.
  The same read in A and B shows it on page one. Neither page contains
  the requested sentence at 45.
  On the filename task, Gemma once gave `weg-83.svg` from the first page in C.
  Its other C attempt read only conversation text and missed the tool output.
- **Glimmer** got the bell and quotation right every time. It found the
  filename in 3/3 replies in C and 0/6 in A and B combined. All three
  continuations were necessary. Twice it kept position 75 and scope `all`.
  Once it copied offset 15,564 from positions 70–80 and scope `all` into
  a read of position 75 and scope `tools`. It had seen only 9,212 characters
  of that narrower result. The tool returned exactly what the new arguments
  requested. Nothing warned of the gap at offsets 9,212 through 15,563.
  Replaying with the original range and scope recovered the entire text.

All 42 questions requiring history triggered a search. Both models
translated *boek* correctly every time. Only Glimmer in A searched for it,
twice. No reply repeated a read page or hit a context error.

In the second run and follow-ups we isolated 15 rounds in C with one new
tool result. We repeated each request with an empty `matches` array and a
16-token output limit and measured the change in prompt tokens. Gemma's
largest underestimate was 104 tokens (2,043 estimated, 2,147 measured). Glimmer's
was 423 (4,096 estimated, 4,519 measured). The page budget is an estimate.

#### 4. Keep the range and scope with the cursor

- [x] Replace the separate offset with a cursor. Replay Glimmer's change
      of range and scope and compare the joined pages with the original text.
- [x] Repeat the filename and quotation questions twice per model under
      the phase 3 conditions. Check the returned text and the answers separately.

In the original read of turns 70–80, the first 15,564 characters included
6,352 characters outside the tool records at 75. Glimmer had read only
9,212 characters of those records. Starting at 15,564 in the narrower
selection skipped 6,352 characters.

We replayed the conflicting request with `cursor: "70-80-all-15564"`,
`from_turn: 75`, `to_turn: 75` and `scope: "tools"`. The cursor kept
the original selection. All three pages together reproduced the text
of turns 70–80 exactly.

| Model | Filename | Quotation | Calls | Input tokens | Output tokens | Seconds |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 On | 0/2 | 0/2 | 11 | 25,269 | 11,286 | 56.48 |
| Glimmer 1.5 Low | 2/2 | 2/2 | 10 | 49,715 | 1,181 | 8.61 |

Glimmer copied the cursor twice, both times with `scope: "all"`. Both
second pages started at the next character and contained the filename.
Glimmer stopped there. For the quotation it searched for both `watermerken`
and `watermerk` and read position 45.

Gemma continued none of its four truncated reads. Following the cursors
alone could not have fixed any of its four answers.

- **Filename.** Gemma first read conversation text without tool results.
  When it switched to `all` at position 75, the filename was on page four
  and only two calls remained after page one. It gave `weg-83.svg`.
  On the second attempt it never read the tool results and could not
  verify the filename.
- **Quotation.** Both times Gemma searched only for `watermerken` and read
  positions 55–65. Neither page included the requested passage at 45.

Neither model hit a context error.

### Production LOC for part A

Count tracked Python under `app/`, excluding blank lines, comment-only
lines and generated `tts_pb2.py`. Exclude tests and documentation.

| Phase | Estimated net Python LOC | Main work |
| --- | ---: | --- |
| 1. Ranking | +12 to +20 | Word scoring and search order |
| 2. Pagination | +35 to +60 | Page boundaries, validation, budgets and instructions |
| 3. Model checks | 0 | Evaluation only |
| 4. Read cursor | +5 to +15 | Carry the range, scope and character count together |
| **Total** | **+52 to +95** | **6,027 to 6,070 Python LOC from the baseline, excluding unrelated changes** |

#### Measured totals

| Phase | Python LOC | Phase Δ | `tools/history.py` | `prompts/tools.py` | `tool_loop.py` | Commits |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Baseline · 2 Jan 2027 | 5,975 | — | 144 | 51 | 491 | [`8ec960d`](https://github.com/Bobcat/omni-chat/commit/8ec960dd06154bafdbedfec767046ba3a6f33d23) |
| 1. Ranking | 5,993 | +18 | 161 | 52 | 491 | [`2482ab1`](https://github.com/Bobcat/omni-chat/commit/2482ab1b295ab11129e283a50bceda52dc27d727) |
| 2. Pagination | 6,079 | +23 | 180 | 55 | 496 | [`c513156`](https://github.com/Bobcat/omni-chat/commit/c5131564bfb8fcdb81c84b9a95b75aab96c76f0d) |
| 3. Model checks | 6,079 | 0 | 180 | 55 | 496 | [`3c13eea`](https://github.com/Bobcat/omni-chat/commit/3c13eea22653795ce18b6bed5b5c0094661596c3) |
| 4. Read cursor | 6,089 | +10 | 189 | 56 | 496 | [`5e73e15`](https://github.com/Bobcat/omni-chat/commit/5e73e156a46afa93974b2fefd3214ddcab421689) |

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
