# Estimating the next prompt

[Automatic history compaction](automatic-history-compaction.md) · Phase 0 · 26 December 2026

**Use the previous prompt measurement when the model and history still
match.** In 114 offline follow-ups on four held-out templates, the median
absolute error fell from 1,172.5 tokens to **17**. The estimate put all
114 on the right side of the compaction trigger. These are template
renders. The archive lacks consecutive measured user turns.

**After a model switch or with no usable measurement**, count digits
and punctuation separately. This caught all 26 recorded Gemma requests
that exceeded the window. Counting one token per three bytes caught none.
The fallback still missed 26 crossings of the softer 70% trigger.

No live model calls, user chats or production changes were involved.

## Decision for phase 1

1. Start with the previous comparable round's prompt and output counts.
   Subtract reasoning that leaves the context at the turn boundary.
   Include the new question and changes to the instructions, tools,
   transient messages and projected history. Save one estimated header
   count per round, including instructions, tools, clock and upload
   notice. Apply its change next time, assuming zero change for records
   without it. Cached input occupies space.
2. Prefer positive reasoning counts. If only the original byte count
   is available, divide by four, round up and cap at the measured
   output for that round when available. This also
   covers a reported zero with nonempty reasoning. Use the original
   size even when the saved excerpt was shortened.
3. For an old batch measured between two comparable model calls, use
   `prompt[k+1] − prompt[k] − output[k]` once for the whole batch.
   Subtract the estimated cost of retained small results, labels and any
   new file instructions to get the saving. Ignore unusable differences.
4. Use the fallback for unmeasured content. Re-estimate from the original
   messages after a model switch. Keep 70% and 40% as the default trigger
   and target. Keep the one retry for a context rejection. An estimate
   cannot guarantee that a request fits.

### Fallback

For a message body of `B` UTF-8 bytes, count `U` units using the left-to-right
matches below. Each digit counts once. Adjacent punctuation, symbols
and line breaks count in pairs, with a final singleton if needed.

```python
units = len(re.findall(r"\d|[^\w \t]{1,2}", text))
tokens = (len(text.encode("utf-8")) + 4 * units + 4) // 5
```

The formula above defines the rule. Add four per match to the full
byte count, divide by five and round up. Count raw content once.

The original replay below used bytes ÷ 3 for headers and message
envelopes, including arguments. In a follow-up we used the same
fallback for those fields as for content. The recorded median error
fell from 203 to 156.5 and p95 rose from 663 to 763. The validation
median fell from 1,257.5 to 1,225. Miss and early counts stayed the
same. Use the single formula in phase 1.

This is a common rule for all models. It can overcount decimal tables
and undercount identifiers. In production, avoid building a list of
matches for the whole conversation. Apply the rule per message only
where counts are missing.

## Recorded first prompts

We replayed the [26 history cases](history-mode-experiments.md#same-104-trials-across-models)
on nine profiles, using [Gemma's 0.35.0 retest](history-mode-experiments.md#history-benchmark-after-the-upgrade).
Each case pairs **Full + Off** with the former **Placeholder + On**.
Both Gemma profiles add 13 long cases at a second table size. Of 260
pairs, 234 have both prompt counts. The other 26 Full requests failed
before a prompt count was available.

We reconstructed the questions, history, clock, tool definitions and
instructions from the original synthetic fixtures and captured requests.
We checked the fixture and header hashes and verified all 80 source
turns against OmniChat's Full and Placeholder projections. The estimates
use no token counts from the request being predicted.

A **miss** means the actual prompt crossed the trigger and the estimate
did not. **Early** means the estimate alone crossed it. The trigger is
the lower of 70% of the window and the window minus requested output.
Errors below are absolute token counts unless a sign is shown.

| Full + Off, 234 measured prompts | Median error | 95th percentile | Worst underestimate | Misses / 52 crossings | Early |
| --- | ---: | ---: | ---: | ---: | ---: |
| Bytes ÷ 3 | 4,650.5 | 14,252 | 14,277 | 52 | 0 |
| Fallback | 203 | 663 | 690 | 26 | 0 |

All 26 misses came from Inkling and the original Muse Glimmer. Their
long prompts had medians of 23,097 and 23,067 tokens. The median estimate for
both was 22,638, just below the 22,938 trigger. All 234 measured prompts
fit the output allowance. The fallback also put all 26 rejected Gemma
requests above the input ceiling. We cannot calculate their exact errors.

At the **60% test trigger** the fallback identified all 104 crossings
with no early decisions. These cases repeat the same sensor data shape.
They do not justify lowering the production trigger.

For the 117 measured long pairs, the median absolute error in the
estimated saving was **124 tokens**, with signed errors from −752 to
+124. The median measured Placeholder prompt across all 234 pairs was
1,313.5 tokens. That mode replaces even the small results. The new Auto
labels and selective rule have no live measurements yet.

## Synthetic follow-ups

Each local template formatted 40 conversations. Four earlier answers
range from 2,500 to 18,500 bytes each. Eight repeated text samples cover
Dutch prose, code, single digits, mixed text, multilingual Unicode,
decimal tables, identifiers and JSON. These are stress cases. Some
histories exceed the destination model's window, as can happen after
a switch.

We tried four rules on Qwen 3.8 and Glimmer 1.5 (80 prompts). We chose
the fallback for its low median error and few missed crossings. We then
kept it fixed for Qwen 4, Gemma 4, Inkling 2 Mini and the original Muse
Glimmer. The validation split holds out templates. It reuses the same
synthetic text samples.

| No previous measurement | Development median | Validation median | Validation p95 | Misses / 72 crossings | Early / 88 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Bytes ÷ 3 | 5,320 | 5,485.5 | 40,743 | 32 | 8 |
| Larger of bytes ÷ 3 and digit plus punctuation count | 2,974.5 | 2,867 | 11,625 | 6 | 14 |
| Fallback grouping digits in pairs | 1,231 | 1,539.5 | 14,399 | 7 | 4 |
| Fallback counting each digit | 1,147.5 | 1,257.5 | 11,532 | 4 | 9 |

The worst fallback errors were **−11,532** tokens for identifiers and
**+26,031** for a decimal table. Against the input ceiling alone, the
fallback missed 2 of 62 crossings and gave 10 early warnings.

For the model-switch check, keep only histories that fit the preceding
template and window in the validation command below. Estimate from the
messages alone for the destination model. Across these 82 switches,
the fallback missed 2 of 22 trigger crossings and gave 5 early warnings.
The switch check is a subset of the 160 cases.

### Using the previous round

We kept the 114 validation cases whose previous exchange fit the window.
The last turn has one or two parallel tool calls, including batches
with a small result. A fixed synthetic reasoning passage leaves the
prompt before the next question. Some requests withdraw the tool.

We counted the template output before and after each scripted assistant
message to simulate the previous output metrics. We counted reasoning
separately. Only then did we render the new request for scoring. This
isolates the arithmetic. Real providers can count output differently,
and the fixed reasoning sample cannot represent every language.

| Same 114 cases | Median error | 95th percentile | Signed range | Misses / 26 crossings | Early |
| --- | ---: | ---: | ---: | ---: | ---: |
| Fallback for the whole prompt | 1,172.5 | 7,508 | −4,681 to +20,079 | 4 | 9 |
| Prior measurement, leave reasoning in the estimate | 677 | 886 | +595 to +886 | 0 | 5 |
| Prior measurement, subtract reasoning bytes ÷ 3 | 283 | 365 | −365 to −74 | 0 | 0 |
| Prior measurement, subtract counted reasoning | 17 | 277 | −22 to +277 | 0 | 0 |

With unchanged tools the last method had a median error of 2 tokens
across 47 cases. With tools withdrawn it was 68 across 67 cases.
Against the input ceiling alone it caught all 16 crossings and gave
one early warning.

Within each template the history text cancels out of the follow-up
calculation. The 114 cases exercise only eight combinations of template
and tool availability. They check arithmetic. They cannot establish
the expected error in live chats. On Qwen 3.8 the signed errors were
−14 tokens with unchanged tools and +178 when withdrawn. On Glimmer
1.5 they were −1 and +446. Across all 176 eligible cases the median
absolute error was 17 and p95 was 446. These runs did not test tools
returning after a round without tools.

We also checked missing reasoning counts against 858 recorded turns
with complete counts. With bytes ÷ 3 the median absolute error was
50 tokens and p95 was 501. Capping each estimate at the round's output
reduced them to 36 and 242. Using bytes ÷ 4 with the cap reduced them
to 30 and 197. This is the phase 1 rule.

### Replacing a batch

We forced one batch into selective Placeholder to check the saving,
independently of the rule that protects recent turns. We kept results
up to 500 bytes and used direct addresses only when tools were offered.

Across 114 cases the predicted saving had a median absolute error of
**10 tokens** and a 95th percentile of 33. The shorter prompts had a
median of 10,483 tokens and a median prediction error of 14.5 tokens.

All 26 cases above the trigger still exceeded the 40% target after
shortening that batch. The remaining context was mostly earlier answer
text. Phase 1 can run out of tool results to shorten. The index in
phase 3 addresses that limit.

## Reproduce

Run [the offline benchmark](../tests/evals/bench_compaction.py) from
the repository root. The recorded replay needs the original local
synthetic archive. It is not part of the checkout.

```sh
python3 tests/evals/bench_compaction.py --archive work/history-modes-20261226
```

The synthetic suite runs independently. Use Python with
`transformers==5.10.2` and `tokenizers==0.22.2`. Point each argument
at a trusted local directory containing `tokenizer.json`,
`tokenizer_config.json` and `chat_template.jinja`. No model weights or
network access are needed. The last two numbers are the window and
requested output tokens.

```sh
python3 tests/evals/bench_compaction.py \
  --template "$MODELS/nvidia/Qwen3.8-27B-NVFP4" 32768 8192 \
  --template "$MODELS/meta-models/Muse-Glimmer-1.5-30B-NVFP4" 32768 8192

python3 tests/evals/bench_compaction.py \
  --template "$MODELS/RadixArk/Qwen4-35B-A3B-NVFP4/tokenizer-compat" 32768 8192 \
  --template "$MODELS/nvidia/Gemma-4-26B-A4B-NVFP4" 20480 4096 \
  --template "$MODELS/thinkingmachines/Inkling-2-Mini" 32768 8192 \
  --template "$MODELS/RedHatAI/Muse-Glimmer-30B-NVFP4" 32768 8192
```
