export function placeBubbles(actors) {
  const placed=[];
  for (const actor of actors) {
    let chosen;
    for (const dy of [0,-130,-260,130,260,-390]) {
      for (const dx of [0,-310,310,-620,620]) {
        const box={id:actor.id,x:Math.max(12,Math.min(1234,actor.x-145+dx)),y:Math.max(12,Math.min(894,actor.y-205+dy)),width:290,height:118};
        const overlaps=placed.some(p=>box.x<p.x+p.width+10&&box.x+box.width+10>p.x&&box.y<p.y+p.height+10&&box.y+box.height+10>p.y);
        if (!overlaps) {chosen=box;break;}
      }
      if (chosen) break;
    }
    if (chosen) placed.push(chosen);
  }
  return placed;
}
