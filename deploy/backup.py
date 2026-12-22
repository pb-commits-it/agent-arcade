"""Operator-only consistent SQLite backups; no provider/session credentials."""
from pathlib import Path
import sqlite3, datetime, os, shutil
SOURCE=Path('/var/lib/after-hours')
DEST=Path('/var/backups/after-hours')
DATABASES=['world.sqlite','players/june/world.sqlite','players/kit/world.sqlite','manager.sqlite','conversations.sqlite']
def main():
 os.umask(0o077); DEST.mkdir(mode=0o700,exist_ok=True)
 stamp=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
 temporary=DEST/('.'+stamp); temporary.mkdir()
 try:
  for name in DATABASES:
   target=temporary/name; target.parent.mkdir(parents=True,exist_ok=True)
   with sqlite3.connect('file:'+str(SOURCE/name)+'?mode=ro',uri=True) as src, sqlite3.connect(target) as dest:
    src.backup(dest)
    if dest.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise RuntimeError('Backup integrity check failed')
  temporary.rename(DEST/stamp)
 except BaseException:
  shutil.rmtree(temporary); raise
 for old in sorted(p for p in DEST.iterdir() if p.is_dir() and not p.name.startswith('.'))[:-7]:shutil.rmtree(old)
 print('Five SQLite databases backed up and integrity-checked; latest seven snapshots retained.')
if __name__=='__main__':main()
