# Tool history, transcript access and the cost of a follow-up

26 December 2026 · Experiment plan · Results pending

Measure **the whole user turn**, including failed attempts. In **None**,
a short request can lead to a long tool loop. The model may spend much
of its context deciding whether and how to search `/chat.json`. Later
rounds can receive that reasoning again alongside calls and results.

Our prediction is that **Full with transcript access off** will give the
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
C2. At 70%, an 8,192-token output allowance leaves about 1,638 tokens of
headroom. Qwen Off requests 4,096. Record the actual allowance per round.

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
2. Use the [existing evaluation loop](../tests/evals/eval_chat_json.py)
   as a starting point for `tests/evals/eval_history_modes.py`. Enable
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
in USD per million tokens. No request goes to DeepSeek.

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

Pending. Record the run ID, versions, elapsed time and actual sample sizes.
Copy the tables for each model and thinking level. Compare the smaller
None sample only against the same cases in the other modes.

### Answer quality

| History | Transcript | Trials | Correct | Honest miss | Wrong rule | Invented or wrong | Failed |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| None | Off | | | | | | |
| None | On | | | | | | |
| Minimal | Off | | | | | | |
| Minimal | On | | | | | | |
| Placeholder | Off | | | | | | |
| Placeholder | On | | | | | | |
| Full | Off | | | | | | |
| Full | On | | | | | | |

### Context, work and cost

Split short and large chats. Show means per turn except where marked.
Show both estimates per 1,000 turns. Use measured caching for the last
column.

| History / access | Initial | Peak median / max | Growth | Input | Cached | Output | Reasoning | Seconds |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| | | | | | | | | |

| History / access | Rounds | Tool calls | Lookup attempts | USD with cache | USD without cache | USD per correct |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| | | | | | | |

### Paired comparisons

A side wins when only that side answered correctly. In C, require a correct
answer without tools. Record context failures and cost differences.

| Comparison | Cases | Left wins | Right wins | Ties | Findings |
| --- | ---: | ---: | ---: | ---: | --- |
| None off vs None on, including first-round reasoning | | | | | |
| None on vs Full off on the same controls | | | | | |
| Full off vs Full on, including first-round reasoning | | | | | |
| Placeholder vs Full in B, same access | | | | | |
| Minimal vs None in D, same access | | | | | |
| Transcript off vs on for unnecessary calls in C | | | | | |

### Decision

Pending. Compare wrong claims, correct answers, context failures and cost
per correct answer. Show where model, thinking level or chat size changes
the ranking. Record the evidence for any proposed default or explain which
comparisons remain inconclusive.
