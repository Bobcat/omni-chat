export class AudioPlayback {
  constructor(onEnded, onProgress) {
    this.context = new AudioContext();
    this.onEnded = onEnded;
    this.onProgress = onProgress;
    this.sources = new Set();
    this.responseId = null;
    this.format = null;
    this.finished = false;
    this.nextAt = 0;
    this.segmentEnds = [];
    this.playedThrough = 0;
  }

  unlock() {
    return this.context.resume();
  }

  begin(id) {
    this.clear();
    this.responseId = id;
  }

  configure(event) {
    if (event.response_id !== this.responseId) return;
    this.format = { rate: event.rate, channels: event.channels, segment: event.segment };
    if (event.paused) this.pause(event.response_id);
  }

  append(bytes) {
    if (!this.responseId || !this.format) return;
    const { rate, channels } = this.format;
    const frames = bytes.byteLength / (2 * channels);
    if (!Number.isInteger(frames) || !frames) return;
    const packet = new DataView(bytes);
    const audio = this.context.createBuffer(channels, frames, rate);
    for (let channel = 0; channel < channels; channel += 1) {
      const samples = audio.getChannelData(channel);
      for (let frame = 0; frame < frames; frame += 1) {
        samples[frame] = packet.getInt16((frame * channels + channel) * 2, true) / 32768;
      }
    }

    const source = this.context.createBufferSource();
    source.buffer = audio;
    source.connect(this.context.destination);
    source.onended = () => {
      source.disconnect();
      this.sources.delete(source);
      this.finishIfDrained();
    };
    const when = Math.max(this.nextAt, this.context.currentTime + 0.02);
    this.sources.add(source);
    source.start(when);
    this.nextAt = when + audio.duration;
  }

  segmentEnd(event) {
    if (event.response_id !== this.responseId || event.segment !== this.format?.segment) return;
    this.segmentEnds.push({ segment: event.segment, endAt: this.nextAt });
    this.reportProgress();
  }

  reportProgress() {
    const previous = this.playedThrough;
    const now = this.context.currentTime;
    while (this.segmentEnds[0]?.endAt <= now) {
      this.playedThrough = this.segmentEnds.shift().segment;
    }
    if (this.playedThrough > previous) this.onProgress(this.responseId, this.playedThrough);
  }

  stop(id) {
    if (id !== this.responseId) return null;
    this.reportProgress();
    const playedThrough = this.playedThrough;
    this.clear(id);
    return playedThrough;
  }

  pause(id) {
    if (id === this.responseId) void this.context.suspend().catch(() => {});
  }

  resume(id) {
    if (id === this.responseId) void this.context.resume().catch(() => {});
  }

  end(id) {
    if (id !== this.responseId) return;
    this.finished = true;
    this.finishIfDrained();
  }

  finishIfDrained() {
    this.reportProgress();
    if (this.responseId && this.finished && this.sources.size === 0) {
      const id = this.responseId;
      const playedThrough = this.segmentEnds.at(-1)?.segment ?? this.playedThrough;
      this.clear();
      this.onEnded(id, playedThrough);
    }
  }

  clear(id = this.responseId) {
    if (id !== this.responseId) return;
    for (const source of this.sources) {
      source.onended = null;
      source.stop();
      source.disconnect();
    }
    this.sources.clear();
    this.responseId = null;
    this.format = null;
    this.finished = false;
    this.nextAt = 0;
    this.segmentEnds = [];
    this.playedThrough = 0;
    void this.context.resume().catch(() => {});
  }

  close() {
    this.clear();
    void this.context.close().catch(() => {});
  }
}
