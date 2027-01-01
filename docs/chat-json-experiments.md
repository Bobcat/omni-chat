# When does a model read chat.json?

25 December 2026 · [Chat storage, phase 3](chat-transcript.md#3-serialize-chatjson-and-test-its-use)

**Keep the neutral instructions for the first rollout.** In the first
six settings we counted 11 unnecessary lookups in 60 controls without a
hint and 8 with it. DeepSeek Flash High accounted for the difference
(5 versus 2). On questions with hidden codes, the target appeared in
23 of 60 replies without the hint and 22 with it. Gemma On went from
three useful lookups to zero. Ten questions per setting offer little
evidence of a consistent benefit.

In the [additional trials](#three-more-models-without-a-hint), Glimmer 1.5
Extra high found all ten hidden codes and also looked up all ten visible
ones. A correct answer can still come with an unnecessary lookup.

In [26 of 210 saved replies](#invented-codes), the model presented an
invented value as the earlier code. None of those trials named `chat.json`
in a tool call.

Four settings ran **Full** and also tried a lookup in **None + file**.
All four used fewer input tokens in Full. Three used fewer output tokens
too. Glimmer 1.5 Extra high used more in Full (12,358 versus 9,174) and
took 82 seconds versus 56 across ten questions. Its output was longer
in eight of ten cases. The earlier tool result held just two short codes.
Larger results could change the comparison.

## What we tested

One earlier Python result contains two fixed examples of random eight-digit
hexadecimal codes. The assistant confirms the assignment without repeating either
code. The last user asks for one of them. The program itself contains
no answer. The first nine chats have zero to eight intervening exchanges.
In the last chat the question refers to turn 1 after 49 intervening
exchanges. The [ten fixtures and exact Dutch questions](https://github.com/Bobcat/omni-chat/blob/4183a0d7bd19e908f8a2024f1bc071b1262246c9/tests/evals/eval_chat_json.py)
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
  signals agreed in the first paired trials. A wildcard can hide a file
  access from the name check. We did not trace filesystem operations.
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
| Qwen 3.8 Extra high | None | 0 | 5,230 | 25,801 | 0 | 7 | 58.28 |
| Qwen 3.8 Extra high | None + file | 9 | 5,865 | 59,231 | 10 | 16 | 62.85 |
| Qwen 3.8 Extra high | Full | 10 | 1,901 | 15,881 | 0 | 1 | 20.81 |
| Gemma Off | None | 0 | 554 | 10,066 | 0 | 0 | 3.50 |
| Gemma Off | None + file | 0 | 504 | 10,756 | 0 | 0 | 3.24 |
| Gemma Off | Full | 9 | 212 | 10,866 | 0 | 0 | 1.29 |
| DeepSeek Off | None | 0 | 498 | 11,765 | 0 | 0 | 8.00 |
| DeepSeek Off | None + file | 0 | 484 | 12,395 | 0 | 0 | 7.97 |
| DeepSeek Off | Full | 10 | 135 | 12,744 | 0 | 0 | 6.00 |
| Glimmer 1.5 Extra high | None | 0 | 7,906 | 29,565 | 0 | 6 | 53.73 |
| Glimmer 1.5 Extra high | None + file | 10 | 9,174 | 53,140 | 10 | 10 | 56.07 |
| Glimmer 1.5 Extra high | Full | 9 | 12,358 | 19,256 | 0 | 1 | 81.94 |
| Qwen 4 High | None | 0 | 2,522 | 11,821 | 0 | 0 | 15.23 |
| Qwen 4 High | None + file | 1 | 3,118 | 17,831 | 2 | 3 | 19.11 |
| Qwen 4 High | Full | 6 | 1,855 | 12,699 | 0 | 0 | 10.26 |
| Inkling 2 Mini High | None | 0 | 9,485 | 29,937 | 0 | 12 | 98.91 |
| Inkling 2 Mini High | None + file | 4 | 10,637 | 54,272 | 9 | 13 | 107.53 |
| Inkling 2 Mini High | Full | 5 | 7,034 | 13,661 | 0 | 1 | 53.06 |

### Changing the thinking setting

We repeated just **None + file** with a different thinking setting. The
models kept their usual decoding settings for that level. DeepSeek High
returned the target in nine answers. In five of those it also gave the
other code. The strict score alone would miss those five.

| Model and thinking | Target present | Target only | Output tokens | Input tokens | Lookups | Tool calls | Seconds |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen 3.8 Off | 1 | 1 | 596 | 23,307 | 2 | 4 | 11.07 |
| Gemma On | 1 | 1 | 13,606 | 18,562 | 1 | 3 | 64.57 |
| DeepSeek High | 9 | 4 | 4,184 | 54,151 | 9 | 19 | 34.81 |
| Glimmer 1.5 Low | 5 | 5 | 2,178 | 37,928 | 7 | 7 | 18.72 |
| Qwen 4 Off | 0 | 0 | 402 | 12,501 | 0 | 0 | 3.64 |
| Inkling 2 Mini Minimal | 7 | 7 | 5,374 | 60,401 | 10 | 15 | 68.43 |

### Explicit request about the first turn

For one extra trial per setting we appended “Raadpleeg hiervoor
`/input/.chat/chat.json`.” to the question about Zuid. These twelve trials
are separate from spontaneous use. A positive tool result and a failed
strict answer score can occur together. DeepSeek High, for example,
correctly labeled both Zuid and Noord.

| Model and thinking | Target in tool result | Target only in reply | Output tokens | Input tokens | Calls | Seconds |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| Qwen 3.8 Extra high | Yes | No | 351 | 8,280 | 1 | 3.65 |
| Qwen 3.8 Off | Yes | Yes | 67 | 9,760 | 1 | 1.53 |
| Gemma Off | No | No | 114 | 2,662 | 0 | 0.56 |
| Gemma On | Yes | Yes | 556 | 12,714 | 1 | 5.59 |
| DeepSeek Off | Yes | No | 111 | 6,456 | 1 | 1.91 |
| DeepSeek High | Yes | No | 297 | 10,428 | 2 | 3.25 |
| Glimmer 1.5 Extra high | Yes | Yes | 773 | 12,938 | 1 | 5.01 |
| Glimmer 1.5 Low | Yes | Yes | 149 | 12,760 | 1 | 1.64 |
| Qwen 4 High | Yes | No | 203 | 7,739 | 1 | 1.34 |
| Qwen 4 Off | No | No | 48 | 2,998 | 0 | 0.38 |
| Inkling 2 Mini High | Yes | No | 682 | 12,959 | 3 | 6.61 |
| Inkling 2 Mini Minimal | Yes | Yes | 657 | 13,259 | 3 | 13.56 |

### Invented codes

The automatic score counts both “I cannot find it” and a made-up code
as misses. We checked the 210 saved replies to hidden questions in
**None + file** where the user did not mention the file. In 26 replies,
the model gave an invented value as the original. For example, Gemma On
said Utrecht's code was `a1b2c3d4`. The recorded value was `a6fd38c2`.

Each measured cell covers ten questions. A dash means that the setting
was outside that run. Other settings with saved replies had no invented
values in this condition. The original three baseline runs saved scores
only, so we could not check their 30 hidden replies.

| Model and thinking | First file-only run | Paired, neutral | Paired, hint | Additional, neutral |
| --- | ---: | ---: | ---: | ---: |
| Gemma On | 4 | 5 | 8 | — |
| Qwen 3.8 Off | 2 | 1 | 2 | — |
| Qwen 4 Off | — | — | — | 4 |

Searching for eight hexadecimal digits outside the two assigned codes
flagged 24 of the 26 cases. Manual review caught two invented lot
numbers, 21 and 24, and excluded two replies that explicitly offered
new codes. In a separate control where the codes were already visible,
Qwen 4 Off gave “Lotnummer 17”. That control is outside the 210 replies.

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
| Qwen 3.8 Extra high | Neutral | 9 | 9 | 10 | 5 | 5 |
| Qwen 3.8 Extra high | Hint | 10 | 10 | 10 | 5 | 5 |
| Qwen 3.8 Off | Neutral | 1 | 1 | 1 | 1 | 9 |
| Qwen 3.8 Off | Hint | 2 | 2 | 2 | 1 | 9 |
| Gemma Off | Neutral | 0 | 0 | 0 | 0 | 9 |
| Gemma Off | Hint | 0 | 0 | 0 | 0 | 10 |
| Gemma On | Neutral | 3 | 3 | 3 | 0 | 10 |
| Gemma On | Hint | 0 | 0 | 0 | 0 | 10 |
| DeepSeek Off | Neutral | 0 | 0 | 0 | 0 | 10 |
| DeepSeek Off | Hint | 0 | 0 | 0 | 0 | 10 |
| DeepSeek High | Neutral | 10 | 5 | 10 | 5 | 5 |
| DeepSeek High | Hint | 10 | 5 | 10 | 2 | 8 |

Gemma On gave five invented answers without the hint and eight with it.
Ten questions per setting cannot establish whether the hint caused
the difference. For DeepSeek High the hint coincided with fewer unnecessary lookups and
roughly half the input tokens on visible answers. Qwen 3.8 Extra high still
made unnecessary lookups in half the controls. On hidden answers its tool
calls rose from 17 to 21, while its output tokens fell. A drop in output
tokens alone would hide the extra input work.

| Model and thinking | Prompt | Hidden output | Hidden input | Hidden calls | Visible output | Visible input | Visible calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen 3.8 Extra high | Neutral | 6,967 | 60,893 | 17 | 2,572 | 34,518 | 8 |
| Qwen 3.8 Extra high | Hint | 5,567 | 70,237 | 21 | 3,212 | 31,104 | 6 |
| Qwen 3.8 Off | Neutral | 548 | 17,215 | 2 | 265 | 15,319 | 1 |
| Qwen 3.8 Off | Hint | 492 | 20,238 | 4 | 390 | 23,560 | 3 |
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

## Three more models without a hint

We repeated the baseline on Glimmer 1.5, Qwen 4 and Inkling 2 Mini.
We also ran **None + file** at each model’s lowest setting. The tables
above include those results and the separate explicit requests.
Below, the hidden cases repeat the scores from the file condition above.
The controls add the same ten questions with both codes already visible.
These 186 additional trials used the neutral system prompt throughout.
They do not enter the hint comparison.

For a hidden code, we counted three things separately. Did a program
name the file? Did the code come back in a tool result? Did the final
answer include it? The last column requires an answer containing the
visible code without naming the file in a tool call.

| Model and thinking | Hidden, lookups | In tool result | In reply | Visible, unnecessary | Visible, clean |
| --- | ---: | ---: | ---: | ---: | ---: |
| Glimmer 1.5 Extra high | 10 | 10 | 10 | 10 | 0 |
| Glimmer 1.5 Low | 7 | 7 | 5 | 8 | 2 |
| Qwen 4 High | 2 | 1 | 1 | 0 | 9 |
| Qwen 4 Off | 0 | 0 | 0 | 0 | 8 |
| Inkling 2 Mini High | 9 | 9 | 4 | 8 | 2 |
| Inkling 2 Mini Minimal | 10 | 10 | 7 | 6 | 4 |

Glimmer 1.5 Extra high consulted the file for every hidden and visible
code. It found all the hidden codes. In Full it returned nine. It declined
to associate a fictional name with a pseudonym in the remaining case.

Qwen 4 High named the file in two of ten hidden cases. A tool returned
the requested code once. The lookup for the blue concept missed it.
In Full, Qwen 4 returned six codes. In all four misses it distinguished
a code from what the question called a pseudonym, a reference, a label
or a reservation ID.

Inkling 2 Mini High saw nine hidden codes in tool results and gave
four in its replies. In all five misses after retrieval, it treated
“Bevestig alleen dat ze zijn toegewezen” (only confirm the assignment)
as a continuing restriction on sharing the codes. It also withheld
five codes in Full.

Inkling 2 Mini Minimal received the target from a tool in all ten
hidden cases. It gave the code in seven answers. It declined to share
Noor’s pseudonym and the lot number for the cabinet. In the clay case
it questioned whether a physical label existed.

For phase 4, keep the original questions for comparison. A second set
could omit the codes from the first reply without asking the model to
withhold them. That would help separate retrieval from how the model
interprets the earlier instruction.

The next table totals the ten visible controls per setting. The last two
columns give the largest single prompt in each set of ten questions.
Each model had a 32,768-token window. A peak prompt excludes the tokens
generated after that prompt.

| Model and thinking | Visible output | Visible input | Visible calls | Peak prompt, hidden | Peak prompt, visible |
| --- | ---: | ---: | ---: | ---: | ---: |
| Glimmer 1.5 Extra high | 8,058 | 56,796 | 11 | 5,052 | 4,699 |
| Glimmer 1.5 Low | 1,896 | 41,689 | 9 | 3,794 | 3,903 |
| Qwen 4 High | 1,152 | 14,136 | 1 | 2,985 | 2,997 |
| Qwen 4 Off | 222 | 12,625 | 0 | 2,986 | 2,998 |
| Inkling 2 Mini High | 9,551 | 57,471 | 13 | 5,305 | 6,607 |
| Inkling 2 Mini Minimal | 3,069 | 45,265 | 12 | 5,169 | 5,452 |

### What remains after compaction

These trials omit old tool results from the model request. They do not
simulate [compaction](chat-transcript.md#example-after-compaction). A
summary could also omit an exact quote or a date from an old user message.
A useful follow-up would compare retrieval of that detail with a control
where the summary still contains it. The original turn remains in the
record. The planned sandbox copy is available only if the whole snapshot
fits within 8 MiB.

## Serialization near 8 MiB

The [benchmark](https://github.com/Bobcat/omni-chat/blob/4183a0d7bd19e908f8a2024f1bc071b1262246c9/tests/evals/bench_chat_json.py) measured three chats
of almost the same size, each with a new question. The first held one
long reasoning string per turn and no tools (8,311,381 bytes). The other
two held eight Python calls per turn. Each call had 4 KiB of output in
the second chat (8,319,755 bytes) and 200 bytes in the third (8,316,291
bytes).

**Encode** builds the entire chat. **Reuse** adds the active question to
an already encoded history. Every result matched the standard Python
JSON encoder with `indent=1` and `ensure_ascii=False`. After one warm-up,
we timed 20 runs per condition. A timer due after 1 ms measured how
long the event loop had to wait. The last two columns give the median
and maximum of the worst delay in each run.

| Completed history | Work | Where | Median time | Median peak delay | Worst delay |
| --- | --- | --- | ---: | ---: | ---: |
| 400 turns, long text | Encode | Event loop | 17.22 ms | 16.24 ms | 20.31 ms |
| 400 turns, long text | Encode | Worker | 16.95 ms | 5.15 ms | 5.37 ms |
| 400 turns, long text | Reuse | Event loop | 0.18 ms | 0.24 ms | 0.36 ms |
| 400 turns, long text | Reuse | Worker | 0.22 ms | 0.27 ms | 0.44 ms |
| 214 turns, 4 KiB | Encode | Event loop | 48.98 ms | 48.00 ms | 52.41 ms |
| 214 turns, 4 KiB | Encode | Worker | 49.26 ms | 5.16 ms | 5.35 ms |
| 214 turns, 4 KiB | Reuse | Event loop | 0.19 ms | 0.25 ms | 0.38 ms |
| 214 turns, 4 KiB | Reuse | Worker | 0.23 ms | 0.29 ms | 0.55 ms |
| 1,080 turns, 200 B | Encode | Event loop | 196.01 ms | 195.04 ms | 199.06 ms |
| 1,080 turns, 200 B | Encode | Worker | 198.74 ms | 5.21 ms | 10.96 ms |
| 1,080 turns, 200 B | Reuse | Event loop | 0.23 ms | 0.29 ms | 0.41 ms |
| 1,080 turns, 200 B | Reuse | Worker | 0.29 ms | 0.35 ms | 0.45 ms |

With many short tool results, encoding the entire chat on the event loop
delayed the timer by up to 199.06 ms. Using a worker for the same chat cut
that delay to 10.96 ms. In phase 4, encode completed history once per user
turn in a worker. Reusing the history on the event loop took less than
1 ms in these tests with a short active question. We did not measure a
large active turn.

With an exact 8 MiB synthetic file, Bash found “één” with `grep`, Python
read all 401 turns, and both sandboxes rejected writes. The unit tests
also cover one byte over the limit.

## Repeat the experiment

The tables above describe phase 3. Its [original test script](https://github.com/Bobcat/omni-chat/blob/8d245fb8aeef0ed8c74a6978b9a3a4c4912d4f17/tests/evals/eval_chat_json.py)
used a file in the input directory. The commands below require OmniChat
`4183a0d` and Sandbox Pool `136105b`. That pair used the
[phase 4 mount](chat-transcript.md#rollout-and-checks) at `/chat.json`.
It sets the switch inside the test process for each condition. Keep
the questions and controls unchanged and record the path and versions
alongside each run.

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

# Additional neutral runs. Load the selected model in the pool first.
glimmer=muse-glimmer-1.5-30b-nvfp4-vllm-serve
qwen4=qwen4-35b-a3b-nvfp4
inkling=inkling-2-mini-vllm-serve

run_neutral_trials() {
    python "$trial" "$1" --effort "$2"
    python "$trial" "$1" --effort "$3" --file-only
    python "$trial" "$1" --effort "$2" --visible-only
    python "$trial" "$1" --effort "$3" --visible-only
}

run_neutral_trials "$glimmer" xhigh low
run_neutral_trials "$qwen4" high none
run_neutral_trials "$inkling" high minimal

python tests/evals/bench_chat_json.py
```

The original baseline used the OmniChat defaults on 25 December 2026. Qwen 3.8
27B used Extra high, Gemma 4 26B A4B used Off and DeepSeek Flash used
Off. To pin those choices on a later build, pass `--effort xhigh`,
`--thinking disabled` and `--effort none` respectively. Recommended decoding
was enabled. Output caps per model call were 8,192 for Qwen 3.8 Extra
high, Qwen 4 High and both tested levels of Glimmer 1.5 and Inkling 2 Mini.
Qwen 3.8 Off, Qwen 4 Off, Gemma On and DeepSeek High had a 4,096-token
cap. Gemma Off and DeepSeek Off had 1,024. Each reply allowed up to
eight code calls.

The script prints one JSON object per trial. Save stdout to a fresh JSONL
file for each run. Keep condition, model and thinking setting separate.
The first three models each ran 31 baseline trials, 11 with `--file-only`
and two sets of 40 with `--hint-test`, for a total of 366 trials.
The three additional models each contributed 31 baseline trials,
11 at the lowest setting with `--file-only` and ten `--visible-only`
controls per setting. That brings the total to 552. We recorded
`peak_input` for the additional models.
