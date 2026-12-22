import {test} from 'node:test';
import assert from 'node:assert/strict';
import {placeBubbles} from '../web/bubble-layout.js';
for (const [name,actors] of [
 ['lounge',[{id:'moss',x:456,y:690},{id:'june',x:456,y:730},{id:'kit',x:456,y:770},{id:'visitor',x:480,y:730}]],
 ['rear cabinets',[{id:'moss',x:731,y:374},{id:'june',x:600,y:374},{id:'kit',x:860,y:374}]],
]) test('speech bubbles stay distinct in '+name,()=>{
 const boxes=placeBubbles(actors);assert.equal(boxes.length,actors.length);
 for(const [i,a] of boxes.entries()){
  assert.ok(a.x>=0&&a.y>=0&&a.x+a.width<=1536&&a.y+a.height<=1024);
  for(const b of boxes.slice(i+1))assert.ok(a.x+a.width<=b.x||b.x+b.width<=a.x||a.y+a.height<=b.y||b.y+b.height<=a.y);
 }
});
