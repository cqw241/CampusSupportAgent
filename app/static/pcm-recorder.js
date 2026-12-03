// Capture mono PCM directly so the WAV played back is the same WAV sent to the model.
class PcmRecorder extends AudioWorkletProcessor {
  constructor({ processorOptions }) {
    super();
    this.remaining = sampleRate * processorOptions.maxSeconds;
    this.samples = new Int16Array(2048);
    this.offset = 0;
    this.done = false;
    this.port.onmessage = () => this.finish();
  }

  flush() {
    if (!this.offset) return;
    const chunk = this.samples.slice(0, this.offset);
    this.port.postMessage(chunk, [chunk.buffer]);
    this.offset = 0;
  }

  finish() {
    if (this.done) return;
    this.done = true;
    this.flush();
    this.port.postMessage(null);
  }

  process(inputs) {
    if (this.done) return false;
    const mono = inputs[0]?.[0];
    if (!mono) return true;
    const count = Math.min(mono.length, this.remaining);
    for (let i = 0; i < count; i++) {
      const value = Math.max(-1, Math.min(1, mono[i]));
      this.samples[this.offset++] = value * (value < 0 ? 32768 : 32767);
      if (this.offset === this.samples.length) this.flush();
    }
    this.remaining -= count;
    if (this.remaining === 0) this.finish();
    return !this.done;
  }
}

registerProcessor("pcm-recorder", PcmRecorder);
