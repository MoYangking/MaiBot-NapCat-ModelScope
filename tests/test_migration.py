import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
from migration_import import import_napcat, restore_checkpoint


class MigrationTests(unittest.TestCase):
    def fixture(self, root, unsafe=False):
        chunks = root / 'chunks'
        chunks.mkdir()
        archive = root / 'test.tar.gz'
        files = 0
        size = 0
        with tarfile.open(archive, 'w:gz') as tar:
            for name in ('qq', 'config', 'plugins'):
                entry = tarfile.TarInfo(name)
                entry.type = tarfile.DIRTYPE
                tar.addfile(entry)
            name = '../escape' if unsafe else 'qq/state.db'
            entry = tarfile.TarInfo(name)
            entry.size = 5
            tar.addfile(entry, io.BytesIO(b'state'))
            files += 1
            size += 5
        raw = archive.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        name = f'snapshot.{sha}.part00000'
        (chunks / name).write_bytes(raw)
        manifest = {'format': 1, 'kind': 'napcat', 'migration_id': 'test-migration',
                    'sha256': sha, 'file_count': files, 'uncompressed_bytes': size,
                    'parts': [{'name': name, 'sha256': sha, 'size': len(raw)}]}
        return chunks, manifest

    def test_restore_and_recover_receipt_without_source(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            chunks, manifest = self.fixture(root)
            target = root / 'target'
            target.mkdir()
            value = restore_checkpoint(manifest, chunks, target / 'live')
            self.assertEqual((target / 'live/qq/state.db').read_bytes(), b'state')
            self.assertEqual(import_napcat(target)['sha256'], value['sha256'])
            self.assertTrue((target / 'migration-import.json').is_file())

    def test_corrupt_chunk_does_not_create_live_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            chunks, manifest = self.fixture(root)
            (chunks / manifest['parts'][0]['name']).write_bytes(b'bad')
            with self.assertRaisesRegex(RuntimeError, 'mismatch'):
                restore_checkpoint(manifest, chunks, root / 'live')
            self.assertFalse((root / 'live').exists())

    def test_path_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            chunks, manifest = self.fixture(root, unsafe=True)
            with self.assertRaisesRegex(RuntimeError, 'Unsafe migration archive'):
                restore_checkpoint(manifest, chunks, root / 'live')
            self.assertFalse((root / 'live').exists())
            self.assertFalse((root / 'escape').exists())

    def test_existing_data_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            chunks, manifest = self.fixture(root)
            (root / 'live').mkdir()
            (root / 'live/precious').write_text('keep')
            with self.assertRaisesRegex(RuntimeError, 'overwrite'):
                restore_checkpoint(manifest, chunks, root / 'live')
            self.assertEqual((root / 'live/precious').read_text(), 'keep')
