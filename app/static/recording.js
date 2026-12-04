export const MAX_RECORDING_SECONDS = 30;

function makeWav(chunks, sampleRate) {
  const bytes = chunks.reduce((size, chunk) => size + chunk.byteLength, 0);
  const buffer = new ArrayBuffer(44 + bytes);
  const header = new DataView(buffer);
  const tag = (offset, value) => header.setUint32(offset, value);
  const short = (offset, value) => header.setUint16(offset, value, true);
  const long = (offset, value) => header.setUint32(offset, value, true);
  tag(0, 0x52494646); // RIFF
  long(4, 36 + bytes);
  tag(8, 0x57415645); // WAVE
  tag(12, 0x666d7420); // fmt
  long(16, 16);
  short(20, 1); // PCM
  short(22, 1); // mono
  long(24, sampleRate);
  long(28, sampleRate * 2);
  short(32, 2);
  short(34, 16);
  tag(36, 0x64617461); // data
  long(40, bytes);
  let offset = 44;
  for (const chunk of chunks) {
    for (const sample of chunk) {
      short(offset, sample);
      offset += 2;
    }
  }
  return new Blob([buffer], { type: "audio/wav" });
}

export async function startRecording(onComplete, onError) {
  if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext || !window.AudioWorkletNode) {
    throw new Error("当前浏览器无法录音，请通过 localhost 或 HTTPS 打开页面");
  }
  const context = new AudioContext({ sampleRate: 16000 });
  let stream;
  const release = () => {
    stream?.getTracks().forEach((track) => track.stop());
    void context.close();
  };
  try {
    // Request access while the record button's activation is still available.
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, autoGainControl: false, echoCancellation: false, noiseSuppression: false },
    });
    await context.resume();
    await context.audioWorklet.addModule("/static/pcm-recorder.js");
    const source = context.createMediaStreamSource(stream);
    const recorder = new AudioWorkletNode(context, "pcm-recorder", {
      channelCount: 1,
      processorOptions: { maxSeconds: MAX_RECORDING_SECONDS },
    });
    const chunks = [];
    recorder.port.onmessage = ({ data }) => {
      if (data) {
        chunks.push(data);
        return;
      }
      release();
      if (chunks.length) onComplete(makeWav(chunks, context.sampleRate));
      else onError("没有录到声音，请重新录制");
    };
    recorder.onprocessorerror = () => {
      release();
      onError("录音中断，请重新录制");
    };
    source.connect(recorder).connect(context.destination);
    return () => recorder.port.postMessage("stop");
  } catch (error) {
    release();
    throw error;
  }
}
