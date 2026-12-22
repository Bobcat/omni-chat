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
in [settings.json](../config/settings.json) or its local override.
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

When upgrading from a version with file support, stop new uploads and pause
background summaries before switching versions. Check pending and running jobs,
including completed transcripts awaiting a summary. A queued summary can go
to the remote model that accepted the job. Stop the old process before starting
the new one. The new process locks the database itself.

Keep the old database, files and worker data together. Startup leaves them
in place. Users can reopen the conversation text but cannot retrieve files
or job results through the app. Deleting a chat can still cascade to related
rows in an old database. The old files remain on disk. Plan migration or
deletion separately.

Remove local overrides for retired file limits and tools. Compare the keys in
`limits` and `temporary_chat` with [settings.json](../config/settings.json).
The timeout for reading a temporary message is now `limits.message_timeout_s`.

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
