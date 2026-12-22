// A latest-action player: never builds a replay backlog or invents in-between frames.
export class ActionPlayback {
  constructor(paint, onPlaying = () => {}, now = () => performance.now()) {
    this.paint = paint;
    this.now = now;
    this.onPlaying = onPlaying;
    this.generation = 0;
    this.timer = null;
  }
  cancel() {
    this.generation++;
    clearTimeout(this.timer);
    this.onPlaying(false);
  }
  showFinal(url, seq) {
    this.cancel();
    this.paint(url, seq, null);
  }
  play(clip, finalURL, seq) {
    this.cancel();
    const generation = this.generation;
    if (
      !clip ||
      clip.seq !== seq ||
      !Array.isArray(clip.frames) ||
      clip.frames.length > 31 ||
      clip.fps !== 60
    ) {
      this.paint(finalURL, seq, null);
      return;
    }
    const began = this.now();
    this.onPlaying(true);
    const frames = clip.frames;
    const draw = (index) => {
      if (generation !== this.generation) return;
      const elapsed = this.now() - began;
      while (
        index + 1 < frames.length &&
        (frames[index + 1].at_frame / 60) * 1000 <= elapsed
      )
        index++;
      if (
        index >= frames.length ||
        elapsed >= ((clip.duration_frames + 1) / 60) * 1000
      ) {
        this.paint(finalURL, seq, null);
        this.onPlaying(false);
        return;
      }
      const sample = frames[index];
      this.paint("data:image/png;base64," + sample.png, seq, sample.at_frame);
      const next = frames[index + 1]?.at_frame ?? clip.duration_frames + 1;
      this.timer = setTimeout(
        () => draw(index + 1),
        Math.max(0, began + (next / 60) * 1000 - this.now()),
      );
    };
    this.timer = setTimeout(
      () => draw(0),
      ((frames[0]?.at_frame || 0) / 60) * 1000,
    );
  }
}
