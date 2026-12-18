"""Bounded, checksummed snapshots without retaining a local Git history."""
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import tarfile
import tempfile
import time

MAIBOT_DIRS = ('config', 'data', 'plugins', 'prompts', 'depends-data', 'logs', 'host')
CHUNK_SIZE = 16 * 1024 * 1024


def atomic_json(path, value):
    staged = path.with_name(path.name + '.new')
    staged.write_text(json.dumps(value, indent=2) + '\n')
    os.replace(staged, path)


def files_under(root, kind):
    for directory, dirs, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        rel = parent.relative_to(root)
        dirs[:] = [name for name in dirs if not (parent / name).is_symlink()
                   and name != '__pycache__'
                   and not (kind == 'maibot' and name in {'.venv', 'node_modules', 'playwright-browsers'})
                   and not (rel == Path('.') and kind == 'maibot' and name not in MAIBOT_DIRS)]
        for name in files:
            path = parent / name
            if path.is_symlink() or not path.is_file() or name.startswith('Singleton'):
                continue
            if kind == 'maibot' and rel == Path('.'):
                continue
            yield path.relative_to(root), path


def process_tree(pid):
    parents = {}
    for process in Path('/proc').iterdir():
        if process.name.isdigit():
            try:
                fields = (process / 'stat').read_text().rsplit(')', 1)[1].split()
                parents[int(process.name)] = int(fields[1])
            except (OSError, ValueError, IndexError):
                pass
    result = [pid]
    for parent in result:
        result.extend(child for child, owner in parents.items() if owner == parent and child not in result)
    return result


def stage_consistent_tree(source, stage, kind, pid=None):
    prior = {}
    for rel, path in files_under(source, kind):
        try:
            stat = path.stat()
            target = stage / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            prior[rel] = (stat.st_size, stat.st_mtime_ns)
        except FileNotFoundError:
            continue
    paused = []
    try:
        if pid:
            for child in reversed(process_tree(pid)):
                try:
                    os.kill(child, signal.SIGSTOP)
                    paused.append(child)
                except ProcessLookupError:
                    pass
            if pid not in paused:
                raise RuntimeError('Application restarted during snapshot preparation; backup cancelled')
        present = set()
        for rel, path in files_under(source, kind):
            stat = path.stat()
            present.add(rel)
            sensitive = any(part.endswith('.leveldb') for part in rel.parts) or any(
                word in path.name.lower() for word in ('.db', '.sqlite', '-wal', '-shm'))
            sensitive = sensitive or path.suffix.lower() in {'.json', '.toml'}
            if sensitive or prior.get(rel) != (stat.st_size, stat.st_mtime_ns):
                target = stage / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
        for rel in prior.keys() - present:
            (stage / rel).unlink(missing_ok=True)
    finally:
        for child in reversed(paused):
            try:
                os.kill(child, signal.SIGCONT)
            except ProcessLookupError:
                pass


def capture(root, kind, pid=None):
    source = root / 'live'
    if not (source / '.initialized').exists():
        raise RuntimeError(f'{kind} data marker missing; refusing an empty backup')
    target = root / 'snapshots-v2'
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f'combined-backup-{kind}-') as temp:
        stage = Path(temp) / 'live'
        stage.mkdir()
        stage_consistent_tree(source, stage, kind, pid)
        files = [(rel, path) for rel, path in files_under(stage, kind)]
        archive = Path(temp) / 'snapshot.tar.gz'
        with archive.open('wb') as raw:
            with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0, compresslevel=3) as compressed:
                with tarfile.open(fileobj=compressed, mode='w|') as tar:
                    for item in sorted(stage.iterdir()):
                        tar.add(item, arcname=item.name, recursive=True)
        cap = int(os.environ.get('R2SYNC_STORAGE_CAP_BYTES', '4294967296'))
        if cap > 0 and archive.stat().st_size > cap:
            raise RuntimeError('Snapshot exceeds configured storage cap; previous backup retained')
        parts = []
        digest = hashlib.sha256()
        with archive.open('rb') as src:
            while block := src.read(CHUNK_SIZE):
                checksum = hashlib.sha256(block).hexdigest()
                name = f'snapshot.{checksum}.part{len(parts):05d}'
                staged = target / (name + '.new')
                staged.write_bytes(block)
                os.replace(staged, target / name)
                digest.update(block)
                parts.append({'name': name, 'size': len(block), 'sha256': checksum})
        manifest = {'format': 1, 'kind': kind, 'created_at': int(time.time()),
                    'sha256': digest.hexdigest(), 'parts': parts,
                    'file_count': len(files), 'uncompressed_bytes': sum(p.stat().st_size for _, p in files)}
        atomic_json(target / 'manifest.json', manifest)
    names = {p['name'] for p in parts}
    for path in target.glob('snapshot.*part*'):
        if path.name not in names:
            path.unlink()
    return manifest


def restore(root, kind):
    live = root / 'live'
    if live.exists():
        if not (live / '.initialized').exists():
            raise RuntimeError(f'{kind} has unmarked live data; refusing overwrite')
        return False
    target = root / 'snapshots-v2'
    manifest = json.loads((target / 'manifest.json').read_text())
    if manifest.get('format') != 1 or manifest.get('kind', kind) != kind:
        raise RuntimeError('Backup belongs to a different application')
    with tempfile.TemporaryDirectory(prefix='restore-', dir=root) as temp:
        stage = Path(temp)
        archive = stage / 'snapshot.tar.gz'
        digest = hashlib.sha256()
        with archive.open('wb') as dst:
            for index, part in enumerate(manifest['parts']):
                checksum = part['sha256']
                if (len(checksum) != 64 or any(c not in '0123456789abcdef' for c in checksum)
                        or part['name'] != f'snapshot.{checksum}.part{index:05d}'):
                    raise RuntimeError('Unsafe backup chunk path')
                block = (target / part['name']).read_bytes()
                if len(block) != part['size'] or hashlib.sha256(block).hexdigest() != checksum:
                    raise RuntimeError('Backup chunk checksum mismatch')
                digest.update(block)
                dst.write(block)
        if digest.hexdigest() != manifest['sha256']:
            raise RuntimeError('Backup archive checksum mismatch')
        restored = stage / 'live'
        restored.mkdir()
        with tarfile.open(archive, 'r:gz') as tar:
            for entry in tar:
                path = PurePosixPath(entry.name)
                if (path.is_absolute() or '..' in path.parts or not (entry.isfile() or entry.isdir())):
                    raise RuntimeError('Unsafe backup archive entry')
                tar.extract(entry, restored, filter='data')
        (restored / '.initialized').touch()
        if kind == 'maibot':
            (restored / '.seeded').touch()
        os.replace(restored, live)
    return True
