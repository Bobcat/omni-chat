# Temporary Chat on dc1 and dc2

The public site uses Cloudflare, a loopback listener on dc1 at port 8006,
and a dedicated SSH forward to OmniChat on dc2 at port 8016. Keep the
original Host header. Cloudflare sees plaintext. The [guest notice](temporary-chat-and-limits.md)
explains this before a public session starts.

## Install

The [deployment files](../deploy/temporary-chat/) use example addresses
and an example account. Make a private copy. Set `dc1` and `dc2` in
`route.json` to the actual IPv4 endpoints. Set `user` and the socket’s
`SocketUser` to the same deployment account. Check the verified SSH host
key, Cloudflare ingress and service paths before use. The dc1 user service must
be able to run `ssh -o BatchMode=yes -o StrictHostKeyChecking=yes dc2 hostname`
without an interactive login. Both user managers need lingering. dc1 uses
the system Python with PyYAML. Check that neither host reserves memory
for kernel crash dumps or has a crash kernel loaded. Both
`/sys/kernel/kexec_crash_size` and `/sys/kernel/kexec_crash_loaded`
should read zero.

1. Generate the manifest in the private copy using the exact order below.
   The installer checks all seven files. Transfer the directory to both
   hosts and check that the manifest digest matches on both. Run
   the host installer on dc2 and then dc1. It saves the previous files under `/var/backups`, masks
   hibernation, hybrid sleep and suspend-then-hibernate, installs the
   route verifier on dc2 and sets memory limits for cloudflared on dc1.
   The installer leaves existing connections open.

   ```bash
   sha256sum 70-omni-memory.conf install-host.sh omni-chat-route.socket \
     omni-chat-route@.service omni-chat-forward.service route.json route.py > SHA256SUMS
   sudo /bin/bash ./install-host.sh
   ```

2. On dc2 install `70-omni-memory.conf` under both
   `~/.config/systemd/user/llm-pool.service.d/` and
   `~/.config/systemd/user/omni-chat-8016.service.d/`. Install
   `71-temporary-startup.conf` only in the latter. Use
   `systemctl --user daemon-reload`. Enable both services. New limits must
   hold for all active processes. If the current pool, its workers or
   cloudflared still have old limits, drain and restart the affected
   service before enabling temporary sessions.
3. On dc1 install `omni-chat-forward.service` in
   `~/.config/systemd/user/` and reload the user manager. Run the test
   below before retiring the old manual SSH forward. It checks a separate
   loopback listener on port 18006 without authorizing public sessions.
   The verifier handles one connection at a time. On an existing installation,
   drain and stop the managed forward before running this check.

   ```bash
   systemd-run --user --pipe --collect --wait -p RuntimeDirectory=omni-route-check \
     -p RuntimeDirectoryMode=0700 -p MemorySwapMax=0 -p LimitCORE=0 \
     -p CoredumpFilter=0x0 -- /usr/local/libexec/omni-chat/route.py check
   ```

4. Drain the old connection, verify the owner of the 8006 listener, then
   stop only the manual forward. Run
   `systemctl --user enable --now omni-chat-forward.service` on dc1.
   On dc2 check that `/run/omni-chat-route/ready` is root-owned, fresh
   and names the exact HTTPS origin. Retire the pilot watcher and its
   runtime user drop-ins. Start OmniChat from the merged checkout with
   one Uvicorn process and `--no-proxy-headers`. Keep the persistent
   `OMNICHAT_PUBLIC_ORIGIN` setting and set `temporary_chat.enabled`,
   `cloudflare_origin` and `verified_models` in the local settings as
   described in the [limits document](temporary-chat-and-limits.md#configuration).
   Retain the other local settings. Leave temporary file and code switches
   off pending their separate verification.
5. Check both model lists, start and end a synthetic chat on each route,
   and verify empty history, rejection of stale keys, disclosure, search,
   and continued access to regular chats. Check the service journals
   and chat store for test markers. A service restart ends temporary chats.
   Verify reconnect and session revocation with synthetic data before
   inviting guests.

## How a connection is verified

The dc1 service starts SSH with strict host key checks and clears inherited
forwards. It requests just the loopback forward over the control socket.
The dc2 relay connects to a local systemd socket owned by the configured user.
The verifier gets the caller PID from the kernel, finds the SSH session
and checks both sshd processes and the connected peer. It sets zero swap
and dump limits for that session before reporting the source port. dc1
compares that port with its own SSH connection before opening the forward.
Both chat modes depend on this verified connection. If dc2 cannot verify
the SSH session, or the peer or listener changes, the whole public site
loses the forward until the service reconnects. Check the expected
`/usr/sbin/sshd` path and process layout before upgrading OpenSSH.

Every five seconds dc1 checks the listener, peer, SSH client and cloudflared
process limits, hibernation masks and Cloudflare configuration. Keep log
overrides out of the config, command line, unit and system manager
environments. The check rejects nonempty `EnvironmentFile=` and
`PassEnvironment=` settings.
If the dc1 memory or Cloudflare checks fail, dc1 withdraws approval for public
Temporary Chat. Regular chat can still use the verified SSH connection
while Cloudflare is available.

The dc2 verifier checks the SSH processes and writes the origin, a connection ID
and a boot-relative timestamp atomically. It removes the record on
disconnect. Only this record authorizes the public route. The app checks
it on access and every five seconds, rejects records aged 20 seconds or
more and closes existing public sessions when the ID changes. A stalled
check can take up to the freshness limit plus one app check interval to
revoke idle sessions. The app also checks its own protections, the LLM
Pool cgroup and each worker. It skips processes that have already released
their address space and rechecks the whole group once if a worker disappears.
It requires at least one live worker. An unreadable live worker or a
local protection failure closes all temporary sessions. The app
logs protection changes without session keys or connection IDs.

For a planned route change, turn off public Temporary Chat first by
clearing `temporary_chat.cloudflare_origin` and restarting OmniChat.
To stop both modes of Temporary Chat, set `temporary_chat.enabled` to
false and restart. Keep the protected tunnel for regular public traffic.
Do not restore the old pilot wrapper or its PID files.
