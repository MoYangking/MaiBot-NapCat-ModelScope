import argparse
import json
import os
from pathlib import Path
import signal

from github_store import GitHubStore
from snapshot_store import atomic_json, capture


def interrupted(signum, frame):
    raise InterruptedError('Backup worker stopped')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('kind', choices=('maibot', 'napcat'))
    parser.add_argument('--pid', type=int, required=True)
    args = parser.parse_args()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupted)
    root = Path('/mnt/workspace') / args.kind
    manifest = capture(root, args.kind, args.pid)
    print(f"[backup] {args.kind} durable checkpoint ready: {manifest['sha256']}", flush=True)
    store = GitHubStore(f"{os.environ['BACKUP_OWNER']}/{args.kind}-data", os.environ['R2SYNC_GITHUB_PAT'])
    commit = store.upload(root / 'snapshots-v2')
    atomic_json(root / 'backup-status.json', {'sha256': manifest['sha256'], 'commit': commit,
                                            'created_at': manifest['created_at'], 'remote_verified': True})
    print(f'[backup] {args.kind} GitHub upload verified: {commit}', flush=True)
