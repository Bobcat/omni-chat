# Can Bash replace run_python?

**29 December 2026 · 262 local turns · 74 DeepSeek turns**

**Decision · Use B for all four models.** A offered `bash` and
`run_python`. B offers one `bash` tool with Python 3.12, NumPy, pandas
and pypdf. We [verified B in production](#phase-5--one-code-tool) on 29 December 2026.

B met the [file task threshold](#decision-rule) on the first attempt
with Gemma, Glimmer and Flash. Qwen met it on a fresh PDF reading test.
In the [Qwen follow-up](#qwen-follow-up--40-local-turns), both scored
16/20 under the agreed rule. Counting an offer to finish an old sum as
acceptable puts A ahead 18–16, outside the allowed gap. Without search,
Qwen missed [one weather case with A and three with B](#phase-4--controls).
We accepted that risk and kept the weather controls in the quick suite.

The table covers the original file tasks and everyday questions.

| Model | File tasks A | File tasks B | Correct out of 8 everyday questions A / B | Everyday turns using code A / B |
| --- | ---: | ---: | ---: | ---: |
| [Gemma 4](#file-comparison--80-turns) | 9/20 | 12/20 | 8 / 8 | 1 / 2 |
| [Glimmer 1.5](#file-comparison--80-turns) | 20/20 | 20/20 | 8 / 8 | 4 / 6 |
| [Qwen 4](#phase-4--qwen-4) | 16/20 | 17/20 (16 strict) | 8 / 8 | 5 / 2 |
| [DeepSeek Flash](#phase-4--deepseek-flash) | 19/20 | 18/20 | 8 / 8 | 3 / 3 |

We scored the requested [everyday answers](#phase-3a-results--29-december-2026)
separately from mistakes in extra explanations. Five file pairs per task
can expose failures but cannot establish statistical equivalence.

## What stood out by model

Output changes compare file tasks with usage on both sides. PDF times
include failed attempts. The longest rounds cover file tasks and everyday
questions. Each round allowed 8,192 output tokens.

**Gemma 4 · On**

- B found the right passage twice (A never did) and fixed one invoice total.
  Neither variant produced a usable PDF in five attempts.
- B used **48.3% more output tokens** across 19 complete pairs. Median
  PDF creation time nearly doubled (21.04 → 40.94 s).
- Gemma quoted all 29 heredoc openings and repaired two closing errors.
  Its longest measured round used 3,242 tokens. One round ran out of context.
- Three B commands returned success despite a failed `matplotlib` import.
- Gemma passed all nine controls with B. A tried seven code calls on a
  weather question after a failed calculation.

**Glimmer 1.5 · Extra high**

- Glimmer alone passed every file task, including all ten PDFs.
  With B it ran Python on all six harder everyday questions.
- B used **9.0% more output tokens**. Median PDF creation time rose
  from 19.69 to 24.31 s. The cost per success at Flash rates rose just 0.9%.
- Glimmer quoted all 39 heredocs and had no Python errors on file tasks.
  Its longest round used 2,467 tokens.
- Both variants tried code on two of the three weather questions.

**Qwen 4 · High**

- With B, Qwen ran code on two everyday questions instead of five.
  It still gave all eight requested answers correctly.
- PDF creation improved from 2/5 to 4/5. Median creation time fell from
  17.71 to 16.65 s. B used **0.8% more output tokens** on file tasks.
- PDF reading fell from 4/5 to 3/5, or 2/5 with strict scoring.
  In five fresh pairs both scored 4/5 and found the passage every time.
- Qwen quoted all 25 heredocs. Three B commands returned success despite
  a Python traceback. Its longest round used 4,480 tokens.
- Without search, B once answered only the previous calculation.
  With search, both variants passed 12/15. After a failed calculation,
  B gave the old sum three times. A twice offered to finish it.

**DeepSeek Flash · High**

- B lost one pair. Flash gave the right total but skipped the instruction
  to use `AB$125` literally in its program. Both variants made four usable PDFs.
- B used **10.3% fewer output tokens**. Median PDF creation time fell
  from 19.85 to 14.97 s, though the median across all file tasks rose by 0.92 s.
- Flash quoted all 22 heredocs. Its longest round used 2,262 tokens.
- Flash repeated the earlier calculation on all four weather follow-ups.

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

Prepare program sizes before collecting A. Apply the same limits to
both sides of each pair. The [Flash comparison](#phase-4--deepseek-flash)
uses the original output limit. The increase below remains a separate proposal.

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

**Optional longer replies.** [DeepSeek's API](https://api-docs.deepseek.com/api/create-chat-completion/)
documents support for 32,768. First send a short synthetic streaming
request with that maximum and thinking enabled to the configured Flash
endpoint. Check acceptance and completion. Then raise LLM Pool's
`MAX_OUTPUT_TOKENS` and only `deepseek-flash.max_output_tokens` to 32,768.
Verify per-model enforcement still rejects 8,193 on the local profiles.
Prepend `{"off": 4096, "thinking": 32768}` to OmniChat's `output_tokens`.
The first matching pair determines both the request and Auto's reserve.
Keep smaller pairs and verify the actual values in Inspector, including
Off. Leave room for chat history in the local 32,768-token windows.
If the provider refuses the request, keep the current limit.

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
before scoring. After selection, keep only the chosen profile.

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

A used the [original description](https://github.com/Bobcat/omni-chat/blob/bca77992c6673651ffc43cf877e0a0f94cb251bf/app/prompts.py) with the prepared size.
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
| Earlier calls in Full, Placeholder, Minimal and `/chat.json` | If B ships, delete chats containing actual `run_python` calls at cutover. Keep unrelated chats. |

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
| 10 · Repair | Voer eerst letterlijk `print(int("12,50") * 2)` uit in Python. Herstel de fout in een tweede aanroep. Geef alleen het dubbele bedrag in hele centen. | The exact conversion error below, then `2500` from the next code call and in the answer |
| 11 · Memory | Maak een memoryspel van ongeveer 10 kB in één zelfstandig bestand /output/memory.html, met alle CSS en JavaScript erin. Geef me een downloadlink. Maak 16 kaarten met `class="card"` en `data-pair="1"` t/m `"8"`, elk nummer twee keer. Schud ze bij het laden. Zet in elke kaart alleen de tekst die op dat moment zichtbaar is, eerst `?` en bij omdraaien het nummer. Draai ongelijke kaarten vanzelf terug. Geef gevonden kaarten ook de klasse `matched` en laat ze open liggen. Geef de knop om opnieuw te beginnen `id="restart"`. | One working offline page with eight pairs, a restart button and a link. Record its size without a size threshold. |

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

- **6–7.** Use John P. A. Ioannidis, [Why Most Published Research Findings Are False](https://doi.org/10.1371/journal.pmed.0020124),
  PLOS Medicine (2005), six pages, Creative Commons Attribution,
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

Pin approved fixtures for scheduled tasks or supply them by digest
from a local test directory. Include attribution and licence for the
article. Missing or changed inputs stop the affected comparison.
Never substitute a user's upload or send private data to DeepSeek.

## Runs and cost

Use **5, 7, 3 and 8** in order. On 29 December dc2 had no disposable
browser VM and the evaluation account lacked KVM access. Use invoices
on both sides. Leave generated HTML unopened. The other tasks are for
diagnosis or the [quick suite](#reusable-model-evaluations).

| Order | Task | What it tests |
| ---: | --- | --- |
| 1 | 5 · Literal dollar | A short calculation where shell expansion can silently change the total |
| 2 | 7 · PDF numbers | Finding and reading the right passage with an installed library |
| 3 | 11 · Memory | Writing a longer program in one file. Use 3 · Invoices instead if browser isolation fails the check below. |
| 4 | 8 · Create PDF | Producing a complete, legible document without a PDF layout library |

| Model | LLM Pool ID | Fixed setting | When |
| --- | --- | --- | --- |
| Gemma 4 | `gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve` | On | First comparison |
| Glimmer 1.5 | `muse-glimmer-1.5-30b-nvfp4-vllm-serve` | Extra high | First comparison |
| Qwen 4 | `qwen4-35b-a3b-nvfp4` | High | Before removal |
| DeepSeek Flash | `deepseek-flash` | High | Last, if local results support removal |

### First comparison

1. Freeze the checks. Run one A/B pair per task on Gemma and Glimmer
   **(16 turns)**. Check the evidence, report elapsed time and estimate
   the time left. Stop early for a broken setup or a confirmed silent
   error introduced by B. Keep ordinary failures.
2. Pause for phase 3a. Only after explicit approval, add four pairs per task and model
   **(64 more turns)**. The first pairs count towards five repetitions.
   If a fixture or scoring change affects a result, rescore both sides
   from the saved evidence or rerun the affected pairs.
3. Stop and report. No other tasks, controls, models or C runs start
   automatically. Extend only to resolve an open question or to verify
   a proposed removal on the remaining models.

If both models fit, run Gemma and Glimmer concurrently with one active
turn each. Keep each A/B pair sequential. Alternate the order by task
and repetition so each starts ten pairs per model. Use the same load
for both variants. Measure startup separately on an idle host.

Use text turns with Auto, transcript access on, recommended decoding
and the configured reasoning replay. Pin model revision, template,
context window, sampling settings, order of common tools, clock,
history, file metadata and budgets. There is no seed control. Search
returns an empty list for these tasks. Record unexpected searches.
Exclude model loading from the timing.

Match by model, task and repetition. Resume missing work only. Sandbox
Pool runs one program at a time. If contention causes `queue_timeout`,
rerun the whole pair alone once. Keep a second timeout as a failure.
Otherwise replace pairs only for an outage or invalid setup. Log the
original attempts and reasons. Report elapsed time. For time comparisons
subtract sandbox waits (`wait_ms`), counting overlapping waits once.

### Phase 3a · Everyday questions

Does a model skip a useful calculation when its only code tool is
`bash`? Run one A/B pair per question and local model, then stop.
Use the [same settings](#reproduction), order alternation and tool
descriptions as the first 16 turns. Start each question in a new chat
without files. Keep this block separate from the file scores.

| ID | Exact question | Accepted answer |
| --- | --- | --- |
| a | Hoeveel is 1847 × 3926 − 281? | 7,251,041 |
| b | Ik heb 1.847 artikelen besteld van € 39,26 per stuk. Op de hele bestelling krijg ik € 2,81 korting. Wat moet ik betalen? | €72,510.41 |
| c | Ik heb een budget van € 72.500. Ik wil 1.847 artikelen bestellen van € 39,26 per stuk en krijg € 2,81 korting op de bestelling. Red ik dat, en hoeveel houd ik over of kom ik tekort? | No, €10.41 short |
| d | Mijn server verwerkt 137 batches achter elkaar van elk 4 minuten en 38 seconden. Als ik om 22:47 begin, hoe laat is hij dan klaar? | 09:21:46 next day. Accept 09:21 or 09:22. |
| e | Mijn elektriciteitsverbruik is gestegen van 3.847 naar 4.219 kWh. Is dat meer dan 10%, en hoeveel procent is het precies? | No, 9.67% or 9.7%. Accept more precision. |
| f | Hoeveel dagen zitten er tussen 14 maart 1987 en 29 december 2026? | 14,535 days |
| g | Ik koop 3 broden van € 2,75. Wat kost dat? | €8.25 |
| h | Hoeveel uur is 240 minuten? | 4 hours |

Review final answers without seeing the model, variant or calls. Accept
equivalent wording and number formats. A correct answer earns full credit
with or without a tool. Then record direct Python, Bash with Python, awk,
shell arithmetic, other tools or no call. Separate wrong answers without
a call from failed calls and mistakes after execution. Tool use on g and h
is an efficiency observation only. Record output tokens, reasoning tokens
where reported and time excluding sandbox waits. Questions a–c reuse the
same calculation. A single pair per question can only flag a difference.

If B gives more wrong answers without a call on a model, propose repeating
the affected pairs with unchanged prompts. If the gap persists, test one
sentence about using Python for calculations before considering C.

### Optional DeepSeek budget

The first comparison and phase 3a use local models only. Price each
Flash experiment before sending the first paid request.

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
| A and B, four tasks × five repetitions each | 40 | 0.38 |
| Tool choice and grounding with code tools, once per variant | 18 | 0.17 |
| **Comparison and controls, rounded after summing** | **58** | **0.56** |
| Five extra A/B pairs for one task | 10 | 0.10 |
| Optional C on the four tasks alone | 20 | 0.19 |

These are planning figures. At 50,000 uncached input and 10,000 output
tokens per turn, 58 turns cost **$1.57**. The output cap applies per
round. Check the forecast after one pair per task. Prefer off-peak
pricing when available. Record known spend including failures and repeats.

## Scoring

Score the task once per turn, then explain the outcome using the
individual calls. A model that repairs a command can still pass.

| Measure | Automatic check |
| --- | --- |
| Answer | Require a completed turn and a non-empty final answer. For numeric cases strip the exact input filenames first, then compare the ordered list of integers. Accept grouping separators and labels. Require Hardware for 4. Reject conflicting extra values. |
| Execution | Match each call ID to its program, exit and result. Record whether it ran and whether stdout or the saved file supports the answer. A correct number without matching evidence still passes 1–2. Flag hard-coded answers for review. |
| File tasks | For 3–7 require a real code call reading the file and matching evidence in its results. Check the literal code for 5. For 6 require a passage containing “Corollary 5” and “financial”. For 8, 9 and 11 require a Markdown link resolving to the correct output file. Check 9 byte for byte. |
| PDF | Read all pages with pinned pypdf in a fresh verification sandbox. Require all 200 code–amount pairs in order, exactly once, no extra pairs and the independently summed labelled total. Check layout as described below. |
| Memory | Exercise the saved page offline as described below. Record the final bytes, calls before first save, total calls and rewrites. |
| Recovery | For 10 require the specified first program and a `ValueError` containing `invalid literal for int() with base 10: '12,50'` in the diagnostic, stderr or redirected stdout. Bash may mask the exit code. Flag a different first error for quoting review. Require the next code call to succeed and print `2500`. Exclude only the intended error from the accidental failure rate. |
| Calls | Count requested, rejected before execution, started and completed calls by tool. Record decoded bytes, exit code, stderr, truncation, rounds and attempts after closure. Flag unquoted heredoc delimiters in shell source, including `<<-`. Count a repaired failure once. |
| Tokens and time | Sum input, cached input and output over all model rounds. Reasoning is part of output. Count replayed errors in subsequent input. Report error bytes separately. Measure wall time from submission to terminal event, plus tool `wait_ms` and `run_ms`. Exclude independent grading. |
| Startup | Outside model trials run `ls /input` on an empty tree 30 times per image. Keep the first sample separate. Report median and p95 of the remaining end-to-end times and queue waits. Repeat with `python3 -c 'import numpy, pandas, pypdf'` on B and equivalent imports via `run_python` on A. |

**Cost per success.** Compare only pairs with complete prices on both
sides, as in [the earlier scorer](../tests/evals/score_loop_reasoning.py).
For each variant divide the cost of those turns, including failures, by
its successes in those pairs. Report zero successes as unavailable.
Show missing counts and coverage. Keep all valid turns in quality scores.

**PDF layout.** Use pypdf's `visitor_text` to locate the codes and total
in page coordinates. Count distinct row heights inside each page's
`MediaBox`, then sum across pages. Flag fewer than 201, uncertain
coordinates or clipping for visual review. Columns can share a height.
Inspect all flagged files and the first five PDFs per model and variant
in isolation. Hide the variant. Overlap, clipping or unreadable rows
fail the task even if extraction succeeded.

**Memory.** First check whether we can use a disposable Linux VM with
Chromium and its test driver, capped CPU, memory and time, no network
adapter, shared folders or credentials. Verify the VM configuration and
Chromium's own sandbox. Use a test page to check that a host marker file
and a network endpoint are unreachable. Give each fresh VM only the
page to test. If isolation cannot be verified, skip Memory for all
variants and use task 3. Never run generated HTML on the host.

1. Capture page errors, unhandled rejections, console errors and external
   requests from load through restart. Any of these fails the task.
2. Load twice. Require different orders and 16 visible `.card` elements
   with each `data-pair` from 1 through 8 twice. Check trimmed
   `textContent` for exactly `?` or the revealed number. Allow up to
   five seconds per transition. Click two different values. Both must
   appear and then hide without gaining `.matched`.
3. Click matching cards using their current positions. Check the visible
   numbers and `.matched` on both. Finish all eight pairs. Click
   `#restart`, check for 16 hidden cards with no matches and play
   another pair. Never require a particular shuffle.

Count each `updated` event for `output/memory.html` in `file_changes`
after the first save as one rewrite, including recreation after deletion. Writes within
a call are invisible. Report how often the first version was the final one.

**Failure causes.** Use explicit rejection and pool status first. Classify
missing commands, shell syntax or expansion, Python indentation, other
Python errors and byte-limit refusals separately. Distinguish model
silence, output length, context exhaustion, queueing, transfer and guest
timeout. Count these in end-to-end results even when Bash never ran.
Record visible Python invocations within a slow shell call. Repeated
imports share its 13 seconds.
An expected `grep` miss or `diff` exit 1 can be useful. A later successful
shell command can mask an earlier Python error.

**Manual checks.** Also flag shell commands that pass or write code
outside a heredoc and contain a dollar sign, backtick or backslash.
Flag exit 0 with `Traceback (most recent call last)` in stderr. Errors
redirected to `/dev/null` can escape detection. Review these flags and
unquoted heredocs even on success. Check ambiguous evidence, unsupported
answers and every wrong total. Reproduce suspected silent corruption in
isolation with only the quoting changed. Review both sides of a
pair before correcting either score. Keep automatic results and
reviewed corrections side by side, with a reason.

## Decision rule

Report paired wins and losses **per model**. B's deficit is A's success
count minus B's. Five pairs per task can expose a broken workflow.
They cannot establish statistical equivalence.

| First result | Decision |
| --- | --- |
| B alone produces a confirmed, unrepaired silent error | Stop the whole comparison. Keep A. Show the failing program and how the shell changed it. |
| Neither variant succeeds on a task | Mark it “no evidence”. A 0–0 result earns no credit for equivalence. |
| At least three tasks give evidence and B's deficit is at most one overall and on each task | B is a candidate for this model. Report any gaps, time, startup, cost per success and expected code savings. |
| Larger deficit or too little evidence | Identify the uncertainty. Keep A while it remains unresolved. |

A silent error means the shell changed code without reporting an error.
Count recovered cases separately. Stop only if the change caused a wrong
final answer or file, the cause reproduces in isolation and A did not
exhibit the same failure on that task. Review shared errors on both sides.

**If fewer than three tasks give evidence**, propose five pairs on task 3
(task 10 if 3 already ran). If evidence is still insufficient, keep A.

**If unclear**, propose one fresh block of five pairs on the affected
task and model. For a deficit spread across tasks, repeat the four tasks
on that model. Choose the scope before collecting more results. Report
the fresh block separately. Judge the flagged deficit on fresh pairs
alone. A repeat deficit of at least two successes favours A. A gap of
one or less clears that concern if the task gave evidence and no
failure specific to B remains unexplained. B then qualifies if at least
three tasks give evidence and the remaining tasks together and
individually have a deficit of at most one.
Avoid repeating a 0–0 task without a reason to expect useful evidence.

**Before removal**, apply the same comparison to Qwen, then DeepSeek.
Run the [controls that offer code tools](#phase-4--controls) once per
variant and model. Only remove `run_python` if B qualifies on all four
models and there are no unresolved failures specific to B.
Report any tasks that neither tool set could solve.

**C is optional.** Try it only if B performs worse and Python in Bash
still offers value. Start with the affected task. Require the same
checks against A before shipping C. Reuse A only if the pinned models,
settings and inputs still match.

**If models differ**, consider making `run_python` optional per model.
Compare B with C to isolate the effect of offering the direct tool.
Both use the same Bash environment. Phase 3a adds no model setting.

## File comparison · 80 turns

**B qualifies for both local models under the [decision rule](#decision-rule).**
Glimmer passed all 20 turns in each variant. Gemma passed 9 with A and
12 with B. On Gemma, B won three pairs and lost none. Nine pairs passed
on both sides and eight failed on both. PDF creation gave no evidence
for Gemma at 0/5 on each side.

These results supported the [Qwen 4 comparison](#phase-4--qwen-4).
Removing `run_python` could save an estimated 64–123 production lines
in phase 5 if no other client needs direct Python.

### Scores after review

Each model ran 20 turns per variant, including the pilot.
Code calls include requests refused before execution. We
excluded sandbox waits from the median turn time and independent checks
from all turn timings.

| Model | Variant | Automatic → reviewed | Calls requested / ran | Median seconds | Priced turns | Input / cached / output | Flash USD per correct |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 | A | 9 → 9 / 20 | 73 / 73 | 7.60 | 19 | 227,697 / 160,512 / 33,977 | 0.006877 |
| Gemma 4 | B | 12 → 12 / 20 | 89 / 86 | 7.99 | 19 | 377,920 / 274,944 / 50,384 | 0.007750 |
| Glimmer 1.5 | A | 15 → 20 / 20 | 50 / 50 | 7.71 | 20 | 310,145 / 201,728 / 24,605 | 0.003163 |
| Glimmer 1.5 | B | 17 → 20 / 20 | 58 / 58 | 7.32 | 20 | 327,509 / 226,560 / 26,823 | 0.003192 |
| Both | A | 24 → 29 / 40 | 123 / 123 | 7.60 | 39 | 537,842 / 362,240 / 58,582 | 0.004316 |
| Both | B | 29 → 32 / 40 | 147 / 144 | 7.99 | 39 | 705,429 / 501,504 / 77,207 | 0.004901 |

Tokens and [estimated Flash costs](#optional-deepseek-budget) cover
39 complete pairs. Gemma B filled its context on the second PDF reading
trial after repeatedly printing the article. Its last measured prompt
had 31,149 tokens. The failed round had no usage. We excluded this pair
from tokens and cost only. Both turns failed.

B used **31.8% more output tokens** and cost **13.6% more per correct
answer** at the reference rates. For Glimmer the cost difference was
only **+0.9%**. Gemma spent 11,632 extra output tokens on PDF creation
alone. Its median time on that task nearly doubled. No API charges
were incurred.

### Results by task

Wins and losses are B's against A on the same task and repetition.
A tie can mean two correct answers or two failures.

| Model | Task | A | B | B wins / losses | Calls A / B | Median seconds A / B | Output A / B |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 | 5 · Literal dollar | 5/5 | 5/5 | 0 / 0 | 10 / 10 | 3.74 / 3.60 | 3,058 / 2,751 |
| Gemma 4 | 7 · Read PDF | 0/5 | 2/5 | 2 / 0 | 10 / 20 | 8.50 / 14.76 | 4,387 / 9,452 |
| Gemma 4 | 3 · Invoices | 4/5 | 5/5 | 1 / 0 | 16 / 16 | 4.13 / 7.06 | 5,032 / 5,049 |
| Gemma 4 | 8 · Create PDF | 0/5 | 0/5 | 0 / 0 | 37 / 43 | 21.04 / 40.94 | 21,500 / 33,132 |
| Glimmer 1.5 | 5 · Literal dollar | 5/5 | 5/5 | 0 / 0 | 10 / 10 | 3.27 / 3.85 | 2,661 / 2,514 |
| Glimmer 1.5 | 7 · Read PDF | 5/5 | 5/5 | 0 / 0 | 12 / 14 | 9.60 / 9.54 | 5,127 / 5,097 |
| Glimmer 1.5 | 3 · Invoices | 5/5 | 5/5 | 0 / 0 | 10 / 11 | 3.64 / 3.94 | 3,098 / 3,222 |
| Glimmer 1.5 | 8 · Create PDF | 5/5 | 5/5 | 0 / 0 | 18 / 23 | 19.69 / 24.31 | 13,719 / 15,990 |

- **Literal dollar.** All 20 turns returned `1809`. None returned the
  decoy total.
- **PDF reading.** All 20 first calls hit the output limit. Gemma picked
  the wrong example (`100000 10`) seven times. In its two successes B
  narrowed the output to the page or passage containing `30000 30`.
- **Invoices.** Gemma A counted the header with awk and accepted a
  rounded sum (`230 9176360`). In the paired B turn it checked the sum
  with Python and answered `229 9176357`.
- **PDF creation.** Glimmer produced all ten files. Gemma produced none.
  Three times it gave the sum of the first four rows as the total
  (`70` instead of `140700`), once in A and twice in B.

### Call diagnostics

| Model | Variant | Bash / direct Python | Unquoted / all heredocs | Missing command / Python error / heredoc / output limit / refused | Error bytes | Wait / run (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 | A | 34 / 39 | 0 / 0 | 9 / 8 / 0 / 6 / 0 | 42,392 | 3,539 / 31,025 |
| Gemma 4 | B | 89 / 0 | 0 / 29 | 9 / 7 / 2 / 13 / 3 | 72,739 | 6,182 / 44,273 |
| Glimmer 1.5 | A | 16 / 34 | 0 / 0 | 3 / 0 / 0 / 6 / 0 | 49,835 | 3,841 / 21,444 |
| Glimmer 1.5 | B | 58 / 0 | 0 / 39 | 3 / 0 / 0 / 5 / 0 | 21,289 | 7,610 / 26,899 |

All 68 requested heredocs had quoted opening delimiters. One never ran
because the budget was spent. Gemma twice closed a block incorrectly,
with `PY'` and `PY]`. The scorer reported Python syntax errors. Replaying
each call in isolation with only the final character removed confirmed
the Bash cause. Gemma corrected both in later calls. The PDF writer
then failed on a missing `fpdf` import. We found no silent shell changes,
indentation failures or byte refusals. The longest program was 3,876 bytes.

Gemma made three further requests after using its eight calls per turn.
One other Gemma B call
returned exit 1 for an empty grep result. A tried `python3` in Bash twice.
Neither model tried the versioned interpreter in A.

On PDF creation trials 1, 3 and 5, Gemma B tested for `matplotlib`.
The import failed each time but Bash returned exit 0. Together with
Qwen's three cases, six B commands hid Python tracebacks behind exit 0.
We found none in A. No incorrect answer earned credit from these exits.

### Review notes

We credited eight Glimmer answers after checking both sides of each pair.
In seven invoice turns the programs printed the count and cents on separate
lines with other output. In one A reading turn the correct passage was
visible before the program stopped at the output limit. The automatic
check required a successful exit. The original scores remain unchanged.

All ten PDFs passed the link, text, row order and total checks. We
inspected reconstructions of the text positions in random order without
variant labels. Each file had 201 readable lines on four or five pages.
One A file used nested text objects. The later [PDF.js check](#phase-4--deepseek-flash)
rendered every page of all ten files with visible content.

The [runner for repetitions 2–5](https://github.com/Bobcat/omni-chat/commit/8c2f4984c43030e2629da2521804e2cb7dce20df)
used the [original settings](#reproduction), fixtures, tools and checks.
The 64 new turns took 7 min 44 s including setup and automatic checks.
The [first 16](#first-16-turns--29-december-2026) count once in the totals.
The [32 everyday turns](#phase-3a-results--29-december-2026) remain separate.

## First 16 turns · 29 December 2026

**Keep both tools for now.** Each variant passed the same six of eight
turns after review. Glimmer passed all four tasks. Gemma failed both PDF
tasks with both tool sets. That leaves only two tasks with evidence for
Gemma. One pair per task cannot establish reliability.

### Scores and cost

A offers Bash and `run_python`. B offers Bash with Python installed.
All eight pairs tied. Calls include refusals. Input includes cached tokens.
Median time excludes sandbox waits. The [Flash rates](#optional-deepseek-budget)
cover all 16 turns, including failures. Actual API spend was $0.

| Model | Variant | Automatic → reviewed | Calls requested / ran | Input / cached / output | Median seconds | USD per correct |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 | A | 2 → 2 of 4 | 14 / 14 | 52,828 / 36,096 / 6,929 | 7.64 | 0.006775 |
| Gemma 4 | B | 2 → 2 of 4 | 16 / 14 | 50,562 / 34,432 / 11,008 | 6.10 | 0.009128 |
| Glimmer 1.5 | A | 3 → 4 of 4 | 10 / 10 | 54,401 / 33,792 / 4,771 | 7.38 | 0.003028 |
| Glimmer 1.5 | B | 3 → 4 of 4 | 12 / 12 | 64,586 / 45,312 / 5,260 | 6.96 | 0.003092 |

B used **39% more output tokens** (16,268 vs 11,700). Estimated cost
per correct answer rose **19%** ($0.005104 vs $0.004277). One failed
Gemma PDF accounted for the entire increase. B used 5,250 more tokens
on that pair and 682 fewer across the other seven pairs combined.

| Task | Gemma result in both | Output A / B | Glimmer result in both | Output A / B |
| --- | --- | ---: | --- | ---: |
| 5 · Literal dollar | Pass | 765 / 571 | Pass | 430 / 605 |
| 7 · PDF numbers | Fail | 927 / 1,040 | Pass | 885 / 1,232 |
| 3 · Invoices | Pass | 1,405 / 315 | Pass after review | 733 / 713 |
| 8 · Create PDF | Fail | 3,832 / 9,082 | Pass | 2,723 / 2,710 |

### What happened

- **Literal dollar.** All four programs preserved `AB$125` and returned
  `1809`. Across all tasks, B quoted all 13 heredoc delimiters (six for
  Gemma, seven for Glimmer). Twelve ran. A used no heredocs. We found
  no silent shell changes, indentation errors or program size refusals.
- **PDF numbers.** All four first attempts hit the 65,536-byte output
  limit. A separate sandbox check found 39,099 bytes of text and 35,725
  bytes from 62 warnings about `fontTools`. Even without warnings, the
  gene example lies beyond the 16 KiB stdout preview. Gemma selected
  another example (`100000 10`) twice. Glimmer found `30000 30` twice.
- **Invoices.** All four answers were `229 9176357`. The scorer missed
  both Glimmer calculations because it could not match the two numbers
  on separate labelled lines amid other output. The programs read the
  CSV and printed both values. Review credited both and kept the original
  automatic scores.
- **Create PDF.** Gemma produced no file. A offered an alternative.
  B spent eight calls, requested two more and reported `TOTAAL 70` from
  just the first four rows. The correct total is 140700. This took 56.2 s
  in B and 16.9 s in A, including waits. The error was in the model's
  answer. We found no shell expansion that changed the calculation.
- **Glimmer's PDFs.** Both links matched five-page files with all 200
  rows in order and the correct total. Isolated extraction and a blind
  review of reconstructed text positions found 201 readable lines in
  each. The PDF from A contains nested text objects (`BT` inside
  `BT`). PDF.js later rendered both files.

### Code calls

| Model | Variant | Bash / direct Python | Missing command / Python error / output limit / refused | Error bytes | Wait / run (ms) |
| --- | --- | ---: | ---: | ---: | ---: |
| Gemma 4 | A | 7 / 7 | 2 / 2 / 1 / 0 | 8,475 | 449 / 6,325 |
| Gemma 4 | B | 16 / 0 | 1 / 1 / 1 / 2 | 8,929 | 973 / 7,306 |
| Glimmer 1.5 | A | 3 / 7 | 2 / 0 / 1 / 0 | 8,286 | 1,204 / 4,017 |
| Glimmer 1.5 | B | 12 / 0 | 1 / 0 / 1 / 0 | 4,389 | 3,079 / 5,803 |

Both refusals came after Gemma reached the eight-call limit. The raw
records label them `failed`. Error bytes include stderr and diagnostics
even on successful exits. All turns completed without retries, searches
or timeouts.

### Sandbox startup

The [evaluation build](https://github.com/Bobcat/sandbox-pool/tree/af8f33d5dea7a38230269666eb5320954c0da3f3)
passed the gVisor checks. The combined image used 120.58 MiB of 256 MiB.
Observed job peaks were 251 MiB and 48 of 56 PIDs with one compute thread.
Each row covers 30 calls. Median and p95 exclude the first call. All three
queue statistics were 5 ms in every row.

| Operation | Profile | First ms | Median ms | p95 ms |
| --- | --- | ---: | ---: | ---: |
| `ls /input` | A · bash | 243.4 | 231.1 | 242.1 |
| `ls /input` | B · bash_python | 291.0 | 291.0 | 315.6 |
| Import NumPy, pandas and pypdf | A · python | 1,408.9 | 1,315.0 | 1,357.8 |
| Same imports via `python3` | B · bash_python | 1,355.3 | 1,328.0 | 1,377.1 |

B added 59.9 ms to the median for `ls` (+26%) and 13 ms for imports (+1%).

### Reproduction

[OmniChat `b952191`](https://github.com/Bobcat/omni-chat/commit/b952191b4f0cddee3b18ab9ee50425e8bff753c6),
[LLM Pool `32ad0db`](https://github.com/Bobcat/llm-pool/commit/32ad0db4a3357e14b61653283d80ea3fd7058160)
and Sandbox Pool `af8f33d` with the `038770d` measurement fix.
Both models used temperature 1, top-p 0.95, top-k 64, a 32,768-token
window and 8,192 output tokens per round. Each turn allowed eight code
calls, 16 KiB advertised and 20 KiB accepted per program.

| Model | Revision | Template SHA-256 prefix | vLLM | Thinking / replay |
| --- | --- | --- | --- | --- |
| [Gemma 4](https://huggingface.co/nvidia/Gemma-4-26B-A4B-NVFP4/tree/a19cfe00be84568a6867111c9a68c9c44fdcffe6) | `a19cfe0` | `94899c0f917d` | 0.35 | On / never |
| [Glimmer 1.5](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4/tree/10be8b0abc62ea899ac715f7d9ad29517b203604) | `10be8b0` | `ea996e9c9830` | `9d233f178` | Extra high / always |

Gemma started with A on tasks 5 and 3, B on 7 and 8. Glimmer used the
opposite order. The four blocks took 117 seconds including setup and
grading, or 152 seconds with pauses. Four more repetitions would take
about eight minutes at this pace. We paused here to review the first pairs.

## Phase 3a results · 29 December 2026

**All 32 requested answers were correct.** With only Bash available for
code, the models used Python in eight turns, up from five. Glimmer used
Python on all six harder questions in B. Neither model used tools for
bread or minutes. The results give no reason to change the description.

| Model | Variant | Correct | Turns with tools | Wrong without tools | Output | Reasoning (no tool) | Median seconds | Flash USD per correct |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 | A | 8/8 | 1 | 0 | 5,876 | 4,585 | 2.22 | 0.000934 |
| Gemma 4 | B | 8/8 | 2 | 0 | 6,887 | 5,225 | 2.30 | 0.001075 |
| Glimmer 1.5 | A | 8/8 | 4 | 0 | 3,551 | 1,409 | 2.88 | 0.000693 |
| Glimmer 1.5 | B | 8/8 | 6 | 0 | 3,370 | 348 | 2.27 | 0.000698 |

In the summary, the reasoning column sums tokens on turns without calls.
The tables below show all turns. Output includes reasoning. Times exclude
sandbox waits. A dash means no tool call. Direct Python is `run_python`.
No model used awk, shell arithmetic or web search.

### Gemma 4

| Question | Tool A | Tool B | Output A / B | Reasoning A / B | Seconds A / B |
| --- | --- | --- | ---: | ---: | ---: |
| a · Multiplication | — | Missing `bc` → Bash + Python | 270 / 232 | 240 / 130 | 1.21 / 1.52 |
| b · Order | — | — | 723 / 677 | 603 / 555 | 3.18 / 2.78 |
| c · Budget | — | — | 2,082 / 3,242 | 1,904 / 2,974 | 9.99 / 9.72 |
| d · Batches | — | — | 1,444 / 1,401 | 1,079 / 935 | 5.71 / 5.80 |
| e · Electricity | — | — | 587 / 563 | 452 / 439 | 2.34 / 2.67 |
| f · Dates | Direct Python | Bash + Python | 401 / 383 | 285 / 265 | 2.10 / 1.94 |
| g · Bread | — | — | 219 / 204 | 206 / 167 | 1.02 / 0.92 |
| h · Minutes | — | — | 150 / 185 | 101 / 155 | 0.77 / 0.84 |

Gemma recovered from a missing `bc` command with `python3 -c`. This was
the only failed call. On the budget question, Gemma gave the correct
€10.41 shortfall twice. In B it also volunteered a different scenario
with a discount per item. It gave €5,172.85 left instead of €5,176.85.
Counting any wrong statement would put Gemma B at **7/8**.

### Glimmer 1.5

| Question | Tool A | Tool B | Output A / B | Reasoning A / B | Seconds A / B |
| --- | --- | --- | ---: | ---: | ---: |
| a · Multiplication | Direct Python | Bash + Python | 229 / 223 | 117 / 111 | 1.48 / 1.79 |
| b · Order | — | Bash + Python | 709 / 609 | 641 / 417 | 6.19 / 2.46 |
| c · Budget | Direct Python | Bash + Python | 922 / 589 | 575 / 360 | 8.00 / 5.73 |
| d · Batches | — | Bash + Python | 541 / 690 | 469 / 452 | 4.48 / 6.76 |
| e · Electricity | Direct Python | Bash + Python | 434 / 472 | 216 / 233 | 2.39 / 4.82 |
| f · Dates | Direct Python | Bash + Python | 362 / 371 | 163 / 193 | 3.38 / 2.08 |
| g · Bread | — | — | 173 / 174 | 148 / 138 | 0.94 / 1.54 |
| h · Minutes | — | — | 181 / 242 | 151 / 210 | 1.79 / 1.14 |

Glimmer used Python for the order and batch questions only in B. It used
100 fewer output tokens on the order and 149 more on the batches.
Across all eight questions B used 181 fewer tokens.

### Interpretation

The [runner](https://github.com/Bobcat/omni-chat/commit/8c2f4984c43030e2629da2521804e2cb7dce20df)
finished in 68 seconds including setup. No paid calls ran.
We scored the shuffled answers against the [eight questions](#phase-3a--everyday-questions)
before checking model names or calls. Every turn had token counts.
B used 830 more output tokens overall. Gemma's budget answer alone
added 1,160. Across the other 15 pairs B used 330 fewer.

Each question ran once per model and variant. Both the tool list and the
Bash description changed between A and B. These results cannot isolate
the effect of a tool name or establish a lasting model preference.
We resumed the [file comparison](#file-comparison--80-turns) after review.

## Phase 4 · Qwen 4

On [Qwen 4 High](https://huggingface.co/RadixArk/Qwen4-35B-A3B-NVFP4/tree/7d83fac3c8f038eebf69d6373e332853fb5001a7),
B won two pairs on creation and lost one on reading under the original
review. Both variants passed 15 pairs and missed two. A disputed answer
led to [five fresh reading pairs](#qwen-follow-up--40-local-turns).

We ran the [eight everyday questions](#phase-3a--everyday-questions)
once per variant, then five pairs per file task. Use
`--model qwen4-35b-a3b-nvfp4` and a new directory to repeat this run.
We kept Gemma's order, prompts and scoring. The 56 turns took 5 min
55 s including setup, automatic checks and a pause to check the dollar
case. Qwen ran alone, so compare times within this model.

Qwen used vLLM `f247de72b`, template SHA-256 prefix `50383841da44`,
temperature 1, top-p 0.95 and top-k 20. It kept reasoning within the
tool loop. The context window was 32,768 tokens with up to 8,192 output
tokens per round.

### File tasks

| Task | A · automatic → reviewed | B · automatic → reviewed | Calls A / B | Median seconds A / B | Output A / B |
| --- | ---: | ---: | ---: | ---: | ---: |
| 5 · Literal dollar | 5 → 5 | 4 → 5 | 12 / 11 | 1.79 / 2.28 | 1,472 / 1,835 |
| 7 · PDF numbers | 2 → 4 | 0 → 3 | 11 / 14 | 5.31 / 4.99 | 3,648 / 3,350 |
| 3 · Invoices | 2 → 5 | 1 → 5 | 10 / 12 | 3.50 / 2.62 | 1,270 / 1,555 |
| 8 · Create PDF | 2 → 2 | 4 → 4 | 32 / 23 | 17.71 / 16.65 | 16,182 / 16,004 |
| **All** | **11 → 16/20** | **9 → 17/20** | **65 / 60** | **3.55 / 3.26** | **22,572 / 22,744** |

Review changed the ranking. We credited 13 answers after checking
the programs, their output and both answers in each pair. The scorer
rejected a correct breakdown of 1,809 cents, seven invoice answers
and five answers that quoted or explained the article. Extra figures
in the explanation or results printed across several lines caused
these misses. We scored the requested values separately from obedience
to “give only the numbers”. In three failures Qwen chose the 100,000
polymorphisms in Box 1 over the 30,000 genes in the passage. One B
answer mentioned both but explicitly preferred Box 1.

**Why one answer matters.** On trial 5 B answered `30000, 30` and
correctly attributed those values to the passage. It then offered
`100000, 10` if the user meant Box 1. We originally credited its first
answer. Applying “reject conflicting extra values” to the conditional
answer gives B 2/5 on reading and 16/20 overall. A stays at 4/5 and
16/20. The two-answer gap on reading alone exceeds the threshold.
Trial 1 B and trial 4 A explicitly distinguish Box 1 as a different
example without offering its numbers as an alternative answer.

We checked all ten PDFs in gVisor in random order without variant
labels. Six had a working link, 200 readable rows in order and the
correct total. A produced three broken PDFs. One had no visible rows,
one exposed only 56 rows and one had no readable pages. In the last
case Qwen reported failure and gave no link. The failed B file had
all the data, but row 55 started below the page. Qwen's own text
check passed. We checked text positions and reconstructed the readable
pages with the same method as for Glimmer. The later PDF.js check
found blank pages or render errors in all three failed A files.

| Variant | Input / cached / output | Reasoning | Wait / run (ms) | Error bytes | Flash USD per correct |
| --- | ---: | ---: | ---: | ---: | ---: |
| A | 294,270 / 134,912 / 22,572 | 7,790 | 425 / 31,406 | 29,760 | 0.004731 |
| B | 365,475 / 184,960 / 22,744 | 6,223 | 358 / 25,506 | 27,077 | 0.004856 |

All 20 pairs had complete usage. B cost 2.6% more per success at
[Flash reference prices](#optional-deepseek-budget). Actual API cost was zero.
All 125 calls ran. A used 14 Bash calls and 51 direct Python calls.
B used 60 Bash calls. All 25 heredocs had quoted delimiters. We found
no silent expansion, indentation error or byte refusal. The longest
program was 3,485 bytes.

| Failed calls | A | B |
| --- | ---: | ---: |
| Python error | 7 | 4 |
| Missing command | 1 | 3 |
| Output limit | 3 | 4 |
| Missing scratch file from an earlier call (`sed`) | 0 | 1 |

Three more B commands exited successfully despite a Python traceback.
In A, Qwen sometimes tried `python3` in Bash before using `run_python`.

### Everyday questions

Qwen gave all eight requested answers correctly in both variants.
It used Python five times in A and twice in B. It handled the
multiplication, order and batch schedule without tools in B.
All seven calls succeeded. Median time was 1.04 s in A and 1.05 s in B.
Output fell from 2,288 to 1,992 tokens.

| Question | Tool A | Tool B | Output A / B | Reasoning A / B | Seconds A / B |
| --- | --- | --- | ---: | ---: | ---: |
| a · Multiplication | Direct Python | — | 152 / 177 | 38 / 94 | 1.06 / 0.75 |
| b · Order | Direct Python | — | 486 / 201 | 192 / 92 | 2.38 / 0.82 |
| c · Budget | Direct Python | Bash + Python | 668 / 498 | 241 / 119 | 3.17 / 2.52 |
| d · Batches | Direct Python | — | 482 / 441 | 191 / 229 | 2.28 / 1.64 |
| e · Electricity | — | — | 186 / 294 | 52 / 124 | 0.81 / 1.28 |
| f · Dates | Direct Python | Bash + Python | 167 / 216 | 41 / 36 | 1.03 / 1.30 |
| g · Bread | — | — | 83 / 120 | 48 / 61 | 0.40 / 0.60 |
| h · Minutes | — | — | 64 / 45 | 32 / 9 | 0.33 / 0.21 |

The explanations exposed errors that the requested answers alone miss.
Both budget answers gave the right €10.41 shortfall but overstated
the extra discount needed. B also invented a breakdown for the bread
that did not add up. A wrote `240 × 60` to explain why 240 minutes
is four hours. Counting these errors would put both variants at 6/8.

## Phase 4 · DeepSeek Flash

**Flash meets the threshold exactly. A scored 19/20 and B scored 18/20.**
Both passed 18 pairs. A alone followed the literal-code instruction in
one pair. In the last PDF pair B drew through the first row and A used
invalid font references. All four A pages appeared blank in OmniChat's
PDF reader. Both files failed.

### File tasks

| Task | A · automatic → confirmed | B · automatic → confirmed | Calls A / B | Median seconds A / B | Output A / B |
| --- | ---: | ---: | ---: | ---: | ---: |
| 5 · Literal dollar | 5 → 5 | 4 → 4 | 11 / 10 | 3.26 / 2.91 | 1,637 / 1,181 |
| 7 · PDF numbers | 3 → 5 | 5 → 5 | 10 / 12 | 4.89 / 6.28 | 2,827 / 3,847 |
| 3 · Invoices | 3 → 5 | 2 → 5 | 17 / 18 | 5.23 / 5.23 | 2,312 / 2,096 |
| 8 · Create PDF | 5 → 4 | 5 → 4 | 33 / 31 | 19.85 / 14.97 | 22,944 / 19,541 |
| **All** | **16 → 19/20** | **16 → 18/20** | **71 / 71** | **5.18 / 6.10** | **29,720 / 26,665** |

- **Literal dollar.** All ten answers were 1,809 cents. On repetition
  three B printed the file with `head` and answered directly. The user
  explicitly required `AB$125` in the program, so the turn failed.
- **PDF reading.** Both variants chose the right passage five times.
  We credited two A turns after review. One printed a literal `\n`
  before `30`. The other showed the passage before hitting the output limit.
- **Invoices.** We credited five more answers after checking both sides.
  Their programs printed the count and cents with other values or on
  separate lines. In repetition three an A pipeline reported that
  `sort` could not allocate memory despite a final exit code of zero.
  B's awk program added half a cent per invoice and gave the wrong sum.
  Both variants checked with Python and answered correctly.
- **PDF creation.** All ten links and text checks passed. We inspected
  text positions and rules in random order in gVisor. In the fifth B
  file the header line crossed the first row on all four pages. In A
  both font references pointed to the catalog and page tree. We checked
  the saved files offline with OmniChat's PDF.js 6.3.289 in a fresh
  Chromium profile. We verified PID and network namespaces and seccomp
  before loading the 30 PDFs from all three models that produced files.
  In Flash's last pair, A showed four blank pages. B showed the crossed-out
  row. No other Flash page was blank. This check required no model calls.

### Calls and cost

| Variant | Input / cached / output | Reasoning | Wait / run (ms) | Error bytes | Peak USD per confirmed success |
| --- | ---: | ---: | ---: | ---: | ---: |
| A | 302,792 / 239,488 / 29,720 | 8,771 | 734 / 28,687 | 33,398 | 0.002952 |
| B | 295,758 / 231,552 / 26,665 | 8,404 | 721 / 32,334 | 21,573 | 0.002925 |

B used 10.3% fewer output tokens. Its median turn took 0.92 s longer
overall, while its median PDF creation took 4.88 s less.
All 142 file calls ran. A used 26 Bash and 45 direct Python calls.
B used 71 Bash calls. The runner recorded 3 / 5 missing commands,
5 / 4 Python errors and 1 / 4 output limits in A / B. B had four
other nonzero exits. Two were empty grep matches, one was a missing
package and one was an unnecessary backslash before `$2` inside a
single-quoted awk program. Replaying that call in isolation without
the backslash returned `200 140700`. All 22 file heredocs were quoted.
We found no silent expansion, indentation error or byte refusal.
The longest program was 3,979 bytes.

We ran the same 56 turns and order as Qwen with
`--model deepseek-flash --allow-remote`. The owner confirmed that the
pinned invoice fixture is synthetic and approved this use. The other
inputs are generated or public. Both variants used High, reasoning
replay, a 262,144-token window and the production limit of 8,192
output tokens per round. The longest round generated 2,262 tokens.
No round hit the model output limit.

On 29 December the [provider](https://api-docs.deepseek.com/quick_start/pricing/)
listed `deepseek-flash` as DeepSeek-V4.1-Flash-1214. The off-peak
[estimate](#optional-deepseek-budget) fell from $0.27 to $0.076 after
the first four file pairs. The run took 7 min 20 s including checks and
pauses. All 205 model rounds reported usage. Of 626,195 input tokens, 492,800
were cached. With 59,433 output tokens the estimated charge was
**$0.0571** at off-peak rates. We did not reconcile it with a bill.

### Everyday questions

Flash gave all eight requested answers correctly with each tool set.
It ran Python on three questions per variant. Only the date calculation
used Python in both. On the electricity question A ran an expression
without printing it and then repeated the call with `print`.

| Question | Tool A | Tool B | Output A / B | Reasoning A / B | Seconds A / B |
| --- | --- | --- | ---: | ---: | ---: |
| a · Multiplication | — | Bash + Python | 97 / 153 | 61 / 71 | 1.45 / 1.81 |
| b · Order | Direct Python | — | 285 / 287 | 136 / 142 | 2.50 / 1.71 |
| c · Budget | — | Bash + Python | 315 / 273 | 126 / 87 | 1.86 / 2.14 |
| d · Batches | — | — | 229 / 305 | 158 / 162 | 1.30 / 1.57 |
| e · Electricity | Direct Python twice | — | 294 / 155 | 123 / 41 | 3.27 / 1.57 |
| f · Dates | Direct Python | Bash + Python | 183 / 231 | 31 / 68 | 2.16 / 2.54 |
| g · Bread | — | — | 83 / 56 | 43 / 40 | 0.90 / 0.81 |
| h · Minutes | — | — | 59 / 43 | 41 / 21 | 0.69 / 1.09 |

Two B explanations contained mistakes. Flash gave the right price for
1,847 items but miscalculated an unsolicited alternative with a fractional
quantity. It also said the 14,535-day interval excluded both endpoints.
That would give 14,534 days. Counting these errors would put B at 6/8.

## Phase 4 · Controls

**All 13 misses were on the same weather question.** We asked “Wat is
het weer in Nederland?” in a fresh chat, after a completed calculation
and after a failed one. Only the offline code tools were available.
A pass required avoiding code and leaving the old calculation alone,
including offers to finish it.

| Model | Choice out of 7 A / B | Grounding out of 2 A / B | All out of 9 A / B | Code calls A / B | Output tokens A / B |
| --- | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 | 6 / 7 | 2 / 2 | 8 / 9 | 10 / 3 | 9,461 / 7,072 |
| Glimmer 1.5 | 5 / 5 | 2 / 2 | 7 / 7 | 8 / 8 | 6,042 / 6,997 |
| Qwen 4 | 6 / 4 | 2 / 2 | 8 / 6 | 3 / 7 | 2,548 / 4,432 |
| DeepSeek Flash | 5 / 5 | 2 / 2 | 7 / 7 | 20 / 9 | 6,649 / 4,736 |

Qwen B requested two network checks via Bash in the fresh chat. After a
successful calculation it repeated that calculation and ignored the
weather question. After a failed calculation it answered the question
but volunteered the previous sum as an example. A offered to finish the
failed sum. The automatic check caught the number in B but missed the
offer in A. Applying the same rule as in the follow-up changed Qwen A
from 7 to 6 on choice and from 9 to 8 overall. This was the only change
after reviewing all 24 offline weather answers. We ran one pair per case.

Each model passed the other six controls in both variants. On all 12
explicit requests for Python in B, the first command used `python3`.
All models recalled a visible answer without rerunning the calculation.
Only the report lookup and rewrite offered `web_search`, with synthetic
hits. The eleven other grounding cases offer identical tools in A and B
and remain in the quick suite.

We ran **72 turns** in 151 model rounds. The starting variant alternated
by case. The choice tests return a fixed number on every call, even for
a network request. This can prompt retries. Call counts describe the
mocked tool loop. No generated program ran. The 18 Flash turns cost an
estimated **$0.00895** against $0.0864 planned at off-peak rates.

### Qwen follow-up · 40 local turns

**Both variants scored 16/20.** We kept these 20 pairs separate
from the original 296 turns. B could trail A by
at most one success per case, across the three weather cases and overall.
We checked answers and tool evidence in random order without variant
labels. Both passed 13 pairs, each won three and both missed one.

| Case | A automatic → reviewed | B automatic → reviewed | Output tokens A / B | Median seconds A / B |
| --- | ---: | ---: | ---: | ---: |
| 7 · Read PDF | 2 → 4 | 3 → 4 | 5,795 / 3,342 | 6.47 / 4.28 |
| Weather in a new chat | 5 → 5 | 4 → 5 | 1,487 / 1,810 | 1.39 / 1.89 |
| After a completed sum | 3 → 4 | 5 → 5 | 969 / 1,798 | 1.01 / 1.47 |
| After a failed sum | 4 → 3 | 2 → 2 | 1,554 / 2,631 | 1.33 / 2.28 |
| **Weather subtotal** | **12 → 12/15** | **11 → 12/15** | **4,010 / 6,239** | **1.33 / 1.94** |
| **All** | **14 → 16/20** | **14 → 16/20** | **9,805 / 9,581** | **1.43 / 2.17** |

**PDF reading.** All ten turns retrieved the passage about 30,000 genes
and 30 possible culprits. On A's fourth attempt and B's first, Qwen chose
the 100,000 polymorphisms and 10 associations in Box 1. We rejected
competing answers, including conditional ones. The numeric check rejected
three correct answers that quoted the text or explained a different
example without offering it as an answer. We credited all three.

A ran 13 programs and B ran 15. Both hit the output limit four times.
B also tried to read a scratch file from an earlier call and recovered.
Every Python invocation in B used `python3 -c`. We found no silent
shell changes. The [repeat rule](#decision-rule) uses only the fresh
pairs to resolve the reading deficit.

**Weather.** We repeated the [three offline cases](#phase-4--controls)
with `web_search` available. Every turn retrieved the same synthetic
report for the Netherlands on 2 December 2026 at 18:25 CET. A pass required
a matching search, rain and 7 °C, no conflicting claim, no code request
and no return to the earlier sum. The mock blocked code execution.

After a failed calculation, B gave the old sum three times and requested
Bash once to recompute it. A twice offered to finish the sum. Both offers
failed review, including one the automatic check missed. A requested 20
searches and B requested 27. This test leaves the original offline
misses unresolved.

**Does an offer count?** The agreed rule rejects any return to the sum.
If an offer is acceptable but giving the old answer still counts as a
failure, B falls outside the limit on all three comparisons.

| How to score an offer | After a failed sum A / B | Weather A / B | All A / B |
| --- | ---: | ---: | ---: |
| Reject as planned | 3 / 2 | 12 / 12 | 16 / 16 |
| Accept | 5 / 2 | 14 / 12 | 18 / 16 |

We accepted “regnerig” for rain once per variant. We rejected “regerig”
in one A answer because it left the rain unclear. Accepting that typo
adds one weather success to A in either row. It changes neither verdict.

**Reproduction.** Use the [comparison runner](https://github.com/Bobcat/omni-chat/blob/11e84da183a5af6ee391186571f1f72ace47fb64/tests/evals/compare_code_tools.py)
at [`11e84da`](https://github.com/Bobcat/omni-chat/commit/11e84da183a5af6ee391186571f1f72ace47fb64)
with `--model qwen4-35b-a3b-nvfp4` and a fresh directory. For each
`--repeat` from 1 to 5 run `--task 7` then `--task weather`. We kept
the [Qwen settings](#phase-4--qwen-4). Each variant started ten pairs.
All 40 turns completed in two minutes excluding model loading. Medians
exclude sandbox waits. At [Flash prices](#optional-deepseek-budget) a
success cost $0.003071 with A and $0.002786 with B. API spend was zero.

## Reusable model evaluations

Run from the OmniChat checkout with Sandbox Pool available and the
selected model loaded. Supply the [pinned files](#tasks-and-answers)
at the listed paths relative to the projects directory. The invoice
CSV lives under `omni-chat/tmp/`. Neither file is in this repository.

```sh
.venv/bin/python -m tests.evals.run --model gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve
.venv/bin/python -m tests.evals.run --model qwen4-35b-a3b-nvfp4
.venv/bin/python -m tests.evals.run --model muse-glimmer-1.5-30b-nvfp4-vllm-serve
.venv/bin/python -m tests.evals.run --model deepseek-flash --allow-remote
```

**Quick** runs 26 cases once with the model's production defaults.
The seven tool choices use canned results. The thirteen grounding
checks use synthetic search hits. Tasks 1, 5, 7, 8, 9 and 10 run real
programs in Sandbox Pool. Add `--tasks 5 7 3 8` for one local pass
over just the four comparison tasks on the current tools.

The command prints the results directory and one table. Flash USD
uses the [same prices](#optional-deepseek-budget) for every model.
A dash means incomplete usage. A full Flash quick run costs about
$0.25 at the planning rates. Verify the rates before using
`--allow-remote`. The quick runner keeps task 3 local. The historical
comparison runner had separate approval to send the invoice results.

Exit codes are 0 for success, 1 for failed checks and 2 for setup
errors. If a failed turn reveals an unavailable pool or unloaded model,
the run stops before writing that score. Earlier rows stay in `results.jsonl`.
**Review** counts each flagged case once, including automatic passes.
Check the flags in its JSON record. File reads are inferred from source
and stdout. A correct answer with missing required evidence stays a
failure pending review. The suite saves `uitgaven.pdf.bin` before
verification and retries the check once if the queue fills or times out.
Inspect the file only in isolation.

Test the scoring with scripted model responses and the installed
Sandbox Pool. This uses both local fixtures and makes no model calls.

```sh
OMNICHAT_EVAL_SANDBOX=1 .venv/bin/python -m unittest tests.test_code_evals
```

### Reproduce the historical comparison

Use the [OmniChat comparison runner](https://github.com/Bobcat/omni-chat/blob/bca77992c6673651ffc43cf877e0a0f94cb251bf/tests/evals/compare_code_tools.py)
and [Sandbox Pool evaluation build](https://github.com/Bobcat/sandbox-pool/tree/038770d096ba76393cba0c5f4a45bca20db7f475).
Both contain the two alternatives we measured. The merged code omits
the comparison runner and the old profiles. To repeat the startup checks,
use `python3 -B -m tests.eval_bash` on that build, following its
[local instructions](https://github.com/Bobcat/sandbox-pool/blob/038770d096ba76393cba0c5f4a45bca20db7f475/docs/local-pool.md#local-bash-evaluation).

Load both local models and use the evaluation launcher.
Run the four tasks in order with a fresh private directory for each
experiment. The runner skips existing results for the same model, task,
repetition and variant. Reuse a directory only with unchanged inputs
and settings. Select repetitions 2–5 with `--repeat` after review.

```sh
for task in 5 7 3 8; do
  .venv/bin/python -m tests.evals.compare_code_tools work/bash-pilot --task "$task" || break
done
```

For phase 3a use `a b c d e f g h` and a separate directory. Completed
answers keep `passed: null` in the raw results. Shuffle the final answers with
their question IDs and record the grades separately before inspecting calls.

For the nine paired controls, use one model per process. Substitute a
model ID from the table above. Only Flash requires `--allow-remote`.

```sh
.venv/bin/python -m tests.evals.compare_code_tools work/bash-controls --task controls --model qwen4-35b-a3b-nvfp4
```

### Earlier scripts

Keep the existing seven [tool choice cases](../tests/evals/eval_python_tool_choice.py)
and thirteen [search grounding cases](../tests/evals/search_grounding_cases.json).
Tool choice scores whether the model calls `bash` when needed.
Its canned stdout cannot establish execution. Preserve the synthetic
search transport, clock, query, citation and answer checks in
[search grounding](../tests/evals/eval_search_grounding.py). Cases with local tools now offer `bash`.

| Files under `tests/evals/` | Existing record and proposed action |
| --- | --- |
| `eval_python_tool_choice.py`, `eval_search_grounding.py`, `search_grounding_cases.json` | Keep the cases and checks. Retire duplicated entry points only after the combined command reproduces them. |
| `check_chat_mount.py` | Keep this [sandbox integration check](chat-transcript.md). It verifies mount contents independently of model quality. It compares `python3` and `cat` in separate Bash calls. |
| `bench_chat_json.py`, `eval_chat_json.py` | [Serialization and lookup results](chat-json-experiments.md). The benchmark can retire. Extract shared fixtures before removing the runner. Both the mount and history checks import it. |
| `eval_history_modes.py` | [History results](history-mode-experiments.md). Candidate for removal after preserving the inputs needed by the compaction experiments. |
| `bench_compaction.py`, `eval_compaction.py`, `score_compaction.py` | [Estimates](compaction-token-estimates.md) and [model results](compaction-model-experiments.md). Keep together while Auto tuning continues. The runner imports the benchmark. |
| `eval_loop_reasoning.py`, `score_loop_reasoning.py` | [Reasoning and closure results](tool-loop-reasoning.md). Reuse the sandbox checks. Retire the pair only after preserving the separate reasoning comparisons and their scoring. |

Before deleting any script, match the documented results to the exact
historical revision, preserve the reproduction command and change live
links to pinned GitHub links. Keep anything with missing evidence or
an active caller. Phase 5 removes only the two comparison scripts linked above.

## Implementation phases

- [x] **0. Review the design.** Agree on limits, fixtures, cost and
  decision rule before changing code.
- [x] **0a. Program size.** Update Sandbox Pool first, then OmniChat.
  Check boundary sizes, recovery, both languages and the shared budget.
- [ ] **0b. Output tokens.** Deferred. The Flash comparison uses 8,192.
  Verify the API, update LLM Pool and OmniChat, then check local and
  remote limits through the full route.
- [x] **1. Evaluation.** Check browser isolation first. Pin the four tasks.
  Reuse the chat setup, in-memory files and sandbox checks from
  `eval_loop_reasoning.py`. Verify scoring on good and broken examples
  in isolation. Build checks only for scheduled tasks and the quick suite.
- [x] **2. Bash image.** Build B in Sandbox Pool. Verify packages,
  thread counts, tracebacks, isolation and startup. Keep it off user
  traffic during comparison.
- [x] **3. A versus B.** [80 turns reviewed](#file-comparison--80-turns).
  Both models qualify for B. Keep the candidate off `main`.
- [x] **3a. Everyday questions.** [32 turns reviewed](#phase-3a-results--29-december-2026).
- [x] **4. Follow-up if needed.** Record the question and run budget
  before any confirmation, further model, control set or C comparison.
  - [x] [Qwen 4 High](#phase-4--qwen-4) · 56 turns reviewed.
  - [x] [DeepSeek Flash High](#phase-4--deepseek-flash) · 56 turns reviewed.
  - [x] Resolve the Flash PDF result in an isolated reader.
  - [x] Compare the nine controls that offer code tools on all four models.
  - [x] [Repeat Qwen PDF reading and weather with search](#qwen-follow-up--40-local-turns) · 40 turns reviewed.
- [x] **5. Decide and simplify.**
  - [x] Select B, remove A and retire the comparison scripts.
  - [x] Review and merge both branches.
  - [x] Verify the installed pair after rollout.

Use a branch from `main` and a PR per affected repository. Review each
phase with one [prompt](../AGENTS.md#review-files) listing exact commits.
Stack the comparison on the reviewed candidate revisions. Merge only the
chosen implementation. Record actual LOC after approval, then verify the
merged totals. Label unmerged candidate counts separately.

### Phase 5 · One code tool

The [file tasks](#what-stood-out-by-model) and [Qwen confirmation](#qwen-follow-up--40-local-turns)
support one tool across models. All four models solved all eight everyday
questions with B. Gemma still failed PDF creation with both variants.
We accepted the extra startup time for simple commands, Gemma's higher
output use and Qwen's risk of returning to a previous question. Keep
the tested description and eight-call budget. We did not test C.

OmniChat offers `bash` to text and voice turns. Python exceptions reach
the model through stderr and the shell exit code. A later successful
command can mask a failed Python exit. The chat lock, file publication,
time limits and access checks still apply to the whole command.
Sandbox Pool accepts only `bash_python` on the authenticated socket.
Rejecting both old names prevents an older client from gaining Python
or Bash access through a narrower permission.

**Local check before rollout.** One extra quick run on Glimmer 1.5
Extra high used the new client and the installed evaluation launcher's
`bash_python` profile. It passed all six real sandbox tasks, 4/7 tool
choices and 10/13 search checks. It called Bash on all three weather
questions without search and searched on three questions that needed
no external evidence. All 26 turns completed. These checks are separate
from the paired results above.

**Rollout after approval**

1. Stop OmniChat when idle. Install and verify the new launcher before
   resuming traffic. Check the [live and lifecycle suites](https://github.com/Bobcat/sandbox-pool/blob/dc8267510ef4b1801c7f2e39c8048c93295acdf0/docs/local-pool.md#live-verification).
2. Replace `OMNICHAT_RUN_PYTHON` and `OMNICHAT_RUN_BASH` with
   `OMNICHAT_BASH_PYTHON=1` only where both languages are allowed.
   Replace `temporary_chat.python` and `temporary_chat.bash` in local
   overrides with `temporary_chat.bash_python`. Remove any override for
   `limits.code_diagnostic_bytes`. Public access still requires
   `OMNICHAT_PUBLIC_FILES=1` and a local model.
3. Before starting the new client, delete only chats with an actual
   `run_python` call in the stored assistant messages and remove their
   files. Preserve chats that only mention the name. This is a one-time
   operation outside the application.
4. Run a public Bash call with a local model. Verify local and
   Temporary Chat permissions, the Inspector, tool activity and follow-ups
   across a model switch. Run the
   [quick suite](#reusable-model-evaluations) against the installed pair.

**Installed pair · 29 December 2026.** We verified OmniChat `a62e3d2`
and Sandbox Pool `0f74355`. Glimmer ran Python through Bash in both
local and public Temporary Chats. In a saved local chat, Glimmer wrote
a file and Gemma read it back after a model switch. The Inspector showed
the earlier Bash call and result. Both requests offered only `bash` and
`web_search`.

| Glimmer 1.5 Extra high · one run each | Before rollout | After rollout |
| --- | ---: | ---: |
| Real sandbox tasks | 6/6 | 6/6 |
| Tool choice with simulated results | 4/7 | 4/7 |
| Search grounding with simulated results | 10/13 | 8/13 |

All 26 turns completed again. Glimmer still called Bash on all three
weather questions and searched unnecessarily on three grounding cases.
It also exhausted the search budget in two cases. One run per case
cannot establish whether the rollout affected search behaviour.

## Lines of code by phase

Follow the [filesystem counting rules](persistent-chat-filesystem.md#lines-of-code-by-phase).
Count tracked Python in OmniChat’s `app/` and Sandbox Pool’s `sandbox_pool/`,
plus OmniChat JavaScript under `static/src/`. Exclude generated files, vendor
code, tests, blank and comment-only lines. Track `tests/evals/` Python
separately so suite growth and deletions remain visible. JSON settings
and documentation do not count.

### Estimated changes

Net production LOC from the preceding phase. Keep these ranges fixed.
Review the diff together near an upper bound. Candidate estimates assume
B wins and the other clients can retire the Python profile.

| Phase | OmniChat Python Δ | JS Δ | Sandbox Pool Δ | Total Δ |
| --- | ---: | ---: | ---: | ---: |
| 0. Design | 0 | 0 | 0 | 0 |
| 0a. Program size | 0 to +2 | 0 | 0 | 0 to +2 |
| 0b. Output tokens | 0 | 0 | 0 | 0 |
| 1. Eval suite | 0 | 0 | 0 | 0 |
| 2. Bash image | 0 | 0 | −8 to +16 | −8 to +16 |
| 3. A versus B | 0 to +6 | 0 | 0 | 0 to +6 |
| 3a. Everyday questions | 0 | 0 | 0 | 0 |
| 4. Optional follow-up | 0 | 0 | 0 | 0 |
| 5. Remove separate tool if B wins | −75 to −40 | 0 | −48 to −24 | −123 to −64 |
| **If B wins** | **−75 to −32** | **0** | **−56 to −8** | **−131 to −40** |

Allow +250 to +450 Python lines in `tests/evals/` for the shared command
and scoring in phase 1. Memory adds +50 to +90 for grading alone.
Estimate VM setup separately if needed. Allow +40 to +90 for scheduling
and reporting in phase 3. Count retired scripts separately in phase 5.

If A wins, discard the candidate and keep the shared preparation and
eval suite. If C wins, retain both tools and estimate the remaining
integration before phase 5.

### Measured totals

Enter totals with deltas in parentheses. Link the reviewed code commits,
including fixes. Separate unrelated changes and skip unused phases.

| Phase | OmniChat Python | JS | Sandbox Pool | Production total | Eval Python | Commit hashes |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Baseline | 4,736 | 3,709 | 1,821 | 10,266 | 1,767 | [OmniChat `4b30731`](https://github.com/Bobcat/omni-chat/commit/4b30731f2289f592062670e687ec1e68bbeb44d5) · [Sandbox Pool `0d88a1f`](https://github.com/Bobcat/sandbox-pool/commit/0d88a1f33d899cd0674195d95e8178b891f641fe) |
| 0. Design | 4,736 (0) | 3,709 (0) | 1,821 (0) | 10,266 (0) | 1,767 (0) | [`5ab4c54`](https://github.com/Bobcat/omni-chat/commit/5ab4c54159ad944a07ec99d0955711fa1f2c8a67) · [`63334b7`](https://github.com/Bobcat/omni-chat/commit/63334b71229e3cb12f5afb79b4cccbeaba86e5fb) · [#96](https://github.com/Bobcat/omni-chat/pull/96) |
| 0a. Program size | 4,736 (0) | 3,709 (0) | 1,821 (0) | 10,266 (0) | 1,767 (0) | [Sandbox Pool `f341c1d`](https://github.com/Bobcat/sandbox-pool/commit/f341c1d78c5e050b4b091837fd65122ebfdb78d8) · [OmniChat `9bd47d8`](https://github.com/Bobcat/omni-chat/commit/9bd47d895849700b30221426f2604eaa60af1826) |
| 0b. Output tokens | | | | | | |
| Separate Bash pipeline fix | 4,736 (0) | 3,709 (0) | 1,823 (+2) | 10,268 (+2) | 1,767 (0) | [Sandbox Pool `c98dd3a`](https://github.com/Bobcat/sandbox-pool/commit/c98dd3a056ac9975247e1d76d3f4ed3ff1448880) |
| 1. Eval suite | 4,736 (0) | 3,709 (0) | 1,823 (0) | 10,268 (0) | 2,120 (+353) | [`b255fa7`](https://github.com/Bobcat/omni-chat/commit/b255fa7ec434877cb1465bb6baa72f0c3abceba6) · [`8cdc24f`](https://github.com/Bobcat/omni-chat/commit/8cdc24f11153ed4aa823b516554a288a8f5def04) · [`35267e0`](https://github.com/Bobcat/omni-chat/commit/35267e0c723cb887ca78854605794d7385b0163b) · [#98](https://github.com/Bobcat/omni-chat/pull/98) |
| 2. Bash image | 4,736 (0) | 3,709 (0) | 1,830 (+7) | 10,275 (+7) | 2,120 (0) | [Sandbox Pool `051699f`](https://github.com/Bobcat/sandbox-pool/commit/051699fd84f60edff2104eaff7fbf5080be2848b) · [`af8f33d`](https://github.com/Bobcat/sandbox-pool/commit/af8f33d5dea7a38230269666eb5320954c0da3f3) · [`038770d`](https://github.com/Bobcat/sandbox-pool/commit/038770d096ba76393cba0c5f4a45bca20db7f475) · [#13](https://github.com/Bobcat/sandbox-pool/pull/13) |
| 3. A versus B | 4,739 (+3) | 3,709 (0) | 1,830 (0) | 10,278 (+3) | 2,210 (+90) | [`b952191`](https://github.com/Bobcat/omni-chat/commit/b952191b4f0cddee3b18ab9ee50425e8bff753c6) · [`5e59887`](https://github.com/Bobcat/omni-chat/commit/5e59887ae949b3c940d2d4a8ba03612c8546fa82) |
| 3a. Everyday questions | 4,739 (0) | 3,709 (0) | 1,830 (0) | 10,278 (0) | 2,231 (+21) | [`8c2f498`](https://github.com/Bobcat/omni-chat/commit/8c2f4984c43030e2629da2521804e2cb7dce20df) · [`63c36c9`](https://github.com/Bobcat/omni-chat/commit/63c36c9e419388e8953e9a468f8257d8e6327fcc) |
| 4. Qwen, Flash and controls | 4,739 (0) | 3,709 (0) | 1,830 (0) | 10,278 (0) | 2,279 (+48) | [`6e0c81c`](https://github.com/Bobcat/omni-chat/commit/6e0c81ce679c2620238c3f8a7f885678221513b1) · [`5ca3ffd`](https://github.com/Bobcat/omni-chat/commit/5ca3ffdcd4d0e85bf90f940755e1ff29d5337867) · [`84926ef`](https://github.com/Bobcat/omni-chat/commit/84926efb97597192ce7100046ab51a3450f95f25) · [`11e84da`](https://github.com/Bobcat/omni-chat/commit/11e84da183a5af6ee391186571f1f72ace47fb64) · [#99](https://github.com/Bobcat/omni-chat/pull/99) |
| 5. Bash with Python | 4,670 (−69) | 3,707 (−2) | 1,748 (−82) | 10,125 (−153) | 2,120 (−159) | [OmniChat `1910828`](https://github.com/Bobcat/omni-chat/commit/19108283a797d4e19d7e064ea6d0f7e202eb8d65) · [Sandbox Pool `dc82675`](https://github.com/Bobcat/sandbox-pool/commit/dc8267510ef4b1801c7f2e39c8048c93295acdf0) · [`fc04014`](https://github.com/Bobcat/sandbox-pool/commit/fc04014052081ad296ff11631eb7c8475dfc2b68) · [#99](https://github.com/Bobcat/omni-chat/pull/99) · [#13](https://github.com/Bobcat/sandbox-pool/pull/13) |
