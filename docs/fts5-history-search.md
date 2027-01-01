# FTS5 for chat history

Give the model the most useful passages first. Keep `search_history` and
`read_history` separate. Search finds positions in this chat.
Read returns the original entries in conversation order.

**Proposal · 2 January 2027.** Build a SQLite word index for saved chats.
Use it to rank turns. Keep literal matches inside words, including filenames,
error codes and Dutch compounds. Use the same search rules in Temporary Chat.

The reason to invest in a persistent index is future search across chats.
A small Python sort tied FTS5 on retrieval in the first replay.
Phase 2 will measure model answers.

## Worked example

In a synthetic reading room chat the user proposes **Koperveer** as the name of
a bell. The assistant suggests **Zilverklank**. Both messages are at
position 23.

```json
{"queries": ["bel"]}
```

The current search finds 55 snippets, including matches in *tabellen*,
*belasting* and *belichting*. Ranking whole words first puts the two
messages about the bell at the top.
The model can then read both in full with one call to `read_history`.

```json
{"from_turn": 23, "to_turn": 23}
```

A different search shows why we keep the other hits. The result at position
75 contains `atlasviewer: min=137 ms, gemiddeld=243 ms, max=386 ms`.
Searching for `viewer` must still find it with `scope: "tools"`.

## Evidence so far

Five model profiles made 116 search attempts in 160 replies on two versions
of the same 148-turn Dutch chat. Five calls failed argument validation.
We replayed the 111 valid searches, including repeats. They covered 91
distinct combinations of chat and arguments. For 84 searches across nine
questions, we could check the required facts or quotation automatically.

| Order or filter | Evidence in first 5 snippets | Evidence in full tool result | Matches before size limit | Bytes returned |
| --- | ---: | ---: | ---: | ---: |
| Current, oldest first | 28/84 | 60/84 | 2,250 | 461,563 |
| Python, whole terms then shorter snippets | 59/84 | 60/84 | 2,250 | 460,945 |
| FTS5, words only | 59/84 | 59/84 | 939 | 195,320 |
| FTS5, words or prefixes | 59/84 | 60/84 | 1,747 | 367,041 |
| FTS5, words first then other literal matches | 59/84 | 60/84 | 2,250 | 461,052 |

The two evidence columns count searches that returned **all** the required
evidence. The last two cover all 111 searches. We counted matches before
truncation and bytes after the 16 KiB cut, excluding the response envelope.

The FTS5 replay used BM25 within one chat. Python counted
distinct whole terms per snippet and broke ties by length, then position.
Reordering alone recovered none of the 24 missing cases. Keeping all
literal matches saved almost no bytes. The prefix variant returned 503 fewer
matches, even though its evidence score stayed at 60.

In a separate storage test, 24 synthetic chats shared one database. After
deletion, expiry and index optimisation, 22 remained. A contentless
`unicode61` index added 36.4% to the space in use. A trigram index added
221.4%. These figures describe that fixture on SQLite 3.51.1.

## Design

### The tool contract

Only the search order and its [description](../app/agent/prompts/tools.py)
change. Describe the order as “Turns matching more whole words or phrases
come first.” Keep the existing rules for text and voice.

- Offer both tools only when earlier turns or tool details were omitted
  and both the server and chat permit access. Share six calls per reply.
- Search the snapshot taken before the current question. Count positions
  from zero. Skip failed turns without renumbering later ones. Keep the
  interruption marker on partial replies.
- Match any of one to eight literal queries, each at most 200 characters.
  Keep the five scopes, the default `conversation` and 200-character snippets.
- Count all matching entries before applying the 16 KiB budget to `matches`.
  Preserve `total_matches` and `truncated`. Keep the inclusive range and
  partial last entry for reads.

```mermaid
flowchart TD
    S[search_history] --> I[FTS5 word matches]
    I --> O[Order positions in this chat]
    O --> L[Check literal matches in original entries]
    L --> F[Snippets with positions]
    F -->|model chooses a range| R[read_history]
    R --> T[Original entries in order]
```

### Ranking within one chat

SQLite’s built-in [BM25](https://www.sqlite.org/fts5.html#the_bm25_function)
uses word frequencies from the entire FTS table.
Filtering by owner and chat limits the rows returned. Other guests' words
could still influence their order. The replay used separate indexes, so
we need to test a ranking that depends only on the current chat.

1. Trim, case-fold and deduplicate the queries. For each one, ask FTS5
   which turns match the word or phrase in the requested columns. Bind
   the MATCH expression as data. Quote each phrase, double embedded quotes
   and take column names from a fixed scope map. Treat `OR`, `*` and
   parentheses as input text.
2. Count each query once per matching turn. Order turns by descending
   count, then by position. Turns with zero word hits come last in
   chronological order. Within a turn, keep the original entry order.
3. Apply the existing case-folded literal check to each entry, including
   the JSON escaping for tool text. Only this check can produce a snippet.
   Queries with no usable FTS tokens still take part in the literal check.

Preserving substring matches still requires a scan of this chat. A future
cross-chat search will need to bound its candidate set before reading turns.

### Storage and access

Put the SQL in `app/chats/search.py`. Use one
[contentless FTS5 table](https://www.sqlite.org/fts5.html#contentless_tables)
with `unicode61` in the chat database. Set `rowid = turns.id`. Index
case-folded user, assistant and tool text in separate columns. Keep one row
per completed or interrupted turn. Skip cleared records. Read snippets
and full entries from the original turns.

Move the entry iterator from [the tool](../app/agent/tools/history.py)
to [ChatTurn](../app/chats/turns.py). Use it for indexing, searching and
reading. Exclude both history tools and their results, reasoning, traces,
attached files and internal metadata. The index contains words from tool
output and needs the same protection as the chat.

- **Saved chats.** [ChatStore](../app/chats/store.py) maintains the index
  in the same transaction as the turn. Index saved turns regardless of
  the access toggle. The toggle controls what the model can request.
  Join hits to turns, chats and guests. Require the current chat, its owner,
  an unexpired guest and a non-empty record before ordering results.
  Map only IDs in the reply snapshot back to positions. Never expose row IDs.
- **Temporary Chat.** Build the same table in a private `:memory:` database
  on demand from the session snapshot. Keep SQLite temporary storage in
  memory. Close it after lookup.
- **Both.** [Reply setup](../app/api/replies.py) supplies the search operation.
  Keep storage imports out of the agent tools. Run the lookup off the event
  loop. Verify ownership before and after it. Discard results if ownership
  expires or the chat disappears.

### Creation and deletion

Build the index once from existing records in a transaction. Keep turn
records unchanged. Check FTS5 and its `secure-delete` option in the target
runtime before activation. Stop the rollout on failure. Never silently
serve a partial index.

Use the same projection to remove old tokens before the last turn becomes
an empty record and before a chat deletion cascades to its turns. Cover
guest expiry too. The prototype used two triggers and a deletion function
registered on each connection. Keep `PRAGMA secure_delete = ON` alongside
[FTS5 secure deletion](https://www.sqlite.org/fts5.html#the_secure_delete_configuration_option).
Neither setting guarantees forensic erasure.

### Later work

An owner-wide search would need a chat reference alongside each position.
A vector index could supply more candidates using the same turn IDs.
Both need separate access and deletion tests. Cross-chat access, embeddings,
UI changes, sandbox files and compaction are outside this plan.

## Phases

Use one branch, PR and review per phase. Record the measured LOC and
commit hashes after approval. Keep the active service on the current
version until the final decision.

### 0. Make the comparison reproducible

- [ ] Keep synthetic fixtures, queries and evidence checks in `tests/evals/`.
      Reproduce the table without private traces or model calls.
- [ ] Compare the proposed turn counts with the Python sort and single-chat
      BM25. Add unrelated chats and guests to the same database.
      Other chats must have no effect on results or order.
- [ ] Require the same literal entries before truncation for all 111 searches
      and 36 edge cases. Check short terms, accents, punctuation, quotes,
      JSON escapes, compounds and repeated queries.
- [ ] Require at least 59/84 in the first five and retain every one of the
      60 evidence hits after truncation. Stop and discuss any miss.

### 1. Put FTS5 behind the existing tools

- [ ] Implement the index, query and lifecycle together. Use a disposable
      store with existing chats and an empty store. Verify reopening,
      rollback, duplicate sends, last-turn deletion, cascades and expiry.
      Check raw index hits and run the FTS5 integrity check.
- [ ] Exercise saved and temporary chat, text and voice, all scopes, both
      access switches, concurrent calls, Stop and deletion during lookup.
      Check that a read after a search returns the correct original entries.
- [ ] Repeat phase 0 through the real tools. Measure index size, first build,
      save, delete and search time, event-loop delay and temporary memory.

### 2. Verify model answers and decide on rollout

- [ ] Compare chronological and ranked search on the same 16 questions
      with fresh copies of the chat. Start with Gemma 4 On and Glimmer 1.5
      Low. One run per condition gives 64 replies. Alternate order.
      Score answers, unnecessary lookups, follow-up reads, truncated
      results, input and output tokens and elapsed time.
- [ ] Inspect paired disagreements. Repeat regressions before deciding.
      For wider coverage use Glimmer Extra high, Qwen 4 High and DeepSeek
      Flash High. Estimate remote cost and get approval first.
- [ ] Report by model. Hold rollout for any isolation or deletion failure,
      repeatable loss of answer quality, or unexplained resource increase.
      If FTS5 only ties Python, decide whether the future reuse warrants
      the measured storage and code cost.

## Production LOC

Count tracked Python under `app/`, excluding blank lines, comment-only
lines and generated `tts_pb2.py`. Count embedded SQL. Exclude tests,
experiments and documentation. No frontend or pool changes are planned.

### Estimated net changes

| Phase | Python Δ | Main work |
| --- | ---: | --- |
| 0. Replay | 0 | Evaluation only |
| 1. Search | +80 to +130 | Index and lifecycle, ranking, temporary lookup and wiring |
| 2. Verification | 0 | Measurements and decision |
| **Total** | **+80 to +130** | **6,055 to 6,105 Python LOC** |

### Measured totals

| Phase | Python LOC | Phase Δ | `tools/history.py` | `chats/turns.py` | `chats/store.py` | `chats/search.py` | Commit hashes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Baseline · 2 Jan 2027 | 5,975 | — | 144 | 138 | 310 | — | [`8ec960d`](https://github.com/Bobcat/omni-chat/commit/8ec960dd06154bafdbedfec767046ba3a6f33d23) |
| 0. Replay | | | | | | | |
| 1. Search | | | | | | | |
| 2. Verification | | | | | | | |
