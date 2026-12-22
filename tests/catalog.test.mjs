import test from 'node:test';import assert from 'node:assert/strict';
import {games} from '../web/catalog.js';import {walkable,pathTo} from '../web/navigation.js';
test('all fifteen cabinets have unique games and reachable floor positions',()=>{
 assert.equal(games.length,15);assert.equal(new Set(games.map(g=>g.id)).size,15);
 for(const g of games){assert.ok(walkable(g.x,g.y),g.id);const route=pathTo({x:760,y:870},g);assert.ok(route.length,g.id);assert.equal(route.at(-1).x,g.x);assert.equal(route.at(-1).y,g.y);}
});
