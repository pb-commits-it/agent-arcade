import test from "node:test";
import assert from "node:assert/strict";
import { ActionPlayback } from "../web/playback.js";
test("a newer action cancels pending playback from an older action", async () => {
  const painted = [];
  const p = new ActionPlayback((url, seq) => painted.push(seq));
  p.play(
    {
      seq: 1,
      fps: 60,
      duration_frames: 2,
      frames: [
        { at_frame: 1, png: "one" },
        { at_frame: 2, png: "two" },
      ],
    },
    "old-final",
    1,
  );
  p.showFinal("new-final", 2);
  await new Promise((resolve) => setTimeout(resolve, 80));
  assert.deepEqual(painted, [2]);
});
test("a mismatched clip falls back to the committed final frame", () => {
  const painted = [];
  new ActionPlayback((url, seq) => painted.push([url, seq])).play(
    { seq: 3, fps: 60, frames: [] },
    "current",
    4,
  );
  assert.deepEqual(painted, [["current", 4]]);
});

test("a throttled callback jumps to the final frame rather than replaying stale samples", async () => {
  let now = 0;
  const painted = [];
  const p = new ActionPlayback(
    (url, seq, sample) => painted.push({ url, sample }),
    undefined,
    () => now,
  );
  p.play(
    {
      seq: 1,
      fps: 60,
      duration_frames: 2,
      frames: [
        { at_frame: 1, png: "one" },
        { at_frame: 2, png: "two" },
      ],
    },
    "final",
    1,
  );
  now = 10000;
  await new Promise((resolve) => setTimeout(resolve, 40));
  assert.deepEqual(painted, [{ url: "final", sample: null }]);
});
