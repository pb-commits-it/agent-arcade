import test from "node:test";
import assert from "node:assert/strict";
import {
  walkable,
  pathTo,
  clearSegment,
  followRoute,
} from "../web/navigation.js";
test("approaching the rear cabinet routes around the lounge", () => {
  const route = pathTo({ x: 760, y: 870 }, { x: 731, y: 405 });
  assert.ok(route.length > 0);
  assert.ok(route.every((p) => walkable(p.x, p.y)));
  assert.ok(route.some((p) => p.x <= 480 || p.x >= 1040));
});
test("solid lounge and walls cannot be movement destinations", () => {
  assert.equal(walkable(700, 550), false);
  assert.equal(walkable(50, 500), false);
  assert.deepEqual(pathTo({ x: 760, y: 870 }, { x: 700, y: 550 }), []);
});

test("wall-adjacent clicks preserve exact destinations", () => {
  const target = { x: 205, y: 910 };
  const route = pathTo({ x: 760, y: 870 }, target);
  assert.deepEqual(route.at(-1), target);
  let from = { x: 760, y: 870 };
  for (const point of route) {
    assert.ok(clearSegment(from, point));
    from = point;
  }
});
test("walking speed is independent of route corners and refresh rate", () => {
  const route = [
    { x: 300, y: 850 },
    { x: 400, y: 850 },
  ];
  const start = { x: 300, y: 900 };
  const single = followRoute(start, structuredClone(route), 100);
  let small = start,
    remaining = structuredClone(route);
  for (let i = 0; i < 100; i++) small = followRoute(small, remaining, 1);
  assert.deepEqual(single, { x: 350, y: 850 });
  assert.deepEqual(small, single);
});
