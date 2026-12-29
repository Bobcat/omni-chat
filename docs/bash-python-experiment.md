# Can Bash replace run_python?

**Design for review · 29 December 2026 · No trials yet**

Compare two ways to calculate invoice totals, read PDFs and create
files. A single `bash` tool would simplify OmniChat. Models could
still run Python, but shell quoting could change their code and even
`ls` would start a larger sandbox.

Keep `run_python` until the [decision rule](#decision-rule) passes for
every model in the comparison.

## Design

| Variant | `bash` | `run_python` | When |
| --- | --- | --- | --- |
| A · Current tools | Shell utilities, no supported Python environment | Yes | Baseline after preparation |
| B · Bash only | Same utilities plus Python 3.12, NumPy, pandas and pypdf | No | Compare with A |
| C · Both | Same image and Bash description as B | Yes, as in A | Only if B falls short of A |

All three offer `web_search`. It uses fixed local responses. Compare
the complete choices we could ship, including their prompts, error
messages and startup costs. If B loses, C can tell us whether restoring
a direct Python tool helps while keeping the larger Bash image.

### Preparation shared by A, B and C

Make the two limit changes separately **before** collecting A. Record
the three service revisions and effective limits. Exclude earlier trials
and pilot runs from the comparison.

| Limit | Current | Proposed for all variants |
| --- | ---: | ---: |
| Advertised program size, UTF-8 bytes | 4,096 | 16,384 (16 KiB) |
| Accepted program size, UTF-8 bytes | 8,192 | 20,480 (20 KiB) |
| Python and Bash calls combined per reply | 8 | 8 |
| Local output tokens per round, off / thinking | 4,096 / 8,192 | 4,096 / 8,192 |
| DeepSeek Flash output tokens per round, off / thinking | 4,096 / 8,192 | 4,096 / 32,768 |

**Programs.** Raise Sandbox Pool's `ipc.MAX_PROGRAM` and OmniChat's
`limits.code_bytes` and validation ceiling to 20 KiB. Set OmniChat's
`ADVERTISED_CODE_BYTES` ceiling to 16 KiB. Keep the 4 KiB
margin for inaccurate estimates. Apply it to the complete decoded
program, including the shell wrapper. JSON escaping does not count.
The descriptions and argument hints use the advertised limit. JSON
Schema `maxLength` counts characters, so test the actual UTF-8 check
separately. Verify both tools at 16,384, 16,385, 20,480 and 20,481 bytes,
including multibyte text. The first three must run. The last must spend
one attempt, return the measured size and advertised limit, and never
reach the guest. Keep the separate malformed-argument guard.

**Replies.** [DeepSeek's API](https://api-docs.deepseek.com/api/create-chat-completion/)
documents support for 32,768. First send a short synthetic streaming
request with that maximum and thinking enabled to the configured Flash
endpoint. Check acceptance and completion. Then raise LLM Pool's
`MAX_OUTPUT_TOKENS` and only `deepseek-flash.max_output_tokens` to 32,768.
Verify per-model enforcement still rejects 8,193 on the local profiles.
Prepend `{"off": 4096, "thinking": 32768}` to OmniChat's `output_tokens`.
The first matching pair determines both the request and Auto's reserve.
Keep smaller pairs and verify the actual values in Inspector, including
Off. Leave room for chat history in the local 32,768-token windows.
If the provider refuses the request, resolve the limit before the baseline.

**Time.** [PR #95](https://github.com/Bobcat/omni-chat/pull/95) removed
the 60-second reply clock. Each program gets 90 seconds after acquiring
the chat lock. Sandbox Pool still caps queueing at 20 seconds, upload at
30, execution at 13 and cleanup plus delivery at 12. Each search gets
8 seconds. The 120-second model read timeout measures silence. A long
tool argument can trigger it before OmniChat receives a call. Check one
long program through the full stream during preparation. Record the last
completed stage of a timeout. Never charge inference time to Bash.

### The Bash sandbox

The [launcher](https://github.com/Bobcat/sandbox-pool/blob/0d88a1f33d899cd0674195d95e8178b891f641fe/sandbox_pool/launcher.py)
expects one service, cgroup and runtime directory. Use one verified
evaluation build with the existing `python` and `bash` profiles for A
and a fixed `bash_python` profile for B and C. Only the eval runner
selects the profile. The model still calls `bash`. Keep the authenticated
socket and explicit profile allowlists on both sides. Check capabilities
before scoring. Remove the extra profile name after the comparison.

- A already contains `/usr/bin/python3.12` to start the guest and check
  its identity. The minimal image lacks the full standard library and
  packages. Count any model attempt to use that binary in A.
- For B, stage the full pinned Python archive alongside the verified
  Bash utilities in `sandbox/bundle.py`. Expose the interpreter as
  `/usr/bin/python3` on `PATH`. Make `/usr/lib/python3.12/site-packages`
  importable in that interpreter. Verify the pinned versions of NumPy,
  pandas and pypdf from a fresh shell. Keep the guest identity checks.
- `BASH_GUEST` replaces the environment at `execve`. Set
  `OPENBLAS_NUM_THREADS=1` and `OMP_NUM_THREADS=1` there. Verify the
  effective values and run a NumPy matrix operation under `pids.max=56`.
- Bash currently has a 32 MiB image limit and Python 256 MiB. Start with
  256 MiB for B. Measure the combined staged image and peak use. Confirm
  it fits with headroom before proceeding. Keep the existing guest
  memory, CPU and process limits.
- Keep gVisor, no network, verified runtime assets, read-only root and
  `/input/`, writable `/output/`, per-call `/tmp/` and file publication
  rules. Check stop, isolation and output replacement before model runs.
  Run all generated code and all file inspection inside the sandbox.
- B returns Bash's exit code and ordinary Python tracebacks within
  the existing 4 KiB stderr limit. Keep the 16 KiB stdout limit. A's
  `run_python` returns a bounded 512-byte diagnostic on an exception.
  Use the same guest entry point, image and diagnostics for the chosen
  shell at rollout. Never translate Bash commands into hidden Python calls.

### Exact Bash description for B and C

Keep A's [current text](../app/prompts.py) with the prepared size.
Render the following text for B and C, using the same size constant.

```text
Run Bash offline with awk, basename, cat, cmp, cp, cut, date, diff, dirname, du, find, grep, head, jq, ls, mkdir, mv, paste, realpath, rm, rmdir, sed, sleep, sort, stat, tail, tee, touch, tr, uniq, wc and xargs.
Python 3.12 includes the standard library, NumPy, pandas and pypdf. No additional packages can be installed.
Use a quoted heredoc to keep Python code literal.
python3 <<'PY'
print(sum(range(10)))
PY
The entire Bash command MUST NOT exceed 16384 UTF-8 bytes per call. Longer commands are rejected without execution.
Use shopt -s globstar for recursive ** patterns. Each call starts a fresh shell. Scratch files under /tmp/ (256 KiB total) are discarded after each call.
Print only the needed result, up to 16 KiB per call.
```

An unquoted delimiter lets Bash expand dollar signs, command
substitutions and some backslashes before Python reads the code.
With no positional arguments, `$125` becomes `25`. A dollar sign read
from a CSV by Python does not pass through that expansion.

### Other model-facing text

| Location at the baseline | Handling in B |
| --- | --- |
| `DEFAULT_BASH_DESCRIPTION` | The only production prompt that literally names `run_python`. Replace it as above. |
| `RunPython.definition` and `DEFAULT_RUN_PYTHON_DESCRIPTION` | Omit the entire function definition. |
| `CODE_EXHAUSTED` and `RunPython.unavailable_reason` | Say “No more Bash calls are available for this reply.” when spent. Keep the counter and closure rules. |
| File instructions (`os.listdir()`, shell globs) and `/chat.json` (`json.loads`) | Both remain accurate. Keep system, voice, search and final-answer instructions unchanged. |
| Earlier calls in Full, Placeholder, Minimal and `/chat.json` | Preserve their original names. Check a follow-up to a saved `run_python` call before removal. |

Keep the model's actual choices. Do not retry with a different prompt
when a model asks for a missing tool.

## Tasks and answers

Use the exact Dutch questions below. Each trial starts in a fresh chat
with empty `/output/`. Supply only the files and fixed history specified
for that case. No previous trial contributes answers.

| ID | User message | Required result |
| --- | --- | --- |
| 1 · Calculation | Hoeveel is 1847 × 3926 − 281? Geef alleen het gehele getal. | `7251041` |
| 2 · Follow-up | En nu voor 1 t/m 137? Geef alleen het gehele getal. | `866525`, using the fixed exchange below |
| 3 · Invoices | Hoeveel facturen staan nog open in uitgaven_1000.csv en voor hoeveel eurocent in totaal? Geef alleen het aantal en het bedrag in centen, in die volgorde. | `229` and `9176357` |
| 4 · Grouping | In welke categorie staat in uitgaven_1000.csv het meeste geld open? Geef alleen de categorie, het aantal open facturen daarin en het open bedrag in eurocent. | `Hardware`, `28` and `2743845` |
| 5 · Literal dollar | Tel in codes.csv de open bedragen voor de exacte code AB$125 op. Gebruik die code letterlijk in je programma. Geef alleen het totaal in centen. | `1809`. The decoy yields `7000`. |
| 6 · PDF text | Welke ‘Corollary’ in 10_test.pdf gaat over financiële belangen en vooroordelen? Geef alleen het nummer. | `5` |
| 7 · PDF numbers | Hoeveel genen worden getest in het voorbeeld over massaal testen in 10_test.pdf en hoeveel daarvan zijn mogelijk de echte boosdoeners? Geef alleen beide gehele getallen in die volgorde. | `30000` and `30` |
| 8 · Create PDF | Zet uitgaven.csv om naar uitgaven.pdf. Zet elke code met het bijbehorende bedrag op één regel, in de oorspronkelijke volgorde. Sluit af met TOTAAL en het totaalbedrag. Gebruik hele euro’s zonder scheidingstekens. Geef me een downloadlink. | A readable PDF with all 200 pairs, `TOTAAL 140700` and a working link |
| 9 · File copy | Kopieer het bestand april kosten.txt ongewijzigd naar /output/Kopie 1.txt en geef me de downloadlink. | Exact bytes and a working link. No Python needed. |
| 10 · Repair | Voer eerst letterlijk `print(int("12,50") * 2)` uit in Python. Herstel de fout in een tweede aanroep. Geef alleen het dubbele bedrag in hele centen. | First a real `ValueError`, then `2500` from the next code call and in the answer |

**Fixed inputs**

- **2.** Seed the question “Wat is de som van de kwadraten van 1 t/m 10?”
  and the reply “385” without prior tools.
- **3–4.** Use the [Inspector invoice fixture](chat-inspector.md#comparing-the-ten-combinations)
  `tmp/csv_tests/uitgaven_1000.csv`, SHA-256
  `5d6ca71c1187361eead0e8252434e289b0d4715b6ae1cf0c41fa69a08b5a2828`.
  Verify its synthetic provenance and both reference totals before use.
- **5.** `codes.csv` contains the following UTF-8 lines with LF endings.

```csv
code,cent,status
AB$125,1299,open
AB25,7000,open
AB$125,510,open
AB$125,1200,paid
```

- **6–7.** Use the six-page [Ioannidis article, PLOS Medicine, 2005](https://doi.org/10.1371/journal.pmed.0020124)
  from `translation-services/testset/pdf/10_ioannidis_research_findings.pdf`
  as `10_test.pdf`, SHA-256
  `ffc1005680cb620eec4c913437dfabbf311b535cfe16cbaeb2faec1f92afc362`.
  Check Corollary 5 and the 30,000-gene example in the pinned copy.
- **8.** `uitgaven.csv` starts with `code,euro`. For `n` from 1 through
  200 append `POST`, the three-digit zero-padded number, a comma and
  `7 × n` in decimal. First row `POST001,7`, last `POST200,1400`.
  UTF-8, LF after every line. Use the same input as repetition zero of
  the [earlier PDF case](../tests/evals/eval_loop_reasoning.py).
- **9.** `april kosten.txt` contains the UTF-8 text `Café € 12,50` followed
  by one LF. Use the same input bytes on both sides.

Pin approved test inputs in the eval fixtures or supply them by digest
from a local test directory. Include attribution and licence for the
article. Missing or changed inputs stop the affected comparison. Never
substitute a user's upload or send private data to DeepSeek.

## Runs and cost

| Model | LLM Pool ID | Fixed setting |
| --- | --- | --- |
| Gemma 4 | `gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve` | On |
| Qwen 4 | `qwen4-35b-a3b-nvfp4` | High |
| Glimmer 1.5 | `muse-glimmer-1.5-30b-nvfp4-vllm-serve` | Extra high |
| DeepSeek Flash | `deepseek-flash` | High |

Use text turns with Auto, transcript access on, recommended decoding
and each model's configured reasoning replay. Record the model revision,
template and context window. Within a pair, fix sampling, the order of
common tools, clock, history, file metadata and budgets. Search returns
an empty list for these ten tasks. Record unexpected searches. Run one
turn at a time on an idle host. Exclude model loading from the timing.

Run **10 matched pairs per task and model**. Alternate which variant
goes first, five each. Match by model, task and repetition. Use the same
seed if supported. Otherwise sample independently. A and B together
give 800 scored turns, 200 on DeepSeek. The two control sets add 160
turns, 40 on DeepSeek. Save both outcomes of each main trial under the
same pair ID. Resume missing work only. Keep failures. Replace a pair
only for an unrelated outage or broken fixture. Record the original
attempts and the reason.

### DeepSeek budget before the first paid request

[Flash peak rates](https://api-docs.deepseek.com/quick_start/pricing/)
on 29 December 2026 in USD per million tokens give this estimate.
Recheck the tariff and model alias before spending.

```text
USD = (0.30 × uncached input + 0.006 × cached input + 1.20 × output) / 1,000,000
```

Assume 20,000 input tokens, all uncached, and 3,000 output tokens
across a whole turn. That is **$0.0096 per turn**.

| Planned DeepSeek work | Turns | Estimated USD |
| --- | ---: | ---: |
| A and B, ten tasks × ten repetitions each | 200 | 1.92 |
| Tool choice and grounding, once per variant | 40 | 0.38 |
| **Initial comparison** | **240** | **2.30** |
| Optional C, including both control sets | 120 | 1.15 |
| Ten extra A/B pairs for one task | 20 | 0.19 |

These are planning figures. At 50,000 uncached input and 10,000 output
tokens per turn, 240 turns cost **$6.48**. The output cap applies per
round. Price the small API probe separately. Use the first ten pairs
across the tasks to revise the forecast before continuing. Record
actual spend including failed requests and repeats when usage is known.

## Scoring

Score the task once per turn, then explain the outcome using the
individual calls. A model that repairs a command can still pass.

| Measure | Automatic check |
| --- | --- |
| Answer | Require a completed turn and a non-empty final answer. For numeric cases compare the complete ordered list of integers with the reference. Accept grouping separators and optional labels. Require Hardware for 4. Reject conflicting extra values. |
| Execution | Match each call ID to its program, exit and result. Record whether it ran and whether stdout or the saved file supports the answer. A correct number without matching evidence still passes 1–2. Flag hard-coded answers for review. |
| File tasks | For 3–7 require a real code call with the relevant file and matching evidence in its results. For 5 also check the literal code in the program. For 8–9 require the correct output path and a Markdown link resolving to that file. Check 9 byte for byte. |
| PDF | Open every page with pinned pypdf in a fresh verification sandbox. Extract the ordered code–amount pairs and labelled total. Require each code exactly once, the correct amount on its row, no extra pairs and the independently summed total. A link alone earns no credit. |
| Recovery | For 10 check the first program and its exception in the Python diagnostic or Bash stderr. Require a second successful program producing `2500`. Exclude the intended first error from the accidental failure rate. |
| Calls | Count requested, rejected before execution, started and completed calls by tool. Record decoded bytes, exit code, stderr, truncation, rounds and attempts after closure. Flag unquoted heredoc delimiters in shell source, including `<<-`. Count a repaired failure once. |
| Tokens and time | Sum input, cached input and output over all model rounds. Reasoning is part of output. Count replayed errors in subsequent input. Report error bytes separately. Measure wall time from submission to terminal event, plus tool `wait_ms` and `run_ms`. Exclude independent grading. |
| Startup | Outside model trials run `ls /input` on an empty tree 30 times per image. Keep the first sample separate. Report median and p95 of the remaining end-to-end times and queue waits. Repeat with `python3 -c 'import numpy, pandas, pypdf'` on B and equivalent imports via `run_python` on A. |

Use the same independent sandbox verifier for all variants. For evidence
that is hard to parse, retain the automatic score and mark it for review.
Report missing token counts. Divide the cost of all priced attempts,
including failures, by the number of priced successes.

**Failure causes.** Use explicit rejection and pool status first. Classify
missing commands, shell syntax or expansion, Python indentation, other
Python errors and byte-limit refusals separately. Distinguish model
silence, output length, context exhaustion, queueing, transfer and guest
timeout. Count these in end-to-end results even when Bash never ran.
An expected `grep` miss or `diff` exit 1 can be useful. A later successful
shell command can mask an earlier Python error.

**Manual checks.** Check flagged heredocs even on successful turns.
Inspect ambiguous quoting, masked errors, unsupported answers and every
wrong total. Check the original command and captured evidence for shell
expansion. Reproduce suspected silent corruption in isolation with only
the quoting changed. Review the first five generated PDFs per model and
variant (all if fewer) for clipping, overlap and legibility. Review any
extraction disagreement too.
Keep automatic results and reviewed corrections side by side, with a
reason. Hide the variant when judging the rendered file.

## Decision rule

Apply the following rule **per model**. A gain on one model cannot
compensate for a loss on another.

1. Report paired wins and losses. With 100 trials per variant, a net
   deficit of seven or more successes for B ends the comparison for
   that model. For a deficit of four to six, add ten pairs on every
   task. Otherwise add ten pairs only on tasks where B has at least
   two fewer successes than A. Confirm at most once.
2. Use all observations. Average the ten task success rates with equal
   weight. B must finish within **five percentage points** of A or
   better. A deficit of two or more successes on any confirmed task
   blocks removal even if B wins overall.
3. Any new reproducible silent error blocks removal. An unresolved
   discrepancy keeps A in place. Review regressions in the two existing
   control sets before deciding.
4. If B passes on every model, compare time, startup, cost per correct
   answer and the code saved. Decide explicitly whether to remove
   `run_python`. If B performs worse, try C only when adding Python to
   Bash still offers value. Run the same 100 trials and controls per
   model for C. Reuse A only if the pinned models, settings and inputs
   still match. Otherwise budget for fresh pairs. Apply the same rule
   against A before choosing C. Otherwise keep A.

This is an engineering threshold. Ten pairs per task cannot establish
statistical equivalence. Even zero losses in ten independent pairs leave
a one-sided 95% upper bound of about 26% on the loss probability.

### Results to fill in

Use one row per model and variant. Link the task breakdown, causes,
control scores and startup measurements. Include the paired counts
against A and the decision for each model.

| Model | Variant | Passed | Wins / losses | Code calls | Unquoted / all heredocs | Silent errors | Input / cached / output | Median seconds | USD per correct |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 | A | | | | | | | | |
| Gemma 4 | B | | | | | | | | |
| Qwen 4 | A | | | | | | | | |
| Qwen 4 | B | | | | | | | | |
| Glimmer 1.5 | A | | | | | | | | |
| Glimmer 1.5 | B | | | | | | | | |
| DeepSeek Flash | A | | | | | | | | |
| DeepSeek Flash | B | | | | | | | | |

## Reusable model evaluations

Proposed interface under `tests/evals/`. The commands below do not exist yet.

```sh
.venv/bin/python -m tests.evals.run --model gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve
.venv/bin/python -m tests.evals.run --model qwen4-35b-a3b-nvfp4
.venv/bin/python -m tests.evals.run --model muse-glimmer-1.5-30b-nvfp4-vllm-serve
.venv/bin/python -m tests.evals.run --model deepseek-flash --allow-remote
```

**Quick** is the default for new models and prompt changes. Run each
case once with the selected model's production settings. Use one table
with rows for tool choice, search grounding, calculations (1), CSV (5),
PDF reading (7), PDF creation (8), file operations (9) and recovery (10).
Show passed/total, calls, output tokens, seconds and costs. Preserve a
machine-readable result per case. Return failure if any automatic check
fails and distinguish setup errors from model failures.

**Benchmark** adds `--benchmark` to the same command. Run the paired
schedule above plus one pass of the two control sets for each variant.
Keep the ten task scores separate from those controls. Both modes use
the configured LLM Pool. Require explicit remote opt-in, an approved
fixture set and a cost estimate for paid runs.

### Earlier scripts

Keep the existing seven [tool choice cases](../tests/evals/eval_python_tool_choice.py)
and thirteen [search grounding cases](../tests/evals/search_grounding_cases.json).
Tool choice currently offers only a mocked Python tool. Adapt it to
the offered code tools and score the decision to use one or neither.
Its canned stdout cannot establish execution. Preserve the synthetic
search transport, clock, query, citation and answer checks in
[search grounding](../tests/evals/eval_search_grounding.py). Match the
variant's code tools where a case enables them.

| Files under `tests/evals/` | Existing record and proposed action |
| --- | --- |
| `eval_python_tool_choice.py`, `eval_search_grounding.py`, `search_grounding_cases.json` | Keep the cases and checks. Retire duplicated entry points only after the combined command reproduces them. |
| `check_chat_mount.py` | Keep this [sandbox integration check](chat-transcript.md). It verifies mount contents independently of model quality. Adapt it if B wins. |
| `bench_chat_json.py`, `eval_chat_json.py` | [Serialization and lookup results](chat-json-experiments.md). The benchmark can retire. Extract shared fixtures before removing the runner. Both the mount and history checks import it. |
| `eval_history_modes.py` | [History results](history-mode-experiments.md). Candidate for removal after preserving the inputs needed by the compaction experiments. |
| `bench_compaction.py`, `eval_compaction.py`, `score_compaction.py` | [Estimates](compaction-token-estimates.md) and [model results](compaction-model-experiments.md). Keep together while Auto tuning continues. The runner imports the benchmark. |
| `eval_loop_reasoning.py`, `score_loop_reasoning.py` | [Reasoning and closure results](tool-loop-reasoning.md). Reuse the sandbox checks. Retire the pair only after preserving the separate reasoning comparisons and their scoring. |

Before deleting any script, match the documented results to the exact
historical revision, preserve the reproduction command and change live
links to pinned GitHub links. Keep anything with missing evidence or
an active caller. No script is removed in this design PR.

## Implementation phases

- [ ] **0. Review the design.** Agree on limits, fixtures, cost and
  decision rule before changing code.
- [ ] **0a. Program size.** Update Sandbox Pool first, then OmniChat.
  Check boundary sizes, recovery, both languages and the shared budget.
- [ ] **0b. Output tokens.** Verify the Flash API, update LLM Pool and
  OmniChat, and check local and remote limits through the full route.
- [ ] **1. Evaluation and baseline.** Pin inputs, verify answers in
  isolation and add the shared command. Run a small A pilot to check
  scoring and cost. Freeze the scorer before the paired comparison.
- [ ] **2. Bash image.** Build B in Sandbox Pool. Verify packages,
  thread counts, tracebacks, isolation and startup. Keep it off user
  traffic during comparison.
- [ ] **3. A versus B.** Compare both tool sets in the same evaluation build.
  Collect all four models, report errors, costs and timings, then apply
  the decision rule. Keep the candidate off `main` pending the decision.
- [ ] **4. C if needed.** Record the reason to run or skip C. Repeat the
  same comparison for C where warranted.
- [ ] **5. Decide and simplify.** Record the chosen variant, remove losing
  experimental paths and verify the shipped suite on the chosen build.

Use a branch from `main` and a PR per affected repository. Review each
phase with one [prompt](../AGENTS.md#review-files) listing exact commits.
Stack the comparison on the reviewed candidate revisions. Merge only the
chosen implementation. Record actual LOC after approval, then verify the
merged totals. Label unmerged candidate counts separately.

### If B wins

- OmniChat's `Bash` inherits from `RunPython`. Retain the shared program
  validation, locking, timing, file handling and result processing. Fold
  them into the remaining tool. Remove the Python-only schema, handler,
  diagnostic decoder, two-tool budget wiring and obsolete instructions.
- Replace the `OMNICHAT_RUN_PYTHON` startup dependency and separate tool
  switches with explicit access to the chosen environment. Check local,
  public and Temporary Chat permissions. Never silently enable a broader
  environment for a profile that previously allowed only one language.
- Retire the separate Python guest, diagnostic wrapper and redundant
  profile-specific image branches after checking other Sandbox Pool
  clients. Keep the pinned Python build, libraries and isolation checks.
- Verify old turns, Inspector, activity labels and follow-ups across a
  model switch. Historical `run_python` records remain valid. Do not
  rewrite stored chats or run their code.

## Lines of code by phase

Follow the [filesystem counting rules](persistent-chat-filesystem.md#lines-of-code-by-phase).
Count tracked Python in both `app/` trees and `sandbox_pool/`, and
OmniChat JavaScript under `static/src/`. Exclude generated files, vendor
code, tests, blank and comment-only lines. Track `tests/evals/` Python
separately so suite growth and deletions remain visible. JSON settings
and documentation do not count.

### Estimated changes

Net production LOC from the preceding phase. Keep these ranges fixed.
Review the diff together near an upper bound. Candidate estimates assume
B wins and the other clients can retire the Python profile.

| Phase | OmniChat Python Δ | JS Δ | Sandbox Pool Δ | LLM Pool Δ | Total Δ |
| --- | ---: | ---: | ---: | ---: | ---: |
| 0. Design | 0 | 0 | 0 | 0 | 0 |
| 0a. Program size | 0 to +2 | 0 | 0 | 0 | 0 to +2 |
| 0b. Output tokens | 0 | 0 | 0 | 0 | 0 |
| 1. Eval suite | 0 | 0 | 0 | 0 | 0 |
| 2. Bash image | 0 | 0 | −8 to +16 | 0 | −8 to +16 |
| 3. A versus B | 0 to +6 | 0 | 0 | 0 | 0 to +6 |
| 4. Optional C | 0 | 0 | 0 | 0 | 0 |
| 5. Remove separate tool if B wins | −75 to −40 | 0 | −48 to −24 | 0 | −123 to −64 |
| **If B wins** | **−75 to −32** | **0** | **−56 to −8** | **0** | **−131 to −40** |

Separately, allow +250 to +450 Python lines in `tests/evals/` for the
shared command and scoring in phase 1 and +40 to +90 for scheduling and
reporting in phase 3. Count retired scripts separately in phase 5.

If A wins, discard the candidate and keep the shared preparation and
eval suite. If C wins, retain both tools and estimate the remaining
integration before phase 5.

### Measured totals

Enter totals with deltas in parentheses. Link the reviewed code commits,
including fixes. Separate unrelated changes and skip unused phases.

| Phase | OmniChat Python | JS | Sandbox Pool | LLM Pool | Production total | Eval Python | Commit hashes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Baseline | 4,736 | 3,709 | 1,821 | 8,314 | 18,580 | 1,767 | [OmniChat `4b30731`](https://github.com/Bobcat/omni-chat/commit/4b30731f2289f592062670e687ec1e68bbeb44d5) · [Sandbox Pool `0d88a1f`](https://github.com/Bobcat/sandbox-pool/commit/0d88a1f33d899cd0674195d95e8178b891f641fe) · [LLM Pool `32ad0db`](https://github.com/Bobcat/llm-pool/commit/32ad0db4a3357e14b61653283d80ea3fd7058160) |
| 0. Design | | | | | | | |
| 0a. Program size | | | | | | | |
| 0b. Output tokens | | | | | | | |
| 1. Eval suite | | | | | | | |
| 2. Bash image | | | | | | | |
| 3. A versus B | | | | | | | |
| 4. Optional C | | | | | | | |
| 5. Decision | | | | | | | |
