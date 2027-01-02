# Keep `/tmp/` for the whole reply

**Design · 2 January 2027 · nothing built yet**

A reply can make several Bash calls. Each call starts with an empty
`/tmp/`, so a script written there is gone in the next call. Some models
still look for it there, although the instructions say otherwise.

A related problem is long output. OmniChat shows the start and end and
throws the middle away. If a program only printed that text, the model has
to run the program again to see it.

We propose two steps.

1. **`/tmp/` lasts until the reply ends.** This needs a change in Sandbox
   Pool and in OmniChat.
2. **OmniChat saves shortened stdout as a file in `/tmp/`.** The model can
   search it with `grep` or `sed`. This replaces the `read_output` tool we
   had in mind.

If the pool has to stay as it is, build
[`read_output`](#if-the-pool-stays-as-it-is) instead.

## What we measured

We counted Bash calls in 140 stored replies from the benchmark runs.

| Model | Replies | Bash calls | Replies using `/tmp/` | Replies missing an earlier file |
| --- | ---: | ---: | ---: | ---: |
| Glimmer 1.5 | 102 | 654 | 5 | 1 |
| DeepSeek Flash | 37 | 360 | 20 | 4 |
| Qwen 3.8 | 1 | 9 | 1 | 1 |

- The missing files were scripts such as `/tmp/check.py` and work
  directories such as `/tmp/work`. All six calls got a "No such file" error.
- How often a model uses `/tmp/` differs a lot. DeepSeek did so in more
  than half of its replies, Glimmer in 5%. The habit probably comes from
  ordinary Linux machines, where `/tmp/` survives between commands. Our
  instructions also name it, which may add to its use.
- No model made a scratch directory under `/output/`, although that works.
- No call ran out of the 256 KiB in `/tmp/`.

We also looked at results that are too long for the token budget.

| Budget | Results | Shortened | Of those, computed by the program |
| --- | ---: | ---: | ---: |
| Glimmer, 4,096 tokens | 584 | 36 | 13 (2.2% of results) |
| DeepSeek, 8,192 tokens | 359 | 0 | 0 |
| All results, 2,048 tokens | 952 | 185 | 55 (5.8% of results) |

The other shortened results showed file text or directory listings, which
a model can read again. Of the 55 computed results, none used the clock or
random numbers. Running those programs again gives the same output and
takes about a second at most. The cost is sending the program again, with
a median of 3,337 bytes.

Both problems are real but modest. Step 1 has the clearer benefit.

## Step 1: `/tmp/` for one reply

### What the model sees

| Path | Lifetime |
| --- | --- |
| `/input/` | Current chat, read-only |
| `/output/` | Current chat |
| `/tmp/` | Current reply, was one call |

Each call still starts a fresh shell in a fresh sandbox. Variables, the
working directory and processes do not survive. `/tmp/` stays `noexec`, so
a script runs as `bash /tmp/check.sh` or `python3 /tmp/check.py`.

The next user message starts with an empty `/tmp/`. If the model hits its
output limit and OmniChat lets it continue, that is still the same reply,
so the files stay. Files that must last longer belong in `/output/`.

Once `/tmp/` works as on an ordinary machine, it needs little explanation. The
instructions change together with the behavior and get shorter.

| Text | Now | New |
| --- | --- | --- |
| File instructions | `/tmp/     Cleared after each tool call (256 KiB).` | `/tmp/     Deleted when your reply ends.` |
| Bash description | `Scratch files under /tmp/ (256 KiB total) are discarded after each call.` | Removed |

One line has to stay. In a later turn the model can see `/tmp/check.py` in
an earlier call and try to open it. The size needs no text, because a full
`/tmp/` gives "No space left on device".

### How it works

OmniChat already sends `/input/` and `/output/` with every call and gets
`/output/` back. `/tmp/` takes the same route.

1. The `Bash` object, which exists for one reply, holds the `/tmp/` files
   in memory. It sends them with each call.
2. The pool puts them in a separate mount before the program starts.
3. After a normal exit, the pool collects `/output/` and then `/tmp/`, with
   the same collector and the same checks.
4. OmniChat saves `/output/` and replaces its copy of `/tmp/`.

When the reply ends, the `Bash` object goes and `/tmp/` goes with it. This
also holds after Stop or an error. OmniChat never writes `/tmp/` to its
disk or database, in saved chats and in Temporary Chat. The files do not
appear in the chat's file list and do not count towards its storage.

### Limits

Allow **4 MiB and 256 files and directories**, apart from the 64 MiB and
256 entries for the chat's own files. We have no measurement that asks for
more than 256 KiB, but files now add up over a reply. Sent both ways,
4 MiB still fits in the pool's 160 MiB staging area. OmniChat holds at most
4 MiB extra per running reply.

### When something goes wrong

| Case | `/output/` | `/tmp/` |
| --- | --- | --- |
| Exit code other than 0 | Saved | Kept |
| Timeout, Stop or output limit | As before the call | As before the call |
| `/output/` is rejected | As before the call | As before the call |
| `/tmp/` is rejected | Saved | As before the call |

The last row matters. Programs can leave links or sockets in `/tmp/`, and
the collector refuses those. Today that does no harm. It must not cost the
model its work in `/output/`, so the pool reports it separately. The result
then gets a field that explains itself, such as
`"tmp": "changes discarded: invalid_tree"`. The instructions do not mention it.

Parallel calls in one reply already wait for each other. Each call sees
the `/tmp/` left by the call before it.

### Isolation

The boundary between users and between chats stays the same. Every call
gets its own sandbox, and `/tmp/` only goes back to the reply that made it.
A program can already leave files for the next call in `/output/`, so this
opens no new route between calls.

The pool does collect a second tree made by untrusted code. It uses the
same unprivileged collector, after all guest processes have stopped. The
mount keeps `nosuid`, `nodev` and `noexec`.

### Changes

| Where | Change |
| --- | --- |
| Pool `files.py` | Read `tmp/` records as a second block with its own limits |
| Pool `nested_runtime.py`, `bundle.py` | Mount `/tmp/` like `/output/`, then seal and collect it |
| Pool `server.py`, `ipc.py` | Sizes and the separate error, protocol tag `volatile-v4` |
| OmniChat `upstreams/sandbox/` | Send and receive the second block |
| OmniChat `agent/tools/bash.py` | Hold the files for one reply |
| OmniChat `agent/prompts/` | The [new texts](#what-the-model-sees) |
| Both repositories | Design docs, and `AGENTS.md` in OmniChat |

`view_image` and the chat's download links keep refusing `/tmp/` paths.

The pool and every OmniChat that uses it must switch at the same moment.
In between, Bash does not work. A rollback also covers both.

### Why not remove or hide `/tmp/`?

Without `/tmp/`, a model would notice the problem while writing the file,
not one call later. But more replies would hit an error. In our runs 26 of
140 replies used `/tmp/`, and only 6 missed a file later.

Some programs also need it. We filled `/tmp/` completely in the real
sandbox and ran the same commands with and without that.

| Command | Without room in `/tmp/` |
| --- | --- |
| Heredoc up to 15 KB, `<(...)`, `sed -i`, importing pandas and Pillow | Works |
| `sort` on 12 MB with its default buffer | Works |
| `sort` on 12 MB with a 1 MB buffer | Fails, also with today's 256 KiB |
| Here-string (`<<<`) of 100 KB | Fails |
| Python `tempfile` | Fails |

Setting `TMPDIR=/output` fixes `tempfile`. Files that a program leaves
behind would then end up in the chat. It also does not help a model that
writes `/tmp/check.py` itself.

We could also keep today's `/tmp/` and not mention it. That needs no pool
change, and programs keep working. But a model that uses `/tmp/` anyway
would lose files without a warning. Models might use it less if we do not
name it.
We have not measured that, because all our runs had the current text.

## Step 2: save shortened stdout

When OmniChat shortens stdout, it writes the text it received to `/tmp/`
and adds the path to the result. The Bash description gets one more
sentence: `If stdout_file is present, it holds the output before shortening.`

```json
{"stdout": "…", "stdout_truncated": true, "stdout_file": "/tmp/stdout-3.txt"}
```

The number is the Bash call within this reply. The path has its own field
because a program can print a fake marker.

- **Content.** The file holds at most the 16 KiB that the pool returns. If
  the pool shortened the output too, its marker is in the file.
- **No room.** If the file does not fit in `/tmp/`, leave out the file and
  the field.
- **Order.** Write the file while the call still holds its lock. Otherwise
  a parallel call could replace `/tmp/` without it.
- **Storage.** The database still gets only what the model received.
- **Stderr** stays as it is. The end, with the error, is already kept.

### Why not `read_output`?

| | File in `/tmp/` | `read_output` |
| --- | --- | --- |
| Pool change | Yes, step 1 | No |
| Extra tool in every chat with Bash | No | Yes |
| Finding one line | `grep`, `sed`, Python | Page by page |
| Costs a Bash call | Yes | No |
| Code for paging | None | Needed |

In the [model comparison](bash-output-budget.md#2b-compare-with-models),
both models fetched an omitted row with `grep`. A file fits what they
already do.

### If the pool stays as it is

Then `read_output` is the better choice, because it needs only OmniChat.

- The model passes `output_id` and `offset`. The result of the Bash call
  contains `output_id` and `next_offset` as separate fields.
- Pages follow `read_history`, with the same token budget and an offset in
  characters. Build it after that paging is on `main` and share the code.
- The text stays in the `Bash` object until the reply ends.
- An unknown `output_id` or an offset past the end gives a clear error.

For scripts, the instructions could then point to `/output/tmp/`. Those
files stay in the chat, show up in its file list and count towards its
storage. We therefore prefer step 1.

## Phases

Use a branch, PR and review per repository in phase 1.

### 1. `/tmp/` for one reply

- [ ] Pool: add the mount, the collection and the new protocol tag.
- [ ] Pool tests: files and directories survive a round trip, and a job
      without `/tmp/` files starts empty. Links, sockets, bad names and too
      many bytes or entries in `/tmp/` leave `/output/` intact. A timeout
      or output stop returns nothing. The mount options are unchanged.
- [ ] OmniChat: hold, send and replace the files. Update the texts.
- [ ] OmniChat tests: two calls in one reply, parallel calls, a new reply,
      Stop, a rejected `/output/`, and Temporary Chat with nothing on disk.
- [ ] Measure the time per call before and after. The median is now 376 ms.
- [ ] Install the pool and deploy OmniChat together.

### 2. Save shortened stdout

- [ ] Add the file and the field, with tests for no room and parallel calls.
- [ ] Ask Glimmer and Gemma 4 two questions, twice each. The answer is in
      the omitted part of a computed table. Check whether they open the
      file or run the program again.

Merge step 2 only if the models use the file. Otherwise leave it out.

### Size

These are estimates.

| Phase | Production Python, net lines without blanks and comments |
| --- | ---: |
| 1. Pool | +40 |
| 1. OmniChat | +40 |
| 2. OmniChat | +15 |

## Out of scope

- A shell, process or variables that survive between calls.
- Keeping `/tmp/` after the reply.
- More than 16 KiB of stdout from the pool. That remains a
  [later step](bash-output-budget.md#later-full-output-from-the-pool).
- Showing `/tmp/` in the browser or the Inspector.

## Decisions for the maintainer

1. **Change the pool for `/tmp/`?** We recommend yes. `/tmp/` then works as
   on an ordinary machine. The price is a new protocol version and one
   joint switch.
2. **A file instead of `read_output`?** We recommend yes, if step 1 goes
   ahead.
3. **4 MiB and 256 entries?** We recommend this as a start. It needs no
   larger staging area.
