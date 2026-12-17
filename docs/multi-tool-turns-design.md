# Multi-tool turns in OmniChat

Status draft

One user turn can require several tool calls and model requests. OmniChat handles
these in the conversation controller shared by text and voice. The model decides
what evidence to retrieve. The controller executes tools and manages the turn.

## Model and tool rounds

The controller sends the user's full request, conversation history, and available
tools to the model. A direct answer or clarification can finish in one model request.
When the model requests tools, the controller returns a result for each call using
its call ID and asks the same model to continue.

For example, a question about next week's weather and Heerenveen's next opponent can
produce two calls to the same web search tool. The weather lookup uses a location
established in the conversation. If the location is missing, the assistant can check
the fixture and ask which location to use for the forecast.

```mermaid
sequenceDiagram
    participant Chat as Text or voice
    participant Controller as Conversation controller
    participant Model as llm-pool
    participant Tools
    Chat->>Controller: One user turn
    loop Until the model answers or the budget is reached
        Controller->>Model: History, tools, and results so far
        alt Tool calls
            Model-->>Controller: Complete calls with IDs
            Controller->>Tools: Run independent calls concurrently
            Controller-->>Chat: Tool activity events
            Tools-->>Controller: Results or errors by call ID
        else Answer or clarification
            Model-->>Controller: Assistant text
            Controller-->>Chat: Stream reply
        end
    end
```

Independent read-only calls can run concurrently in the first implementation.
When a lookup depends on an earlier result, it can run in a later model round.
For example, the model can open a source discovered by search when that tool is
available. Context, available tools, and the evidence determine the next step.

The controller records each assistant tool-call message and its matching results
in the turn's working history. It records text from that model round once. A tool
failure or invalid schema field becomes a tool result, so the model can use the
other results. A malformed batch, such as truncated JSON or duplicate call IDs,
ends the turn before the batch enters model history.

The first model round uses the normal llm-pool stream timeout. The first tool
batch starts a 60-second budget. Each turn allows up to four web searches,
with an eight-second limit per search. Bash and Python share a separate budget
of eight attempts. The tool window ends after 40 seconds to leave time for the
final response.
A model round that has already started streaming text can keep streaming until
the deadline. When the tool window closes, the controller asks for an answer
from the available evidence. One slow lookup can time out while successful
lookups remain usable.

## Conversation history and reasoning

Each model request receives the earlier conversation and the current user
message. Later rounds of that user turn also receive its assistant tool calls
and matching results. Local vLLM models receive the visible assistant text and
structured tool messages. For DeepSeek, OmniChat also passes back the original
`reasoning_content` that accompanied the active turn's earlier tool calls.

OmniChat drops reasoning when the turn ends. The next user turn starts without
the previous reasoning, whether the chat is still in memory or has been restored
from SQLite. The llm-pool adapter can fill in an empty reasoning field when
needed. DeepSeek documents replaying earlier reasoning when a request includes
tools. In the synthetic check for PR #36, DeepSeek returned the expected
value on a follow-up with either live tool history or restored text history.
Both requests used empty reasoning fields for the completed turn. A stricter
provider check could reject follow-ups with thinking enabled and tools present.
[DeepSeek thinking mode](https://api-docs.deepseek.com/guides/thinking_mode/#tool-calls)

### Tool history after reopening a chat

SQLite stores the user and assistant text, model, and tool activity. Bash and
Python activity includes the call ID and a status such as `completed`. For a
completed text turn, the live chat keeps structured calls and results when every
call passed preparation and used `bash` or `run_python` without an attached CSV.
This can include an execution error. A search, CSV read, CSV export or
transcription in the same turn leaves only the visible conversation text for
later model requests. After a restore from SQLite, the controller rebuilds
earlier model messages from the saved user and assistant text. The chat still
shows the recorded tool activity.

Opening another chat in the sidebar switches the view. When the user returns
and sends a message, the server reuses the conversation in memory if it still
exists. Switching models sends that same history to the newly selected model,
including DeepSeek. An OmniChat restart clears that memory. Creating a new chat
also evicts conversations that have been idle for more than 24 hours.

Suppose the user asks for three sample values and their sum without a CSV.
Python runs `print(12, 19, 34, sep=", ")` and returns `12, 19, 34`. The assistant replies
“The sum is 65.” If the user immediately asks for the middle value, the model
can read `19` from the retained Python output. In a restored chat, the saved
reply gives it only the sum, so it cannot recover the original middle value
from that reply. The code and values are still available as conversation text
if the assistant included them in its visible reply.

## Tool activity, sources, and voice

The controller publishes the existing tool activity events against the same
assistant reply throughout the turn. The browser updates each row by call ID.
Source numbers are unique within the answer and follow tool-call order within
each batch. The results sent to the model and the links below the answer use the
same numbers, even when parallel calls finish out of order. Lists inside tool
rows are unnumbered.

Keep direct answers and user-facing text streaming through the existing audio path.
A short acknowledgement can play while tools run. Tool arguments, results, and
model reasoning stay out of TTS. The model should wait for evidence before stating
current facts. The streaming protocol currently carries text deltas and reports
tool calls at the end of a model round. Strictly buffering all text until that
event would also delay audio for direct answers. The first implementation keeps
streaming and tests the spoken behavior on both direct and tool-assisted turns.

A confirmed barge-in cancels the turn's active model stream and tool tasks and stops
playback. Results that arrive after cancellation belong to the stopped reply.
Keep the existing history rule for voice replies and commit speech through the
last fully played segment before starting the next model response.

## Backend proof and rollout

The deployed Gemma server uses vLLM 0.22.0 with MTP. With two calls enabled
directly against that server, both streaming trials truncated the first call's
arguments. The non-streaming control returned two complete calls. The deployed
`llm-pool` also forwarded a truncated call with parallel calls disabled.

An isolated text-only instance of vLLM 0.22.0 without MTP streamed two valid calls
with distinct IDs in all three trials. In each trial it also streamed an answer
using both fixed tool results, with tools enabled and disabled on the follow-up
request.

The Gemma parser fix shipped in vLLM 0.24.0. On vLLM 0.25.1 with Model Runner V2,
CUDA 13, and Marlin, the same checkpoint streamed two complete tool calls with
MTP enabled in all five trials. Gemma used both fixed results in every follow-up,
and the server recorded accepted MTP tokens. This test used text-only eager mode.
It did not measure throughput for the shared profile.
[vLLM parser issue](https://github.com/vllm-project/vllm/issues/41967) ·
[vLLM runner issue](https://github.com/vllm-project/vllm/issues/48848)

The local `llm-pool` patch forwards `parallel_tool_calls` from `/v1/responses`
to vLLM when the request offers tools. The option defaults to `false`.
With `true`, an isolated pool running Gemma 4 26B NVFP4 on vLLM 0.22.0 without
MTP returned two complete calls with distinct IDs in all five trials. Feeding
back both fixed results under those IDs produced a streamed answer in all five
trials, both with and without tools offered on the follow-up. Omitting the
option produced one valid call. On vLLM 0.22.0 with MTP enabled, the first call's JSON was
truncated in all five trials and in the single-call control.

Both profiles ran in text-only eager mode on dc2. The MTP profile used six
draft tokens. These are client-side medians of five warmed runs per profile.
The fixed-result comparison sent the same valid two-result history to each
profile.

| Measurement | With MTP | Without MTP |
| --- | ---: | ---: |
| Direct reply, first text | 52 ms | 41 ms |
| Direct reply, complete | 769 ms | 1,404 ms |
| Fixed-result reply, first text | 72 ms | 102 ms |
| Fixed-result reply, complete | 859 ms | 1,746 ms |

Without MTP, the complete tool-call batch arrived after 1,029 ms. The two
model rounds took 1,131 ms to reach the first answer text with tools still
offered. These timings exclude search and TTS.

The shared controller now runs the same tool loop for text and voice. Tests
cover a later search round, out-of-order results, timed-out calls, duplicate
IDs, and barge-in while searches and playback are active. The browser lists
reply sources in the same order as the numbers sent to the model.

### Voice timing

An isolated OmniChat instance used Gemma without MTP, local ASR and TTS, and
prerecorded Dutch microphone input. The two search fixtures responded in 100 ms
and 200 ms. Each column gives the median of three runs after a warm-up. Timing
starts when the browser receives `spoken_turn` after ASR commits the transcript.
Headless Chromium measured the first non-silent signal in its AudioContext.

| Browser event | Direct reply | Two searches |
| --- | ---: | ---: |
| First tool activity | — | 1,060 ms |
| First answer text | 52 ms | 1,364 ms |
| First audible speech | 1,551 ms | 2,532 ms |

Playback completed in all six measured runs. The combined answer used both
fixtures and displayed their links in citation order in each run.

### Live search

Chromium used a separate OmniChat instance with the configured DeepSeek search
service and Gemma without MTP. With 4,096 context tokens, vLLM rejected the
follow-up after both searches succeeded. With the 20,480-token context window
and 4 GiB KV cache used by the deployed Gemma profile, both typed tests and all
three spoken tests completed. The combined follow-ups used 3,800 to 3,896 input
tokens with 1,024 tokens reserved for output.

Each combined turn displayed ten source links in call order. The three voice
runs reached the first tool activity after a median of 899 ms, the first answer
text after 1,784 ms, and the first audible speech after 2,649 ms. Timing starts
at `spoken_turn`.

Source selection still needs work. The general weather search found mostly
monthly outlooks. When asked for official sources, Gemma searched the wrong
club domain. A follow-up with both domains supplied gave no usable KNMI hits
after date filtering and surfaced older club articles. Gemma answered AZ from
one of those articles. The official fixture lists SC Cambuur on 6 December 2026.
[Official fixture](https://www.sc-heerenveen.nl/hoofdelftallen/1e-mannen-elftal/seasons/20262027/sc-heerenveen-sc-cambuur-vriendenloterij-eredivisie)

[OpenAI function calling](https://developers.openai.com/api/docs/guides/function-calling) ·
[Claude tool use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/how-tool-use-works)
