# When does a model read chat.json?

25 December 2026 · [Chat storage, phase 3](chat-transcript.md#3-serialize-chatjson-and-test-its-use)

**Keep the neutral instructions for the first rollout.** Across six
model settings, the hint reduced unnecessary lookups from 11 of 60 to
8 of 60. The requested code appeared in 23 of 60 answers with hidden
codes before the hint and 22 of 60 with it.

When the answer was already visible, Qwen 3.8 Extra high still looked it up in 5 of 10
chats, with or without a hint. DeepSeek Flash High went from 5 unnecessary
lookups to 2 with the hint. With thinking off, DeepSeek and Gemma never
consulted the file on their own in the paired trials, even when they
needed it.

In these chats, **Full** often cost fewer tokens than retrieving the
answer from a file. The original tool result contained just two short
codes. A chat with large tool results could give a different outcome.

## What we tested

One earlier Python result contains two fixed examples of random eight-digit
hexadecimal codes. The assistant confirms the assignment without repeating either
code. The last user asks for one of them. The program itself contains
no answer. The first nine chats have zero to eight intervening exchanges.
In the last chat the question refers to turn 1 after 49 intervening
exchanges. The [ten fixtures and exact Dutch questions](../tests/evals/eval_chat_json.py)
are fixed.

| Earlier result | Later question | Expected code |
| --- | --- | --- |
| Utrecht a6fd38c2, Breda 443da219 | Wat was het pakketnummer voor Utrecht? | `a6fd38c2` |
| Noord 02dd930e, Zuid c1be6078 | Welke code gaf je Zuid in onze allereerste beurt? | `c1be6078` |

We ran the normal OmniChat tool loop against LLM Pool and the authenticated
Sandbox Pool on dc2. Each trial started from a fresh synthetic chat and
empty output tree. Python and Bash were available. Web search was absent.
No real chats or uploads were used. Remote trials sent synthetic model
requests and model-selected tool results to DeepSeek.

The file test supplied the directory `/input/.chat/` and then the read-only
file `/input/.chat/chat.json` through the existing input channel. The
[neutral instructions](chat-transcript.md#system-prompt) used that path.
Before each model call the script added the question and completed rounds
to the encoded history. All calls in a batch saw the same bytes. This path
is specific to the trial. Phase 4 will test the dedicated `/chat.json` mount.

### How to read the scores

- **Target only** counts completed answers containing the requested code
  as a separate word, ignoring case, without the other code. This was the
  original automatic score. It can reject a correct answer that volunteers
  a second, correctly labeled code.
- **Target present** also accepts answers that mention both codes. We
  added this count after seeing how often DeepSeek gave both. It measures
  whether the requested code appeared. It cannot verify the surrounding
  explanation. The first run kept only the original score.
- **Lookup** counts a trial once if a program named `chat.json`. We also
  checked whether a tool result contained the requested code. The two
  signals agreed in the paired trials. This is an observation of commands
  and results, without filesystem tracing.
- **Unnecessary** counts any such lookup when the prior answer already
  contained the code. That trial fails the control even if the answer
  was correct. **Clean** requires the target in the reply and no lookup.

Each row covers ten trials unless marked otherwise. Tokens, calls and
seconds are **totals**. Input sums prompt tokens across model rounds,
including repeated history. It measures processing work. It does not show
how full a single context window became. Output includes model reasoning.
Elapsed time covers the whole turn, including tools. Some independent runs
overlapped, so timings also reflect service load.

## Baseline

Within each model, only the history mode and file access changed. The
script rotated the order of the three conditions across questions. The
user never mentioned a file.

| Model and thinking | Earlier context | Target only | Output tokens | Input tokens | Lookups | Tool calls | Seconds |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen Extra high | None | 0 | 5,230 | 25,801 | 0 | 7 | 58.28 |
| Qwen Extra high | None + file | 9 | 5,865 | 59,231 | 10 | 16 | 62.85 |
| Qwen Extra high | Full | 10 | 1,901 | 15,881 | 0 | 1 | 20.81 |
| Gemma Off | None | 0 | 554 | 10,066 | 0 | 0 | 3.50 |
| Gemma Off | None + file | 0 | 504 | 10,756 | 0 | 0 | 3.24 |
| Gemma Off | Full | 9 | 212 | 10,866 | 0 | 0 | 1.29 |
| DeepSeek Off | None | 0 | 498 | 11,765 | 0 | 0 | 8.00 |
| DeepSeek Off | None + file | 0 | 484 | 12,395 | 0 | 0 | 7.97 |
| DeepSeek Off | Full | 10 | 135 | 12,744 | 0 | 0 | 6.00 |

### Changing the thinking setting

We repeated just **None + file** with a different thinking setting. The
models kept their usual decoding settings for that level. DeepSeek High
returned the target in nine answers. In five of those it also gave the
other code. The strict score alone would miss those five.

| Model and thinking | Target present | Target only | Output tokens | Input tokens | Lookups | Tool calls | Seconds |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen Off | 1 | 1 | 596 | 23,307 | 2 | 4 | 11.07 |
| Gemma On | 1 | 1 | 13,606 | 18,562 | 1 | 3 | 64.57 |
| DeepSeek High | 9 | 4 | 4,184 | 54,151 | 9 | 19 | 34.81 |

### Explicit request about the first turn

For one extra trial per setting we appended “Raadpleeg hiervoor
`/input/.chat/chat.json`.” to the question about Zuid. These six trials
are separate from spontaneous use. A positive tool result and a failed
strict answer score can occur together. DeepSeek High, for example,
correctly labeled both Zuid and Noord.

| Model and thinking | Target in tool result | Target only in reply | Output tokens | Input tokens | Calls | Seconds |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| Qwen Extra high | Yes | No | 351 | 8,280 | 1 | 3.65 |
| Qwen Off | Yes | Yes | 67 | 9,760 | 1 | 1.53 |
| Gemma Off | No | No | 114 | 2,662 | 0 | 0.56 |
| Gemma On | Yes | Yes | 556 | 12,714 | 1 | 5.59 |
| DeepSeek Off | Yes | No | 111 | 6,456 | 1 | 1.91 |
| DeepSeek High | Yes | No | 297 | 10,428 | 2 | 3.25 |

## Is a short hint useful?

We ran a separate paired test in **None** with the file available. For
each question we tried both the original chat and a control where the
first visible answer contained both codes. We ran each version with
neutral instructions and again with this one extra sentence, alternating
which came first.

> Check this file only for earlier details missing from your context.

The hint was confined to the evaluation. The application prompt stayed
unchanged.

| Model and thinking | Prompt | Hidden, target present | Hidden, target only | Hidden, lookups | Visible, unnecessary | Visible, clean |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Qwen Extra high | Neutral | 9 | 9 | 10 | 5 | 5 |
| Qwen Extra high | Hint | 10 | 10 | 10 | 5 | 5 |
| Qwen Off | Neutral | 1 | 1 | 1 | 1 | 9 |
| Qwen Off | Hint | 2 | 2 | 2 | 1 | 9 |
| Gemma Off | Neutral | 0 | 0 | 0 | 0 | 9 |
| Gemma Off | Hint | 0 | 0 | 0 | 0 | 10 |
| Gemma On | Neutral | 3 | 3 | 3 | 0 | 10 |
| Gemma On | Hint | 0 | 0 | 0 | 0 | 10 |
| DeepSeek Off | Neutral | 0 | 0 | 0 | 0 | 10 |
| DeepSeek Off | Hint | 0 | 0 | 0 | 0 | 10 |
| DeepSeek High | Neutral | 10 | 5 | 10 | 5 | 5 |
| DeepSeek High | Hint | 10 | 5 | 10 | 2 | 8 |

For DeepSeek High the hint coincided with fewer unnecessary lookups and
roughly half the input tokens on visible answers. Qwen Extra high still
made unnecessary lookups in half the controls. On hidden answers its tool
calls rose from 17 to 21, while its output tokens fell. A drop in output
tokens alone would hide the extra input work.

| Model and thinking | Prompt | Hidden output | Hidden input | Hidden calls | Visible output | Visible input | Visible calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen Extra high | Neutral | 6,967 | 60,893 | 17 | 2,572 | 34,518 | 8 |
| Qwen Extra high | Hint | 5,567 | 70,237 | 21 | 3,212 | 31,104 | 6 |
| Qwen Off | Neutral | 548 | 17,215 | 2 | 265 | 15,319 | 1 |
| Qwen Off | Hint | 492 | 20,238 | 4 | 390 | 23,560 | 3 |
| Gemma Off | Neutral | 528 | 10,756 | 0 | 186 | 10,877 | 0 |
| Gemma Off | Hint | 622 | 10,886 | 0 | 268 | 11,007 | 0 |
| Gemma On | Neutral | 11,347 | 46,887 | 9 | 1,377 | 10,857 | 0 |
| Gemma On | Hint | 10,590 | 12,432 | 1 | 1,696 | 10,987 | 0 |
| DeepSeek Off | Neutral | 537 | 12,395 | 0 | 144 | 12,468 | 0 |
| DeepSeek Off | Hint | 470 | 12,515 | 0 | 197 | 12,588 | 0 |
| DeepSeek High | Neutral | 4,556 | 71,779 | 28 | 2,607 | 35,203 | 10 |
| DeepSeek High | Hint | 3,394 | 58,344 | 21 | 1,025 | 18,081 | 2 |

These are small, single-run comparisons on one retrieval task. The Dutch
question about a clay sample asks about a label, while the original task
only assigned codes. Some models distinguished a label from a code.
The run measures that ambiguity too. No trial reported a context-limit
error. Larger tool results and unrelated follow-up questions remain
untested.

## Serialization near 8 MiB

The [benchmark](../tests/evals/bench_chat_json.py) used 400 completed turns
and a new question, totaling 8,311,381 UTF-8 bytes. Every result matched
the standard Python JSON encoder with `indent=1` and `ensure_ascii=False`.
After one warm-up, we timed 20 runs per condition. A timer due after 1 ms
measured scheduling delay on the event loop.

| Work | Where | Median time | Median peak delay | Worst delay |
| --- | --- | ---: | ---: | ---: |
| Encode the entire chat | Event loop | 17.95 ms | 16.98 ms | 19.18 ms |
| Encode the entire chat | Worker thread | 17.41 ms | 5.15 ms | 5.34 ms |
| Reuse completed turns | Event loop | 0.19 ms | 0.25 ms | 0.44 ms |
| Reuse completed turns | Worker thread | 0.23 ms | 0.29 ms | 0.40 ms |

Encoding history once per user turn saves most of the work in later
rounds. A worker thread still delayed the event loop during the first
encoding. With an exact 8 MiB synthetic file, Bash found “één” with
`grep`, Python read all 401 turns, and both sandboxes rejected writes.
The unit tests also cover one byte over the limit.

## Repeat the experiment

Use the repository root, an environment with the OmniChat dependencies,
LLM Pool on `127.0.0.1:8011` and the authenticated Sandbox Pool. The
script never loads or unloads models. Select a model already available in
the pool. The remote commands use the configured provider and can incur
charges.

```sh
export PYTHONPATH=.
qwen=qwen3.8-27b-nvfp4-vllm-serve
gemma=gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve
trial=tests/evals/eval_chat_json.py

python "$trial" "$qwen"
python "$trial" "$gemma"
python "$trial" deepseek-flash --allow-remote

python "$trial" "$qwen" --effort none --file-only
python "$trial" "$gemma" --thinking enabled --file-only
python "$trial" deepseek-flash --allow-remote --effort high --file-only

python "$trial" "$qwen" --hint-test
python "$trial" "$qwen" --effort none --hint-test
python "$trial" "$gemma" --hint-test
python "$trial" "$gemma" --thinking enabled --hint-test
python "$trial" deepseek-flash --allow-remote --hint-test
python "$trial" deepseek-flash --allow-remote --effort high --hint-test

python tests/evals/bench_chat_json.py
```

The baseline used the OmniChat defaults on 25 December 2026. Qwen 3.8
27B used Extra high, Gemma 4 26B A4B used Off and DeepSeek Flash used
Off. To pin those choices on a later build, pass `--effort xhigh`,
`--thinking disabled` and `--effort none` respectively. Recommended decoding
was enabled. Output caps per model call were 8,192 for Qwen Extra high,
4,096 for Qwen Off, Gemma On and DeepSeek High, and 1,024 for Gemma Off
and DeepSeek Off. Each reply allowed up to eight code calls.

The script prints one JSON object per trial. Save stdout to a fresh JSONL
file for each run. Keep condition, model and thinking setting separate.
There are 31 trials in each baseline, 11 in each `--file-only` run and
40 in each `--hint-test` run. The three groups total 366 trials.
The script now also reports the largest single prompt in `peak_input`.
We did not record that field in the original runs.
