import { mkdir, readFile, writeFile, stat, rm } from 'node:fs/promises';
import path from 'node:path';
// Local PID lock. A missing owner is only recoverable after the startup grace period.
export async function processLock(directory) {
  try { await mkdir(directory, {mode: 0o700}); }
  catch (error) {
    if (error.code !== 'EEXIST') throw error;
    let pid;
    try { pid = Number(await readFile(path.join(directory, 'pid'), 'utf8')); }
    catch (e) { if (e.code !== 'ENOENT') throw e; }
    if (Number.isInteger(pid) && pid > 1) {
      try { process.kill(pid, 0); throw new Error('Manager review already running'); }
      catch (e) { if (e.code !== 'ESRCH') throw e; }
    } else if (Date.now() - (await stat(directory)).mtimeMs < 240000) {
      throw new Error('Manager lock initialization in progress');
    }
    // One supervisor owns launch authority; mkdir after removal still rejects overlap.
    await rm(directory, {recursive: true});
    await mkdir(directory, {mode: 0o700});
  }
  await writeFile(path.join(directory, 'pid'), String(process.pid), {mode: 0o600});
  return async () => {
    const pid = Number(await readFile(path.join(directory, 'pid'), 'utf8'));
    if (pid === process.pid) await rm(directory, {recursive: true});
  };
}
