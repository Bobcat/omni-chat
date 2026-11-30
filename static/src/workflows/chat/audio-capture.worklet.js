const TARGET_RATE = 16000;
const CHUNK_SAMPLES = 1280;

class OmniChatPCM extends AudioWorkletProcessor {
  constructor() {
    super();
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.offset = 0;
    this.chunk = new DataView(new ArrayBuffer(CHUNK_SAMPLES * 2));
  }

  process(inputs) {
    const samples = inputs[0]?.[0];
    if (!samples) {
      return true;
    }
    for (const sample of samples) {
      this.phase += TARGET_RATE;
      this.sum += sample;
      this.count += 1;
      if (this.phase >= sampleRate) {
        this.phase -= sampleRate;
        const mean = Math.max(-1, Math.min(1, this.sum / this.count));
        const pcm = Math.round(mean * (mean < 0 ? 32768 : 32767));
        this.chunk.setInt16(this.offset * 2, pcm, true);
        this.sum = 0;
        this.count = 0;
        this.offset += 1;
        if (this.offset === CHUNK_SAMPLES) {
          this.port.postMessage(this.chunk.buffer, [this.chunk.buffer]);
          this.offset = 0;
          this.chunk = new DataView(new ArrayBuffer(CHUNK_SAMPLES * 2));
        }
      }
    }
    return true;
  }
}

registerProcessor("omnichat-pcm", OmniChatPCM);
