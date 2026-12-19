# OmniChat

OmniChat is a self-hosted web app for text and live voice chat. Pick a
model, follow its reply as it streams, and reopen saved conversations
in the same browser.

FastAPI serves the browser interface from `static/`. The backend in
`app/` stores chats in SQLite and sends model requests to
[LLM Pool](https://github.com/Bobcat/llm-pool).

## Run locally

Use Python 3.11 or newer and Git. Load a model in LLM Pool that supports
multi-turn chat and tool calls. Run these commands from the repository
root, replacing `your-loaded-model-id` with that model's ID.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
export OMNICHAT_MODEL="your-loaded-model-id"
python -m uvicorn app.main:app --host 127.0.0.1 --port 8016 --no-proxy-headers
```

Set `OMNICHAT_LLM_POOL_URL` before startup if LLM Pool runs somewhere
other than `http://127.0.0.1:8011`. Open [OmniChat](http://127.0.0.1:8016/)
and send a message.

Run the tests with `python -m unittest discover -s tests` in the same
virtual environment.

## Optional features

Override [the defaults](config/settings.json) in the Git-ignored
`config/local.json`. Include only the settings you want to change.

- [Live voice](docs/voice-assistant-architecture.md#voice-settings) uses
  ASR Pool for speech recognition and a local voice activity detector.
  Configure TTS Pool for spoken replies.
- Set `DEEPSEEK_API_KEY` to enable web search through DeepSeek.
- [Local tools](docs/local-python-pilot.md) use a separate Sandbox Pool
  service for Python, Bash and file inspection. You can analyze a CSV
  and download the result in chat.

## License

This repository does not specify a project license.
