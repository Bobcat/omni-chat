export async function openAudioCapture(onFrame) {
  if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext) {
    throw new Error("Microphone capture requires a secure browser page.");
  }
  const context = new AudioContext();
  let stream;
  let source;
  let worklet;

  const stop = () => {
    if (worklet) {
      worklet.port.onmessage = null;
      worklet.disconnect();
    }
    source?.disconnect();
    stream?.getTracks().forEach((track) => track.stop());
    void context.close().catch(() => {});
  };

  try {
    await context.resume();
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    await context.audioWorklet.addModule(new URL("./audio-capture.worklet.js", import.meta.url));
    source = context.createMediaStreamSource(stream);
    worklet = new AudioWorkletNode(context, "omnichat-pcm", {
      numberOfInputs: 1,
      numberOfOutputs: 0,
      channelCount: 1,
    });
    worklet.port.onmessage = (event) => onFrame(event.data);
    source.connect(worklet);
    return stop;
  } catch (error) {
    stop();
    throw error;
  }
}
