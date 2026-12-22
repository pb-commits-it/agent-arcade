import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp, rm, mkdir, writeFile} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {processLock} from '../agent/process-lock.mjs';
test('live manager excludes overlap and releases cleanly', async () => {
 const root=await mkdtemp(path.join(os.tmpdir(),'arcade-lock-'));
 try { const lock=path.join(root,'lock'); const unlock=await processLock(lock);
 await assert.rejects(processLock(lock), /already running/); await unlock();
 const next=await processLock(lock); await next(); } finally {await rm(root,{recursive:true});}
});
test('dead manager is recovered, incomplete new lock is preserved', async () => {
 const root=await mkdtemp(path.join(os.tmpdir(),'arcade-lock-'));
 try {const lock=path.join(root,'lock'); await mkdir(lock);
 await assert.rejects(processLock(lock), /initialization/);
 await writeFile(path.join(lock,'pid'),'2147483647'); const unlock=await processLock(lock); await unlock();
 } finally {await rm(root,{recursive:true});}
});
