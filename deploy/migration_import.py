"""Verified, non-destructive import from the old NapCat space."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import tempfile
import time


def download(url, destination, token):
    subprocess.run(['curl', '--fail', '--silent', '--show-error', '--location',
                    '--retry', '5', '--retry-all-errors', '--connect-timeout', '20', '--max-time', '600',
                    '-H', 'Authorization: Bearer ' + token, '-o', str(destination), url], check=True)


def verify_part(path, part):
    digest = hashlib.sha256()
    with path.open('rb') as src:
        for block in iter(lambda: src.read(1024 * 1024), b''):
            digest.update(block)
    if path.stat().st_size != part['size'] or digest.hexdigest() != part['sha256']:
        raise RuntimeError('Migration chunk size/SHA-256 mismatch')


def restore_checkpoint(manifest, chunks, destination):
    if destination.exists():
        raise RuntimeError('Refusing to overwrite an existing NapCat live directory')
    with tempfile.TemporaryDirectory(prefix='restore-migration-', dir=destination.parent) as temp:
        stage = Path(temp)
        archive = stage / 'checkpoint.tar.gz'
        digest = hashlib.sha256()
        with archive.open('wb') as dst:
            for index, part in enumerate(manifest['parts']):
                if (not re.fullmatch(r'[0-9a-f]{64}', part['sha256'])
                        or part['name'] != f"snapshot.{part['sha256']}.part{index:05d}"):
                    raise RuntimeError('Unsafe migration part name/order')
                path = chunks / part['name']
                verify_part(path, part)
                with path.open('rb') as src:
                    for block in iter(lambda: src.read(1024 * 1024), b''):
                        digest.update(block)
                        dst.write(block)
        if digest.hexdigest() != manifest['sha256']:
            raise RuntimeError('Migration archive SHA-256 mismatch')
        live = stage / 'live'
        live.mkdir()
        files = 0
        size = 0
        with tarfile.open(archive, 'r:gz') as tar:
            for item in tar:
                path = PurePosixPath(item.name)
                if (path.is_absolute() or '..' in path.parts or not path.parts
                        or not (item.isfile() or item.isdir())):
                    raise RuntimeError('Unsafe migration archive entry')
                tar.extract(item, live, filter='data')
                if item.isfile():
                    files += 1
                    size += item.size
        if files != manifest['file_count'] or size != manifest['uncompressed_bytes']:
            raise RuntimeError('Migration file count/size mismatch')
        for name in ('qq', 'config', 'plugins'):
            if not (live / name).is_dir():
                raise RuntimeError(f'Migration lacks required data directory: {name}')
        (live / '.initialized').touch()
        value = {'sha256': manifest['sha256'], 'file_count': files, 'uncompressed_bytes': size,
                 'migration_id': manifest['migration_id'], 'imported_at': int(time.time())}
        (live / '.migration-import.json').write_text(json.dumps(value, indent=2))
        os.replace(live, destination)
    return value


def import_napcat(root=Path('/mnt/workspace/napcat')):
    receipt = root / 'migration-import.json'
    recovered = root / 'live/.migration-import.json'
    if not receipt.exists() and recovered.exists():
        receipt.write_bytes(recovered.read_bytes())
    if receipt.exists():
        value = json.loads(receipt.read_text())
        if not (root / 'live/.initialized').exists():
            raise RuntimeError('Migration receipt exists but live data is missing')
        print('[migration] NapCat checkpoint already imported: ' + json.dumps(value), flush=True)
        return value
    url = os.environ.get('MIGRATION_SOURCE_URL', '').rstrip('/')
    token = os.environ.get('MIGRATION_TRANSFER_TOKEN', '')
    if not url or not token:
        raise RuntimeError('Migration source URL/token required before enabling the merged deployment')
    if not url.startswith('https://'):
        raise RuntimeError('Migration transfer requires HTTPS')
    root.mkdir(parents=True, exist_ok=True)
    chunks = root / 'migration-checkpoint'
    chunks.mkdir(exist_ok=True)
    download(url + '/manifest.json', chunks / 'manifest.json', token)
    manifest = json.loads((chunks / 'manifest.json').read_text())
    if manifest.get('format') != 1 or manifest.get('kind') != 'napcat' or not manifest.get('parts'):
        raise RuntimeError('Unsupported migration manifest')
    print(f"[migration] Importing {len(manifest['parts'])} chunks; SHA-256 {manifest['sha256']}", flush=True)
    for index, part in enumerate(manifest['parts']):
        if not re.fullmatch(r'snapshot\.[0-9a-f]{64}\.part[0-9]{5}', part['name']):
            raise RuntimeError('Unsafe migration download path')
        target = chunks / part['name']
        valid = False
        if target.exists():
            try:
                verify_part(target, part)
                valid = True
            except RuntimeError:
                pass
        if not valid:
            staged = target.with_suffix(target.suffix + '.download')
            download(url + '/' + part['name'], staged, token)
            verify_part(staged, part)
            os.replace(staged, target)
        print(f"[migration] Verified chunk {index + 1}/{len(manifest['parts'])}", flush=True)
    value = restore_checkpoint(manifest, chunks, root / 'live')
    receipt.write_text(json.dumps(value, indent=2) + '\n')
    subprocess.run(['curl', '--fail', '--silent', '--show-error', '--retry', '3', '--max-time', '60',
                    '-H', 'Authorization: Bearer ' + token, '-H', 'Content-Type: application/json',
                    '--data-binary', json.dumps(value), url + '/ack'], check=True)
    print('[migration] NapCat checkpoint restored and verified: ' + json.dumps(value), flush=True)
    return value
