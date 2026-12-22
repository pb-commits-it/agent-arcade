// World units match the room art. Keep movement and collision deterministic.
export const STEP = 24;
export function walkable(x, y) {
  return (
    x >= 205 &&
    x <= 1340 &&
    y >= 365 &&
    y <= 910 &&
    !(x > 480 && x < 1040 && y > 430 && y < 705)
  );
}
export function pathTo(from, to) {
  if (!walkable(from.x, from.y) || !walkable(to.x, to.y)) return [];
  const cell = (p) => {
    const candidates = [];
    const x = Math.round(p.x / STEP),
      y = Math.round(p.y / STEP);
    for (let dx = -1; dx <= 1; dx++)
      for (let dy = -1; dy <= 1; dy++) {
        const point = { x: (x + dx) * STEP, y: (y + dy) * STEP };
        if (clearSegment(p, point)) candidates.push([x + dx, y + dy]);
      }
    candidates.sort(
      (a, b) =>
        Math.hypot(a[0] * STEP - p.x, a[1] * STEP - p.y) -
        Math.hypot(b[0] * STEP - p.x, b[1] * STEP - p.y),
    );
    return candidates[0];
  };
  const start = cell(from),
    end = cell(to);
  if (!start || !end) return [];
  const key = (p) => p.join(","),
    queue = [start],
    previous = new Map([[key(start), null]]);
  for (let i = 0; i < queue.length && i < 2500; i++) {
    const current = queue[i];
    if (key(current) === key(end)) {
      const path = [];
      let cursor = current;
      while (cursor) {
        path.push({ x: cursor[0] * STEP, y: cursor[1] * STEP });
        cursor = previous.get(key(cursor));
      }
      // Preserve exact endpoints; rounding could strand clicks near a wall.
      return path.reverse().concat([{ ...to }]);
    }
    for (const [dx, dy] of [
      [1, 0],
      [-1, 0],
      [0, 1],
      [0, -1],
    ]) {
      const next = [current[0] + dx, current[1] + dy];
      if (previous.has(key(next)) || !walkable(next[0] * STEP, next[1] * STEP))
        continue;
      previous.set(key(next), current);
      queue.push(next);
    }
  }
  return [];
}

export function clearSegment(from, to) {
  const steps = Math.max(
    1,
    Math.ceil(Math.hypot(to.x - from.x, to.y - from.y) / 2),
  );
  for (let i = 0; i <= steps; i++) {
    if (
      !walkable(
        from.x + ((to.x - from.x) * i) / steps,
        from.y + ((to.y - from.y) * i) / steps,
      )
    )
      return false;
  }
  return true;
}

// Consume a whole frame's distance, including leftover distance at corners.
export function followRoute(position, route, distance) {
  position = { ...position };
  while (route.length && distance > 0) {
    const target = route[0];
    const length = Math.hypot(target.x - position.x, target.y - position.y);
    if (length <= distance) {
      position = { ...route.shift() };
      distance -= length;
    } else {
      position.x += ((target.x - position.x) / length) * distance;
      position.y += ((target.y - position.y) / length) * distance;
      break;
    }
  }
  return position;
}
