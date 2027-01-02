# How much Bash output should the model see?

**Design · 2 January 2027 · step 1 installed, step 2 built and compared**

Sandbox Pool used to keep the first 16 KiB of a program's stdout and throw
the rest away. The last line, often the result, was the first thing lost.
Results that fit can still cost a small model a large part of its context.

We propose two small steps and keep a larger one for later.

1. **Sandbox Pool keeps the start and end of stdout,** as it already does
   for stderr. The limits and the protocol stay the same.
2. **OmniChat shortens each result to a token budget** that fits the
   model's context window, again keeping the start and end.
3. **Later, if needed, the pool returns up to 1 MiB** and OmniChat does all
   the shortening. This needs a new protocol version.

## A lost verdict

In a benchmark run, Glimmer wrote a script that checked its own files. It
printed a `PASS` or `FAIL` line per check and ended with `ALL_OK` or
`SOME FAILURES`. The output passed 16 KiB, so the verdict never arrived.
Glimmer's reasoning in the next round began:

> Truncated but seemed all pass.

All checks it could see had passed. A failure further down would have gone
unnoticed.

With step 1 the model would see something like this. The count and the last
lines are illustrative.

```
PASS /output/screening_ledger.csv no BOM
PASS ledger header matches template order
…
[... output shortened, 9213 bytes omitted ...]
…
PASS included_studies distinct study_id among included
ALL_OK
```

## What happened before these steps

| Step | Where | Limit |
| --- | --- | --- |
| Capture | Pool, `execution.py` | Stops the job at 64 KiB of stdout and stderr together. A stopped job also loses its changes to `/output/`. |
| Shorten stdout | Pool, `execution.py` | First 16 KiB |
| Shorten stderr | Pool, `execution.py` | Start and end within 4 KiB, with a gap marker |
| Receive | [client.py](../app/upstreams/sandbox/client.py) | Rejects a result above those two limits |
| Show, store and send to the model | [bash.py](../app/agent/tools/bash.py), [tool_batch.py](../app/agent/tool_batch.py) | Same text everywhere, plus `truncated` flags |

After a timeout the model sees only "Bash timed out." This design does not
change that.

### How often it matters

We replayed every Bash result stored by the trial instance on 2 January,
counting stdout and stderr as the JSON text the model receives. The runs
are benchmark tasks with many repeats, so the shares say little about
ordinary chats.

| Estimated tokens | Glimmer, 566 results | Already cut by the pool | Complete today | DeepSeek Flash, 359 results |
| --- | ---: | ---: | ---: | ---: |
| Above 2,048 | 160 | 14 | 146 | 20 |
| Above 4,096 | 34 | 14 | 20 | 4 |
| Above 8,192 | 1 | 1 | 0 | 0 |

- **Bytes are a poor measure of context.** The 14 results cut at 16 KiB
  cost between 5,225 and 8,937 estimated tokens each. Plain prose of
  that size would cost about 4,096.
- **One of the 925 jobs hit the 64 KiB stop.** It ran `ls -Rla` from the
  root directory. The commands after it never ran.

## Step 1. The pool keeps the end of stdout

Use the existing start-and-end rule for both streams. One marker serves
both and says how much is missing, such as
`[... output shortened, 9213 bytes omitted ...]`. The pool counts the
escaped text between the two parts, so the number is exact. The separate
rule for stdout in `execution.py` disappears. One unit test, one check in
`live_smoke.py` and the text in the pool's `design.md` change too.

Long check output comes back as 16 KiB with the final `ALL_OK` in place.
The pool's 49 unit tests pass.

- **OmniChat needs no change.** Sizes, fields and protocol tag stay the
  same, so the pool can be installed on its own.
- **If the pool stops a job at 64 KiB,** the model sees the start and the
  last text before the stop, with `stopped: true` as today.
- **The isolation does not change.**

Run the live and lifecycle tests during installation on dc2, as in earlier
pool installations. The offline VM on dc2 contains neither gVisor nor
RootlessKit, so it cannot run them. Install while no jobs are running, keep
the old launcher and put it back if a test fails.

## Step 2. OmniChat shortens to a token budget

### Budget

The budget says how much room one call may take. Use the formula from
[history pagination](history-search-and-pagination.md#page-size-by-estimated-tokens):
one sixteenth of the context window, at most 8,192 tokens, and 4,096 when
the window is unknown. The window is already a number of tokens, so this
step estimates nothing.

| Context window | Tokens per call | Eight calls |
| ---: | ---: | ---: |
| 32,768 | 2,048 | 16,384 |
| 65,536 | 4,096 | 32,768 |
| 262,144 | 8,192 | 65,536 |

Eight is the default number of Bash calls per reply. They can fill half of
a 32K or 65K window. Six full history pages on top of that would leave too
little room for the answer. The existing context checks still apply, and
this design does not shrink earlier results inside a reply.

**This also shortens results that arrive complete today.** In the replay
that is 20 of Glimmer's 566 results at 4,096 tokens. A 2,048-token budget
would affect 146 of them. They lose their middle and the model gains
context. Whether its answers suffer is the question for the
[model comparison](#2b-compare-with-models).

### Counting

Count the output with the existing
[`prose_tokens`](../app/agent/history/tokens.py), the
[measured fallback](compaction-token-estimates.md#fallback) for text
without a token count. Apply it to the JSON text that
[the tool batch](../app/agent/tool_batch.py) sends. The exact count is only
known after the next model call, which is too late for cutting.

We compared it with the real growth of the prompt in the stored runs, for
rounds with at least 4,000 bytes of Bash results.

| Estimate divided by real tokens | Rounds | 5th percentile | Median | 95th percentile |
| --- | ---: | ---: | ---: | ---: |
| Glimmer, `prose_tokens` | 256 | 1.05 | 1.13 | 1.27 |
| DeepSeek Flash, `prose_tokens` | 53 | 1.03 | 1.12 | 1.21 |
| Glimmer, bytes ÷ 4 | 256 | 0.66 | 0.83 | 0.98 |

It counts about an eighth too many, so results normally stay within budget.
Bytes ÷ 4 would usually count too few.

### Dividing it over stdout and stderr

Stderr may use a quarter of the budget plus whatever stdout leaves. Stdout
gets everything stderr does not use. A failed script often writes only to
stderr and then has the whole budget.

Bash may not import `prose_tokens` from the history package. The
[tool loop](../app/agent/tool_loop.py) therefore gives Bash two things: the
budget as a number, and `prose_tokens` as the function that counts the
output. It takes the window from `options["context_limit_tokens"]`, which
is set in every history mode. The history tools need the same two things.
Both should use one function for the budget and receive them the same way.
Step 2a adds `result_budget` next to `prose_tokens` and passes both with
`limit_output`.

### Shortening rules

1. Leave text within its budget unchanged.
2. Otherwise give half to the start and half to the end, after setting
   aside room for the marker.
3. Cut at a line break if that keeps at least half of the part. Otherwise
   cut between characters. One very long line must not empty the result.
4. Put the same marker on its own line in the gap, with the number of bytes
   OmniChat removed. If the pool's flag says that it shortened this stream
   too, write "at least", because this cut usually replaces the pool's own
   marker. Two markers can remain in a large window, and both are then
   correct.
5. Never interpret the text. It is untrusted program output.

Keep the fields `truncated`, `stopped`, `stdout_truncated` and
`stderr_truncated`, and set them for cuts on either side. The Inspector
already shows "output shortened" for `truncated`. A program can print a
fake marker, so only the fields count as the signal.

### Where it runs

Shorten in `Bash.finish()`, without a worker thread. Files are saved
before that point. A wait between saving files and recording the result
would let Stop keep the changed file and lose the turn. The text is at most
20 KiB, so the work is negligible.

### What we store

Store and show the shortened text, as today. The turn record, browser,
Inspector, Temporary Chat budget and model all get the same version.

### Reading the omitted part

Leave this out for now. `/input/` is read-only and commands can run again,
so a model can repeat the command with `grep`, `sed` or `head`. Both models
did so in the [comparison](#2b-compare-with-models). A tool for reading on
is a [later step](#reading-on-with-read_output).

### Tool description

Replace "Print only the needed result, up to 16 KiB per call." with:

> Print only the needed result. Long output keeps its start and end, with
> the omitted part marked.

This changes the prompt of every chat that has Bash.

## Phases

Use one branch, PR and review per phase.

### 1. Keep the end of stdout in the pool

- [x] Change the rule, marker, tests and design text.
- [x] Install on dc2 when no jobs are running and run the live and
      lifecycle tests. Keep the old launcher for rollback.

### 2a. Shorten in OmniChat

- [x] Add `result_budget`. The history pagination branch waits for it.
- [x] Add the shortening function and the tool description.
- [x] Test exact boundaries, one long line, multibyte text, JSON escapes,
      empty streams, stderr alone, both streams full, a pool marker in the
      middle and an unknown window.
- [x] Replay the stored results. Every result stays within its budget.

### 2b. Compare with models

Compare **complete, as today** with **start and end at 2,048 tokens**. Keep
every output below 16 KiB, so the pool cuts nothing. Use two copies of
the app that differ only in the budget.

| Question | Where the answer is |
| --- | --- |
| Did my checks pass? | Last line after many `PASS` lines |
| What is the value for one row? | Middle of a long table, inside the omitted part |
| What does the header say? | First lines |
| Why did the script fail? | Traceback at the end, with stderr sent to stdout |

Run each question twice per method with Glimmer and Gemma 4, 32 short
replies in total. Record the answer, repeated commands, prompt tokens and
whether the model claims to have seen everything. Repeat any disagreement
before deciding. Glimmer's own budget is 4,096 tokens in a 65K window, so
repeat a poor result at that size before rejecting the design for it.

- [x] Run the comparison. All 32 answers were correct.

| Model | Output | Correct | Bash calls | Prompt tokens |
| --- | --- | ---: | ---: | ---: |
| Gemma 4 | Complete | 8 of 8 | 8 | 55,413 |
| Gemma 4 | Start and end | 8 of 8 | 10 | 35,183 (−37%) |
| Glimmer 1.5 | Complete | 8 of 8 | 10 | 60,429 |
| Glimmer 1.5 | Start and end | 8 of 8 | 13 | 49,189 (−19%) |

- When the row was in the omitted part, both models fetched it with `grep`.
  No model invented a value.
- Asked whether all checks passed, Gemma 4 answered "no" both ways. Only
  with complete output did it also name the failed check. Glimmer looked
  the name up itself.
- The commands were quick and could be repeated. This rules out a clear
  failure. It cannot prove that the two are equally good.

Merge step 2 only after this comparison and after step 1 is installed.
Before step 1, OmniChat would keep the end of a text that is not the real
end.

### Size

| Phase | Production Python, net lines without blanks and comments |
| --- | ---: |
| 1. Pool | 0 |
| 2a. OmniChat | +40 |

## Later: full output from the pool

In this step the pool stops shortening. It returns up to 1 MiB of raw
output and OmniChat does all the cutting. The pool then has one hard limit
and OmniChat one rule.

Build it if jobs regularly hit the 64 KiB stop, if large-context models
need more than 16 KiB, or if models need to page through omitted output.
None of these showed up in the replay. At 8,192 tokens only one result was
over budget, and DeepSeek Flash never reached 16 KiB.

What we know so far:

- **Protocol.** Send text as counted bytes after the JSON frame, also for
  stopped jobs, under a new tag `volatile-v4`. As JSON, 1 MiB of raw output
  became up to 6 MiB.
- **Lengths.** Escaping can enlarge text four times. Check the sum of both
  lengths against 4 MiB before reading, read everything, then check the
  characters in a worker thread.
- **Memory.** Escaping 1 MiB briefly needs up to 72 MiB of working memory,
  because Python keeps a small object per character until the text is
  joined. The result itself is at most 6 MiB as JSON. The pool may use
  3 GiB.
- **Diagnostics.** Runtime messages share the program's stderr. More of
  them could reach OmniChat than today's 4 KiB.
- **Switching.** Every OmniChat on the pool must switch at the same moment,
  including a trial instance. Otherwise its Bash stops working.
- **A second pool for testing** would need its own account, subordinate UID
  range, unit, socket and directories, with names derived from one instance
  name in the launcher, its child processes, the storage checks and the
  live tests. An overlapping UID range would break the main pool too. To
  see how a model handles longer output, replay a recorded result first.

### Reading on with `read_output`

With the full output in OmniChat, a model could read the omitted part
without running the program again.

```json
{"name": "read_output", "arguments": {"output_id": "o3", "offset": 8192}}
```

- **Paging** follows `read_history`, with the same budget per page and a
  `next_offset`.
- **Storage.** The full output stays in memory until the reply ends. It adds
  no files to `/output/`. SQLite gets only what the model received.
- **Fields.** Give `output_id` and `next_offset` as separate fields. A
  program can print a fake marker.
- **Value.** It helps most with commands that are slow, have side effects or
  give a different result each time. With today's pool it could reach at
  most 16 KiB of stdout, so build it together with the 1 MiB step.
- **Cost.** Every chat with Bash gets one more tool in its prompt, and a
  small model one more choice.

## Out of scope

- Shrinking earlier tool results inside one reply.
- A scratch directory that survives between calls.
- A second execution slot in one pool.
- Limits on the number of Bash calls.

## Decisions for the maintainer

1. **Small steps first?** We recommend steps 1 and 2 now and full output
   later. Together they fix the lost verdict and the token cost without a
   new protocol or a second pool.
2. **Same budget as history?** We recommend yes, provided the comparison
   shows no clear loss. The price is the middle of some results that are
   complete today.
3. **Build a trial pool?** We recommend no for this design. Keeping
   benchmark runs out of the normal queue is a separate reason and a
   separate choice.
