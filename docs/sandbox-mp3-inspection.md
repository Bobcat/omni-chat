# Offline MP3 inspection

This records the former OmniChat launcher. For the current setup, see
[Switch OmniChat to Sandbox Pool](sandbox-pool-cutover.md).

The dc2 lab can run a small MP3-only `ffprobe` in the same nested gVisor
boundary as the [fixed Python probe](sandbox-runner-probe.md). The upload
route on the integration branch uses that profile. The running service has
not been switched.

## What passed

The lab used the runtime and cgroup code from `541a145` and an FFmpeg 6.1.7 release
verified against the [FFmpeg signing key](https://ffmpeg.org/download.html#releases).
The locally built `ffprobe` was 953,616 bytes. Its only shared library
dependencies were libc and libm, plus the dynamic loader.

| Synthetic input | Parser result |
| --- | --- |
| 4,800-byte MP3 | 2,400 ms |
| Plain text | Rejected |
| MP3 longer than two hours | 7,200,024 ms |
| MP3 of exactly 128 MiB | 67,108,864 ms |

Each job mounted only its input file, read-only and `noexec`. The file was
on disk, outside the in-memory root image. Sentry and gofer ran under the
subordinate host UID. Every job cgroup was removed. The lab used fixed
inputs in a temporary user unit. It did not exercise the launcher socket,
receive any uploads or run the installed services. See
`work/gvisor-probe-logs/dc2-offline-mp3.qE3woH.log`. The local lab script
and verified binary are in `work/mp3-sandbox-lab.msf8dQ/`.

The build used the same FFmpeg minor line as the current dc2 parser and
enabled just the MP3 demuxer, MPEG audio parser, MP3 decoders and file
protocol. No network protocols or other FFmpeg programs were built.
The [source archive](https://ffmpeg.org/releases/ffmpeg-6.1.7.tar.xz)
SHA-256 was `bda602e66efa78163a8c6d3280b984f75e680d6fe4d521761fa8d72c816e2e08`.

```bash
./configure --disable-everything --disable-autodetect --disable-network \
  --disable-doc --disable-debug --disable-x86asm --disable-ffmpeg \
  --disable-ffplay --disable-avdevice --disable-avfilter --disable-swscale \
  --disable-swresample --enable-ffprobe --enable-demuxer=mp3 \
  --enable-protocol=file --enable-parser=mpegaudio --enable-decoder=mp3,mp3float
make -j2 ffprobe
```

## Upload route

OmniChat opens `/run/omnichat-launcher/mp3.sock`, verifies the runner UID
and sends a bounded byte stream. The launcher checks the app UID, stages
one private file and mounts it at `/input.mp3`. Neither filenames nor host
paths travel through the socket. The launcher replies only after it has
removed that job's cgroup and staging. A disconnected request closes its
socket. The runner records pending MP3 jobs for crash recovery and removes
the record after cleanup. It does not publish an MP3 receipt. The 4,096
receipt limit applies only to the fixed Python profile.

OmniChat generates a fresh ID for each inspection and does not retry.
The runner refuses duplicate IDs while an inspection is pending. It
forgets the MP3 ID after cleanup. Requests still need the authorized app
peer and a valid admission deadline.

The MP3 listener owns one inspection slot. OmniChat holds at most one
additional upload waiting on that slot, within the same 30-second budget
as inspection. Further concurrent uploads return 503. MP3 inspection can
run during the separate fixed Python job under the same launcher limits.
A fatal listener error restarts the launcher and stops both jobs. The
local end-to-end test sent a valid upload during a live fixed Python job. The upload
returned 201 and the Python job still returned `385`. Malformed and
overlong files returned 422, including a file of exactly 128 MiB that
passed the byte cap. An absent socket returned 503. Rejected uploads and
runner staging were removed. The test used the real upload handler and
gVisor with temporary sockets under one account. Two generated recordings,
one CBR and one VBR, matched the reference parser at 2,429 ms. See
`work/gvisor-probe-logs/dc2-mp3-upload.mTMjXv.log`. That lab run used
uncommitted code. The log records source hashes for the tested files.

The host-side `ffprobe` call was removed. An unavailable or timed-out
inspection returns 503 without saving the attachment. There is no host
fallback.

## Check the system services before rollout

The launcher binds the inspection socket only with
`OMNICHAT_MP3_INSPECTION=1` and the matching root-owned `ffprobe` file next
to `launcher.pyz`. Package `runner/profiles/mp3.py` with the launcher.
Use the pinned binary from the lab, not `/usr/bin/ffprobe`.

The persistent smoke checks the actual app, launcher and status accounts
with transient system units. It checks that two concurrent uploads finish
through one MP3 slot, and that only the fixed Python receipt remains.
It logs the source, launcher package and parser hashes. The command installs nothing and refuses
to replace existing units or runner state. It needs sudo for the two
temporary units.

```bash
bash tests/sandbox/run-persistent-probe-smoke.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime \
  --mp3 work/mp3-sandbox-lab.msf8dQ/ffprobe
```

On dc2 at `3e9f823`, the earlier smoke passed with the separate app,
launcher and status accounts. A valid upload returned 201 while the Python guest was
active, and the Python guest finished. Malformed and overlong MP3s
returned 422, including the 128 MiB file. A missing socket returned 503.
The test removed rejected uploads and verified that runner staging and
pending state were empty. Both temporary units were removed. See
`work/gvisor-probe-logs/dc2-persistent-probe.uUgZQD.log`. The running app
was not switched.

The extended concurrent-upload and receipt checks passed at `6cc0c57`
under one account in a temporary user unit. See
`work/gvisor-probe-logs/dc2-review3-mp3.QslOoS.log`. They have not yet
run with the separate system accounts. Repeat the wrapper before rollout.

MP3 disconnect and restart cleanup have regression tests. The system-unit
MP3 smoke did not include a live disconnect or a launcher crash.

This phase does not change the worker that transcribes an accepted upload.
That worker and its decoder are separate from the inspection sandbox.
