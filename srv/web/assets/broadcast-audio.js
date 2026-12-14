window.OpsBroadcastAudio = class {
  constructor() {
    this.context = null;
    this.nextTime = 0;
    this.sources = new Set();
  }

  unlock() {
    const AudioContext = window.AudioContext || window.webkitAudioContext;
    if (!AudioContext) return;
    if (!this.context || this.context.state === "closed") this.context = new AudioContext();
    if (this.context.state !== "running") this.context.resume().catch(() => {});
  }

  stop() {
    for (const source of this.sources) {
      source.stop();
      source.disconnect();
    }
    this.sources.clear();
    this.nextTime = 0;
  }

  push(payload, codec) {
    if (!this.context || this.context.state === "closed") this.unlock();
    const context = this.context;
    if (!context || !payload.length) return;
    const pcm = ["pcm_s16le_48k_stereo", "s16le48", "pcm"].includes(String(codec).toLowerCase());
    if (pcm && payload.length % 4) return;
    const channels = pcm ? 2 : 1;
    const frames = pcm ? payload.length / 4 : payload.length;
    const buffer = context.createBuffer(channels, frames, pcm ? 48000 : 8000);
    const view = new DataView(payload.buffer, payload.byteOffset, payload.byteLength);
    for (let channel = 0; channel < channels; channel++) {
      const output = buffer.getChannelData(channel);
      for (let i = 0; i < frames; i++) {
        if (pcm) {
          output[i] = view.getInt16(i * 4 + channel * 2, true) / 32768;
        } else {
          const value = (~payload[i]) & 255;
          const magnitude = ((((value & 15) << 3) + 132) << ((value >> 4) & 7)) - 132;
          output[i] = (value & 128 ? -magnitude : magnitude) / 32768;
        }
      }
    }
    if (this.nextTime - context.currentTime > 0.6) this.stop();
    if (this.nextTime <= context.currentTime) this.nextTime = context.currentTime + 0.12;
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(context.destination);
    this.sources.add(source);
    source.onended = () => {
      this.sources.delete(source);
      source.disconnect();
    };
    source.start(this.nextTime);
    this.nextTime += buffer.duration;
  }
};
