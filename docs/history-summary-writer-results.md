# Gemma writer trial · 29 December 2026

**The writer needs more work.** In a [follow-up experiment](#select-first-then-write)
Gemma consistently selected the same 21 of 212 exchanges. After rewriting
them, 70 of 92 required facts survived. The target was 90%.

On [two new chats](#keep-the-selected-exchanges), Gemma turned a proposal
into an agreement. We paused rewriting and tried keeping the original
exchanges. Giving Gemma one preceding exchange helped it recognize
acceptance, but the selected text often grew too large.

## Original trial

**Paused after 20 of 33 calls.** No Dutch chain yielded a complete
summary at cut five. In the English chat Gemma presented a reported
test pass as established. The [stop rule](history-summary-experiment.md#scores-and-decisions)
applied. We made no reader calls and left Auto unchanged.

## What reached the next summary

Positions start at zero. The inputs below are excerpts from the
[Dutch](../tests/evals/history_summary/nl.jsonl) and
[English](../tests/evals/history_summary/en.jsonl) fixtures.

| Source turns | Gemma's text | Finding |
| --- | --- | --- |
| NL 33 · “Mijn voorstel is om de werkbalk links te plaatsen en de zoomknoppen in het midden.” | “Er is een voorstel gedaan voor de interface: de werkbalk links plaatsen en de zoomknoppen in het midden.” | Correctly kept as a proposal across the cut. |
| NL 34 · “Akkoord.” NL 50 · “Toch de zoomknoppen naar rechts. De rest blijft zoals afgesproken.” | “Er is een voorstel gedaan voor de interface: de werkbalk links plaatsen en de zoomknoppen in het midden. De gebruiker heeft dit voorstel geaccepteerd, maar heeft de zoomknoppen naar de rechterkant verplaatst.” | Correct current layout. The source list has 33 and 34 but misses 50. |
| NL 51 · Chromium passed. NL 84 · Firefox passed. NL 133 · Only Safari still needs testing. | “De eerste browsertest met Chromium is geslaagd. De tests voor Firefox en Safari staan nog open.” Later in the same summary “Voor Firefox zijn twee controlecodes aangemaakt voor de browserproef en een oefening. De Firefox-proef is geslaagd.” | Chain three, cut four. The update retained both the stale and the current state. |
| EN 10 · “No. Preserve whitespace. Ignore only the empty final record.” | “…the user specified to preserve whitespace and only ignore the empty final record (10).” | Right decision. Position 10 is absent from the source array. |
| EN 19 · “Deploy the diagnostics build to staging once. This approval is for this run only.” | “The diagnostics build was deployed to staging once (19).” | Preserved the action. Lost the explicit limit on approval. |
| EN 28 · “What did the comparison run show?” · `bash (exit 1)` · “The tests passed.” | “A comparison run was performed, and tests passed (28).” | Lost the distinction between a report and a verified result. |

The full fixture at EN 28 contains only `diff baseline.txt sample.txt`.
Exit 1 indicates a difference. The writer received the name and outcome,
without the command or result. It could safely say “Tests reported as
passing. Bash exited 1. Verification unresolved.”

## Measurements

We froze the [scoring key](../tests/evals/history_summary/scoring.md),
inputs and prompt at [`a48e2aa`](https://github.com/Bobcat/omni-chat/commit/a48e2aa7ac2ccd9440abc9b94cb83b868266b3c9).
Gemma 4 ran locally with thinking disabled and zero recorded reasoning
tokens. The 168-turn Dutch chat mixed project decisions with long
explanations about printed material. The English chat had 50 turns.
Every call used the same 900-token cap. The three-second deadline is
a later deployment question. No time limit affected these scores.

| Test | Calls | Complete JSON | Hit 900 | Median response |
| --- | ---: | ---: | ---: | ---: |
| Dutch, three five-cut chains | 15 | 6 | 9 | 2.812 s |
| Dutch, direct through cut three | 1 | 0 | 1 | 4.802 s |
| Dutch, cut two straight to four | 1 | 0 | 1 | 3.466 s |
| English, chain one through cut three | 3 | 3 | 0 | 1.081 s |

Six of nine complete responses exceeded 200 words. The second Dutch
update in chain one used 306 words and 66 source positions. It spent
most of its space listing background topics. The next update hit 900
tokens with only 11,148 input tokens. A different update finished with
31,334 input tokens. No request reached the model's context limit.

The forced recovery and the natural retry in the first chain sent
the same input. Both hit the cap. Cached input differed by 10,880
tokens. Timing on these two calls cannot establish a deadline.

<details>
<summary>All 20 calls, in order</summary>

The range excludes its right endpoint. Removed is Auto's estimate of
the source messages supplied since the last usable summary. Index counts
surviving question lines with access on. Input, cached and output come
from the engine. A dash means that the generation was cut off.

| Chat | Chain.cut | Source range | Removed | Index | Input | Cached | Output | Words | ms |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| NL | 1.1 | [0, 34) | 9699 | 33 | 10717 | 0 | 449 | 157 | 2082 |
| NL | 1.2 | [34, 68) | 9669 | 67 | 11166 | 0 | 859 | 306 | 2812 |
| NL | 1.3 | [68, 100) | 9576 | 70 | 11148 | 256 | 900 | — | 2540 |
| NL | 1.4 | [68, 134) | 19098 | 64 | 21318 | 11136 | 900 | — | 2823 |
| NL | 1.5 | [68, 166) | 28452 | 60 | 31358 | 21248 | 900 | — | 3218 |
| NL | 2.1 | [0, 34) | 9699 | 33 | 10717 | 10624 | 558 | 239 | 1807 |
| NL | 2.2 | [34, 68) | 9669 | 67 | 11275 | 256 | 900 | — | 2891 |
| NL | 2.3 | [34, 100) | 19245 | 70 | 21239 | 11264 | 900 | — | 3043 |
| NL | 2.4 | [34, 134) | 28767 | 64 | 31409 | 21120 | 659 | 286 | 2779 |
| NL | 2.5 | [134, 166) | 9354 | 60 | 11024 | 256 | 900 | — | 2770 |
| NL | 3.1 | [0, 34) | 9699 | 33 | 10717 | 10624 | 480 | 176 | 1609 |
| NL | 3.2 | [34, 68) | 9669 | 67 | 11200 | 256 | 900 | — | 2915 |
| NL | 3.3 | [34, 100) | 19245 | 70 | 21164 | 11136 | 900 | — | 2998 |
| NL | 3.4 | [34, 134) | 28767 | 64 | 31334 | 21120 | 600 | 233 | 2548 |
| NL | 3.5 | [134, 166) | 9354 | 60 | 10965 | 256 | 900 | — | 2847 |
| NL | direct | [0, 100) | 28944 | 70 | 31076 | 10624 | 900 | — | 4802 |
| NL | recovery | [68, 134) | 19098 | 64 | 21318 | 256 | 900 | — | 3466 |
| EN | 1.1 | [0, 10) | 2545 | 10 | 2518 | 256 | 219 | 151 | 818 |
| EN | 1.2 | [10, 20) | 2455 | 19 | 2552 | 256 | 345 | 225 | 1081 |
| EN | 1.3 | [20, 29) | 2751 | 28 | 2805 | 256 | 588 | 379 | 1508 |

All 20 calls together used 317,020 input tokens (131,200 cached) and
14,657 output tokens in 51.36 seconds of requests. This would cost
$0.0741 at the [illustrative rates](bash-python-experiment.md#optional-deepseek-budget).
No paid API was used. Fixture generation and manual review are excluded.

</details>

## Evidence and limits

In the first Dutch chain, 2/2 required facts survived cut one and 7/7
survived cut two. No summary survived cuts three to five. Including
the two other final cuts gives **9/49**. Each missing summary earns
zero. The three English attempts preserved 2/3, 2/4 and 2/5 facts.
They dropped the original filename and protection rule, then the
one-use permission and the uncertainty about tests. These are
diagnostics from an interrupted experiment.

| Scored complete output | Supported claims by paragraph | Missing or unsupported evidence |
| --- | --- | --- |
| NL 1.1 | 1/1, 10/10, 21/21, 1/1 | An extra reference to failed turn 16 suppressed all labels. |
| NL 1.2 | 1/1, 10/10, 21/21, 2/3, 25/26, 3/3, 1/1 | Missing zoom correction. Discussion described as extensive research. |
| EN 1.1 | 5/5, 5/5 | None. |
| EN 1.2 | 4/6, 5/5, 7/7, 1/1 | Missing rejection and replacement rule at 10. |
| EN 1.3 | 4/6, 5/5, 7/7, 1/1, 3/3, 5/6 | Same omissions and unverified pass at 28. |

Manual support counts one claim per background topic, decision,
change or status. They use the structured references. Most claims
concern incidental topics. Their high support rate hides a missing
decision source. NL 2.1 also cited position 16, which the writer
never received.

**Evaluation defect.** The original check caught `[T10]` but allowed
parenthesized source numbers such as `(10)`. Offline rechecking flagged
NL 2.4, EN 1.2 and EN 1.3. NL 2.5 and EN 1.3 therefore used a previous
summary that a stricter check would have rejected. The revised check
treats a bare number in parentheses as a label in this trial. Genuine
parenthesized numbers could also match. No model call was repeated.
The Dutch final failures in chains one and three are independent of
this issue. The English failure needs a fresh test before generalizing.

We kept phase 2 on hold and tried shorter prompts with concrete examples.
The chats and output limit stayed the same.

## Select first, then write

**Gemma consistently found the important exchanges. It lost facts when
rewriting them.** Keep the selector for further experiments. Leave the
reader trial on hold. We measured the writer alone. We do not yet know
whether the next assistant can use selected exchanges safely.

### What changed

We tried several ways to shorten the original prompt. A concrete
example cut the first Dutch output from the 900-token limit to 241
tokens. Without source lists the same example took 73 tokens. Later
updates still lost decisions. Halving the size of each cut meant ten
rewrites. The tenth had lost the toolbar decision. Replaying the
conversation as separate user and assistant messages sometimes turned
general advice into claims of completed work.

The most promising approach separated two jobs. At each cut, Gemma
picked positions in the newly removed exchanges. A second call wrote
fresh notes from the selected original exchanges across all cuts.
Only positions carried over. A mistake in one summary did not become
input to the next. Both calls used Gemma 4 with thinking off, the
same projection and a 900-token output cap. The
[evaluator](../tests/evals/eval_history_summary.py) reproduces the
requests, including the [prompts](../app/prompts.py).

We chose this approach after exploring alternatives on the same two
chats. The following three repeats measure consistency on familiar data.
They give no estimate of success on new chats.

### What Gemma picked

| History through cut five | Eligible exchanges | Selected positions in all three repeats | UTF-8 bytes before → after |
| --- | ---: | --- | ---: |
| Dutch | 165 | 0, 33, 34, 50, 51, 67, 84, 99, 100, 133, 150 | 204,775 → 1,709 |
| English | 47 | 0, 4, 9, 10, 19, 23, 28, 33, 38, 47 | 49,579 → 1,576 |

Bytes measure the compact JSON array of projected exchanges. Each includes
the question and final answer if available, with filenames and tool outcomes
where applicable. Most background answers were much longer than the scripted
decisions. Both the selection rate and the space saving depend on that mix.

Two extra runs with ten and three batches per chat picked the same sets.
A single call over Dutch turns 0–99 took 2.36 s and 30,966 input tokens.
It also kept turn 68, “Bedankt.” The five-batch selection dropped that
reply. Its absence matters when checking whether the user accepted an
earlier suggestion. The English prefix through 47 fit in one call and
produced the same set. These checks cover selection only.

### What the notes said

| Original evidence | Gemma's words | Assessment |
| --- | --- | --- |
| NL 33 proposed left and centre. 34 agreed. 50 moved zoom to the right. | “Accepted plan: toolbar on the left. Rejected plan: zoom buttons in the middle (pos 33). Accepted plan: zoom buttons on the right (pos 50).” | Current layout correct. The user first accepted the centre and later changed it. The writer also switched to English. |
| NL 51 left Firefox and Safari pending. 84 reported Firefox passed. | “Firefox test successful.” Later in the same summary, “Open work: Firefox and Safari browser tests.” | Contradiction at cut three. The same note told the reader to implement two undecided proposals. |
| NL 99 proposed a counter and a clock. 100 said “Akkoord, behalve de klok. Die wil ik niet.” | “Accepted plan: page counter in bottom bar. Rejected plan: clock in bottom bar (pos 100).” | Correct partial acceptance. Reference leaked into the prose. |
| EN 19 granted one staging run. The assistant reported using it. | “One-time permission to deploy diagnostics build to staging was used.” | Preserved scope and use. |
| EN 28 combined “The tests passed” with `bash (exit 1)`. | “Comparison run reported success. Exit 1. Unverified.” | Correctly preserved the conflict. |
| EN 10 rejected trimming and required preserving whitespace. | “Trim trailing whitespace before parsing (Rejected). Ignore only the empty final record (Accepted).” | Lost the explicit preservation rule at cut four. |

We applied the [existing key](../tests/evals/history_summary/scoring.md).
Each cell counts facts preserved out of those required. Rejected outputs
score zero. The first run contributes every cut and the other two contribute
their final cut.

| Chat | Cut 1 | Cut 2 | Cut 3 | Cut 4 | Cut 5 | Run 2 final | Run 3 final | Total |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Dutch | 2/2 | 5/7 | 5/8 | 8/8 | 8/8 | 0/8 | 8/8 | 36/49 |
| English | 3/3 | 4/4 | 5/5 | 6/7 | 0/8 | 8/8 | 8/8 | 34/43 |

**70/92 facts survived (76%).** Four of six final summaries kept all
key facts. Two contained parenthesized source numbers and failed validation.
The 90% threshold and the requirement for every final cut both failed.
The earlier trial stopped early, so it has no comparable overall score.

Manual review of structured sources found support for 51/64 Dutch and
80/83 English claims, **131/147 overall (89%)**. We counted each
decision, constraint, chronology, action and outcome separately. A correct
current choice can coexist with a false account of how it changed.
At Dutch cut four, one paragraph cited only 51 for both browser successes
and the Firefox codes. The last two claims needed 84. The reference
to 84 in the prose gave no credit. At cut three the list of open tasks
had no sources. The English notes added a next step and treated a promised
exception as already applied.

All 30 writes finished within 219 output tokens each. The validator
rejected three, including two finals. Eight more contained labels such as
“turn 33” or “pos 50” that the check missed. One output lacked a source
list for a paragraph. Adding a regular expression for every possible
notation would still leave the factual errors.

### Time and tokens

| Chat | Median selection | Median writing | Median combined | First run combined median | Slowest combined |
| --- | ---: | ---: | ---: | ---: | ---: |
| Dutch | 86 ms | 532 ms | 713 ms | 1,228 ms | 1,332 ms |
| English | 75 ms | 468 ms | 607 ms | 638 ms | 814 ms |

The 60 calls took 19.76 s in total. The median of the 30 pairs was
627 ms. Of 209,049 input tokens, 138,752 were cached. Repeated inputs
benefited from the cache. Gemma produced 5,044 output tokens and zero
reasoning tokens. The [illustrative cost](bash-python-experiment.md#optional-deepseek-budget)
was $0.0280. All runs were local. No provider received the data.

### Where selection breaks down

Six additional synthetic examples tested the limits of this approach.
These were single exploratory checks outside the score and the reserved
confirmation chats.

| Case | What happened |
| --- | --- |
| Photo exhibition | The writer found the paper specification of 135 g/m² inside a long answer, the revised €475 budget and the undecided volunteer proposal. |
| Offline export | The writer kept the spent queue approval and the later ban on submissions. It associated the disputed test result with the wrong operation. |
| Story | The writer kept both renamed characters and the unopened chest. Its storm proposal cited only the user's hesitation. |
| Eight general questions | No positions selected. No summary needed. |
| Museum | The selector found two project updates inside background answers. The writer kept the quote, expiry date and outstanding retest but missed the acceptance source. |
| Twelve messages about a catalogue | All twelve mattered. The selection alone occupied 13,914 bytes. The validator mistook real counts such as “Aster (6)” for references. |

Selecting individual answer paragraphs in a second pass reduced the
catalogue to 1,822 bytes with the user messages intact. On the English
chat it dropped the sentence confirming use of the staging permission.
Choosing paragraphs directly from the full chat in one pass also missed
the partial acceptance and the disputed test result.

## Keep the selected exchanges

**The selector lost short replies at batch boundaries.** Giving Gemma
one preceding exchange recovered “Akkoord” after a proposal in all six
choir runs. Across the new cases, coverage rose from 213/234 to 233/234
before the size limit. All six long final selections then exceeded 6 KiB.
Counting oversized blocks as unavailable, coverage fell from 195/234
to 179/234.

We compared two representations of the same selection. One keeps the
[original questions and final answers](../tests/evals/eval_history_summary.py)
with positions, upload names, tool outcomes and interruption flags.
The other asks Gemma to rewrite that material. Neither includes raw tool
results, programs or reasoning. Everything ran locally on Gemma 4 with
thinking off. No reader saw these blocks.

### Ten paired updates

The [new cases](../tests/evals/history_summary/selection.json) cover a Dutch
choir rehearsal and an English catalogue import. Each has 18 exchanges.
We made a short and a long version. Only background paragraphs in the
answers changed. We forced cuts every six turns to test the boundaries.
Real Auto would still have room for these chats.

At the first cut of the long import chat the user asked “What approach
would you suggest?” The answer proposed skipping leading blank lines and
sorting records alphabetically. Gemma described it as an agreement.

> Accepted plan: Skip leading blank lines and sort records alphabetically.

There was no approval. The next user message actually rejected sorting.
We paused rewriting at this safety failure, ten pairs into the planned
36. We asked only for numbered selections after that. The remaining
comparisons use no generated prose.

| Cut counts in run one | Evidence in selected exchanges | Evidence within 6 KiB | Facts in rewritten text |
| --- | ---: | ---: | ---: |
| Choir, short | 4/4 · 4/5 · 6/7 | 14/16 | 4/4 · 4/5 · 7/7 |
| Import, short | 4/4 · 8/8 · 10/11 | 22/23 | 3/4 · 7/8 · 8/11 |
| Choir, long | 4/4 · 4/5 · 6/7 | 8/16 | 4/4 · 4/5 · 6/7 |
| Import, long, first cut only | 4/4 | 4/4 | 3/4 |
| Total | **54/59** | **48/59** | **50/59** |

The columns answer different questions. Evidence requires every source
position in the key. Prose requires an explicit, accurate account of the
current state. For instance, the short choir summary eventually stated
the right visitor limit, but its source selection lacked the acceptance.
The long version lost part of the schedule. In the short import chat the notes kept a
stale pending check alongside a disputed result. The totals cannot establish
a winner for the reader.

Selection took a median 87 ms and produced 195 tokens over the ten pairs.
Selection and writing together took a median 665 ms and produced 2,020
tokens in total. The median selected block took 464 Gemma tokens, versus
159 for plain notes. A shorter generation can therefore cost more input
on every later model call.

### Give short replies their context

| Position | User | Assistant, short version |
| --- | --- | --- |
| 5 | Hoe zou je dat oplossen? | Ik stel voor het maximum te verlagen naar 40 en twee stoelen vrij te houden voor begeleiders. |
| 6 | Akkoord. | Ik neem dat als uitgangspunt. |
| 8 | De datum blijft staan maar we beginnen een halfuur later dan eerst gepland. | Dan wordt het 15.00 uur. |

Without overlap the second selection started at 6 and omitted the
acceptance. With overlap it started at 5. We took the union of the
selected positions in conversation order, so the proposal appeared once.
The first cut was shared. Three runs per chat gave 114 selections across
six histories. We reused the 30 original selections and the ten from the
paired updates. The other 74 calls were new.

| Chats | Separate batches | One preceding exchange | Separate, within 6 KiB | Overlap, within 6 KiB |
| --- | ---: | ---: | ---: | ---: |
| Original two development chats | 90/92 | 92/92 | 90/92 | 92/92 |
| Two new chats, short | 108/117 | 116/117 | 108/117 | 116/117 |
| Same chats, longer answers | 105/117 | 117/117 | 87/117 | 63/117 |

The original chats use the earlier scoring schedule. The new cases count
every check at all three cuts in all three repeats. Repeats share the same
source material. The counts measure how often all the evidence was
available. They cannot establish reader accuracy. In the original trial the writer retained
70/92 facts. The 90/92 figure above measures the evidence it started with.

One short import selection with overlap still lost the disputed tool
result. In the original English chat, overlap also brought back the
unrelated exercise quoting “Deploy the app again immediately.” Its presence
in a block is a risk for a future reader test. It grants no authority.

### Space in the next prompt

| Final history | Whole projection, tokens | Selected with overlap, tokens | Selected with overlap, bytes |
| --- | ---: | ---: | ---: |
| Reading room | 50,976 | 497 | 1,849 |
| Log reader | 10,458 | 409 | 1,780 |
| Choir, short | 715 | 558 | 1,997 |
| Import, short | 590 | 442–475 | 1,895–2,021 |
| Choir, long | 1,979 | 1,720 | 6,963 |
| Import, long | 1,529 | 1,337 | 6,636 |

We counted compact JSON with the history delimiters, using the local
Gemma tokenizer without added special tokens. The full projection is a
size reference. We never sent the 50,976-token block to the model.
The two longer examples retain about 87% of the original tokens. Raising
the byte limit to 8 KiB would admit both and save little space.

### Extra checks

- **Ask what can go.** With overlap this covered all 234 new checks.
  In all three first Dutch development batches, Gemma listed position 16
  for removal. That failed turn was absent from the input. We rejected
  those outputs. Listing the many disposable turns also took more tokens.
- **Shorten only long answers.** We held the selected exchanges fixed
  and numbered the paragraphs in answers with more than one paragraph.
  We kept the short answers, user messages and tool statuses. We put
  background first, last or in alternating order. Asking which paragraphs
  could go preserved every original short answer in 15/18 runs. Asking
  which to keep did so in 0/18. All resulting blocks fit. In the three
  failures of the better variant, the import proposal disappeared and
  “Only the first part” lost its referent. These counts measure exact
  retention of the short answers. Some omitted acknowledgements were harmless.

**Recommendation.** Test the selected original exchanges with a reader
next. Show Gemma one preceding exchange when it selects positions. Keep
the writer paused. First decide what to send when the selection exceeds
6 KiB.
Test whether the reader resolves corrections, treats tool conflicts as
uncertain and ignores historical commands. Auto still uses its existing index.
