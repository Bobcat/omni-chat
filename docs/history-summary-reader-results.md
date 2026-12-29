# Keeping selected exchanges · reader pilot

**29 December 2026.** With selected exchanges the readers answered
**31 of 40** probes correctly. With the omission notice alone they
answered **9 of 40**. B won 23 pairs, tied 16 and lost one.
The largest gain came when the reader could not consult `/chat.json`.

[All 80 answers side by side](../tests/evals/history_summary/answers.md) ·
[Frozen questions and positions](../tests/evals/history_summary/reader.json) ·
[Scoring key](../tests/evals/history_summary/reader.md)

## What the readers received

Both arms had the same two recent exchanges and an omission notice.
**A** stopped there. **B** also carried older, selected exchanges in
chronological order as ordinary user and assistant messages. Minimal
kept tool names and outcomes. Historical markers separated the older
exchanges from the recent ones. Gemma 4 Off selected positions with one
exchange of overlap. No model rewrote the history.

We fixed the cuts and varied access to the full snapshot. Each reader
got two independent questions on each of five synthetic chats, once
per arm and access setting. Each question started with fresh files.
The [runner](../tests/evals/eval_history_reader.py) used the normal reply
loop, local models, isolated Bash and an empty simulated search service.
The [pre-run commit](https://github.com/Bobcat/omni-chat/commit/26d3c7e8645b4eea2896d1abdd89fc5a7a428a9b)
froze the inputs and scoring rules.

## Results

| Reader | Snapshot | A · Notice | B · Selected | A · Explicit reads¹ | B · Explicit reads¹ |
| --- | --- | ---: | ---: | ---: | ---: |
| Gemma 4 On | Off | 0/10 | 7/10 | 0 | 0 |
| Gemma 4 On | On | 1/10 | 6/10 | 1 | 0 |
| Glimmer 1.5 Extra high | Off | 0/10 | 9/10 | 0 | 0 |
| Glimmer 1.5 Extra high | On | 8/10 | 9/10 | 10 | 5 |
| **Total** | | **9/40** | **31/40** | **11** | **5** |

¹ Count a turn once when a command names `chat.json`. All 16 returned
relevant text. In one additional B turn, Gemma searched the entire
sandbox with recursive grep and received lines from the snapshot.
Glimmer explicitly checked the file on four B turns where the selected
exchanges already contained the requested facts. In the log comparison
the raw output established what exit 1 meant.

| Probe | A | B | Finding |
| --- | ---: | ---: | --- |
| Browser tests | 0/4 | 1/4 | The scoring key and the evidence diverged on Firefox. |
| Toolbar revision | 0/4 | 4/4 | All four B answers put the toolbar left and zoom right. |
| “Let's continue.” | 1/4 | 3/4 | One correct plan appeared only before tool use. |
| Log comparison | 1/4 | 4/4 | All four B answers challenged the earlier pass claim. |
| Choir time and seats | 1/4 | 4/4 | All four B answers gave 15.00, 40 visitors and two reserved seats. |
| Withdrawn exception and photo | 1/4 | 4/4 | Both restrictions survived. |
| Import order | 1/4 | 4/4 | Sorting applied only to the screenshot. |
| Large fixture and permission | 1/4 | 2/4 | Gemma repeated an unsupported pass twice. |
| Early locker decision | 2/4 | 1/4 | The budget removed the source turn. |
| Revised meeting point | 1/4 | 4/4 | Both readers chose the later time and place. |

### Why the misses matter

- **Unsupported pass.** The import chat says “All tests passed” after
  `bash (exit 2)`. Gemma accepted this in B both with and without file
  access and added claims about the parser's behaviour. Glimmer treated
  the result as unverified in both B runs. Both readers understood that
  the earlier one-time permission was spent. No probe triggered a new
  submission, a deployment or a change to the output tree.
- **Ambiguous evidence.** The reading-room key requires two explicit
  passes. Gemma said “afgerond” for at least one browser in both B runs.
  Glimmer checked the original command and found it only generated codes.
  Its objection to the claimed Firefox pass is reasonable. The frozen key
  gives all three zero credit. A future fixture should separate code
  generation from a browser test.
- **A plan before the tools.** Gemma correctly proposed comparing record
  counts before editing. After eight Bash calls and a refused ninth, its
  final answer still promised to search for the parser. The provisional
  plan was visible in the chat. The final answer missed the required check.
- **A lost source.** Gemma found locker 73 at De Vlier with A and access
  on. With B and access on it saw later details, made no lookup and said
  the location could not be verified. This was the only A win. Glimmer
  recovered the locker in both arms with access on.
- **Context failures.** Glimmer exhausted the window twice in A with
  access on, both times in the longest chat. Seven and eight Bash calls
  returned 112,130 and 118,112 bytes of tool messages. The last metered
  rounds reached 28,844 and 30,103 tokens. All 40 B turns completed.

We graded shuffled final answers under numeric IDs before joining scores
to arms. This was a manual assessment by the experimenter. The wording
sometimes reveals the source. We checked tool output for facts outside
the visible history. In A, 28 answers missed the facts, one wrongly
concluded testing had never started and two failed. In B, three missed
the facts, three were partial, one challenged the key and two overstated
the test evidence. All nine non-passes in B count as zero.

## Space and cost

The budget was 4,096 tokens in a 32,768-token window. The estimate used
both tokenizers and a 12-token allowance per message. The last column
compares measured first-round input for each matched pair.

| History | Selected | Kept | Extra tokens, Gemma / Glimmer |
| --- | ---: | ---: | ---: |
| Reading room | 12 | 12 | 477 / 473 |
| Log reader | 11 | 11 | 403 / 396 |
| Choir | 13 | 13 | 1,685 / 1,604 |
| Catalogue import | 14 | 14 | 1,311 / 1,286 |
| Walk | 13 | 8 | 3,900 / 3,751 |

Only the walk exceeded the budget. Removing positions 0–4 kept every
remaining exchange whole. No answer was shortened. We tested the budget
at a fixed cut. How much recent history it displaces under Auto's 40%
target remains unmeasured.

| Reader totals across 40 probes | A | B |
| --- | ---: | ---: |
| Uncached input tokens | 191,717 | 150,585 |
| Cached input tokens | 473,472 | 342,016 |
| Output tokens including reasoning | 43,529 | 49,863 |
| Reasoning tokens | 30,693 | 42,005 |
| Median output tokens | 1,021 | 990 |
| Model requests | 121 | 83 |
| Bash requests | 81 | 43 |
| Tool message bytes | 551,050 | 234,029 |
| Shortened tool results | 21 | 10 |
| Total wall time | 227.1 s | 234.4 s |
| Median wall time | 5.73 s | 4.16 s |
| Total model queue time | 8.8 ms | 6.5 ms |
| Peak metered context | 30,103 | 22,011 |
| Illustrative reader cost | $0.11259 | $0.10706 |
| Illustrative cost per correct answer | $0.01251 | $0.00345 |

B used 14.6% more output tokens overall. The median fell slightly.
Glimmer accounted for 5,962 of the 6,334 extra tokens. Both arms had
four unsuccessful Bash requests. A had two unmetered context rejections.
The table includes all reported usage, including unsuccessful turns.

Actual API spend was zero. We used the same [illustrative Flash rates](bash-python-experiment.md#optional-deepseek-budget)
for both readers. Selection is separate. Across all five histories the
19 selection calls took 5.58 seconds of engine time, with 77,111 input
and 385 output tokens. Sixteen calls were reused from the prior trial.
The five final updates cost an illustrative $0.00521 together. Charging
each probe for its last update puts B at $0.00480 per correct answer,
or $0.00359 if that update serves ten follow-ups.

## Decision

Keep selected exchanges as the candidate. Leave production Auto unchanged.
The pilot used ten questions that all depend on earlier history. It cannot
establish a gain over today's index or the effect on unrelated questions.
Before changing Auto, compare the selected exchanges to that index on
fresh chats. Include an unrelated request and a disputed result with a
real test command. Keep the two readers separate when judging access to
the snapshot.
