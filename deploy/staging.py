"""Data-concentration phase: checkpoint MaiBot, import NapCat, run MaiBot only."""
import json
from pathlib import Path
import tempfile
import time

from migration_import import import_napcat
from snapshot import pack_live, publish_snapshot


def checkpoint_maibot():
    root = Path('/mnt/workspace/maibot')
    target = root / 'migration-before-merge'
    if (target / 'manifest.json').exists():
        print('[migration] Existing pre-merge MaiBot checkpoint preserved', flush=True)
        return
    if not (root / 'live/.initialized').exists():
        raise RuntimeError('Existing MaiBot data marker missing; refusing empty initialization')
    print('[migration] Checkpointing stopped MaiBot data before any migration changes', flush=True)
    with tempfile.TemporaryDirectory(prefix='maibot-premerge-') as temp:
        archive = Path(temp) / 'checkpoint.tar'
        pack_live(root / 'live', archive)
        publish_snapshot(archive, target)
    manifest = json.loads((target / 'manifest.json').read_text())
    print('[migration] Pre-merge MaiBot checkpoint ready: ' + manifest['sha256'], flush=True)


if __name__ == '__main__':
    checkpoint_maibot()
    import_napcat()
    import launch
    # Data is already initialized and checkpointed; do not reuse the legacy
    # persistent Git worktree while completing this controlled migration.
    launch.sync = lambda: None
    launch.backup = lambda bot=None: None
    raise SystemExit(launch.main())
