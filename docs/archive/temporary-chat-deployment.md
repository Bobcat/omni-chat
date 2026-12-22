# Temporary Chat setup

OmniChat runs without a host monitoring service. Use one app process per
chat store. Temporary sessions live in that process until the guest ends
them, they expire or the app stops. A failed network connection can delay
the browser's close signal. The idle timeout still applies.

## Local use

Set `temporary_chat.enabled` to `true` in `config/local.json`. Keep your
other settings. The LLM Pool URL must use `127.0.0.1` or `::1`.
OmniChat rejects remote chat models in temporary sessions. Web search can
send queries to DeepSeek Search when configured.

Bind the app to IPv4 loopback. The server port must match `loopback_port`
in [settings.json](../../config/settings.json) or its local override.
Changing this setting does not change the port that Uvicorn binds.

```bash
python -m uvicorn app.main:app --host 127.0.0.1 --port 8016 --no-proxy-headers
```

Open `http://127.0.0.1:8016` directly. Only direct local requests can use
local tools. See [Sandbox Pool setup](local-python-pilot.md) for their
separate switches and restrictions.

## Public text and search

Expose the site through a trusted HTTPS proxy. Set `OMNICHAT_PUBLIC_ORIGIN`
to one HTTPS origin without a port, path or trailing slash. Set the same
origin and a list of allowed local models for Temporary Chat. Replace the
example host and model with your own values.

```json
{
  "temporary_chat": {
    "enabled": true,
    "public_origin": "https://chat.example.org",
    "verified_models": ["local-model"]
  }
}
```

Keep the backend on loopback. Configure the proxy to accept only your
public hostname, preserve the public Host and browser Origin, and replace
any incoming `X-Forwarded-Proto` with a single `https` value on HTTPS
requests. A proxy that rewrites Host to the loopback address and omits
forwarding headers can expose local tools to public clients.

For example, set these headers in the nginx location that forwards
requests for the allowed HTTPS host.

```nginx
proxy_set_header Host $host;
proxy_set_header X-Forwarded-Proto https;
```

Disable request body logging and response caching. Keep cookies and
session keys out of access logs.

The opening notice links to **Learn more**. The same explanation of how
OmniChat handles data is available from **Privacy & data** in the sidebar.
The app checks the origin, confirmation, guest cookie and separate tab key.
The proxy handles TLS and any site access controls. Public temporary chats
have no code or voice tools.

## Upgrading an existing installation

Check the directory containing the chat database before restarting. OmniChat
creates a missing directory with mode `0700`. It refuses to start if the
directory belongs to another user or grants any group or other permissions.
It leaves existing permissions unchanged.

### If the installation used chat files

Start with an empty database. Set `OMNICHAT_CHAT_DB` to a new path in a
private directory. The old chats will disappear from Recent chats. OmniChat
does not copy, delete or fall back to the old data. Installations without
file data can keep their existing database.

Starting a regular or temporary chat in the new database replaces the
browser's guest cookie. Switching back to the old database will no longer
give that browser access to its old chats.

Before switching, stop the old OmniChat process. This stops uploads and
background summaries. A pending summary could otherwise send a transcript
to the remote model that accepted the job. The old and new processes use
different locks. The new one locks `<database>.lock` before opening SQLite.

If the old database has a `transcription_jobs` table, check outstanding
work with this read-only query.

```sql
SELECT state, COUNT(*)
FROM transcription_jobs
WHERE state IN ('pending', 'submitted')
   OR (state = 'completed' AND summary IS NULL AND summary_failed = 0)
GROUP BY state;
```

Check the ASR worker queue named by `OMNICHAT_TRANSCRIPTION_QUEUE`.
Withdraw unclaimed OmniChat jobs in `inbox` or let them finish. Wait for
the worker to release running jobs. Check its `done` and `error` copies too.
Leave other applications' jobs alone.

Before reopening access, account for the old database, `<database>.files/`,
`<database>.audio/`, any older `audio-attachments/` directory and the worker
copies. Arrange their retention or removal in the same maintenance window.
Switching databases leaves these bytes on disk. The 30-day CSV expiry has
stopped. Deleting a chat in the new app cannot reclaim old files.

Reusing a file-era database would show old tool activity and queued replies
without current job status. Markdown links from CSV content that previously
appeared as plain text would become clickable. Following one can send data
in its URL to a third party.

Remove `OMNICHAT_CSV_ATTACHMENTS`, `OMNICHAT_PYTHON_CSV` and
`OMNICHAT_TRANSCRIPTION_QUEUE` from the OmniChat service configuration.
Ask users to reload open tabs so the old upload button disappears.

### Configuration and restart

Remove local overrides for retired file limits and tools. Compare the keys in
`limits` and `temporary_chat` with [settings.json](../../config/settings.json).
The timeout for reading a temporary message is now `limits.message_timeout_s`.

In `config/local.json`, remove every key under `web_search` except
`env_file`. OmniChat ignores other keys in this section.

Before restarting, rename `temporary_chat.cloudflare_origin` to
`temporary_chat.public_origin` and remove any overrides for
`limits.temporary_guard_s` and `limits.temporary_route_max_age_s`.
Unknown keys in these sections prevent startup. Keep the existing public
URL and model list. Remove the obsolete top-level `public_proxy_name` setting. Set
`temporary_chat.public_origin` to `null` to keep Temporary Chat local only.

A code update leaves installed host services alone. If a separate service
carries the site's traffic, keep it running until a replacement has passed
the local and public checks. Plan for a short interruption when switching
the listener. Restarting OmniChat ends every temporary session.

Check the local and public pages. Through the public proxy,
`GET /api/models` must omit model switching controls
and remote models, even with an `Origin` header set to the local URL.
End a test chat, confirm the old key fails and check that the chat never
appears in history. See
[limits and data handling](temporary-chat-and-limits.md).
