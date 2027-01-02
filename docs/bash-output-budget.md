# How much Bash output should the model see?

**Design · 2 January 2027 · nothing built**

Today Sandbox Pool keeps the first 16 KiB of a program's stdout and throws
the rest away. The last line, often the result, is the first thing lost.

The proposal has two parts.

- **OmniChat decides what the model sees.** It keeps the start and the end
  of long output, marks the gap and sizes the result in estimated tokens
  for the model's context window.
- **Sandbox Pool returns everything up to 1 MiB.** It keeps its hard stop
  and no longer shortens text.

OmniChat can build and test its part on the current pool. Real use needs
both. Above 16 KiB the end is already gone when OmniChat receives the
result.

## A lost verdict

In a benchmark run, Glimmer wrote a script that checked its own files. It
printed a `PASS` or `FAIL` line per check and ended with `ALL_OK` or
`SOME FAILURES`. The output passed 16 KiB, so the verdict never arrived.
Glimmer's reasoning in the next round began:

> Truncated but seemed all pass.

All checks it could see had passed. A failure further down would have gone
unnoticed.

With this design the model would see something like this. The numbers and
the last lines are illustrative.

```
PASS /output/screening_ledger.csv no BOM
PASS ledger header matches template order
…
[... 96 lines, 7 KiB omitted ...]
…
PASS included_studies distinct study_id among included
ALL_OK
```

## What happens today

| Step | Where | Limit |
| --- | --- | --- |
| Capture | Pool, `execution.py` | Stops the job at 64 KiB of stdout and stderr together. A stopped job also loses its changes to `/output/`. |
| Shorten stdout | Pool, `execution.py` | First 16 KiB |
| Shorten stderr | Pool, `execution.py` | Start and end within 4 KiB, with a gap marker |
| Receive | [client.py](../app/upstreams/sandbox/client.py) | Rejects a result above those two limits |
| Show, store and send to the model | [bash.py](../app/agent/tools/bash.py), [tool_batch.py](../app/agent/tool_batch.py) | Same text everywhere, plus `truncated` flags |

Stderr already keeps its end. Only stdout loses it.

### How often it matters

We replayed every Bash result stored by the trial instance on 2 January,
counting stdout and stderr as the JSON text the model receives. The runs
are benchmark tasks with many repeats, so the shares say little about
ordinary chats.

| Estimated tokens | Glimmer, 566 results | Of which the pool had already cut | DeepSeek Flash, 359 results |
| --- | ---: | ---: | ---: |
| Above 2,048 | 160 | 14 | 20 |
| Above 4,096 | 34 | 14 | 4 |
| Above 8,192 | 1 | 1 | 0 |

- **Bytes are a poor measure of context.** The 14 results cut at 16 KiB
  cost between 5,225 and 8,937 estimated tokens each. The history
  design counts on 4,096 for the same size.
- **The longest results are the ones we cannot fix in OmniChat alone.**
  Of the 34 above 4,096 tokens, 14 reached OmniChat without their end.
- **One job hit the 64 KiB stop.** It ran `ls -Rla` from the root
  directory. The commands after it never ran.

## Part 1. OmniChat shortens

### Budget

Use the formula from
[history pagination](history-search-and-pagination.md#page-size-by-estimated-tokens):
`min(context_window // 16, 8192)` estimated tokens per call, and 4,096
when the window is unknown.

| Context window | Tokens per call | Eight calls |
| ---: | ---: | ---: |
| 32,768 | 2,048 | 16,384 |
| 65,536 | 4,096 | 32,768 |
| 262,144 | 8,192 | 65,536 |

Eight is the default number of Bash calls per reply. They can fill half of
a 32K or 65K window. Six full history pages on top of that would leave too
little room for the answer. The existing context checks still apply, and
this design does not shrink earlier results inside a reply.

Estimate with the existing
[`prose_tokens`](../app/agent/history/tokens.py), applied to the JSON text
that [the tool batch](../app/agent/tool_batch.py) sends. Stderr gets at most
a quarter of the budget. Stdout gets everything stderr leaves unused.

The tools may not import the history package. The
[tool loop](../app/agent/tool_loop.py) therefore passes the budget and the
estimator to Bash. History pagination needs the same two values. Both
should use one function and one way of passing them. Whichever branch
lands first adds it.

### Shortening rules

1. Leave text within its budget unchanged.
2. Otherwise give half to the start and half to the end, after setting
   aside room for the marker.
3. Cut at a line break if that keeps at least half of the part. Otherwise
   cut between characters. One very long line must not empty the result.
4. Put `[... 96 lines, 7 KiB omitted ...]` on its own line in the gap.
5. Never interpret the text. It is untrusted program output.

Three cases need their own rule.

| Case | What the model sees |
| --- | --- |
| Complete output over budget | Start, marker, end |
| The pool already cut it (until part 2) | Start only, then `[... output after the first 16 KiB was not kept ...]`. The last bytes we hold are not the real end. |
| The pool stopped the job at its cap | Start, marker, the last text before the stop, and `stopped: true` as today |

Keep the fields `truncated`, `stopped`, `stdout_truncated` and
`stderr_truncated`. The Inspector already shows "output shortened" for
`truncated`. A program can print a fake marker, so only the fields count
as the signal.

### What we store

Store and show the shortened text, as today. The turn record, browser,
Inspector, Temporary Chat budget and model all get the same version. Drop
the full text once it has been shortened.

### Reading the omitted part

Leave this out of the first version. `/input/` is read-only and commands
can run again, so a model can repeat the command with `grep`, `sed` or
`head`. It can also write long output to a file under `/output/`, though
that file then appears among the chat's files.

The pool's design already describes a later step: OmniChat keeps a copy in
memory for the duration of the reply and lets the model page through it.
Build that only if the model runs show repeated commands or wrong answers
because of the gap.

### Tool description

Replace "Print only the needed result, up to 16 KiB per call." with:

> Print only the needed result. Long output keeps its start and end, with
> the omitted part marked.

This changes the prompt of every chat that has Bash.

## Part 2. Sandbox Pool returns everything

| | Today | Proposed |
| --- | --- | --- |
| Stop the job at | 64 KiB raw, both streams together | 1 MiB raw, both streams together |
| Shorten stdout and stderr | 16 KiB and 4 KiB | No |
| Escape control characters | Yes | Yes |
| Text on the wire | Strings inside the JSON frame | Counted bytes after the JSON frame, before the files |
| Protocol tag | `volatile-v3` | `volatile-v4` |

- **Complete or stopped.** Without shortening, a result has all its text
  unless the job hit the cap. `stdout_truncated` and `stderr_truncated`
  then say which stream hit it.
- **Escaping can enlarge text by up to four times,** for example a NUL
  byte that becomes `\x00`. The client accepts at most 4 MiB of text.
- **Raw bytes avoid JSON inflation.** In our test 1 MiB of raw output
  became up to 6 MiB as JSON. The reply frame can shrink to metadata.
- **Jobs between 64 KiB and 1 MiB now finish** and keep their changes to
  `/output/`.
- **Both sides must switch together.** The pool refuses a header with
  another tag before admission, so a mixed installation runs no Bash at
  all.

### Time

One measurement per input on dc2, with 1 MiB of raw output.

| Input | Escape in the pool | Check in OmniChat, current code | Estimate all tokens |
| --- | ---: | ---: | ---: |
| Log lines | 21 ms | 16 ms | 27 ms |
| NUL bytes | 82 ms | 64 ms | 130 ms |
| Random bytes | 65 ms | 28 ms | 57 ms |

Run the check and the shortening in a worker thread, so other chats do not
wait. The estimate never goes below one token per four bytes, so only the
first and last few tens of KiB need estimating.

### Safety

The isolation stays as it is: no network, the cgroup limits, the 13-second
limit, the private temporary filesystems and the file collector. Two
things grow.

- The launcher holds up to 1 MiB of raw output instead of 64 KiB.
- OmniChat receives up to 4 MiB of untrusted text instead of 20 KiB. It
  checks sizes and characters and cuts. It does not parse the content.

Keep raw output out of the service journal, as now.

## A second pool for testing

Another developer uses the running pool, and it runs one job at a time. A
second pool is more than another port. It is a systemd service on a Unix
socket, and its checks expect fixed names.

| Fixed today | Where |
| --- | --- |
| Account `sandbox-pool` | Pool `launcher.py`, [client.py](../app/upstreams/sandbox/client.py) |
| `/run/sandbox-pool`, `/var/lib/sandbox-pool` | Pool `launcher.py`, client, live tests |
| cgroup path of `sandbox-pool.service` | Pool `launcher.py`, `storage.py` |
| `/etc/sandbox-pool.conf`, `/usr/local/lib/sandbox-pool` | systemd unit |

Add one instance name with two allowed values, `sandbox-pool` and
`sandbox-pool-trial`. The pool reads it from its root-owned configuration
and derives every path and account from it. OmniChat gets the matching
setting. Every startup check stays and uses the derived name.

The trial pool needs its own account, a separate range of 65,536
subordinate UIDs and GIDs, its own unit, configuration and asset directory.
It may use another 3 GiB of memory and 225% CPU. dc2 had about 30 GiB
available and has 32 cores. The maintainer installs it with `sudo`.

Before that, run the pool's live tests in the offline isolation VM on dc2.

## Smallest alternative

Shorten stdout in the pool the way it already shortens stderr. That is
about one changed line plus a neutral marker text, with no protocol change
and no second pool. It would have saved the verdict in the example.

It still needs a pool installation. It also keeps a fixed 16 KiB for every
model, the 64 KiB stop, and results of up to 9,000 tokens in a 65K
window. We could do this first and decide on the rest later.

## Phases

Use one branch, PR and review per phase.

### 1. Shorten in OmniChat

- [ ] Agree the budget function with the history pagination branch.
- [ ] Add the shortening function and the three cases above.
- [ ] Test exact boundaries, one long line, multibyte text, JSON escapes,
      empty streams, stderr above its share and an unknown window.
- [ ] Replay the stored results. Every result stays within its budget and
      keeps its first and last line when those fit.

### 2. Compare with models

Use the trial instance and the current pool. Compare **start only** with
**start and end**, both at 2,048 tokens, where output still arrives
complete. Keep every output below 16 KiB.

| Question | Where the answer is |
| --- | --- |
| Did my checks pass? | Last line after many `PASS` lines |
| What is the value for one row? | Middle of a long table |
| What does the header say? | First lines |
| Why did the script fail? | Traceback at the end, with stderr sent to stdout |

Run each question twice per method with Glimmer and Gemma 4, 32 short
replies in total. Record the answer, repeated commands, and whether the
model claims to have seen everything. Repeat any disagreement before
deciding. This can show a clear failure. It cannot prove that two methods
are equally good.

Hold phase 1 back from `main` until this is done. On its own it gives a
65K model less text than today for results between 4,096 tokens and
16 KiB.

### 3. Return full output from the pool

- [ ] Raise the cap, remove shortening and send text as counted bytes.
- [ ] Add the instance name to the pool and OmniChat.
- [ ] Test the cap, each stream overflowing, both streams full, NUL bytes,
      invalid UTF-8, wrong sizes, a lost connection and a mixed version.
- [ ] Run the live and lifecycle tests in the VM, then on the trial pool.
- [ ] Repeat the verdict question with output above 16 KiB.

### 4. Switch the main pool

- [ ] Stop new requests, wait for running jobs, and install the pool and
      OmniChat together. Keep the old pair for rollback.
- [ ] Update the pool's design and local guide.

### Expected size

| Phase | Production Python, net lines |
| --- | ---: |
| 1. OmniChat | +35 to +60 |
| 3. Pool | −5 to +15 |
| 3. OmniChat client | +5 to +20 |

## Out of scope

- Paging through omitted output.
- Shrinking earlier tool results inside one reply.
- A scratch directory that survives between calls.
- A second execution slot in one pool.
- Limits on the number of Bash calls.

## Decisions for the maintainer

1. **Full design or the smallest alternative first?** We recommend the full
   design. The alternative fixes the lost verdict but not the token cost,
   and both need a pool installation.
2. **Same budget as history?** We recommend yes. One rule is easier to
   reason about, and a model can rerun a command.
3. **Keep the trial pool afterwards?** We recommend deciding after phase 3.
   Keeping it would stop benchmark runs from queueing behind normal use. It
   would also be a second service to upgrade.
