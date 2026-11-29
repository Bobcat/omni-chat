# OmniChat architecture

OmniChat is a proposed self-hosted assistant for questions, explanations, brainstorming, and
editing text. Users can type or talk in the same conversation and read or listen to replies.
During live voice, a turn engine decides when to wait, answer, resume, or yield the turn.
A timing model can advise on that decision. The conversation controller carries out the actions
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
        C <-->|"Events and turn actions"| Turn["realtime-turn-engine"]
        C <-->|"Tool calls and results"| Tools["Tool handlers (planned)"]
    end
    subgraph Pools["Pool services"]
        ASRPool["asr-pool"]
        LLMPool["llm-pool<br/>Response model<br/>Optional timing model"]
        TTS["tts-pool"]
    end
    Mic -->|"PCM input"| C
    Chat <-->|"Typed input and reply text"| C
    C -->|"PCM and playback commands"| Player
    Player -->|"Playback status"| C
    C <--->|"ASR tasks and results"| ASRPool
    C <--->|"Conversation, replies, and timing advice<br/>Tool calls and results (planned)"| LLMPool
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

## Proposed source tree

```text
.
├── app/
│   ├── main.py                        # FastAPI, static assets, HTTP, and WebSocket
│   ├── conversation.py                # History, ASR runner, turn actions, and tool calls
│   ├── realtime_turn_engine.py        # Turn state, timing rules, and actions
│   ├── tools/                         # Planned tool handlers
│   └── upstreams/
│       ├── asr_pool.py                # Submit ASR tasks and receive results
│       ├── llm_pool.py                # Stream replies and request timing advice
│       └── tts_pool.py                # Synthesize speech and stream PCM over gRPC
├── static/
│   ├── index.html                     # Shared chat page for desktop and phones
│   ├── app.css                        # Responsive chat layout and controls
│   ├── foundation/
│   │   └── spa-foundation/            # Base styles
│   └── src/
│       ├── app.js                     # Mount the chat workflow
│       ├── api-client.js              # HTTP and WebSocket messages
│       └── workflows/
│           └── chat/
│               ├── index.js           # Text input, message list, and voice button
│               ├── audio-capture.js   # Open the microphone and send PCM
│               └── audio-playback.js  # Play and stop audio, report playback status
├── tests/
│   └── test_realtime_turn_engine.py   # Test actions and late decisions with events
└── pyproject.toml                     # Python dependencies, including realtime-asr-engine
```

A typed message goes from `static/src/workflows/chat/index.js` through `api-client.js` and
`app/main.py` to `app/conversation.py`. The controller adds the conversation history and
requests a reply through `llm_pool.py`.

For voice, PCM arrives over the same backend. `conversation.py` runs ASR tasks through
`asr_pool.py` and passes speech observations, timers, and playback status to
`realtime_turn_engine.py`. When the turn engine requests a reply, the controller calls
`llm_pool.py`, sends text to `tts-pool` through `tts_pool.py`, and delivers PCM to
`audio-playback.js`.

## Text and voice in the same conversation

The first page has a message list, a text input with **Send**, and a **Start voice conversation**
button. Sending text commits a typed turn immediately. For speech, the controller adds the
final transcript once the turn boundary is confirmed. The browser sends each typed message
with its conversation ID, and `app/conversation.py` keeps a shared history of typed and spoken
turns. Incoming text fragments update a single assistant message.

In the first prototype, the voice button enables the microphone and spoken replies together.
Users can keep typing and reading during a voice conversation. **Stop voice conversation**
closes the microphone and stops playback. The same chat stays open for typed messages.

## Desktop and mobile layout

OmniChat serves one responsive chat page on desktop and phones. `static/index.html` loads the
base styles from `spa-foundation`. `static/src/app.js` mounts the chat workflow, and
`api-client.js` connects it to a local conversation on the FastAPI backend. The message list
scrolls within the available screen height. The text input, **Send**, and the voice button stay
together at the bottom and remain accessible with the on-screen keyboard open.

## Turn taking

The first prototype uses one `realtime-turn-engine` per voice session. This Python module runs
inside the FastAPI backend. The ASR engine reports speech activity and transcript revisions.
The turn engine tracks who has the turn and marks the end of a user turn on the audio timeline.
ASR can confirm a segment while the turn is still open. The controller carries out turn actions
and manages the conversation context, model streams, and playback buffer.

The turn engine receives timestamped events for speech transitions, elapsed silence, and
playback status. Both fixed rules and a timing model can evaluate the same event sequence.

| Action | What the controller does |
| --- | --- |
| `wait` | Keeps the microphone open and forwards the next relevant event. |
| `start_answer` | Starts the response model once ASR has processed the speech up to the chosen turn boundary. |
| `resume` | Resumes the paused reply from the same playback position. |
| `yield` | Cancels the active reply and clears the playback buffer. |

The turn engine issues at most one timing request at a time per session and associates it with
the current version of the turn state. The controller makes the model call and returns the
advice. The turn engine applies it if the version is still current and the action fits the
state. If the user keeps speaking, advice to start answering may expire. Recording continues
throughout.

## Interruptions and conversation history

When the user starts speaking during a reply, the turn engine immediately requests a pause.
Its timing decision determines whether playback resumes or the reply is cancelled. On
cancellation, the controller invalidates the response ID, clears the playback buffer, and
cancels the active LLM and TTS streams. The player drops any late audio for that response.

A typed message sent during a reply cancels the active reply and starts a new turn. The
controller keeps the text that was shown or spoken and marks the reply as interrupted. The
next model call includes that text and the earlier user turns. In the first prototype, the
player reports completion for each fully played TTS segment. After an interruption in the
middle of a segment, words the user heard may be missing from the context if they had yet to
appear in the chat.

## Tool calling

Tool calling is planned for a follow-up phase. `app/conversation.py` will include the available
tool definitions when it requests a reply. When the response model calls a tool, the controller
validates its arguments and runs the matching handler in `app/tools/`. The controller records
the call and its result in the same conversation using the call ID, then asks the model to
continue. The resulting reply follows the usual text or speech path.

Start with one web search or local lookup in text chat. This phase requires `llm-pool` to
carry tool definitions, structured calls, and tool results through its API.
[Current llm-pool request fields](https://github.com/Bobcat/llm-pool#request-fields)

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
  replies. Over WebSocket, the browser reports how much audio played for use in the history.
  [Smart Turn](https://github.com/huggingface/speech-to-speech#smart-turn-endpointing) · [Interruption handling](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md#interruption-handling) · [Browser playback](https://github.com/huggingface/speech-to-speech/blob/main/demo/README.md#faster-interruptions)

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

## Running on dc1

Once the app is installed in `.venv`, start it with Uvicorn from the checkout.

```bash
cd ~/projects/omni-chat
source .venv/bin/activate
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8006
```

OmniChat uses port 8006 on dc1 and port 8016 on dc2. The
`translation-services` worktrees use `8030 + 100*n` for the service and `8012 + 100*n` for
Workbench, with `n` from 1 to 9.

The tunnel on dc1 loads `/etc/cloudflared/config.yml`. Add the OmniChat hostname to its
`ingress` list above the final catch-all rule.

```yaml
  - hostname: chat.omniscripta.com
    service: http://127.0.0.1:8006
```

In Cloudflare's **DNS → Records** for `omniscripta.com`, add a proxied CNAME named `chat`
with the same tunnel target as `translate`. Validate the ingress rules and restart
`cloudflared` to load the change. Open `https://chat.omniscripta.com` on the phone once
Uvicorn is running on dc1.
[Local tunnel configuration](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/configuration-file/) · [Tunnel DNS records](https://developers.cloudflare.com/tunnel/concepts/routing/#dns-records)

Update the checkout on dc1 with `git pull --ff-only` and then restart Uvicorn.
[OmniChat on GitHub](https://github.com/Bobcat/omni-chat)

## First trial

Use Gemma 4 26B through `llm-pool` as the first response model.

1. **Replay turn events.** Compare fixed rules and the timing model on a thinking pause, a brief
   acknowledgement, and a genuine interruption. Delay decisions deliberately and check that the
   turn engine rejects stale ones.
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
playback. Count false interruptions and replies that start too early. Measure how long timing
requests wait while the response model is generating to see which timing model fits the
existing pool.
