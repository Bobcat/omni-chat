# OmniChat roadmap

OmniChat is a small self-hosted general-purpose assistant. The project is a way
to learn how assistant features work by building a small, usable version of
each. Text and voice use the same assistant. Voice remains an interface, not
the organizing goal of the project.

OmniChat already streams replies, runs multiple web searches in a turn, and
displays sources with each answer. Chats are currently held in memory. Model
inference uses the shared llm-pool. The existing
[multi-tool turn design](multi-tool-turns-design.md) and
[voice architecture](voice-assistant-architecture.md) describe those parts.

## What survives a turn

Keep three kinds of state separate.

- **Chat record** preserves what happened and what the user can reopen.
- **Model context** is the part of that record, plus any relevant evidence or
  summary, that the app sends to the model for this request.
- **Memory** is information intended to carry across chats. It can be inspected
  and edited without changing the original transcript.

## First milestones

### 1. Save and resume chats

Start with local SQLite storage for chats and completed turns. Keep the
messages, the model used, and the sources and tool activity associated with
each answer. Reopen or delete a chat from the sidebar. Preserve the existing
rules for what enters the transcript when a reply is interrupted.

The first milestone is complete when a chat with a cited answer can be reopened
after an OmniChat restart and continued. The old source numbers still identify
the original answer's sources. Reopening does not make those sources part of
every new model request. [Example SQLite conversation store](https://llm.datasette.io/en/stable/logging.html)

### 2. Select a model from the shared pool

Have the OmniChat server read the llm-pool admin API and offer loaded profiles
that support the chat workflow. Check streaming tool calls and multi-tool turns
per profile. Do not infer support from the backend name. Selecting a model does
not load it or change the shared pool defaults.

Record the model per reply. Add a way to retry a question with another model
without losing the original answer. Compare the dense Gemma 4, Muse, Qwen,
Inkling, and smaller Gemma 4 profiles when they are available and compatible.
Use the existing eval fixtures to compare when they search and how well they
use evidence.

### 3. Inspect and compact context

Start with a small per-reply panel showing the model, token usage, time to first
visible text, and what history or summary the model received. Show only metrics
the app or pool actually reports.

Add manual compaction. Summarize older turns, keep the recent turns verbatim,
and leave the saved transcript intact. Test that an earlier decision still
affects the answer after compaction. Consider automatic compaction after the
app can account for the selected model's context limit and reserve room for
the answer and tool results. [Example of compaction that keeps recent turns](https://platform.claude.com/docs/en/build-with-claude/compaction-keep-recent-turns)

### 4. Add explicit memory across chats

Start with requests like “remember this”, “what do you remember?”, and
“forget this”. Make saved memories visible and editable. Verify that a new
chat can use a saved item and no longer receives it once it is removed.
Automatic extraction from chats is a later experiment. [Example of memory kept
outside chat context](https://platform.claude.com/cookbook/tool-use-context-engineering-context-engineering-tools)

## Follow-up experiments

- **Remember the last model for new chats.** Store the user's explicit model
  choice in the browser. If that model is not loaded, open new chats with the
  default without erasing the preference. Keep each saved chat's own model.
- **Evaluate model defaults for OmniChat.** Compare modes on the same search
  cases before changing defaults. On vLLM, Qwen 4 uses
  `reasoning_effort: "none"` for off. In two runs per case, Qwen off skipped 7
  of 16 required searches. High skipped none but searched on 4 of 8 prompts
  that did not need it. Keep the default effort unchanged. The modes use
  different model-card sampling.
  Keep Gemma 4's pool sampling for now. With thinking off and three runs per
  case, it passed 22 of 36 runs versus 21 with the card's sampling. Leave
  other pool clients' defaults alone. Add persistent per-model user settings
  later if useful.
- **Reuse evidence from an earlier turn.** Support “what did source 2 say?”
  using the stored source and the turn it belongs to. Pass only useful
  evidence to the model. A separate read-a-page tool can test the difference
  between finding a page and actually reading it.
- **Make large tool output readable in later calls.** Try files scoped to one
  reply first. State that lifetime in the tool result and discard the files
  when the reply ends. A file intended for later turns can be a chat artifact
  with its own retention policy.
- **Search and branch saved chats.** Start with text search. Later, branch
  from an earlier message to try a different approach without overwriting
  the original thread.
- **Add chat-specific instructions.** Keep them explicit and separate
  from memory.
- **Keep files with their chat.** Start with the catalog and one CSV input
  and output. Leave the sidebar and additional formats for later.
  [Attachment design](attachments-design.md)
- **Measure Python tool latency before adding persistent kernels.** Keep a
  fresh sandbox per call and use the standard library for small calculations.
  If we add a pinned analysis profile, benchmark a small calculation and a
  representative CSV summary. Time sandbox setup, interpreter startup,
  imports, work and cleanup separately. Report median and p95 across fresh
  processes. Use [Python import timing](https://docs.python.org/3.12/using/cmdline.html#cmdoption-X)
  to diagnose expensive imports. If setup dominates, try preparing the
  read-only image ahead of time. Revisit per-chat kernels only if repeated
  imports dominate and the savings justify the memory and lifecycle costs.

## How to evaluate changes

Keep the regular tests fast. Use the opt-in model evals for changes to context,
prompts, model profiles, and tool behavior. A saved-chat test can check restart
and continuation without a model. A compaction or memory eval should test what
the model can still use, not require the same wording.

The search eval separates tool use and answer checks. Its local tool cases
check that the model searches for current facts and uses no tool for a rewrite.
The Python choice eval uses fixed results to check when the model calls Python.
The Python CSV eval checks whether the model can inspect and then calculate
in separate gVisor sandboxes. It replays the calculation with a changed invoice
to verify that the total follows the input. It also checks the final answer.
These evals use synthetic data.
