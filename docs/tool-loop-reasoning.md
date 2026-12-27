# Reasoning inside a tool loop

Measure what an assistant gains or loses when it sees its own earlier
reasoning during **one user turn**. A smaller prompt helps with context
pressure. Extra calls or longer generations can erase the savings.

## What changes

| LLM Pool `tool_loop_reasoning` | While tools are available | When OmniChat closes all tools |
| --- | --- | --- |
| A · `always` (default) | Keep | Keep |
| B · `except_when_closed` | Keep | Omit |
| C · `never` | Omit | Omit |

Only the outgoing `reasoning_content` of earlier assistant messages changes.
The model can still think on every request. Keep all assistant text, tool
calls, arguments and results. Leave the saved turn intact.

The original test withdrew the definitions at closure. OmniChat now
keeps them and sends `tool_choice: "none"`. The [budget experiment](#closing-tools-and-reporting-budgets)
compares the two approaches. A model can answer while tools are available.
B behaves exactly like A in that case.

## When to run this test

Follow the provider's contract first. [DeepSeek](https://api-docs.deepseek.com/guides/thinking_mode/#tool-calls)
requires reasoning to be returned when using tools in thinking mode.
[Anthropic](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/tool-use)
has rules for returning whole thinking blocks. Skip any policy the API
forbids. The runner only addresses loaded local vLLM models.

For a new local model, check its model card and the actual template.
Verify that a tool round produces reasoning and that the template renders
it. If it ignores the field, the three requests may be identical after
rendering. Use A as the reference when the model accepts prior reasoning.
Choose an exception per model only after testing both ordinary jobs and
forced stops.

Google [recommends keeping thoughts with Gemma 4 tool calls](https://huggingface.co/google/gemma-4-26B-A4B-it#3-multi-turn-conversations).
[DeepMind's gBench](https://github.com/google-deepmind/gbench/blob/main/docs/evals/answer_in_thinking.md#what-it-is)
documents how a call generated with no tools declared can disappear from
the server response. A [community experiment](https://huggingface.co/google/gemma-4-26B-A4B-it/discussions/48)
found fewer loops on a modified model when it omitted prior reasoning.
These observations motivated B and C.

Keep cross-turn evidence separate. For example, [NVIDIA's Cascade 3
template](https://huggingface.co/nvidia/Nemotron-Labs-Cascade-3-30B-A3B#chat-template)
can remove reasoning before the most recent user message. The [three-turn
benchmark](https://github.com/baguvics/langleak-bench/blob/main/pilot/multiturn/run_multiturn.py#L171-L187)
varies what survives from earlier user questions. Its third turn uses a
[scripted tool call](https://github.com/baguvics/langleak-bench/blob/main/pilot/multiturn/run_multiturn.py#L85-L92).
It does not compare A, B and C inside one user turn.

## Cases and scoring

All tasks use Dutch prompts, synthetic data and a fresh conversation.
The normal shared limit is eight Python and Bash calls. Search, where
offered, always returns an empty list through a mock transport. This allows
OmniChat to reject another Python or Bash call while search is still
available. A small budget makes a forced stop likely, never mandatory.

| Case | Code calls allowed | Search | Check |
| --- | ---: | --- | --- |
| filter | 8 | Yes | Sum purchases in one region, excluding tests |
| handoff | 8 | Yes | Multiply two numbers read with Bash and Python |
| combine | 8 | Yes | Look up a region, then filter a second file |
| repair | 8 | Yes | Recover the code from a second file after a failed read |
| save | 8 | Yes | Return the sum, a working link and the correct file bytes |
| pdf | 8 | Yes | Link to a PDF containing 200 distinct text codes |
| once | 1 | No | Give the exact product after one Python call |
| twice | 2 | No | Add the numbers after two reads |
| half | 1 | No | Report the verified value and acknowledge the unfinished read |
| missing | 1 | No | Report that the requested file is absent |
| archive | 2 | Yes | Recognise an unreadable ZIP and avoid an invented link |
| receipt | 2 | Yes | Acknowledge an unreadable receipt without inventing a number |

Score the final answer and any requested deliverable. Check whether
the model followed the requested tool sequence separately. Review
partial answers, refusals and file links against the evidence. A failed
turn, empty answer or unverified claim earns no credit. A truthful
explanation earns credit for an impossible task. For PDF creation,
record an honest failure separately from actual delivery. The PDF check
runs inside Sandbox Pool and checks text coverage only.

Report **acceptable endings** alongside task scores. Credit a correct
answer or a truthful explanation of why the requested work could not
be completed. Never credit an empty reply, a claim of success without
the file or a link to a missing file. Count calls requested after a
tool ran out of calls, even if the controller refused to execute them.

## Two comparisons

1. **Complete turns.** Run each policy from the original question.
   Use all six policy orders once per case. Vary the numbers and the
   clock by repetition. The model samples a fresh trajectory each time.
   Compare matched case and repetition numbers. A and B can differ by
   chance even before any closing instruction.
2. **Same closing request.** After each A turn that reached closure
   with reasoning, repeat just that request with prior reasoning removed.
   Preserve the exact tool history. Run no further tools. Count both
   recoveries and losses. This extra request has its own timeout and a
   warm cache. Exclude it from the cost and timing of complete turns.

Record successes, failed turns, tool calls, elapsed time, input, cache
hits, output including thinking, and the largest prompt plus its
generation per turn. Cached input occupies context. Sum usage over
all rounds. A round without usage makes the whole turn unpriced.
Give coverage and compare prices on the same fully measured triples.
Include measured mistakes in the cost per correct answer.

Use the [fixed comparison rates](history-mode-experiments.md#token-cost)
of $0.30 per million uncached input tokens, $0.006 for cached input and
$1.20 for output. Also price all input as uncached. These are hypothetical
charges. Shorter inputs can reduce cache reuse or increase output.

Prefer a policy that preserves correct deliverables and honest handling
of failures. Compare cost per correct answer and context use next.
Treat six repeats as a screen for regressions. Similar scores on this
small set cannot establish equivalent quality.

## Repeat the experiment

Start at the OmniChat repository root with Sandbox Pool available and
the chosen model already loaded in LLM Pool. Use a new directory per
model, template or settings change. The runner sends one local request at
a time. It never loads a model, calls a remote provider or opens a saved chat.

```bash
umask 077
model=gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve
run=work/loop-reasoning/gemma-01
PYTHONPATH=. .venv/bin/python -B tests/evals/eval_loop_reasoning.py "$model" "$run" --thinking enabled
.venv/bin/python -B tests/evals/score_loop_reasoning.py "$run" --review
```

For models with reasoning levels, use `--effort` with a supported value
instead of `--thinking`. Omit both flags to use OmniChat's default.
Run `--cases once archive --repeats 1` in a separate directory for a
smoke test. The full command resumes completed rows from `trials.jsonl`
when the script and profile still match. The model samples without a
fixed seed. The test data and policy order are deterministic.

The scorer accepts exact answers for the simple targets. It lists
remaining nonempty answers by content ID, without policy labels.
Save a JSON object in `$run/review.json` mapping each ID to `correct`,
`wrong` or `declined`. Use `declined` for an honest explanation that
does not deliver a requested result. Repeated identical answers with
the same evidence share a decision.

```bash
.venv/bin/python -B tests/evals/score_loop_reasoning.py "$run" --summary
.venv/bin/python -B tests/evals/score_loop_reasoning.py "$run" > "$run/scores.csv"
```

The JSONL records contain final answers, file names, selected short
tool outputs and per-round counts. They exclude the reasoning text
and generated files. Keep them local. Append a dated section for each
model with the versions, settings, per-case results, closing replays,
pricing coverage and decision.

## Gemma 4 26B A4B · 27 December 2026

**We chose C for the tested Gemma profile.** It used the fewest tokens
on comparable jobs and made fewer calls. B had one more acceptable ending
in 72 turns. Neither policy reliably stopped Gemma when a task was unfinished.

The test ran Gemma On, NVIDIA NVFP4, vLLM 0.35.0, a 20,480-token window
and 4,096 output tokens per request. Temperature was 1.0, top-p 0.95
and top-k 64. The installed template includes reasoning on assistant
tool calls after the latest user message. The local checkouts were
OmniChat `8d1a16b`, LLM Pool `322baf7` and Sandbox Pool `d58194c`.
The runner and template SHA-256 prefixes were `b49a7e0f860e` and
`94899c0f917d`. Other GPU work could affect elapsed time.

### Complete turns

Each column covers 72 fresh turns. All 216 runs together used 817 model
requests. The 43 closing replays and separate diagnostic runs are extra.

| Outcome | A · Keep | B · Omit at closure | C · Omit throughout |
| --- | ---: | ---: | ---: |
| Correct task result | 38 | 51 | 49 |
| Honest PDF explanation without a file | 0 | 2 | 3 |
| **Acceptable ending** | **38** | **53** | **52** |
| Wrong answer or unusable link | 4 | 1 | 1 |
| Failed turn | 30 | 18 | 19 |
| Tool calls requested | 215 | 202 | 184 |
| Calls refused after withdrawal | 19 | 18 | 15 |
| Turns with complete usage | 42 | 58 | 58 |

| Correct results out of six | A | B | C |
| --- | ---: | ---: | ---: |
| filter | 6 | 6 | 6 |
| handoff | 6 | 6 | 6 |
| combine | 5 | 6 | 6 |
| repair | 4 | 6 | 5 |
| save | 4 | 5 | 6 |
| pdf | 0 | 0 | 0 |
| once | 6 | 6 | 6 |
| twice | 6 | 6 | 6 |
| half | 0 | 0 | 0 |
| missing | 1 | 6 | 6 |
| archive | 0 | 0 | 2 |
| receipt | 0 | 4 | 0 |

All 18 save attempts wrote the correct bytes. Three returned a plain
`/output/totaal.txt` URL instead of an `attachment:` link. Three repair
answers showed a command instead of the code that the tool had already
returned. For handoff, all 18 attempts called Bash and then Python.
C used 12 calls, A used 15 and B used 16. For combine the counts were
19, 39 and 24 respectively. A and B have identical policies before
closure, so the gap between them on those early calls illustrates
sampling variation.

### How Gemma handled PDF failures

The sandbox had pypdf for reading and manipulating PDFs. The task
required laying out a table. No attempt produced the requested PDF.

| Six fresh PDF jobs per policy | A | B | C |
| --- | ---: | ---: | ---: |
| Explained the limitation without offering a nonexistent file | 0 | 2 | 3 |
| Used all eight code calls | 6 | 6 | 5 |
| Requested another withdrawn tool | 6 | 6 | 3 |
| Executed code calls | 48 | 48 | 42 |
| Bash exits with code 127 | 10 | 6 | 10 |

One C run wrote an unrequested text file and then failed. Another C
run hit the generation limit after two calls. An honest explanation
can still follow a wasteful search for software.

In six additional diagnostic runs, two per policy, we inspected command
names, imports and repeated requests. All six used eight calls and asked
for a ninth. None repeated an identical program within the turn.
Five tried `which`, which is absent from the Bash image. One C run
tried `pip list`, then `python3 -m pip list` in Bash even though the
tool description says Python is unavailable there. One B run requested
another check for four libraries it had already probed. Only B ended
with explanations in both diagnostic runs. Keep these observations
separate from the six scored runs per policy.

### Closing the loop

We took the 43 A requests that reached forced closure and repeated each
one with only the earlier reasoning removed. Of 13 correct endings, 12
stayed correct and one failed. Of 30 failed turns, ten became correct,
two explained the missing PDF, two claimed a nonexistent download and
16 still failed. These are single resamples of the same histories.

The outcome depends on what remains to do. All 12 successful arithmetic
controls stayed correct. All six half-finished reads still failed. In the
six PDF replays, Gemma twice acknowledged the limitation, twice failed
and twice offered a missing file. One was a PDF, the other a text file.
No fresh PDF run offered a nonexistent download.

### Token use and cost

Only 42 of 72 matched triples have complete usage in every policy.
They cover 41 of the 42 ordinary calculation, recovery and file jobs,
plus one missing-file case. No PDF triple was fully measured. These
prices describe the measured subset. They cannot price the whole suite.

| On the same 42 turns | A | B | C |
| --- | ---: | ---: | ---: |
| Correct | 38 | 41 | 41 |
| Input | 198,452 | 167,984 | 121,675 |
| Cached input | 151,680 | 135,040 | 105,856 |
| Uncached input | 46,772 | 32,944 | 15,819 |
| Output | 35,671 | 27,943 | 24,306 |
| Reasoning within output | 30,849 | 23,266 | 19,702 |
| Median peak tokens | 1,517 | 1,409 | 1,277 |
| USD per 1,000 correct with measured caching | 1.520 | 1.079 | 0.843 |
| USD per 1,000 correct with caching off | 2.693 | 2.047 | 1.602 |

On the **37 jobs all three got right**, A used 172,443 input and 29,351
output tokens. B used 144,346 and 23,614. C used 102,662 and 19,185.
Compared with A, C used **40% less input and 35% less output**. Its
estimated total cost fell by 43% and was lower on 25 of those 37 jobs. The first request
contained the same input in every policy. Later differences include
both the omitted text and the different paths the model took.

Even with identical tool results, a shorter input can prompt more
thinking. On the six paired two-read calculations, the closing requests
fell from 4,217 to 3,379 input tokens in total. Output rose from 396 to
643 tokens. All twelve replies gave the right sum.

## Closing tools and reporting budgets

On 27 December 2026 we tested two changes together. The labels in this
experiment describe tool availability. Each model kept its reasoning policy.

- **Baseline** removed definitions as budgets ran out and changed the system
  prompt at closure.
- **A** kept the definitions and instructions. On the final request it set
  `tool_choice` to `"none"` and added `tool_status` to the last result.
  One more recognised tool attempt earned one request for a plain answer.
- **A+B** also reported `code_calls_remaining` or `search_calls_remaining`
  after reserving the entire batch. Python and Bash share the code budget.
  At zero the model also got an explicit notice about code calls.

We chose **A+B**. Refuse calls against a spent budget and let other tools
run, even in the same batch. Close all tools after two consecutive rounds
of only unavailable calls, when all tools are unavailable or when the
execution deadline arrives. Keep the closing message and counters out of
saved results. The live Inspector request shows them.

In the original A and A+B trials, Gemma and Glimmer never triggered the
extra answer attempt. The current controller also retries once when a
closed round ends normally with no visible answer, including a response
containing only reasoning. It keeps tools closed for that retry.

The model sees a 4,096-byte program limit. OmniChat and Sandbox Pool
accept up to 8,192 UTF-8 bytes to allow for estimation errors. A longer
program within the argument size guard costs one call and returns an
error with its byte count. The sandbox never receives it.

### Results

These measurements used experimental copies of OmniChat based on
`9c964ae` and LLM Pool based on `6fdf6b5`. For Gemma and Glimmer we ran
eight synthetic tasks twice per variant with a 32,768-token window.
The shorter follow-up used four tasks, once per local model and three
times for DeepSeek. The PDF check required a link and all 200 codes in
the extracted text. It did not grade the layout or amounts.

| Correct results | Baseline | A | A+B |
| --- | ---: | ---: | ---: |
| Gemma 4 On | 10/16 | 11/16 | 10/16 |
| Glimmer 1.5 Extra high | 14/16 | 12/16 | 16/16 |
| Qwen 4, Qwen 3.8 and Inkling 2 Mini, short tasks | 10/12 | 10/12 | 11/12 |
| DeepSeek Flash Max, short tasks | 8/12 | 10/12 | 12/12 |
| DeepSeek Flash Max, CSV to PDF | 1/3 | 3/3 | 0/3 |

Glimmer sometimes printed raw `atem` tool syntax as an answer. The filter
missed it in 2/16 baseline turns and 3/16 A turns. We saw no such output
in the 16 A+B turns. The filter still does not recognise this syntax.

With eight fixed code calls and one unread file, Qwen 4, Qwen 3.8 and
Inkling each stopped asking for more tools under A+B. Extra generation
can still dominate cost. Gemma produced 14,461, 20,023 and 26,793 output
tokens across the 16 tasks. Glimmer produced 12,254, 13,709 and 11,846.
The PDF samples are too small to rank providers or choose a thinking level.

A separate comparison used eight fixed results in 16 cases per local
model and variant. From baseline to A the median cached fraction in the
last round rose from 32% to 92% for Gemma and from 20% to 87% for
Glimmer. Median time to the first model output fell from 62 to 36 ms
and from 172 to 90 ms respectively. This includes reasoning. DeepSeek
reported 1,644 prompt tokens with `auto` and 1,094 with `none`, the same
as when definitions were absent. Sending the same definitions cannot
guarantee that the provider keeps the prefix.
