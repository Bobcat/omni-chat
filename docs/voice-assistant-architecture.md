# OmniChat architecture

OmniChat is a proposed self-hosted assistant for questions, explanations, brainstorming, and
editing text. Users can type or talk in the same conversation and read or listen to replies.
During live voice, a turn engine decides when to wait, answer, resume, or yield the turn.
The turn engine can use an optional local classifier. The conversation controller carries out the actions
and keeps the microphone open during playback.

## Components

One FastAPI backend serves `static/index.html` at `/` and serves its JavaScript and CSS from
`static/`. The same backend keeps the conversation history, receives typed messages over HTTP,
and uses a WebSocket for live audio and playback status.

```mermaid
flowchart LR
    subgraph Browser["User and browser"]
        Player["Browser audio player"]
        Mic["Microphone"]
        Chat["Chat page"]
        Player -->|"Audio"| Speakers["Speakers or headphones"]
    end
    subgraph Backend["OmniChat backend"]
        C["Conversation controller"] <-->|"PCM, tasks, and transcripts"| ASR["realtime-asr-engine"]
        C <-->|"Events and turn actions"| Turn["realtime-turn-engine<br/>Optional local classifier (planned)"]
        C <-->|"Tool calls and results"| Tools["Web search handler"]
    end
    subgraph Pools["Upstream services"]
        ASRPool["asr-pool"]
        LLMPool["llm-pool<br/>Response model"]
        TTS["tts-pool"]
        Search["DeepSeek Search API"]
    end
    Mic -->|"PCM input"| C
    Chat <-->|"Typed input and reply text"| C
    C -->|"PCM and playback commands"| Player
    Player -->|"Playback status"| C
    C <--->|"ASR tasks and results"| ASRPool
    C <--->|"Conversation, replies, and tool calls"| LLMPool
    Tools <--->|"Query and search results"| Search
    C <--->|"Text and PCM"| TTS
    %% Keep the speakers within the browser column.
    Speakers ~~~ C
```

`realtime-asr-engine` schedules transcription and returns revisions with provisional and confirmed
text. The controller submits the tasks to `asr-pool`.
[realtime-asr-engine](https://github.com/Bobcat/realtime-asr-engine) · [asr-pool](https://github.com/Bobcat/asr-pool)

The controller sends conversation context through `POST /v1/responses` on `llm-pool` and streams
the reply text to the browser. In voice mode, it sends short segments of the same text to
`tts-pool` for playback.
[llm-pool](https://github.com/Bobcat/llm-pool) · [Response streaming](https://github.com/Bobcat/llm-pool#inference-example) · [tts-pool](https://github.com/Bobcat/tts-pool)

The first prototype gives the response model the transcript and conversation history.

## Source tree

```text
.
├── app/
│   ├── main.py                        # FastAPI, static assets, HTTP, and WebSocket
│   ├── config.py                      # Defaults and machine-local voice settings
│   ├── conversation/
│   │   ├── controller.py              # Conversation history and reply generation
│   │   ├── live_voice.py              # ASR, turn actions, and audio delivery
│   │   └── realtime_turn_engine.py    # Turn state, timing rules, and actions
│   ├── tools/
│   │   └── web_search.py              # Search the web through the DeepSeek Search API
│   └── upstreams/
│       ├── asr/
│       │   ├── pool.py                # Live speech recognition
│       │   └── worker.py              # Background transcription jobs
│       ├── llm/
│       │   ├── client.py              # Send requests and stream model replies
│       │   └── tool_text.py           # Recognize tool syntax in streamed text
│       ├── tts/
│       │   ├── client.py              # Synthesize speech and stream PCM over gRPC
│       │   └── proto/                 # Generated tts-pool protocol messages
│       └── sandbox/                   # Local sandbox transport
├── static/
│   ├── index.html                     # Shared chat page for desktop and phones
│   ├── app.css                        # Responsive chat layout and controls
│   ├── foundation/
│   │   └── spa-foundation/            # Vendored shell, presets, router, dialogs, and icons
│   ├── vendor/                        # Markdown parser and HTML sanitizer
│   └── src/
│       ├── app.js                     # Sidebar and chat workflow mounting
│       ├── api-client.js              # HTTP and WebSocket messages
│       └── workflows/
│           └── chat/
│               ├── index.js           # Text input, message list, and voice button
│               ├── markdown.js        # Safe rendering of typed chat replies
│               ├── tool-activity.js   # Tool calls and source links
│               ├── audio-capture.js          # Open and close the microphone
│               ├── audio-capture.worklet.js  # Convert browser audio to PCM16
│               └── audio-playback.js  # Play and stop audio, report playback status
├── config/                            # Shared settings and local overrides
├── tests/
│   ├── test_conversations.py          # Message length and idle conversations
│   ├── test_playback_history.py       # Playback progress and conversation history
│   ├── test_realtime_turn_engine.py   # Turn and interruption timing
│   ├── test_voice_input.py            # Speech gating and ASR recovery
│   ├── test_voice_session.py          # Spoken reply failure handling
│   └── test_web_search.py             # Search requests and tool results
└── pyproject.toml                     # Python dependencies, including realtime-asr-engine
```

A typed message enters through `app/main.py`. The controller in
`app/conversation/controller.py` adds the conversation history and requests a reply through
`app/upstreams/llm/client.py`.

The WebSocket sends microphone PCM to `app/conversation/live_voice.py`. The voice session
dispatches ASR tasks through `app/upstreams/asr/pool.py` and passes speech and playback
observations to the turn engine. When the user finishes speaking, the session requests a reply
through the same controller, sends the resulting text to `tts-pool`, and streams PCM to the browser.

## Text and voice in the same conversation

The message composer includes a send arrow, a voice-mode button, and a spoken language
picker. The send arrow appears when there is a draft. Typed messages allow up to 16,000
characters. The browser sends each typed message
with its conversation ID. For speech, the controller starts the reply from the final transcript.
The controller keeps a shared history of typed and spoken turns. Typed replies render as
sanitized Markdown while they stream. Spoken replies appear as plain text with playback
tracking. Creating a conversation clears chats idle for 24 hours.
Chats with an open voice connection or a reply in progress stay active.

In the first prototype, the voice button enables the microphone and spoken replies together.
Users can keep typing and reading during a voice conversation. The status shows when the
assistant is speaking with the microphone on. The stop button closes the microphone and
stops playback. The same chat stays open for typed messages.

## Desktop and mobile layout

OmniChat serves one responsive chat page on desktop and phones. `static/index.html` loads the
`spa-foundation` base, shell, and modern preset. `static/src/app.js` uses its `ShellState` and
mobile sidebar binding. The vendored package matches Omni Translate and includes route and
dialog modules for future views. `api-client.js` connects the chat workflow to a local
conversation on the FastAPI backend. The message list
scrolls within the available screen height. The composer sits in the middle of an empty
desktop chat and moves to the bottom after the first message. On mobile it stays at the
bottom, including when the on-screen keyboard opens.

The desktop sidebar remembers its last state. Collapsing it leaves a narrow strip with the
docking icon and **New**. On mobile the docking icon opens the sidebar from the header.
**New** clears the page, stops the active voice session, and cancels any ongoing text reply.
The next typed or spoken turn starts a separate conversation.

## Turn taking

The first prototype uses one `realtime-turn-engine` per voice session. This Python module runs
inside the FastAPI backend. The ASR engine reports speech activity and transcript revisions.
The turn engine tracks who has the turn and marks the end of a user turn on the audio timeline.
ASR can confirm a segment while the turn is still open. The controller carries out turn actions
and manages the conversation context, model streams, and playback buffer.

The turn engine receives timestamped events for speech transitions, elapsed silence, and
playback status. The first voice trial uses fixed rules.

| Action | What the controller does |
| --- | --- |
| `wait` | Keeps the microphone open and forwards the next relevant event. |
| `start_answer` | Starts the response model once ASR has processed the speech up to the chosen turn boundary. |
| `resume` | Resumes the paused reply from the same playback position. |
| `yield` | Cancels the active reply and clears the playback buffer. |

A follow-up experiment can give the turn engine a small local classifier that scores whether
the user has finished. The turn engine uses that score along with the current speech state and
chooses the action. The controller supplies audio observations and executes the action.

## Interruptions and conversation history

When the user starts speaking over a reply, the turn engine requests a pause. If the
overlap passes, playback resumes from the same position. A confirmed interruption stops
playback and cancels the active LLM and TTS streams.

The controller tracks the text of each TTS segment under its response ID. A segment usually
contains one sentence. The controller sends a segment ID before its PCM and marks the end
after its final chunk. The player reports progress as each complete segment finishes
playing.

On a confirmed interruption, the player reports that segment for the stopped response.
The controller keeps the response record until it has applied this report. It then commits
the text through the last fully played segment to conversation history and marks the reply
as interrupted. When playback finishes normally, the controller commits the complete
spoken reply. An interrupted chat bubble shows the committed text with an Interrupted
label. A partly played segment may be repeated on continuation. If synthesis fails, the
controller keeps the reply as text. An interruption during this fallback keeps the text
generated so far.
A model error discards the failed turn. The browser puts the transcript in an empty input field.

```mermaid
sequenceDiagram
    participant Browser
    participant Controller
    participant Pools as LLM and TTS
    Controller-->>Browser: Segment ID, PCM, segment end
    Browser->>Controller: User audio overlaps playback
    Controller-->>Browser: Pause
    alt Brief overlap
        Controller-->>Browser: Resume playback
    else Confirmed interruption
        Controller-->>Browser: Stop response
        Controller->>Pools: Cancel response
        Browser->>Controller: Stopped response ID and last fully played segment
        Controller->>Controller: Commit played text and interruption
        Controller->>Pools: Next request with updated history
    end
```

ASR can process the new turn while the controller waits for the playback report. The next
model request starts after the history update. This applies even if the LLM finished
generating before the interruption. When a typed message stops playback, the browser waits
for confirmation of the history update before sending the text request. A playback report
applies only to its own response ID. Closing the voice connection releases the wait and
commits any playback already confirmed for that reply.

The controller marks the interrupted reply in the model input. The instructions tell the
model how to use that stopping point. A new request takes priority. A request to wait gets
a brief acknowledgement. When the user asks to continue, the model can pick up after the
last complete segment, even if an acknowledgement came in between.

Test an interruption during synthesis, during a sentence, and after the LLM finishes
while audio is still queued. Check that a brief overlap resumes playback, a typed
interruption updates history before the next answer, and a late report leaves newer
replies untouched.

## Tool calling

OmniChat offers `web_search` for typed and spoken turns when a DeepSeek key is available.
Set `DEEPSEEK_API_KEY` in its process environment, or point `web_search.env_file`
in `config/local.json` at a dotenv file. The process value takes precedence.
The controller runs one search per reply when the model requests it. It sends the query to the DeepSeek Search API
and returns the results with their publication dates when available. Gemma receives the current
server time for date and time questions. The search handler adds the language and any publication
window requested by Gemma. For a time-bounded search, it removes sources dated before
the window and keeps undated sources with an unknown publication date.
Set `web_search.market` in `config/local.json` to give shopping queries a default country.
The browser shows the tool status, arguments, and effective query in the reply's
Tool activity block. It lists numbered source links below completed replies.
Spoken answers can refer to sources by name.

The Gemma `vllm_serve` instance uses the Gemma 4 tool parser. `llm-pool` sends tool
calls in the terminal streaming event. The controller validates the arguments
before it runs a search or adds the call to the next model request. The next
request includes the tool result and generates the reply.
[DeepSeek Search API](https://api-docs.deepseek.com/api/search/)

## Design references

- **LLM Workbench** is the reference for the message list, status display, and composer. Its
  `#chat` workflow sends with Enter, adds a line break with Shift+Enter, and lets input methods
  finish composing characters. It restores drafts after a failed send and renders assistant
  Markdown with `markdown-it` and DOMPurify.
- **Omni Translate** is the reference for serving the frontend from FastAPI and for the
  full-height mobile layout. Its audio path illustrates PCM over WebSocket, `vad_state` events,
  and acknowledgements when playback finishes. Its desktop shell uses `spa-foundation`.
- **ChatGPT Voice** used speech recognition, a text model, and synthesis in Standard Voice.
  GPT-Live processes speech directly and can listen while speaking. It can delegate search and
  reasoning to a separate model. The application server converts continuous speech to chat
  messages, with the latest message still open to revision.
  [Standard Voice](https://help.openai.com/en/articles/20001638-retiring-advanced-and-standard-voice-in-chatgpt) · [GPT-Live engineering article](https://openai.com/index/continuous-voice-interaction-with-gpt-live/)
- **Claude Voice** keeps listening in hands-free mode, responds to natural pauses, and stops
  when the user starts speaking again. Users can choose Haiku, Sonnet, or Opus to generate
  replies. The Claude Cookbook shows a separate example that uses ElevenLabs for ASR and TTS
  and Claude for replies.
  [Voice mode in Claude](https://claude.com/resources/articles/think-through-hard-problems-in-voice-mode) · [Hands-free voice and interruptions](https://support.claude.com/en/articles/11101966-use-voice-mode) · [Claude Cookbook](https://platform.claude.com/cookbook/third-party-elevenlabs-low-latency-stt-claude-tts)
- **OpenAI Realtime API** uses `semantic_vad` to allow a longer pause when the words suggest an
  unfinished thought. This is a reference for testing provisional transcripts. On WebSocket
  interruption, the client reports how much audio played using `conversation.item.truncate`,
  and the server truncates the item in the conversation history.
  [Semantic VAD](https://developers.openai.com/api/docs/guides/realtime-vad#semantic-vad) · [Interruption and truncation](https://developers.openai.com/api/docs/guides/realtime-conversations#interruption-and-truncation)
- **Hugging Face Speech to Speech** connects separate VAD, ASR, LLM, and TTS backends. Smart
  Turn v3.2 estimates from audio whether the user has finished. A separate tracker owns turn
  state and can reopen a turn after processing has started. During a possible interruption,
  the browser lowers playback volume. Once new speech is confirmed, the default behaviour
  cancels the reply and clears playback. Generation IDs discard late output from cancelled
  replies. Over WebSocket, the browser reports how much audio played. The server uses
  that report to trim the model history to the played text.
  [Smart Turn](https://github.com/huggingface/speech-to-speech#smart-turn-endpointing) · [Interruption handling](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md#interruption-handling) · [Browser playback](https://github.com/huggingface/speech-to-speech/blob/main/demo/README.md#faster-interruptions) · [Interrupted replies](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md#interrupted-replies)

  Its Realtime Engine pairs a WebSocket or WebRTC client per session with a `PipelineUnit`
  that has its own queues, turn state, and cancellation. `RealtimeService` processes audio and
  commits the ASR revision to the history before calling the LLM. The interface can return
  provisional and final transcripts.
  [Realtime Engine architecture](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md#realtime-engine----high-level-architecture)

  The client registers functions like `web_search` with the model. When the model calls one, the
  client runs it and adds its result to the conversation. The client requests a follow-up reply
  if the result should be spoken. The browser demo uses Serper for search and can pass a camera
  frame to a model with vision.
  [Tool calling](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md#tool-calling-design) · [Browser demo tools](https://github.com/huggingface/speech-to-speech/blob/main/demo/README.md#tools)

  If a tool result arrives during a new user turn, the Python client sends it immediately and
  waits until that turn is committed before requesting a separate spoken follow-up. A finished
  reply that already used the result suppresses the follow-up. The engine and client track the
  result by `call_id`.
  [Handling late tool results](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md#packaged-python-client-tools)

  The Open WebUI example combines text chat with a live voice conversation. A typed message
  sent during the call updates the context for the next spoken reply.
  [Open WebUI example](https://github.com/huggingface/speech-to-speech/blob/main/demo/openwebui/README.md#same-call-smoke-test)
- **LiveKit Agents** handles end-of-turn and interruption decisions independently and can resume
  after a false interruption. Its adaptive detector uses audio to distinguish a listener's
  brief acknowledgement from a genuine interruption.
  [Turn handling](https://docs.livekit.io/agents/logic/turns/) · [Adaptive interruption handling](https://docs.livekit.io/agents/logic/turns/adaptive-interruption-handling/)
- **Pipecat** prioritizes interruptions over queued text and audio. This is a reference for
  prioritizing the browser's stop action.
  [Pipecat frames](https://github.com/pipecat-ai/docs/blob/main/api-reference/server/frames/overview.mdx)
- **Twilio Media Streams** can empty the playback buffer with `clear`. Cleared audio can still
  produce a `mark` acknowledgement, so a phone adapter must track which segments it cleared.
  [Twilio WebSocket messages](https://www.twilio.com/docs/voice/media-streams/websocket-messages#send-a-mark-message)
- **Moshi** is a full-duplex speech-to-speech example. It processes user and assistant speech
  as parallel audio streams.
  [Moshi paper](https://arxiv.org/abs/2410.00037)

## Public route through dc1

The [protected forward](temporary-chat-deployment.md) owns port 8006 on
dc1 and connects to OmniChat on dc2 at port 8016. Keep a single OmniChat
process for the chat store and temporary sessions. To run the app manually
on dc2 while its user service is stopped, use the checkout with `.venv`
installed.

```bash
cd ~/projects/omni-chat
source .venv/bin/activate
OMNICHAT_PUBLIC_ORIGIN=https://chat.omniscripta.com \
  python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8016 --no-proxy-headers
```

The
`translation-services` worktrees use `8030 + 100*n` for the service and `8012 + 100*n` for
Workbench, with `n` from 1 to 9.

The public Host and Origin must match `OMNICHAT_PUBLIC_ORIGIN`. Do not
rewrite the Host to a loopback address. Without the configured origin, the
public site cannot start chats or voice sessions.

The tunnel on dc1 loads `/etc/cloudflared/config.yml`. Add the OmniChat hostname to its
`ingress` list above the final catch-all rule.

```yaml
  - hostname: chat.omniscripta.com
    service: http://127.0.0.1:8006
```

In Cloudflare's **DNS → Records** for `omniscripta.com`, add a proxied CNAME named `chat`
with the same tunnel target as `translate`. Validate the ingress rules and restart
`cloudflared` to load the change. Open `https://chat.omniscripta.com` on the phone once
the forward is running on dc1 and Uvicorn is running on dc2.
[Local tunnel configuration](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/configuration-file/) · [Tunnel DNS records](https://developers.cloudflare.com/tunnel/concepts/routing/#dns-records)

Update the deployed checkout on dc2 and restart the `omni-chat-8016` user service.
[OmniChat on GitHub](https://github.com/Bobcat/omni-chat)

## Voice settings

`OMNICHAT_LLM_POOL_URL` selects the LLM pool and defaults to `http://127.0.0.1:8011`.
`OMNICHAT_MODEL` selects the model and defaults to
`gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve`.

Set `llm_pool.locked_model` in `config/local.json` to the pool ID of a
loaded model to enable switching at `http://127.0.0.1:8016`. The locked
model stays loaded during OmniChat switches. Each switch can unload one
idle model. When several are idle, OmniChat uses the largest measured
VRAM use reported by llm-pool. The public origin lists available and unloaded
models. Only loaded models can be selected there.

The clock normally goes in a system message just before the current user
message. For models listed in `llm_pool.leading_system_only_models`, the
pool client folds it into the leading instructions. Qwen 3.8 needs this
because its template allows only the first message to be a system message.
The user text stays unchanged. Updating the leading instructions reduces
prefix cache reuse for those models.

`config/settings.json` defines the ASR pool URL, recognition options, rolling audio windows,
and silence interval. `config/local.json` holds machine-specific overrides, including the
ASR pool token if needed and the path to the VAD runtime. Set `tts_pool.target` to the
gRPC address of a running `tts-pool` to enable spoken replies. The language picker sets the
recognition language. Synthesis receives the separate `tts_pool.language` setting. Playback
acknowledgements keep the reply active until the queued audio has finished.

```json
{
  "live": {
    "rolling": {
      "vad": { "venv": "/path/to/whisperx/.venv" }
    }
  }
}
```

## First trial

Use Gemma 4 26B through `llm-pool` as the first response model.

1. **Replay turn events.** Test the fixed rules on a thinking pause, a brief acknowledgement,
   and a genuine interruption. Use the same cases when evaluating a local classifier later.
2. **Try a live conversation in the browser.** Start with a headset, then test speakers with
   echo cancellation. Check that playback resumes from the same position, late audio stays
   silent after cancellation, and the next reply accounts for what the user heard. Ask a
   question in text with voice mode off. Start the voice conversation and ask for a shorter
   explanation. Stop voice mode and continue typing. Check that context carries over in both
   directions. Repeat on a phone and check that the composer and buttons remain reachable
   with the on-screen keyboard open.
3. **Test provisional transcripts.** A brief “mm-hm” and “stop” can produce the same events at
   the same duration. Use these cases to see whether a provisional transcript improves the
   decision. The assistant interjecting while the user is still talking is a follow-up
   experiment.

Measure the time from the end of user speech to the first audible reply, from the start of
an interruption to the assistant falling silent, and from a brief acknowledgement to resumed
playback. Count false interruptions and replies that start too early. Compare the end-of-turn delay and early replies with the fixed-rule baseline if a local
classifier is added.
