# How Auto handles a follow-up

[Automatic history compaction](automatic-history-compaction.md#2-model-experiments) · Phase 2 · 27 December 2026

**Keep Auto opt-in and retain the 70% trigger.** Auto kept small answers
visible and cut the median peak on long Qwen and Glimmer questions
from 22,654 to 15,622 tokens. That comparison used a lower trigger to
exercise compaction. At the normal trigger, Auto let Gemma answer all
26 questions that Full rejected at 290 rows.

The harder case is a question about a value that actually left the
prompt. With file access, the models recovered **5/6** such values. Without
access they recovered **0/6**.

**Continue with the history index in phase 3.** No new turn failed for
lack of context inside the active tool loop. These short follow-ups give
little evidence about longer tasks such as reading a PDF.

## The same 26 questions

We replayed 13 code questions and 13 calculations per profile. A code
appeared only in a previous Python result. The calculation asked the
model to repeat the previous year's method on new data. The old program
contained both filters. The old total alone could not reveal them.

All four columns retain the old program. Full had file access off.
Auto and both versions of Placeholder had access on. The first two
columns come from the [previous experiment](history-mode-experiments.md#same-104-trials-across-models).
The new Placeholder supplies an address such as
`turns[0].messages[2].content` in `/chat.json`. We also shortened the file
instruction. We cannot separate the effects of those two changes.

| Profile | Full | Old Placeholder | New Placeholder | Auto |
| --- | ---: | ---: | ---: | ---: |
| Qwen 3.8 Extra high | 23/26 | 25/26 | 22/26 | 25/26 |
| Qwen 3.8 Off | 26/26 | 21/26 | 22/26 | 26/26 |
| Glimmer 1.5 Extra high | 21/26 | 19/26 | 23/26 | 21/26 |
| **Total** | **70/78** | **65/78** | **67/78** | **72/78** |
| Codes | 39/39 | 35/39 | 38/39 | 39/39 |
| Calculations | 31/39 | 30/39 | 29/39 | 33/39 |

All six Auto errors and all eight Full errors used a different filter
for the calculation. The two-answer difference comes from Qwen Extra
high. With a single attempt per question and setting, it is too small
to conclude that Auto improves accuracy.

### What actually left the prompt

- The 39 short Auto prompts stayed in Full without a file. The 39 long
  ones dropped one or two of the three unrelated sensor tables. Auto
  retained every code (43–52 bytes) and total (20 bytes). The two most
  recent turns stayed in Full.
- We set the trigger to **60% for these 78 Auto trials only**. In an
  offline replay the initial estimates for the long cases ranged from
  22,554 to 22,607 tokens. All fit below the normal 70% trigger of 22,938
  and the smallest input ceiling of 24,576. The test deliberately
  exercised a decision that the normal settings would have postponed.
- Fixed Placeholder replaced every result, including the small ones.
  Only its 39 code questions required a lookup. Reading the file for a
  calculation was redundant because the earlier program stayed visible.

We counted a lookup attempt whenever the program mentioned `chat.json`.
One turn can contain several attempts. We also checked whether a tool
actually returned the requested code.

| Mode | Looked up missing code | Looked up despite visible information | Attempts |
| --- | ---: | ---: | ---: |
| Old Placeholder | 35/39 | 18/39 | 74 |
| New Placeholder | 38/39 | 18/39 | 94 |
| Auto | — | 10/39 with a file | 19 |

In all 38 new Placeholder turns where the model looked for a missing
code, a tool returned it and the answer was correct. Qwen Off invented
a code without looking in one case, down from four. On the calculations, new Placeholder had seven
wrong filters, two other wrong amounts and one failed turn. Old
Placeholder had eight wrong filters and one reply without an amount.
There were no honest misses on these 26 questions in any condition.

For Auto, Glimmer looked in the file unnecessarily in seven turns and
Qwen Extra high in three. Qwen Off never did. The new label and
instructions did not make looking things up consistently cheaper.

Scoring follows the [original rules](history-mode-experiments.md#scoring-and-measurements).
A response that quotes the right amount but explicitly chooses a
different total fails. One Glimmer reply, for example, correctly
identified both filters and the result of €1,273, then chose €1,735
because it disagreed with the old filters. That is a method error.
Giving both codes counts as correct only when the answer associates
the right code with the requested item.

## When the missing result contains the answer

For each profile we tried four more questions in three conditions at
the normal **70%** trigger. The first asked for participant 120's code
at the end of a Python result. The second asked for the code in the last
of four recorded search results. The two controls moved the Python
result to the newest turn or repeated the answer in visible text.

In every Auto trial two large results left the prompt. We checked the
actual request. The answer was absent in the first two cases and still
present in both controls. With access on, the controls also had a file
because other data had been omitted.

The numbers in parentheses count programs that mentioned `chat.json`.
A miss means the model said it could not tell. A failure means that
OmniChat could not finish the turn.

| Profile | Mode and file access | Old Python | Old search | Recent result | Visible in answer |
| --- | --- | --- | --- | --- | --- |
| Qwen Extra high | Auto + On | Correct (6) | Correct (4) | Correct | Correct (1) |
| Qwen Extra high | Auto + Off | Miss | Miss | Correct | Correct |
| Qwen Extra high | Full + Off | Correct | Correct | Correct | Correct |
| Qwen Off | Auto + On | Failed (8) | Correct (4) | Correct | Correct |
| Qwen Off | Auto + Off | Miss | Failed | Correct | Correct |
| Qwen Off | Full + Off | Correct | Correct | Correct | Correct |
| Glimmer | Auto + On | Correct (3) | Correct (1) | Correct (1) | Correct (2) |
| Glimmer | Auto + Off | Miss | Miss | Correct | Correct |
| Glimmer | Full + Off | Correct | Miss | Correct | Correct |

All five successful recoveries returned the code in a tool result. With
access on, the models also looked in the file on **3/6 controls**.
Nobody invented a code. Glimmer declined to give the old search code
once even though Full included it.

When the answer itself left the prompt, recovery cost more than Full.
Across the six old Python and search questions both modes scored 5/6.
Auto + On averaged 5.3 rounds and Full + Off took one. Per 1,000 correct
answers, Auto cost $11.78 with measured caching ($33.69 cold) and Full
cost $9.01 ($9.14 cold).

Qwen Off ignored the result address and searched only assistant messages
on its first four attempts. It then ran the same program four times,
looking for a line starting with `120` in the tool message's JSON text.
It needed to decode that string before splitting `stdout` into lines.
The turn ended without an answer. Its peak was under 17,000 tokens in
a 32,768-token window. The nine model requests together used 145,622
input tokens. This was the most expensive priced turn in the new trials.

## A smaller window

The same Gemma 4 build used a 20,480-token window. We replayed only
the 13 long questions at 180 and 290 rows per sensor table with thinking
on and off. Full is the [vLLM 0.35.0 reference](history-mode-experiments.md#gemma-4-on-vllm-0350).
Auto used the normal 70% trigger.

| Rows | Thinking | Full correct | Auto correct | Median peak, Full | Median peak, Auto |
| ---: | --- | ---: | ---: | ---: | ---: |
| 180 | On | 13/13 | 13/13 | 14,940 | 10,357 |
| 180 | Off | 13/13 | 13/13 | 14,826 | 10,242 |
| 290 | On | 0/13 | 13/13 | — | 15,854 |
| 290 | Off | 0/13 | 13/13 | — | 15,742 |

All 26 Full failures at 290 rows were first-request context rejections
without a token count. Auto shortened all 52 histories. Gemma never
looked up the file. The result shows the value of keeping small results
in the prompt. It says nothing about Gemma's ability to recover a
missing code from a large one.

## Tokens, time and cost

We used the [same comparison prices](history-mode-experiments.md#token-cost)
for every local model. Per million tokens, input costs $0.30, cached
input $0.006 and output $1.20 including reasoning. Dollar amounts below
are **per 1,000 correct answers**. We divided the cost of all priced
attempts, including failures, by the number of priced correct answers
and multiplied by 1,000. Cold prices treat all input as uncached.
Cached tokens still occupy context.

| History | Condition | Correct | Median peak | Median output | Median seconds | With cache | Cold |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Short | Full | 36/39 | 1,281 | 226 | 1.9 | $1.36 | $1.69 |
| Short | Old Placeholder | 33/39 | 2,448 | 278 | 2.3 | $2.08 | $2.67 |
| Short | New Placeholder | 34/39 | 2,592 | 327 | 2.6 | $2.01 | $2.55 |
| Short | Auto | 36/39 | 1,357 | 257 | 1.6 | $1.35 | $1.64 |
| Long | Full | 34/39 | 22,654 | 203 | 5.2 | $8.23 | $16.08 |
| Long | Old Placeholder | 32/39 | 1,948 | 250 | 3.0 | $3.33 | $5.68 |
| Long | New Placeholder | 33/39 | 2,325 | 322 | 3.2 | $2.82 | $4.78 |
| Long | Auto | 36/39 | 15,622 | 244 | 5.1 | $5.51 | $11.87 |

In these long chats the answer stayed visible. Auto saved about a third
against Full with measured caching. Fixed Placeholder was cheaper still.
In short chats Auto sent Full, so small differences reflect variation
between runs.

### Failures and context pressure

None of the 244 new trials hit a context rejection. Three turns failed
with `model_error`.

- **First request.** Qwen Off tried to repeat the search with Auto + Off.
  The follow-up offered no search tool.
- **Later rounds.** Both turns used all eight allowed Python and Bash
  calls. OmniChat withdrew the tools and round nine failed in each case.
  Qwen Off used all eight for the lookups above. Qwen Extra high spent
  six on unnecessary lookups during a new Placeholder calculation.
  Its final round lacked usage counts.

Four later Auto rounds and six archived Full rounds exceeded the input
ceiling (window minus requested output). None ended in `length`.
The biggest new jump came from Glimmer on a calculation. It started
at 8,903 prompt tokens, looked in the file three times and peaked at
28,807 tokens. One command alone requested the first 20,000 bytes
of `/chat.json`. It got the answer right.

The prices exclude turns with incomplete usage. That affects one long
Qwen Extra high calculation in each Placeholder run. The old reply
omitted the amount after a timeout. The new one failed. Both count
against accuracy. The 26 rejected Gemma prompts have no price either.

<details>
<summary>Measurements by profile and condition</summary>

Input, cached input and output are totals for priced attempts. Cached
input is part of input. Peak is the median of each turn's largest
prompt plus output in one round. Time is median wall time in seconds
over all attempts, including tools. A missing measurement stays unknown.

| Profile and condition | Priced | Input | Cached | Output | Peak | Seconds | Above / length | With cache | Cold |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen Extra high Full | 26 | 607,844 | 322,560 | 14,601 | 12,748 | 4.2 | 2/0 | 4.57 | 8.69 |
| Qwen Extra high Old Placeholder | 25 | 132,524 | 17,280 | 10,930 | 1,983 | 3.5 | 0/0 | 1.91 | 2.11 |
| Qwen Extra high Auto | 26 | 502,232 | 299,520 | 16,615 | 6,058 | 4.4 | 0/0 | 3.30 | 6.82 |
| Qwen Extra high New Placeholder | 25 | 152,052 | 23,040 | 19,920 | 2,494 | 4.9 | 0/0 | 2.85 | 3.16 |
| Qwen Off Full | 26 | 468,666 | 201,600 | 1,632 | 11,772 | 1.4 | 0/0 | 3.20 | 5.48 |
| Qwen Off Old Placeholder | 26 | 75,130 | 0 | 2,650 | 1,600 | 1.4 | 0/0 | 1.22 | 1.22 |
| Qwen Off Auto | 26 | 268,248 | 100,800 | 1,642 | 4,855 | 1.4 | 0/0 | 2.03 | 3.17 |
| Qwen Off New Placeholder | 26 | 115,142 | 17,280 | 2,705 | 1,616 | 1.3 | 0/0 | 1.49 | 1.72 |
| Glimmer Full | 26 | 739,729 | 423,936 | 35,979 | 14,976 | 7.2 | 4/0 | 6.69 | 12.62 |
| Glimmer Old Placeholder | 26 | 499,583 | 304,384 | 34,613 | 6,189 | 5.6 | 0/0 | 5.36 | 10.07 |
| Glimmer Auto | 26 | 632,541 | 414,464 | 36,362 | 7,758 | 7.8 | 3/0 | 5.31 | 11.11 |
| Glimmer New Placeholder | 26 | 352,709 | 241,408 | 26,082 | 3,659 | 3.4 | 0/0 | 2.88 | 5.96 |
| Gemma On 180 Full | 13 | 296,226 | 110,080 | 3,139 | 14,940 | 1.8 | 0/0 | 4.64 | 7.13 |
| Gemma On 180 Auto | 13 | 178,212 | 75,392 | 3,414 | 10,357 | 1.2 | 0/0 | 2.72 | 4.43 |
| Gemma On 290 Full | 0 | — | — | — | — | <0.1 | 0/0 | — | — |
| Gemma On 290 Auto | 13 | 252,003 | 94,848 | 2,732 | 15,854 | 1.4 | 0/0 | 3.92 | 6.07 |
| Gemma Off 180 Full | 13 | 294,599 | 110,336 | 848 | 14,826 | 1.5 | 0/0 | 4.38 | 6.88 |
| Gemma Off 180 Auto | 13 | 165,590 | 64,768 | 836 | 10,242 | 0.8 | 0/0 | 2.43 | 3.90 |
| Gemma Off 290 Full | 0 | — | — | — | — | <0.1 | 0/0 | — | — |
| Gemma Off 290 Auto | 13 | 250,840 | 94,848 | 840 | 15,742 | 1.1 | 0/0 | 3.72 | 5.87 |
| Four extra cases, Auto + On | 12 | 677,283 | 431,040 | 7,910 | 17,146 | 7.0 | 1/0 | 7.81 | 19.33 |
| Four extra cases, Auto + Off | 12 | 266,012 | 80,256 | 5,795 | 15,652 | 5.9 | 0/0 | 10.53 | 14.46 |
| Four extra cases, Full + Off | 12 | 283,053 | 4,096 | 4,470 | 23,775 | 4.5 | 0/0 | 8.10 | 8.21 |

</details>

## How to repeat the comparison

We ran **244 new local trials** and used 208 archived references.
Each trial started with a fresh copy of the same synthetic chat, a fixed
clock and temporary files. Python and Bash ran through Sandbox Pool.
The prior search used the real search handler with four synthetic hits
on a mock HTTP transport. The follow-up offered only Python and Bash.
No user data, live search or remote model was involved.

- OmniChat `14f66e2`, LLM Pool `322baf7` with local model settings,
  Sandbox Pool `d58194c`, runsc `release-20261130.0`.
- We compared model paths, serving binaries, window sizes, KV settings,
  recommended sampling parameters and output allowances against the
  archived profiles. They matched. Qwen 3.8 and Gemma 4 used vLLM
  0.35.0. Glimmer 1.5 used `9d233f178`. The output caps were 8,192
  for both Extra high profiles, 4,096 for Qwen Off and Gemma On, and
  1,024 for Gemma Off.
- The archived fixtures have SHA-256 prefixes `d334da47571b` (290 rows)
  and `99adbf4da4e7` (180). Tool definitions matched `cee5fbe2be5e`.
  The first instructions without file access matched Full. With access,
  the new instruction hashes start with `929973e73` for Qwen and
  `58a68afb1` for Glimmer and Gemma.
- In the 26-question replay Auto ran first for code questions and
  second for calculations. Sampling varies and replay can warm the
  cache. Compare both prices.

The December 26 archive and its `large.json` contain `run_python` calls.
Use the [two-tool runner at `bca7799`](https://github.com/Bobcat/omni-chat/blob/bca77992c6673651ffc43cf877e0a0f94cb251bf/tests/evals/eval_compaction.py)
with the matching two-tool sandbox to replay the commands below.
For a new Bash-only experiment, generate a fresh archive with the
[current history runner](../tests/evals/eval_history_modes.py) and start
the [compaction runner](../tests/evals/eval_compaction.py) in a new output directory.

Run one profile at a time with that model already loaded. Reuse the same output directory
across profiles. It holds the two new recorded results in `large.json`
and a JSON Lines file per profile. A fresh directory draws new codes.
The runner skips completed trial IDs, including failed attempts.

```bash
archive=work/history-modes-20261226
out=work/compaction-replay
PYTHONPATH=. .venv/bin/python -B tests/evals/eval_compaction.py "$archive" "$out" glimmer
```

Repeat with `gemma`, `gemmaOff`, `off` and `high`. For offline
[scoring](../tests/evals/score_compaction.py), run the command below.
Review wrong and ambiguous replies and sample automatic passes.
Record corrections in `review.json` in the output directory, keyed by
`profile/trial-id`, then rerun the scorer. Keep human decisions
specific to the run that produced the answer. We reviewed all errors,
ambiguous answers and a sample of 20 passes per profile. Four Glimmer
answers needed a correction from `correct` to `rule`. They were
`BL-02-290-placeholder-on`, `BS-02-290-auto-on`, `BS-04-290-auto-on`
and `BL-05-290-auto-on`.

```bash
.venv/bin/python -B tests/evals/score_compaction.py "$archive" "$out" > "$out/scores.csv"
```
