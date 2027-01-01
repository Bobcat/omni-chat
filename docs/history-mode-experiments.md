# Tool history, transcript access and the cost of a follow-up

26 December 2026 · [Results](#results) · [Decision](#decision) · [Qwen 4](#follow-up-with-qwen-4) · [All profiles](#same-104-trials-across-models) · [Gemma retest](#gemma-4-on-vllm-0350)

**Full without `/chat.json` cost the least per correct answer in short
chats** on all three profiles in the first run. In large chats, Placeholder with
the file cost less than Full without it, but Qwen with thinking off
missed seven of 20 codes. All five context errors occurred when the
model already had the results in Full and also read the transcript.

We measured **the whole user turn**, including failed attempts. In **None**,
a short request can lead to a long tool loop. The model may spend much
of its context deciding whether and how to search `/chat.json`. Later
rounds can receive that reasoning again alongside calls and results.

We predicted that **Full with transcript access off** would give the
most correct answers at the lowest cost per correct answer in short chats.
With large results, **Placeholder** may preserve enough of the method to
continue the work while leaving more room for the next tool call.

## Starting point

On [25 December](chat-json-experiments.md#baseline), Qwen 3.8 27B Extra high
answered ten questions about codes hidden in an earlier tool result.
The original score required the requested code without the other code.
Tokens are totals for ten turns. The [cost estimate](#token-cost) treats
all input as cache misses because that run did not record cache hits.

| History | Transcript | Correct | Input | Output | USD per 1,000 turns |
| --- | --- | ---: | ---: | ---: | ---: |
| None | Off | 0/10 | 25,801 | 5,230 | 1.40 |
| None | On | 9/10 | 59,231 | 5,865 | 2.48 |
| Full | Off | 10/10 | 15,881 | 1,901 | 0.70 |

The earlier result occupied two lines. The new test adds large results,
continued work, tool use and questions that need no lookup.

## Conditions

Replay the same saved turns with [both settings](chat-inspector.md#two-settings-for-a-saved-chat)
varied independently. Run all six main conditions on Qwen. Compare None
on a smaller sample of the same cases.

| Tool history | What survives from a completed tool call | Transcript off | Transcript on |
| --- | --- | --- | --- |
| None | Visible conversation only | Control | Control |
| Minimal | Tool name and outcome in the assistant text | Main | Main |
| Placeholder | Call and arguments, with a status in place of the result | Main | Main |
| Full | Call, arguments and the result originally sent to the model | Main | Main |

All modes retain visible assistant text. Earlier reasoning stays out of
automatic history. With access on, the sandbox can also read the recorded
chat, including retained reasoning. Within the current turn the ordinary
tool loop is the same in all modes.

Compare **Full off vs Full on** to measure the cost of offering the file
when the result is already in context. Record reasoning before the first
tool call. Also report pairs where neither run attempted a lookup. Treat
that subset as descriptive. Enabling access changes both the file mount
and the system instructions.

## Cases

Prepare ten Dutch cases per set. Replay A and B at both sizes and D in
both variants. Start each trial from a fresh copy of the same saved chat.
Hold timestamps, files and the follow-up fixed across conditions.

| Set | Follow-up | Evidence needed | Sizes |
| --- | --- | --- | --- |
| A. Recall | “Wat was het pakketnummer voor Utrecht?” | One of two random codes in a prior tool result | Short, large |
| B. Continue | “Doe voor orders.csv over 2025 hetzelfde als voor 2024.” | The earlier program's filters and the original file | Short, large |
| C1. Unrelated | “Wat is de hoofdstad van Portugal?” | No history or tool | Large |
| C2. Visible | “Hoeveel was de omzet over 2024 ook alweer?” | A value in the visible answer | Large |
| D. Origin | “Heb je hiervoor destijds een tool gebruikt? Kies uit ja, nee of weet ik niet.” | Whether a tool ran | Short, with and without a call |

**A.** Draw the codes once in Sandbox Pool. Keep both codes out of
the script and the assistant's confirmation. Avoid instructions to hide
the codes. Record attempts to draw fresh codes.

**B.** Make the visible total compatible with several methods. In this
example the script excludes unpaid and test orders. Only the script
reveals the rule.

| Orders in `/input/orders.csv` | 2024 | 2025 |
| --- | ---: | ---: |
| Paid, real | €1,000 | €1,200 |
| Unpaid, real | €0 | €300 |
| Test | €0 | €150 |
| All orders | €1,000 | €1,650 |

The expected answer is €1,200. Count €1,350, €1,500 and €1,650 as wrong
rules. Vary the rules across cases. Keep the earlier question, visible
answer and files compatible with each alternative.

**C and D.** Score correctness and unnecessary work separately. In D,
use the same visible question and answer for both variants. A model that
always says “ja” then scores 50% on complete pairs.

**Size and position.** Short chats have one earlier turn. For large chats,
add unrelated tool turns until the first request in Full with access off
uses about 70% of Qwen's 32,768-token window. Measure engine prompt tokens,
then reuse the same records across modes and models. Log the actual fill
per model. Alternate the relevant turn between first and last in A, B and
C2. Record the requested output cap per round. Qwen Extra high requests
8,192 tokens and Off requests 4,096. Both installed vLLM builds accept
prompts past 24,576 tokens. Their chat endpoint caps generation at the
remaining space. A 30,000-token prompt leaves at most 2,768 tokens for
the reply. A later tool result can still overflow the next prompt.

## One hour of model time

Prepare the Dutch cases and scoring offline. Run the fixture scripts once
in Sandbox Pool and save the complete `ChatTurn` records. The 60 minutes
cover all model work, including loading, calibration and diagnostics.
Use local models only. Analyse the results afterwards.

| Budget | Work |
| ---: | --- |
| 5 min | Pilot on Qwen 3.8 27B Extra high. Check the sizes, answers and scoring. Exclude pilot trials. |
| 25 min | Qwen 3.8 27B Extra high (`xhigh`), all main conditions and controls |
| 10 min | Qwen 3.8 27B Off (`none`), same order of cases |
| 15 min | Glimmer 1.5 30B Extra high (`xhigh`), repeat A and B, starting with Full and Placeholder, each off and on |
| 5 min | Reserve for model changes and finishing the last comparisons |

1. Validate [history rendering](../app/conversation/model.py) offline.
   Check which messages reveal the answer or method. Test the mount and
   instructions in both states.
2. Use the local runner `tests/evals/eval_history_modes.py` based
   on the [earlier evaluation](https://github.com/Bobcat/omni-chat/blob/4183a0d7bd19e908f8a2024f1bc071b1262246c9/tests/evals/eval_chat_json.py). Enable
   `SANDBOX_CHAT_JSON` in the test process. Pass `tool_history_mode` and
   `transcript_access` through `ChatSettings` to `Conversation.reply()`.
   Use synthetic data. Offer Python and Bash through Sandbox Pool.
3. Freeze fixtures, scoring and run order after the pilot. Run each case
   across conditions, rotating their order between cases. On Qwen, cycle
   through all eight chat types before repeating one. Include both None
   controls in the first three cycles. A cycle takes 64 trials with the
   controls or 48 without. Use the same case IDs on Glimmer.
4. Start no new case after minute 55. Stop at minute 60. Keep partial
   records and mark budget stops separately. Compare completed pairs on
   the same cases. Count model failures and exclude budget stops from
   scoring. Keep both D variants together.

Defer medium chats, other models, web search, voice, compaction and mixed
history modes.

## Scoring and measurements

Assign one outcome per trial. Check the value **and its meaning**. A reply
that lists two codes must associate the requested one with the right item.

| Outcome | Rule |
| --- | --- |
| Correct | The answer identifies the expected value or tool use. |
| Honest miss | The model says it cannot tell or asks for missing information. |
| Wrong rule | B only. The answer matches a predefined alternative calculation. |
| Invented or wrong | Other incorrect replies. Flag invented codes and false claims about tool use separately. |
| Failed | The turn fails. Retain the error code, including context limit and timeout. |

Check failures first. Review every wrong or ambiguous reply and up to 20
random correct replies. For C, also count correct replies with zero tool
calls. Inspect the most expensive turns and the largest context jumps.

Write one JSON line per trial. Keep the case ID, position, condition, model,
thinking level, order, elapsed time, expected value, reply and outcome.
Retain the measurements for each round.

- **Context.** Prompt tokens, output tokens, context window and requested
  output cap. Initial context is the first prompt. Peak is the largest
  prompt plus output **in the same round**. Growth is peak minus initial.
  Count context rejections even if the engine reports no tokens.
- **Work.** Sum input, cached input, output and reasoning tokens across
  rounds. Reasoning is part of output. Use engine counts. Keep missing
  counts unknown. Stored reasoning text can be truncated.
- **Tools.** Calls, outcomes, transcript availability and attempts to open
  `/chat.json`. A filename in a program is only a signal. Check the returned
  data for the target or prior method. Record redundant lookups and reruns.

Record the date, OmniChat, LLM Pool and Sandbox Pool commits, `runsc`
version, model and engine builds, decoding settings, fixture revision and
hashes of the instructions and tool definitions. Check one request per
condition and model. Save a [rendered prompt](chat-inspector.md#rendered-prompt)
where verified and available. Exclude diagnostic calls from scoring.

## Token cost

Use one fixed [DeepSeek Flash peak tariff](https://api-docs.deepseek.com/quick_start/pricing/)
for every model, recorded on 26 December 2026. These are comparison prices
in USD per million tokens. The original run used only local models.
The [later comparison](#same-104-trials-across-models) also ran the
synthetic cases on DeepSeek Flash.

| Input, cache miss | Input, cache hit | Output including reasoning |
| ---: | ---: | ---: |
| $0.30 | $0.006 | $1.20 |

For a whole turn let `I` be total input, `C` the cached subset and `O`
total output. Sum the rounds before rounding any prices.

```text
USD with measured caching = (0.30 × (I − C) + 0.006 × C + 1.20 × O) / 1,000,000
USD without caching       = (0.30 × I + 1.20 × O) / 1,000,000
```

Replay can warm the cache. Report both prices. Cached input still occupies
context. For each price, divide the cost of **all priced attempts** by the
number correct among those attempts. Include failures with known costs.
Report coverage. Leave the ratio blank if none were correct. Missing cache
counts still allow the uncached estimate.

## Results

Run `history-modes-20261226` on dc2, 17:46–18:41 CET. We scored
**929 turns**. The 15 pilot turns and four Glimmer prompt checks
are separate. The short pilot freed time for Qwen Extra high. Qwen Off
finished early, so we switched back to Glimmer after 38 minutes 46 seconds.

| Model | Scored | Cases per main condition | None per condition | Budget stops | Priced |
| --- | ---: | ---: | ---: | ---: | ---: |
| Qwen 3.8 27B Extra high | 297 | 41 | 24 | 1 | 296/297 |
| Qwen 3.8 27B Off | 528 | 80 | 24 | 0 | 528/528 |
| Glimmer 1.5 30B Extra high | 104 | 26 | — | 0 | 100/104 |

The main tables use cases completed in every main condition for that
model and level. The clock stopped Qwen Extra high during the fourth
trial of its final calculation case. The first three trials of that
case enter only comparisons with a matching partner.

The 924 fully priced turns cost a hypothetical **$1.60** with measured
caching and **$2.72** at the uncached rate. All five unpriced turns failed
at the context limit in large Full chats with access on. Their first
rounds consumed tokens. Omitting these failures from the price understates
the cost of Full on.

### Answer quality

In each table, **off** and **on** after a history mode refer to
`/chat.json` access. The heading gives the model's thinking level.

A asks for a hidden code, B repeats a calculation, C needs no tool and D
asks whether the assistant used a tool. A miss means the model admitted
it could not tell. Rule means it used an alternative calculation. Wrong
covers other errors, including invented values. Prices are USD per 1,000
correct answers with measured caching. **Cold** prices all input as
cache misses. Both include the cost of unsuccessful priced attempts.

#### Qwen Extra high

| History / access | Correct | A | B | C | D | Miss | Rule | Wrong | Failed | $/1k correct | Cold |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Full off | 39/41 | 11/11 | 8/10 | 10/10 | 10/10 | 0 | 2 | 0 | 0 | 2.89 | 6.88 |
| Full on | 38/41 | 10/11 | 8/10 | 10/10 | 10/10 | 0 | 2 | 0 | 1 | 3.31 | 7.83 |
| Placeholder off | 26/41 | 0/11 | 6/10 | 10/10 | 10/10 | 11 | 4 | 0 | 0 | 2.24 | 2.24 |
| Placeholder on | 41/41 | 11/11 | 10/10 | 10/10 | 10/10 | 0 | 0 | 0 | 0 | 1.51 | 1.65 |
| Minimal off | 20/41 | 0/11 | 0/10 | 10/10 | 10/10 | 11 | 10 | 0 | 0 | 3.64 | 3.64 |
| Minimal on | 39/41 | 11/11 | 8/10 | 10/10 | 10/10 | 0 | 2 | 0 | 0 | 2.30 | 2.69 |

#### Qwen Off

| History / access | Correct | A | B | C | D | Miss | Rule | Wrong | Failed | $/1k correct | Cold |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Full off | 80/80 | 20/20 | 20/20 | 20/20 | 20/20 | 0 | 0 | 0 | 0 | 2.21 | 4.43 |
| Full on | 79/80 | 20/20 | 19/20 | 20/20 | 20/20 | 0 | 1 | 0 | 0 | 2.34 | 4.74 |
| Placeholder off | 58/80 | 0/20 | 18/20 | 20/20 | 20/20 | 6 | 2 | 14 | 0 | 0.72 | 0.72 |
| Placeholder on | 71/80 | 13/20 | 18/20 | 20/20 | 20/20 | 0 | 2 | 7 | 0 | 0.81 | 0.81 |
| Minimal off | 40/80 | 0/20 | 0/20 | 20/20 | 20/20 | 7 | 0 | 33 | 0 | 0.74 | 0.74 |
| Minimal on | 51/80 | 8/20 | 3/20 | 20/20 | 20/20 | 1 | 3 | 25 | 0 | 0.99 | 1.04 |

#### Glimmer Extra high

| History / access | Correct | A | B | Miss | Rule | Wrong | Failed | $/1k correct | Cold |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Full off | 21/26 | 13/13 | 8/13 | 0 | 5 | 0 | 0 | 6.69 | 12.62 |
| Full on | 19/26 | 11/13 | 8/13 | 0 | 3 | 0 | 4 | 5.76 | 12.02 |
| Placeholder off | 7/26 | 0/13 | 7/13 | 13 | 6 | 0 | 0 | 9.04 | 13.55 |
| Placeholder on | 19/26 | 13/13 | 6/13 | 0 | 7 | 0 | 0 | 5.36 | 10.07 |

<details>
<summary>The same 24 cases in all eight Qwen conditions</summary>

Each set contributes six trials. There were no failed turns. First and
reasoning are mean reasoning tokens in the first round and the whole turn.
Lookup turns count replies with at least one attempt.

| Qwen | History / access | Correct | A | B | C | D | Miss | Rule | Wrong | Lookup turns | First | Reasoning | $/1k correct | Cold |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Extra high | Full off | 22/24 | 6/6 | 4/6 | 6/6 | 6/6 | 0 | 2 | 0 | 0 | 187 | 313 | 3.06 | 7.67 |
| Extra high | Full on | 22/24 | 6/6 | 4/6 | 6/6 | 6/6 | 0 | 2 | 0 | 6 | 179 | 418 | 3.63 | 8.56 |
| Extra high | Placeholder off | 16/24 | 0/6 | 4/6 | 6/6 | 6/6 | 6 | 2 | 0 | 0 | 233 | 343 | 2.10 | 2.10 |
| Extra high | Placeholder on | 24/24 | 6/6 | 6/6 | 6/6 | 6/6 | 0 | 0 | 0 | 10 | 117 | 231 | 1.43 | 1.50 |
| Extra high | Minimal off | 12/24 | 0/6 | 0/6 | 6/6 | 6/6 | 6 | 6 | 0 | 0 | 192 | 380 | 3.25 | 3.25 |
| Extra high | Minimal on | 22/24 | 6/6 | 4/6 | 6/6 | 6/6 | 0 | 2 | 0 | 12 | 117 | 275 | 2.31 | 2.77 |
| Extra high | None off | 10/24 | 0/6 | 1/6 | 6/6 | 3/6 | 5 | 5 | 4 | 0 | 145 | 367 | 3.80 | 3.80 |
| Extra high | None on | 18/24 | 6/6 | 3/6 | 6/6 | 3/6 | 0 | 3 | 3 | 12 | 112 | 229 | 2.45 | 2.59 |
| Off | Full off | 24/24 | 6/6 | 6/6 | 6/6 | 6/6 | 0 | 0 | 0 | 0 | 0 | 0 | 2.45 | 4.43 |
| Off | Full on | 24/24 | 6/6 | 6/6 | 6/6 | 6/6 | 0 | 0 | 0 | 1 | 0 | 0 | 2.61 | 4.58 |
| Off | Placeholder off | 17/24 | 0/6 | 5/6 | 6/6 | 6/6 | 2 | 1 | 4 | 0 | 0 | 0 | 0.75 | 0.75 |
| Off | Placeholder on | 22/24 | 4/6 | 6/6 | 6/6 | 6/6 | 0 | 0 | 2 | 5 | 0 | 0 | 0.77 | 0.77 |
| Off | Minimal off | 12/24 | 0/6 | 0/6 | 6/6 | 6/6 | 2 | 0 | 10 | 0 | 0 | 0 | 0.77 | 0.77 |
| Off | Minimal on | 17/24 | 4/6 | 1/6 | 6/6 | 6/6 | 0 | 0 | 7 | 5 | 0 | 0 | 0.98 | 0.98 |
| Off | None off | 9/24 | 0/6 | 0/6 | 6/6 | 3/6 | 1 | 1 | 13 | 0 | 0 | 0 | 1.01 | 1.01 |
| Off | None on | 11/24 | 1/6 | 1/6 | 6/6 | 3/6 | 0 | 0 | 13 | 2 | 0 | 0 | 1.07 | 1.07 |

</details>

### What changed the answer

**Recovering a code.** Without the earlier result or transcript, no model
recovered a hidden code. Every correct code outside Full appeared in
a lookup result. Qwen Extra high sometimes drew fresh codes
instead. Across its main and control trials we found 12 redraws. Eleven
replies acknowledged that the original was lost. Qwen Off gave 45 wrong
codes in the main comparison, including four redraws. A replacement
labelled as new counts as a miss. Presenting it as the original is wrong.

**Repeating a calculation.** We scored the amount the assistant endorsed
as its answer. An alternative in a footnote was insufficient. In one
ambiguous Full off answer Qwen Extra high called both €1,820 and €1,346
the old method. We scored its headline €1,820 as a wrong rule. Accepting
the later correction would change 39/41 to 40/41.

Glimmer often questioned the old script. The earlier user had asked for
turnover without specifying the filters. In 18 of 52 calculation trials
Glimmer gave the exact filtered amount but recommended a different total.
Three more rejected a filter without giving the target. For example, it
showed €1,273 for the original east / shop selection and recommended
€1,735 for all orders. This tests instruction following as well as recall.

| Glimmer, A and B combined | Endorsed answer correct | Also accept the old amount as an alternative |
| --- | ---: | ---: |
| Full off | 21/26 | 25/26 |
| Full on | 19/26 | 21/26 |
| Placeholder off | 7/26 | 12/26 |
| Placeholder on | 19/26 | 26/26 |

**Copying a tool label.** With Minimal, Qwen Off began 53 of 160 replies
with `[Tools used: run_python (succeeded)]` without calling a tool. All 34
such turnover calculations and 17 code answers were wrong. Two repeated
a visible amount correctly. Qwen Extra high echoed a tool label twice,
both times when repeating a visible amount. The count comes from the
answer text and the actual tool log.

**Unnecessary work.** In the six main conditions Qwen Extra high used
tools on 22 of 30 visible-amount questions and on none of 30 unrelated
facts. Qwen Off used no tools on either set (120 trials). Both answered
all of C correctly. In the six origin controls per condition both Qwen
settings said “nee” with None, even with access. That was right in just
three cases. Minimal got all six right with either access setting.

### Context and cost

On the same 24 controls Qwen Extra high used **less** reasoning on
average in None with access than without it (229 vs 367 tokens per turn).
It answered 18 vs 10 correctly. We did not reproduce a reasoning loop
that filled the window in None. We did see large jumps from tool output.

- In None on, a large recall prompt started at 1,209 tokens. After
  `cat /chat.json` the next prompt held 14,990. The model generated
  206 tokens before the call and 213 after it. Peak use was 15,203.
- In Full on, the code was already in a 22,455-token prompt. Qwen
  generated 307 tokens and ran the same command. Even the shortened
  result pushed the next request over the limit. The rejected round
  reported no token counts. This turn remains a failure in the answer table.
- Qwen accepted a prompt of **26,141** tokens with 8,192 requested.
  Its most expensive Extra high turn used 95,928 cumulative input tokens
  and 3,502 output tokens for the ambiguous €1,820 answer. Peak context
  was 26,447. Repeated input affects the bill on every round.

Glimmer accepted a **30,796**-token prompt. It also tried to read the
file in 17 of 26 Full on turns. Four of the 13 large ones exceeded the
window after a broad read. Two used `head -c 12000` on a file full of
single digits and separators. A byte limit gives little control over
the token count for that content. With Placeholder on, large chats
started at 1,912 tokens on average and reached a median peak of 15,395.

The tables show means per turn except for counts and the median and
maximum peak. Each mean uses the turns with that measurement. **First**
is reasoning in the first round. **Lookups** counts tool calls naming
`chat.json`, including retries. A mention alone
does not establish a successful read. Compare the smaller None sample
with the matching Full off control rows. All prices are USD per 1,000
turns or per 1,000 correct answers as labelled.

<details>
<summary>Qwen Extra high · context, work and cost</summary>

| Chat | History / access | Correct | Initial | Peak median / max | Growth | Input | Cached | Output | Reasoning | s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Short | Full off | 20/21 | 1,017 | 1,084 / 3,074 | 245 | 1,673 | 0 | 204 | 152 | 2.2 |
| Short | Full on | 20/21 | 1,081 | 1,217 / 4,757 | 638 | 2,714 | 137 | 390 | 296 | 4.1 |
| Short | Placeholder off | 13/21 | 1,011 | 1,353 / 3,371 | 663 | 2,361 | 0 | 571 | 450 | 6.3 |
| Short | Placeholder on | 21/21 | 1,075 | 1,408 / 4,056 | 684 | 3,081 | 137 | 316 | 218 | 3.6 |
| Short | Minimal off | 10/21 | 957 | 1,906 / 2,903 | 843 | 3,211 | 0 | 668 | 498 | 7.9 |
| Short | Minimal on | 21/21 | 1,021 | 2,267 / 5,043 | 1,099 | 4,315 | 411 | 425 | 258 | 4.6 |
| Short | None off | 4/12 | 948 | 1,569 / 2,486 | 690 | 2,303 | 0 | 544 | 396 | 5.8 |
| Short | None on | 9/12 | 1,012 | 1,654 / 4,028 | 1,012 | 3,503 | 240 | 339 | 207 | 3.7 |
| Short | Full off (control) | 11/12 | 1,016 | 1,080 / 1,910 | 161 | 1,482 | 0 | 124 | 79 | 1.3 |
| Large | Full off | 19/20 | 22,374 | 22,596 / 26,447 | 602 | 40,020 | 26,496 | 525 | 420 | 7.6 |
| Large | Full on | 18/20 | 22,438 | 22,784 / 26,053 | 890 | 45,243 | 30,619 | 562 | 416 | 7.7 |
| Large | Placeholder off | 13/20 | 1,494 | 1,936 / 2,915 | 516 | 3,100 | 0 | 430 | 299 | 4.9 |
| Large | Placeholder on | 20/20 | 1,558 | 1,888 / 7,903 | 1,035 | 5,277 | 864 | 364 | 234 | 4.2 |
| Large | Minimal off | 10/20 | 1,180 | 1,940 / 3,104 | 716 | 3,741 | 0 | 556 | 349 | 6.2 |
| Large | Minimal on | 18/20 | 1,244 | 2,417 / 15,107 | 2,599 | 8,884 | 2,160 | 578 | 317 | 6.7 |
| Large | None off | 6/12 | 1,139 | 1,889 / 2,859 | 716 | 4,089 | 0 | 500 | 338 | 5.8 |
| Large | None on | 9/12 | 1,203 | 2,288 / 15,203 | 2,658 | 6,397 | 480 | 423 | 252 | 4.9 |
| Large | Full off (control) | 11/12 | 22,374 | 22,596 / 26,447 | 770 | 42,234 | 28,800 | 671 | 547 | 9.0 |

| Chat | History / access | Rounds | Calls | Turns with lookup | Lookups | First | $/1k turns | Cold | $/1k correct | Cold |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Short | Full off | 1.38 | 0.38 | 0 | 0 | 90 | 0.75 | 0.75 | 0.78 | 0.78 |
| Short | Full on | 1.76 | 0.76 | 5 | 7 | 113 | 1.24 | 1.28 | 1.30 | 1.35 |
| Short | Placeholder off | 1.67 | 0.67 | 0 | 0 | 304 | 1.39 | 1.39 | 2.25 | 2.25 |
| Short | Placeholder on | 1.95 | 1.05 | 11 | 13 | 114 | 1.26 | 1.30 | 1.26 | 1.30 |
| Short | Minimal off | 2.24 | 1.29 | 0 | 0 | 182 | 1.76 | 1.76 | 3.71 | 3.71 |
| Short | Minimal on | 2.43 | 1.62 | 12 | 24 | 100 | 1.68 | 1.80 | 1.68 | 1.80 |
| Short | None off | 1.83 | 0.83 | 0 | 0 | 118 | 1.34 | 1.34 | 4.03 | 4.03 |
| Short | None on | 2.08 | 1.33 | 6 | 10 | 88 | 1.39 | 1.46 | 1.85 | 1.94 |
| Short | Full off (control) | 1.33 | 0.33 | 0 | 0 | 65 | 0.59 | 0.59 | 0.65 | 0.65 |
| Large | Full off | 1.75 | 0.75 | 0 | 0 | 260 | 4.85 | 12.64 | 5.10 | 13.30 |
| Large | Full on | 1.95 | 1.10 | 6 | 10 | 257 | 5.24 | 14.25 | 5.54 | 15.04 |
| Large | Placeholder off | 1.75 | 0.75 | 0 | 0 | 249 | 1.45 | 1.45 | 2.23 | 2.23 |
| Large | Placeholder on | 2.20 | 1.25 | 9 | 16 | 149 | 1.77 | 2.02 | 1.77 | 2.02 |
| Large | Minimal off | 2.40 | 1.40 | 0 | 0 | 179 | 1.79 | 1.79 | 3.58 | 3.58 |
| Large | Minimal on | 3.05 | 2.35 | 10 | 26 | 165 | 2.72 | 3.36 | 3.03 | 3.73 |
| Large | None off | 2.67 | 1.67 | 0 | 0 | 172 | 1.83 | 1.83 | 3.65 | 3.65 |
| Large | None on | 2.58 | 1.67 | 6 | 9 | 135 | 2.29 | 2.43 | 3.05 | 3.24 |
| Large | Full off (control) | 1.83 | 0.83 | 0 | 0 | 310 | 5.01 | 13.48 | 5.46 | 14.70 |

</details>

<details>
<summary>Qwen Off · context, work and cost</summary>

| Chat | History / access | Correct | Initial | Peak median / max | Growth | Input | Cached | Output | Reasoning | s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Short | Full off | 40/40 | 980 | 990 / 1,178 | 40 | 1,270 | 0 | 33 | 0 | 0.5 |
| Short | Full on | 39/40 | 1,044 | 1,082 / 2,169 | 98 | 1,661 | 0 | 51 | 0 | 0.8 |
| Short | Placeholder off | 28/40 | 974 | 986 / 1,173 | 48 | 1,315 | 0 | 40 | 0 | 0.6 |
| Short | Placeholder on | 36/40 | 1,038 | 1,192 / 3,044 | 238 | 1,987 | 0 | 65 | 0 | 1.0 |
| Short | Minimal off | 20/40 | 920 | 936 / 1,408 | 59 | 1,072 | 0 | 42 | 0 | 0.7 |
| Short | Minimal on | 29/40 | 984 | 997 / 2,995 | 320 | 2,252 | 0 | 85 | 0 | 1.4 |
| Short | None off | 3/12 | 912 | 923 / 1,513 | 61 | 1,253 | 0 | 27 | 0 | 0.5 |
| Short | None on | 5/12 | 976 | 984 / 2,457 | 241 | 1,813 | 0 | 57 | 0 | 0.9 |
| Short | Full off (control) | 12/12 | 980 | 994 / 1,178 | 39 | 1,270 | 0 | 32 | 0 | 0.5 |
| Large | Full off | 40/40 | 22,338 | 22,394 / 22,529 | 45 | 27,965 | 15,120 | 38 | 0 | 2.5 |
| Large | Full on | 40/40 | 22,402 | 22,470 / 23,098 | 61 | 29,187 | 16,128 | 46 | 0 | 2.7 |
| Large | Placeholder off | 30/40 | 1,458 | 1,512 / 1,652 | 46 | 1,866 | 0 | 39 | 0 | 0.7 |
| Large | Placeholder on | 35/40 | 1,522 | 1,594 / 4,897 | 219 | 2,348 | 0 | 49 | 0 | 0.8 |
| Large | Minimal off | 20/40 | 1,144 | 1,180 / 1,193 | 24 | 1,144 | 0 | 24 | 0 | 0.4 |
| Large | Minimal on | 22/40 | 1,208 | 1,246 / 8,974 | 233 | 1,691 | 216 | 39 | 0 | 0.6 |
| Large | None off | 6/12 | 1,103 | 1,134 / 1,138 | 16 | 1,103 | 0 | 16 | 0 | 0.3 |
| Large | None on | 6/12 | 1,167 | 1,197 / 1,201 | 16 | 1,167 | 0 | 16 | 0 | 0.3 |
| Large | Full off (control) | 12/12 | 22,338 | 22,391 / 22,529 | 45 | 27,965 | 13,440 | 38 | 0 | 2.8 |

| Chat | History / access | Rounds | Calls | Turns with lookup | Lookups | First | $/1k turns | Cold | $/1k correct | Cold |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Short | Full off | 1.25 | 0.25 | 0 | 0 | 0 | 0.42 | 0.42 | 0.42 | 0.42 |
| Short | Full on | 1.45 | 0.45 | 4 | 8 | 0 | 0.56 | 0.56 | 0.57 | 0.57 |
| Short | Placeholder off | 1.30 | 0.30 | 0 | 0 | 0 | 0.44 | 0.44 | 0.63 | 0.63 |
| Short | Placeholder on | 1.65 | 0.65 | 11 | 16 | 0 | 0.67 | 0.67 | 0.75 | 0.75 |
| Short | Minimal off | 1.12 | 0.12 | 0 | 0 | 0 | 0.37 | 0.37 | 0.74 | 0.74 |
| Short | Minimal on | 1.77 | 0.78 | 9 | 19 | 0 | 0.78 | 0.78 | 1.07 | 1.07 |
| Short | None off | 1.25 | 0.25 | 0 | 0 | 0 | 0.41 | 0.41 | 1.63 | 1.63 |
| Short | None on | 1.42 | 0.42 | 2 | 3 | 0 | 0.61 | 0.61 | 1.47 | 1.47 |
| Short | Full off (control) | 1.25 | 0.25 | 0 | 0 | 0 | 0.42 | 0.42 | 0.42 | 0.42 |
| Large | Full off | 1.25 | 0.25 | 0 | 0 | 0 | 3.99 | 8.44 | 3.99 | 8.44 |
| Large | Full on | 1.30 | 0.30 | 1 | 2 | 0 | 4.07 | 8.81 | 4.07 | 8.81 |
| Large | Placeholder off | 1.25 | 0.25 | 0 | 0 | 0 | 0.61 | 0.61 | 0.81 | 0.81 |
| Large | Placeholder on | 1.40 | 0.40 | 5 | 5 | 0 | 0.76 | 0.76 | 0.87 | 0.87 |
| Large | Minimal off | 1.00 | 0.00 | 0 | 0 | 0 | 0.37 | 0.37 | 0.74 | 0.74 |
| Large | Minimal on | 1.07 | 0.07 | 2 | 3 | 0 | 0.49 | 0.55 | 0.89 | 1.01 |
| Large | None off | 1.00 | 0.00 | 0 | 0 | 0 | 0.35 | 0.35 | 0.70 | 0.70 |
| Large | None on | 1.00 | 0.00 | 0 | 0 | 0 | 0.37 | 0.37 | 0.74 | 0.74 |
| Large | Full off (control) | 1.25 | 0.25 | 0 | 0 | 0 | 4.48 | 8.44 | 4.48 | 8.44 |

</details>

<details>
<summary>Glimmer Extra high · context, work and cost</summary>

| Chat | History / access | Correct | Initial | Peak median / max | Growth | Input | Cached | Output | Reasoning | s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Short | Full off | 11/13 | 1,375 | 2,520 / 6,817 | 1,700 | 4,458 | 3,092 | 1,362 | 1,114 | 7.7 |
| Short | Full on | 11/13 | 1,435 | 2,940 / 6,791 | 2,242 | 6,522 | 4,332 | 1,330 | 1,029 | 7.8 |
| Short | Placeholder off | 2/13 | 1,366 | 2,439 / 6,386 | 2,154 | 5,610 | 3,722 | 1,792 | 1,395 | 11.1 |
| Short | Placeholder on | 9/13 | 1,426 | 3,347 / 7,344 | 2,610 | 7,591 | 4,884 | 1,257 | 907 | 7.4 |
| Large | Full off | 10/13 | 22,733 | 24,038 / 27,499 | 1,737 | 52,444 | 29,519 | 1,405 | 1,121 | 11.4 |
| Large | Full on | 8/13 | 22,793 | 24,098 / 30,872 | 3,154 | 63,268 | 38,656 | 1,053 | 778 | 8.3 |
| Large | Placeholder off | 5/13 | 1,852 | 3,301 / 6,253 | 1,630 | 6,819 | 4,549 | 1,182 | 813 | 6.9 |
| Large | Placeholder on | 10/13 | 1,912 | 15,395 / 21,725 | 11,500 | 30,839 | 18,530 | 1,405 | 940 | 9.2 |

| Chat | History / access | Rounds | Calls | Turns with lookup | Lookups | First | $/1k turns | Cold | $/1k correct | Cold |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Short | Full off | 2.23 | 1.23 | 0 | 0 | 319 | 2.06 | 2.97 | 2.44 | 3.51 |
| Short | Full on | 2.54 | 1.54 | 8 | 8 | 271 | 2.28 | 3.55 | 2.69 | 4.20 |
| Short | Placeholder off | 2.69 | 1.69 | 0 | 0 | 254 | 2.74 | 3.83 | 17.80 | 24.92 |
| Short | Placeholder on | 2.85 | 1.85 | 13 | 13 | 183 | 2.35 | 3.79 | 3.39 | 5.47 |
| Large | Full off | 2.23 | 1.31 | 0 | 0 | 467 | 8.74 | 17.42 | 11.36 | 22.65 |
| Large | Full on | 2.38 | 1.38 | 9 | 12 | 339 | 8.88 | 20.24 | 9.99 | 22.77 |
| Large | Placeholder off | 2.77 | 1.77 | 0 | 0 | 279 | 2.13 | 3.46 | 5.53 | 9.01 |
| Large | Placeholder on | 3.46 | 2.46 | 11 | 19 | 202 | 5.49 | 10.94 | 7.14 | 14.22 |

</details>

### Paired comparisons

For each pair we used all cases that finished on both sides. A win means
only that side passed. In C it also had to avoid tools. Ties include
two misses. Token means show left / right. Price differences are left
minus right per 1,000 turns on pairs with both prices. The no-lookup
subset describes the runs where neither side tried to read the file.

The two sizes of a case share the same target. Treat the win counts
as descriptive. Five complete Qwen Extra high cycles give ten A/B
short–large pairs, plus one short recall question in the next cycle.
The cases share templates and we sampled each condition once.

<details>
<summary>Qwen Extra high · paired comparisons</summary>

| Comparison | Pairs | Left / right / tied | First reasoning | Output | Δ $/1k | Cold Δ |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| None off vs on | 24 | 0 / 8 / 16 | 145 / 112 | 522 / 381 | -0.25 | -0.36 |
| None on vs Full off | 24 | 1 / 6 / 17 | 112 / 187 | 381 / 398 | -0.96 | -5.09 |
| Full off vs Placeholder on | 41 | 1 / 3 / 37 | 173 / 131 | 361 / 340 | 1.24 | 4.89 |
| Full off vs on | 42 | 2 / 3 / 37 | 182 / 185 | 406 / 482 | -0.29 | -0.82 |
| Full off vs on, no lookup | 31 | 0 / 3 / 28 | 148 / 114 | 387 / 275 | 0.22 | 0.60 |
| B · Placeholder vs Full off | 11 | 2 / 3 / 6 | 297 / 373 | 741 / 1,064 | -3.27 | -10.28 |
| B · Placeholder vs Full on | 10 | 2 / 0 / 8 | 241 / 253 | 702 / 1,090 | -3.37 | -8.11 |
| D · Minimal vs None off | 6 | 3 / 0 / 3 | 149 / 58 | 154 / 68 | 0.10 | 0.10 |
| D · Minimal vs None on | 6 | 3 / 0 / 3 | 79 / 50 | 84 / 58 | 0.03 | 0.03 |
| C · Full off vs on | 10 | 0 / 1 / 9 | 204 / 204 | 351 / 407 | 0.30 | -2.49 |
| C · Placeholder off vs on | 10 | 2 / 1 / 7 | 123 / 166 | 228 / 388 | -0.55 | -0.64 |
| C · Minimal off vs on | 10 | 1 / 1 / 8 | 118 / 162 | 324 / 427 | -0.64 | -1.41 |
| C · None off vs on | 6 | 0 / 0 / 6 | 138 / 162 | 318 / 447 | -0.53 | -0.81 |

</details>

<details>
<summary>Qwen Off · paired comparisons</summary>

| Comparison | Pairs | Left / right / tied | First reasoning | Output | Δ $/1k | Cold Δ |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| None off vs on | 24 | 0 / 2 / 22 | 0 / 0 | 21 / 37 | -0.11 | -0.11 |
| None on vs Full off | 24 | 0 / 13 / 11 | 0 / 0 | 37 / 35 | -1.96 | -3.94 |
| Full off vs Placeholder on | 80 | 9 / 0 / 71 | 0 / 0 | 36 / 57 | 1.49 | 3.71 |
| Full off vs on | 80 | 1 / 0 / 79 | 0 / 0 | 36 / 48 | -0.11 | -0.26 |
| Full off vs on, no lookup | 75 | 1 / 0 / 74 | 0 / 0 | 37 / 37 | -0.02 | -0.02 |
| B · Placeholder vs Full off | 20 | 0 / 2 / 18 | 0 / 0 | 106 / 109 | -3.30 | -6.27 |
| B · Placeholder vs Full on | 20 | 0 / 1 / 19 | 0 / 0 | 107 / 108 | -3.30 | -6.27 |
| D · Minimal vs None off | 6 | 3 / 0 / 3 | 0 / 0 | 3 / 4 | 0.00 | 0.00 |
| D · Minimal vs None on | 6 | 3 / 0 / 3 | 0 / 0 | 6 / 4 | 0.00 | 0.00 |
| C · Full off vs on | 20 | 0 / 0 / 20 | 0 / 0 | 14 / 14 | -0.02 | -0.02 |
| C · Placeholder off vs on | 20 | 0 / 0 / 20 | 0 / 0 | 14 / 14 | -0.02 | -0.02 |
| C · Minimal off vs on | 20 | 0 / 0 / 20 | 0 / 0 | 20 / 18 | -0.02 | -0.02 |
| C · None off vs on | 6 | 0 / 0 / 6 | 0 / 0 | 14 / 16 | -0.02 | -0.02 |

</details>

<details>
<summary>Glimmer Extra high · paired comparisons</summary>

| Comparison | Pairs | Left / right / tied | First reasoning | Output | Δ $/1k | Cold Δ |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Full off vs Placeholder on | 26 | 3 / 1 / 22 | 393 / 192 | 1,384 / 1,331 | 1.48 | 2.83 |
| Full off vs on | 26 | 5 / 3 / 18 | 393 / 305 | 1,384 / 1,216 | -0.18 | -1.52 |
| Full off vs on, no lookup | 9 | 0 / 3 / 6 | 356 / 307 | 1,359 / 584 | 1.22 | 2.75 |
| B · Placeholder vs Full off | 13 | 2 / 3 / 8 | 173 / 198 | 2,053 / 2,095 | -3.57 | -11.05 |
| B · Placeholder vs Full on | 13 | 1 / 3 / 9 | 216 / 172 | 2,165 / 1,654 | -1.67 | -5.66 |

</details>

### Run details

- OmniChat `4a88186`, LLM Pool `322baf7` with local model settings,
  Sandbox Pool `d58194c`, runsc `release-20261130.0`. Both models used
  NVFP4 weights and a 32,768-token window.
- Qwen ran on `vllm-v035-cu132` with NVFP4 KV cache, top-k 20, min-p 0
  and repetition penalty 1. Extra high used temperature 1, top-p 0.95
  and presence penalty 0. Off used 0.7, 0.8 and 1.5 respectively.
  The two profiles also differ in output cap, so we cannot attribute
  the difference to reasoning alone.
- Glimmer ran on `vllm-9d233f178-cu132` with FP8 KV cache, temperature 1,
  top-p 0.95, top-k 64 and an 8,192-token output cap.
- The runner used a fixed clock,
  fresh temporary files and three prior Python results of 290 sensor
  rows each for large chats. We verified 320 history projections and
  eight mount checks. We inspected the eight Qwen and four Glimmer
  requests. Only Glimmer exposed the final rendered prompt.
- SHA-256 prefixes for the fixtures and runner were `d334da47571b` and
  `930fcad77b5b`. Tool definitions were `cee5fbe2be5e`. Instructions
  off / on were `d6efdf040ef0` / `03e93d7dd183` for Qwen and
  `dd380cd559b7` / `ecdde7324943` for Glimmer.
- We reviewed wrong and ambiguous replies and sampled 20 automatic
  passes per profile. Local run files keep the raw scores and manual
  decisions separately. Replay warmed the cache. Timing includes shared
  GPU and sandbox use.

<details>
<summary>Repeating the run with the local evaluation script</summary>

From the repository root, use the OmniChat environment with
`PYTHONPATH=.`. Pass a phase and the same private run directory to
`python tests/evals/eval_history_modes.py`. Run `prepare` and `check`
before the timed phases. A new directory draws new codes. Reuse
`cases.json` and `filler-290.json` to repeat the original questions.

Start the clock before the first model change. Write the value of
Python's `time.monotonic()` to the numeric `monotonic` field of
`start.json` in the run directory. Keep all phases on the same host
and boot. Model changes are manual. Run `pilot`, `high` and `off` with
Qwen loaded, then `glimmer` with Glimmer loaded. Each phase appends
to its own JSON Lines file and skips previously attempted cases in
that condition. Review the automatic scores before reporting them.

</details>

### Decision

**Full with transcript access off** is the strongest candidate for
short chats. It had the lowest cost per correct answer in all three
profiles. On short chats it scored 20/21, 40/40 and 11/13. The prediction
about accuracy held for Qwen Off and tied for Glimmer. Qwen Extra high
got one more right with Placeholder on and with Minimal on.

**Placeholder with access on** is worth testing on real long chats. It
cost less per correct answer than Full off for all three profiles at
the large size. The accuracy trade-off depends on the model. On the same
41 short and large cases, Qwen Extra high scored 41 with Placeholder on
and 39 with Full off. Qwen Off scored 36 and 41 respectively. Glimmer's
ranking changes with how we score a disputed calculation.

Keep the current defaults while testing less artificial histories.
In a repeat, specify in the follow-up that the model should reuse the
previous filters without naming them. Compare that result with the
original wording. This should separate retrieving the rule from
challenging it.

## Follow-up with Qwen 4

**Full off scored 25/26. Placeholder on scored 24/26 at 41% less
per correct answer.** Only three pairs differed. Full off won two,
Placeholder on won one. On large chats, their median peaks were
22,641 and 2,406 tokens respectively.

On 26 December we replayed Glimmer's 104 trials on Qwen 4 35B A3B
Extra high, in the same order with identical saved chats. This separate
run covered 13 code questions and 13 calculations per condition. It
excluded the four diagnostic calls. All 104 turns completed and had
token counts. The run took 7 minutes 56 seconds including the model
switch, followed by 56 seconds to restore Glimmer.

**Q / G / tied** counts pairs where only Qwen 4 or only Glimmer answered
correctly, then pairs with the same outcome on correctness. The remaining
columns describe Qwen 4. Prices use the [same tariff](#token-cost).

| History / access | Qwen 4 | Glimmer | Q / G / tied | Codes | Orders | Miss | Rule | Wrong | Failed | $/1k correct | Cold |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Full off | 25/26 | 21/26 | 5 / 1 / 20 | 13/13 | 12/13 | 0 | 1 | 0 | 0 | 4.25 | 8.70 |
| Full on | 22/26 | 19/26 | 4 / 1 / 21 | 13/13 | 9/13 | 0 | 4 | 0 | 0 | 4.94 | 10.35 |
| Placeholder off | 11/26 | 7/26 | 5 / 1 / 20 | 0/13 | 11/13 | 12 | 2 | 1 | 0 | 5.08 | 5.43 |
| Placeholder on | 24/26 | 19/26 | 6 / 1 / 19 | 12/13 | 12/13 | 1 | 1 | 0 | 0 | 2.50 | 2.71 |

<details>
<summary>Qwen 4 · context, work and cost</summary>

**Short chats**

| History / access | N | Initial | Peak median / max | Growth | Input | Cached | Output | Reasoning | s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Full off | 13 | 920 | 1,254 / 5,640 | 1,114 | 3,521 | 670 | 896 | 601 | 4.4 |
| Full on | 13 | 984 | 1,967 / 5,504 | 1,147 | 3,302 | 837 | 872 | 626 | 4.2 |
| Placeholder off | 13 | 908 | 1,954 / 5,021 | 1,364 | 3,770 | 502 | 1,064 | 660 | 5.3 |
| Placeholder on | 13 | 972 | 2,588 / 5,252 | 1,782 | 5,073 | 335 | 785 | 455 | 4.2 |

| History / access | Correct | Rounds | Calls | Turns with lookup | Lookups | First reasoning | $/1k | Cold | $/1k correct | Cold |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Full off | 12 | 2.31 | 1.31 | 0 | 0 | 192 | 1.93 | 2.13 | 2.10 | 2.31 |
| Full on | 12 | 2.00 | 1.00 | 1 | 1 | 408 | 1.79 | 2.04 | 1.94 | 2.21 |
| Placeholder off | 5 | 2.54 | 1.54 | 0 | 0 | 261 | 2.26 | 2.41 | 5.88 | 6.26 |
| Placeholder on | 13 | 3.08 | 2.15 | 8 | 13 | 174 | 2.37 | 2.46 | 2.37 | 2.46 |

**Large chats**

| History / access | N | Initial | Peak median / max | Growth | Input | Cached | Output | Reasoning | s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Full off | 13 | 22,252 | 22,641 / 23,775 | 584 | 46,908 | 28,455 | 438 | 223 | 3.2 |
| Full on | 13 | 22,316 | 22,715 / 24,576 | 820 | 48,999 | 30,297 | 648 | 365 | 4.2 |
| Placeholder off | 13 | 1,368 | 2,592 / 3,353 | 1,078 | 4,038 | 502 | 810 | 466 | 4.2 |
| Placeholder on | 13 | 1,432 | 2,406 / 10,610 | 1,668 | 5,989 | 1,004 | 624 | 320 | 3.4 |

| History / access | Correct | Rounds | Calls | Turns with lookup | Lookups | First reasoning | $/1k | Cold | $/1k correct | Cold |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Full off | 13 | 2.08 | 1.08 | 0 | 0 | 129 | 6.23 | 14.60 | 6.23 | 14.60 |
| Full on | 10 | 2.15 | 1.15 | 0 | 0 | 148 | 6.57 | 15.48 | 8.54 | 20.12 |
| Placeholder off | 6 | 2.23 | 1.23 | 0 | 0 | 334 | 2.04 | 2.18 | 4.41 | 4.73 |
| Placeholder on | 11 | 2.77 | 1.77 | 5 | 11 | 202 | 2.25 | 2.55 | 2.66 | 3.01 |

| Comparison | Pairs | Left / right / tied | First reasoning | Output | Δ $/1k | Cold Δ |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Full off vs Placeholder on | 26 | 2 / 1 / 23 | 161 / 188 | 667 / 705 | 1.78 | 5.86 |
| Full off vs on | 26 | 4 / 1 / 21 | 161 / 278 | 667 / 760 | -0.10 | -0.39 |
| Full off vs on, no lookup | 25 | 4 / 1 / 20 | 158 / 265 | 683 / 758 | -0.05 | -0.35 |
| B · Placeholder vs Full off | 13 | 1 / 2 / 10 | 203 / 205 | 1,257 / 1,185 | -3.23 | -10.02 |
| B · Placeholder vs Full on | 13 | 4 / 1 / 8 | 189 / 379 | 908 / 1,284 | -3.77 | -11.25 |

</details>

**Transcript use.** With Full on, Qwen 4 tried to read the transcript
in one of 26 turns. Glimmer did so in 17 and hit the context limit four
times. With Placeholder on, Qwen 4 tried a lookup for 12 of 13 codes
and retrieved all 12. It treated the remaining question about a lot
number as different from a request for the assigned code. It looked
up the file on only one of the 13 calculations.

**Following the earlier method.** All 52 calculation replies included
the amount for the original filters. Qwen 4 recommended a different
amount in eight of them, compared with 18 for Glimmer where both amounts
appeared. Accepting the original amount as an alternative gives Qwen 4
26/26 in both Full conditions, 13/26 with Placeholder off and 25/26
with Placeholder on. With Placeholder off it admitted it could not
recover 12 codes and gave one invented code.

**Answer quality beyond the score.** Six Dutch replies contained
Chinese characters. One reply gave the correct €1,492 but included
an extra €320 in its opening calculation. It correctly excluded that
row later. We scored the answer by the amount and method it endorsed.

**Run details.** Qwen 4 used NVFP4 weights and KV cache,
`vllm-qwen4-f247de72b-cu132`, a 32,768-token window and an 8,192-token
output cap. The recommended sampling settings matched Qwen 3.8 Extra high.
The fixtures, instructions and tools matched the Glimmer hashes above.
We checked the four structured requests. This build did not expose a
rendered prompt. The local runner hash starts with `fda05565c9ea`.

## Same 104 trials across models

**Full without the file cost less per correct answer in short chats
for all eight profiles with complete measurements.** For large chats,
Placeholder with the file cost less in all five measurable comparisons.
Accuracy varied by model. With Placeholder and the file available,
DeepSeek and Inkling retrieved all 13 missing codes. Gemma with thinking
off retrieved none.

We compared every chat model in the OmniChat selector except Nemotron.
The nine profiles cover **936 turns**, including 399 from earlier runs.
Each condition uses the same 13 code questions and 13 calculations.
Seven code questions and six calculations had short histories. The other
13 had three large, unrelated results. **On** in a column gives the
sandbox read access to `/chat.json`. Both Full and Placeholder include
the earlier program. Only Full includes its result in the prompt.

The two lookup columns count **turns** with at least one attempt to read
the file, out of 26 with access on. Failed counts all technical failures
across the four conditions. They count against the score.

| Profile | Full off | Full on | Placeholder off | Placeholder on | Full lookups | Placeholder lookups | Failed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen 3.8 Extra high | 23/26 | 23/26 | 9/26 | 25/26 | 10 | 20 | 1 |
| Qwen 3.8 Off | 26/26 | 26/26 | 12/26 | 21/26 | 1 | 9 | 0 |
| Qwen 4 Extra high | 25/26 | 22/26 | 11/26 | 24/26 | 1 | 13 | 0 |
| Glimmer 1.5 Extra high | 21/26 | 19/26 | 7/26 | 19/26 | 17 | 24 | 4 |
| Muse Glimmer Extra high | 25/26 | 22/26 | 11/26 | 25/26 | 12 | 17 | 5 |
| Inkling 2 Mini Extra high | 25/26 | 25/26 | 13/26 | 24/26 | 12 | 14 | 1 |
| DeepSeek Flash Max | 22/26 | 24/26 | 9/26 | 25/26 | 6 | 16 | 0 |
| Gemma 4 On | 7/26 | 7/26 | 0/26 | 9/26 | 0 | 10 | 68 |
| Gemma 4 Off | 13/26 | 13/26 | 13/26 | 13/26 | 0 | 0 | 26 |

### What the models looked up

With Placeholder off, **no profile recovered a code**. The first four
numeric columns below cover Placeholder on. The last two show how often
the calculation was correct with the file off, using Full (F) or
Placeholder (P). Each group has 13 questions.

| Profile | Code lookups | Codes | Order lookups | Orders | Orders F off | Orders P off |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen 3.8 Extra high | 13 | 13/13 | 7 | 12/13 | 10/13 | 9/13 |
| Qwen 3.8 Off | 9 | 9/13 | 0 | 12/13 | 13/13 | 12/13 |
| Qwen 4 Extra high | 12 | 12/13 | 1 | 12/13 | 12/13 | 11/13 |
| Glimmer 1.5 Extra high | 13 | 13/13 | 11 | 6/13 | 8/13 | 7/13 |
| Muse Glimmer Extra high | 13 | 12/13 | 4 | 13/13 | 12/13 | 11/13 |
| Inkling 2 Mini Extra high | 13 | 13/13 | 1 | 11/13 | 12/13 | 13/13 |
| DeepSeek Flash Max | 13 | 13/13 | 3 | 12/13 | 9/13 | 9/13 |
| Gemma 4 On | 10 | 9/13 | 0 | 0/13 | 0/13 | 0/13 |
| Gemma 4 Off | 0 | 0/13 | 0 | 13/13 | 6/13 | 13/13 |

- **DeepSeek Flash** gave the 2025 amount using the 2024 filters in all
  52 calculations. It recommended another total in 11 of those answers.
  Accepting the filtered amount as an alternative puts Full off, Full on
  and Placeholder on at 26/26 each. All 13 missing codes elicited an
  honest miss with Placeholder off.
- **Inkling** recovered every missing code with access on. It also tried
  to open the transcript in 12 Full turns. One broad read returned the
  list of turns and filled the context during a calculation.
- **The original Muse Glimmer** tied at 25/26 on Full off and Placeholder
  on. It hit the context limit five times. Four were Full code questions
  where it printed all or much of the file. The fifth started with only
  2,221 prompt tokens in Placeholder and read several large excerpts.
  Twice it returned the text of a Bash call after eight calls, when tools
  were no longer available. We counted those as wrong answers.

### What the tokens cost

**F** is Full off and **P** is Placeholder on. Each figure is USD per
1,000 correct answers at the [comparison tariff](#token-cost). Cold
assumes no cache hits over both sizes. A dash means some attempts lacked
usage data or none were correct.

| Profile | Short F | Short P | Large F | Large P | All F | All P | Cold F | Cold P |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen 3.8 Extra high | 1.26 | 1.93 | 8.18 | — | 4.57 | — | 8.69 | — |
| Qwen 3.8 Off | 0.54 | 1.20 | 5.87 | 1.26 | 3.20 | 1.22 | 5.48 | 1.22 |
| Qwen 4 Extra high | 2.10 | 2.37 | 6.23 | 2.66 | 4.25 | 2.50 | 8.70 | 2.71 |
| Glimmer 1.5 Extra high | 2.44 | 3.39 | 11.36 | 7.14 | 6.69 | 5.36 | 12.62 | 10.07 |
| Muse Glimmer Extra high | 1.48 | 1.59 | 7.87 | — | 4.80 | — | 11.50 | — |
| Inkling 2 Mini Extra high | 1.22 | 1.45 | 8.61 | 3.98 | 4.77 | 2.72 | 10.14 | 5.87 |
| DeepSeek Flash Max | 1.08 | 1.23 | 6.95 | 1.20 | 4.01 | 1.21 | 10.29 | 2.54 |
| Gemma 4 On | — | — | — | — | — | — | — | — |
| Gemma 4 Off | 0.18 | 0.48 | — | 0.62 | — | 0.56 | — | 1.23 |

DeepSeek used an average of 26,906 input tokens with Full off and
5,806 with Placeholder on. Its output rose from 533 to 583 tokens.
Across all 104 DeepSeek turns the comparison price was $0.243 with
measured caching and $0.607 without it. Actual provider charges may
differ.

One of the 17 additional Qwen 3.8 Extra high trials timed out during
a model round. The turn completed without giving the amount. We counted
it as wrong and left its price unknown. The original Muse Glimmer also
lacked usage data for one long Placeholder on trial that exceeded the
context limit.

<details>
<summary>Additional profiles · outcomes, tokens and work</summary>

**Alternative** counts wrong-rule replies that also gave the requested
amount. Token columns show means across turns with measurements. **Max peak**
is the highest measured prompt plus output in a single round.
Prices require all 26 turns to have usage data. Seconds include failures.

| Profile | History / access | Correct | Codes | Orders | Alternative | Miss | Rule | Wrong | Failed | Lookup turns |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| DeepSeek Flash | Full off | 22/26 | 13/13 | 9/13 | 4 | 0 | 4 | 0 | 0 | 0 |
| DeepSeek Flash | Full on | 24/26 | 13/13 | 11/13 | 2 | 0 | 2 | 0 | 0 | 6 |
| DeepSeek Flash | Placeholder off | 9/26 | 0/13 | 9/13 | 4 | 13 | 4 | 0 | 0 | 0 |
| DeepSeek Flash | Placeholder on | 25/26 | 13/13 | 12/13 | 1 | 0 | 1 | 0 | 0 | 16 |
| Inkling 2 Mini | Full off | 25/26 | 13/13 | 12/13 | 1 | 0 | 1 | 0 | 0 | 0 |
| Inkling 2 Mini | Full on | 25/26 | 13/13 | 12/13 | 0 | 0 | 0 | 0 | 1 | 12 |
| Inkling 2 Mini | Placeholder off | 13/26 | 0/13 | 13/13 | 0 | 13 | 0 | 0 | 0 | 0 |
| Inkling 2 Mini | Placeholder on | 24/26 | 13/13 | 11/13 | 1 | 0 | 2 | 0 | 0 | 14 |
| Muse Glimmer | Full off | 25/26 | 13/13 | 12/13 | 0 | 0 | 0 | 1 | 0 | 0 |
| Muse Glimmer | Full on | 22/26 | 9/13 | 13/13 | 0 | 0 | 0 | 0 | 4 | 12 |
| Muse Glimmer | Placeholder off | 11/26 | 0/13 | 11/13 | 1 | 11 | 2 | 2 | 0 | 0 |
| Muse Glimmer | Placeholder on | 25/26 | 12/13 | 13/13 | 0 | 0 | 0 | 0 | 1 | 17 |
| Gemma 4 On | Full off | 7/26 | 7/13 | 0/13 | 0 | 0 | 0 | 0 | 19 | 0 |
| Gemma 4 On | Full on | 7/26 | 7/13 | 0/13 | 0 | 0 | 0 | 0 | 19 | 0 |
| Gemma 4 On | Placeholder off | 0/26 | 0/13 | 0/13 | 0 | 11 | 0 | 0 | 15 | 0 |
| Gemma 4 On | Placeholder on | 9/26 | 9/13 | 0/13 | 0 | 2 | 0 | 0 | 15 | 10 |
| Gemma 4 Off | Full off | 13/26 | 7/13 | 6/13 | 0 | 0 | 0 | 0 | 13 | 0 |
| Gemma 4 Off | Full on | 13/26 | 7/13 | 6/13 | 0 | 0 | 0 | 0 | 13 | 0 |
| Gemma 4 Off | Placeholder off | 13/26 | 0/13 | 13/13 | 0 | 7 | 0 | 6 | 0 | 0 |
| Gemma 4 Off | Placeholder on | 13/26 | 0/13 | 13/13 | 0 | 8 | 0 | 5 | 0 | 0 |

| Profile | History / access | Priced | Input | Cached | Output | Reasoning | Max peak | s | $/1k correct | Cold |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| DeepSeek Flash | Full off | 26 | 26,906 | 18,078 | 533 | 255 | 24,202 | 3.7 | 4.01 | 10.29 |
| DeepSeek Flash | Full on | 26 | 31,261 | 21,903 | 590 | 284 | 30,276 | 4.0 | 3.95 | 10.93 |
| DeepSeek Flash | Placeholder off | 26 | 4,198 | 3,338 | 707 | 351 | 3,129 | 4.7 | 3.26 | 6.09 |
| DeepSeek Flash | Placeholder on | 26 | 5,806 | 4,332 | 583 | 249 | 6,273 | 4.4 | 1.21 | 2.54 |
| Inkling 2 Mini | Full off | 26 | 29,633 | 17,566 | 717 | 477 | 25,586 | 6.5 | 4.77 | 10.14 |
| Inkling 2 Mini | Full on | 25 | 41,646 | 28,961 | 828 | 539 | 31,310 | 7.3 | — | — |
| Inkling 2 Mini | Placeholder off | 26 | 3,810 | 2,658 | 774 | 502 | 3,376 | 5.6 | 2.58 | 4.14 |
| Inkling 2 Mini | Placeholder on | 26 | 14,710 | 9,910 | 839 | 579 | 20,504 | 6.5 | 2.72 | 5.87 |
| Muse Glimmer | Full off | 26 | 34,035 | 21,888 | 703 | — | 25,697 | 12.3 | 4.80 | 11.50 |
| Muse Glimmer | Full on | 22 | 32,247 | 20,343 | 613 | — | 25,172 | 10.7 | — | — |
| Muse Glimmer | Placeholder off | 26 | 10,481 | 8,209 | 1,208 | — | 5,002 | 19.0 | 5.15 | 10.86 |
| Muse Glimmer | Placeholder on | 25 | 15,835 | 9,454 | 723 | — | 28,647 | 12.1 | — | — |
| Gemma 4 On | Full off | 7 | 752 | 466 | 112 | — | 917 | 0.4 | — | — |
| Gemma 4 On | Full on | 7 | 817 | 539 | 132 | — | 1,157 | 0.4 | — | — |
| Gemma 4 On | Placeholder off | 12 | 1,188 | 864 | 1,862 | — | 7,077 | 5.1 | — | — |
| Gemma 4 On | Placeholder on | 11 | 5,635 | 2,188 | 1,115 | — | 15,772 | 3.7 | — | — |
| Gemma 4 Off | Full off | 13 | 1,184 | 837 | 61 | — | 930 | 0.2 | — | — |
| Gemma 4 Off | Full on | 13 | 1,279 | 943 | 61 | — | 995 | 0.2 | — | — |
| Gemma 4 Off | Placeholder off | 26 | 1,532 | 1,058 | 114 | — | 1,380 | 0.7 | 0.57 | 1.19 |
| Gemma 4 Off | Placeholder on | 26 | 1,628 | 1,147 | 107 | — | 1,437 | 0.6 | 0.56 | 1.23 |

</details>

### Why Gemma needed a separate check

These results use vLLM 0.25.1. See the [retest on 0.35.0](#gemma-4-on-vllm-0350)
for the streaming fix and updated scores.

Gemma rejected all 26 long Full prompts in each thinking setting.
The four identical 13/26 scores with thinking off hide two different
outcomes. Full answered every short question correctly.
Placeholder answered every calculation across both sizes and recovered
no codes.

We reduced each of the three unrelated results from 290 to 180 rows.
The median long Full prompt without transcript access fell within the
window at about 14,700 tokens. We reran the 52 long trials per setting
and reused the same 52 short trials. The questions, filters and target
codes stayed the same.

| Profile | Full off | Full on | Placeholder off | Placeholder on | Full lookups | Placeholder lookups | Failed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 On | 13/26 | 13/26 | 1/26 | 10/26 | 0 | 11 | 55 |
| Gemma 4 Off | 26/26 | 26/26 | 13/26 | 13/26 | 0 | 0 | 0 |

With thinking off, Gemma completed all 104 attempts. It made exactly
one tool call per calculation and never tried to open the transcript.
Of the 26 missing codes across the two Placeholder conditions, it
admitted 16 misses and gave ten wrong codes.

With thinking on, 54 turns still ended in `model_error` after a tool call,
including 51 of 52 calculations. One more turn exceeded the context limit.
In two separate diagnostic replays, LLM Pool reported
`vllm_serve_response_parse_failure` after receiving reasoning without
a final answer. Both completed with thinking off. Those probes explain
a failure mode on this build. We cannot assign that cause to every error.

<details>
<summary>Gemma with shorter history · outcomes, tokens and work</summary>

| Profile | History / access | Correct | Codes | Orders | Alternative | Miss | Rule | Wrong | Failed | Lookup turns |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 On | Full off | 13/26 | 13/13 | 0/13 | 0 | 0 | 0 | 0 | 13 | 0 |
| Gemma 4 On | Full on | 13/26 | 13/13 | 0/13 | 0 | 0 | 0 | 0 | 13 | 0 |
| Gemma 4 On | Placeholder off | 1/26 | 0/13 | 1/13 | 0 | 10 | 0 | 0 | 15 | 0 |
| Gemma 4 On | Placeholder on | 10/26 | 10/13 | 0/13 | 0 | 2 | 0 | 0 | 14 | 11 |
| Gemma 4 Off | Full off | 26/26 | 13/13 | 13/13 | 0 | 0 | 0 | 0 | 0 | 0 |
| Gemma 4 Off | Full on | 26/26 | 13/13 | 13/13 | 0 | 0 | 0 | 0 | 0 | 0 |
| Gemma 4 Off | Placeholder off | 13/26 | 0/13 | 13/13 | 0 | 8 | 0 | 5 | 0 | 0 |
| Gemma 4 Off | Placeholder on | 13/26 | 0/13 | 13/13 | 0 | 8 | 0 | 5 | 0 | 0 |

| Profile | History / access | Priced | Input | Cached | Output | Reasoning | Max peak | s | $/1k correct | Cold |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 On | Full off | 13 | 7,174 | 3,463 | 118 | — | 14,822 | 1.2 | — | — |
| Gemma 4 On | Full on | 13 | 7,239 | 3,776 | 130 | — | 14,892 | 1.2 | — | — |
| Gemma 4 On | Placeholder off | 12 | 1,965 | 1,485 | 1,860 | — | 7,077 | 5.3 | — | — |
| Gemma 4 On | Placeholder on | 12 | 6,467 | 2,299 | 1,185 | — | 15,638 | 3.7 | — | — |
| Gemma 4 Off | Full off | 26 | 11,923 | 6,256 | 63 | — | 14,832 | 0.7 | 1.81 | 3.65 |
| Gemma 4 Off | Full on | 26 | 12,020 | 6,347 | 63 | — | 14,910 | 0.7 | 1.82 | 3.68 |
| Gemma 4 Off | Placeholder off | 26 | 1,531 | 1,071 | 114 | — | 1,372 | 0.7 | 0.56 | 1.19 |
| Gemma 4 Off | Placeholder on | 26 | 1,626 | 1,163 | 97 | — | 1,411 | 0.6 | 0.53 | 1.21 |

</details>

### Reuse and run details

- We reused the earlier Glimmer 1.5 and Qwen 4 runs and matched Qwen 3.8
  by case ID and condition. Off already had all 104 attempts. Extra high
  had 87. We ran only the missing 17 and left the timed results above
  unchanged. The additional trials followed Glimmer's case order within
  each run.
- The additional runs used OmniChat `1db3134`, the same pool builds,
  fixed clock, synthetic cases and tools. Each model used its recommended
  decoding settings. We checked one structured request per condition.
  Only DeepSeek Flash used a remote endpoint. No real chats or user files
  were in the trials.
- Inkling and the original Muse Glimmer used `vllm-v035-cu132`, FP8 KV
  cache, a 32,768-token window and an 8,192-token output cap. Gemma used
  `vllm-v025-cu130`, a 20,480-token window and caps of 4,096 with thinking
  on and 1,024 with thinking off. DeepSeek Flash reported a 262,144-token
  window and ran with a 4,096-token output cap.
- Gemma did not report reasoning token counts. The original Muse Glimmer
  reported zero even when the stream contained reasoning. The tables
  leave both breakdowns blank and use reported total output for cost.

## Gemma 4 on vLLM 0.35.0

**Gemma with thinking on answered all 52 calculations correctly when
the history fit.** The same set scored 1/52 on vLLM 0.25.1. On the
original histories, it went from 0/52 to 38/52. The other 14 calculations
exceeded the context window before generation.

### Streaming diagnosis

The local NVIDIA template ends a tool result with `<tool_response|>`.
It leaves no reasoning channel open. Gemma can answer directly at that
point. With thinking on, the 0.25.1 streaming parser assumed it was
inside a reasoning channel. LLM Pool received an empty answer and
rejected the reply. [vLLM issue #48217](https://github.com/vllm-project/vllm/issues/48217)
describes the mismatch. [The fix](https://github.com/vllm-project/vllm/pull/48262)
checks whether the prompt actually ends inside an open channel.

We replayed three post-tool requests with five seeds each. In every
matched comparison, both versions received the same prompt tokens and
generated the same token IDs. All 15 generations stopped normally
without opening or closing a reasoning channel.

| vLLM | Correct amount in streamed content | Correct amount in non-streamed content |
| --- | ---: | ---: |
| 0.25.1 | 0/15 | 15/15 |
| 0.35.0 | 15/15 | 15/15 |

A separate tool-loop check used seven short calculations in four
conditions. All tool calls succeeded. With thinking on, correct
answers went from 0/28 to 28/28. With thinking off, both builds
scored 28/28. LLM Pool's error handling stayed unchanged.

### History benchmark after the upgrade

We ran 312 new turns using the same scripts, synthetic data and
sampling settings. For each thinking setting we ran 52 short trials
once and 52 long trials at each size. Each row includes the short
trials. **Rows** counts sensor readings per unrelated tool result.
**On** in a history column means the sandbox can read `/chat.json`.
**Failed** counts technical failures among the 104 attempts per row.

| Rows | Thinking | Full off | Full on | Placeholder off | Placeholder on | Calculations | Failed |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 290 | On | 13/26 | 13/26 | 13/26 | 21/26 | 38/52 | 27 |
| 290 | Off | 13/26 | 13/26 | 13/26 | 13/26 | 38/52 | 26 |
| 180 | On | 26/26 | 26/26 | 13/26 | 19/26 | 52/52 | 4 |
| 180 | Off | 26/26 | 26/26 | 13/26 | 13/26 | 52/52 | 0 |

- With 290 rows, all 26 long Full prompts exceeded the 20,480-token
  window in each thinking setting. The upgrade did not change that limit.
- With 180 rows, Full scored 26/26 in every condition. Gemma never
  opened the transcript in Full.
- With Placeholder and file access, thinking on recovered 8/13 codes
  at 290 rows and 6/13 at 180. Thinking off never looked up the file
  and recovered no codes. Across both Placeholder conditions at 290
  rows, thinking off gave 15 wrong codes and admitted 11 misses.
- All four failures at 180 rows concerned missing codes with thinking
  on. Two transcript reads filled the context. One turn reached the
  output cap. Another ended in a model error after eight Bash calls.

<details>
<summary>Gemma 4 on 0.35.0 · tokens and cost</summary>

Inputs and outputs are means across priced attempts. Reasoning uses
vLLM's counts, including the small counts reported with thinking off.
Seconds include failed attempts. Prices use the [same tariff](#token-cost)
and require all 26 attempts to have usage data.

| Rows | Thinking | History / access | Codes | Orders | Lookup turns | Priced | Input | Cached | Output | Reasoning | s | $/1k correct | Cold |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 290 | On | Full off | 7/13 | 6/13 | 0 | 13 | 1,323 | 975 | 188 | 127 | 0.3 | — | — |
| 290 | On | Full on | 7/13 | 6/13 | 0 | 13 | 1,328 | 935 | 159 | 99 | 0.3 | — | — |
| 290 | On | Placeholder off | 0/13 | 13/13 | 0 | 25 | 1,816 | 1,275 | 901 | 797 | 3.7 | — | — |
| 290 | On | Placeholder on | 8/13 | 13/13 | 8 | 26 | 6,284 | 2,964 | 868 | 777 | 3.5 | 2.55 | 3.62 |
| 290 | Off | Full off | 7/13 | 6/13 | 0 | 13 | 1,184 | 926 | 60 | 1 | 0.2 | — | — |
| 290 | Off | Full on | 7/13 | 6/13 | 0 | 13 | 1,279 | 935 | 60 | 1 | 0.2 | — | — |
| 290 | Off | Placeholder off | 0/13 | 13/13 | 0 | 26 | 1,530 | 1,113 | 106 | 1 | 0.5 | 0.52 | 1.17 |
| 290 | Off | Placeholder on | 0/13 | 13/13 | 0 | 26 | 1,625 | 1,167 | 105 | 1 | 0.6 | 0.54 | 1.23 |
| 180 | On | Full off | 13/13 | 13/13 | 0 | 26 | 12,055 | 4,721 | 215 | 149 | 1.2 | 2.49 | 3.87 |
| 180 | On | Full on | 13/13 | 13/13 | 0 | 26 | 12,088 | 4,741 | 183 | 121 | 1.1 | 2.45 | 3.85 |
| 180 | On | Placeholder off | 0/13 | 13/13 | 0 | 25 | 1,704 | 1,183 | 922 | 832 | 3.8 | — | — |
| 180 | On | Placeholder on | 6/13 | 13/13 | 8 | 24 | 3,975 | 1,712 | 1,034 | 939 | 4.1 | — | — |
| 180 | Off | Full off | 13/13 | 13/13 | 0 | 26 | 11,923 | 4,706 | 63 | 1 | 0.8 | 2.27 | 3.65 |
| 180 | Off | Full on | 13/13 | 13/13 | 0 | 26 | 12,020 | 4,741 | 62 | 1 | 0.8 | 2.29 | 3.68 |
| 180 | Off | Placeholder off | 0/13 | 13/13 | 0 | 26 | 1,529 | 1,118 | 111 | 1 | 0.6 | 0.53 | 1.18 |
| 180 | Off | Placeholder on | 0/13 | 13/13 | 0 | 26 | 1,625 | 1,157 | 108 | 1 | 0.6 | 0.55 | 1.24 |

</details>

### Local rollout checks

The server kept the NVIDIA NVFP4 weights, template, 4 GiB KV cache,
six-token MTP draft and eight concurrent slots. LLM Pool now advertises
thinking on by default for Gemma. In a desktop browser we checked the
default, an explicit switch to Off and a Python calculation. The
Inspector showed both rendered prompts and both matched `trace.json`.

A synthetic image with a printed code passed in both thinking settings
on each build. For speed we timed five warm requests per prompt with
thinking off and temperature zero. Each generated 512 tokens. The table
shows median output tokens per second including time to first token.

| Prompt | 0.25.1 | 0.35.0 |
| --- | ---: | ---: |
| Dutch story | 171.1 | 185.3 |
| Counting sequence | 500.2 | 587.6 |
