import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
import tomlkit
from github_store import GitHubStore
from merged_config import configure_maibot, configure_napcat
from snapshot_store import capture, restore, stage_consistent_tree


class CombinedConfigurationTests(unittest.TestCase):
    def test_maibot_preserves_models_and_chat_filters_and_uses_loopback(self):
        with tempfile.TemporaryDirectory() as temp:
            live = Path(temp)
            (live / 'config/plugins').mkdir(parents=True)
            (live / 'data').mkdir()
            (live / 'plugins').mkdir()
            (live / 'host').mkdir()
            (live / 'host/config.toml').write_text('[webui]\nport=7860\n')
            (live / 'config/bot_config.toml').write_text('[webui]\nport=7860\n[bot]\nname="keep"\n')
            (live / 'host/webui.json').write_text('{"access_token":"old","first_setup_completed":true}')
            adapter = live / 'config/plugins/napcat.toml'
            adapter.write_text('[plugin]\nenabled=false\n[napcat_server]\nhost="remote.example"\nport=3001\n[chat]\nprivate_list=["123"]\n')
            unified = live / 'config/plugins/snowluma.toml'
            unified.write_text('[plugin]\nenabled=true\n[client]\nclient_type="napcat"\nserver="remote.example"\nport=3001\ntoken="old"\n')
            paths = configure_maibot(live, 'new-ui-token', 'new-internal-token')
            config = tomlkit.parse(adapter.read_text())
            self.assertEqual(config['napcat_server']['host'], '127.0.0.1')
            self.assertEqual(config['napcat_server']['token'], 'new-internal-token')
            self.assertEqual(config['chat']['private_list'], ['123'])
            self.assertFalse(config['plugin']['enabled'])
            unified_config = tomlkit.parse(unified.read_text())
            self.assertTrue(unified_config['plugin']['enabled'])
            self.assertEqual(unified_config['client']['server'], '127.0.0.1')
            self.assertEqual(unified_config['client']['token'], 'new-internal-token')
            self.assertEqual(tomlkit.parse((live / 'config/bot_config.toml').read_text())['bot']['name'], 'keep')
            self.assertEqual(json.loads((live / 'host/webui.json').read_text())['access_token'], 'new-ui-token')
            self.assertEqual({Path(path).as_posix() for path in paths}, {'config/plugins/napcat.toml', 'config/plugins/snowluma.toml'})

    def test_napcat_keeps_account_data_and_remembers_the_previously_active_account(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            root = Path(temp)
            live, app, defaults, home = [root / name for name in ('live', 'app', 'defaults', 'home')]
            for directory in ('qq', 'config', 'plugins'):
                (live / directory).mkdir(parents=True)
            defaults.mkdir()
            (live / 'qq/login.db').write_bytes(b'precious login')
            (live / 'config/webui.json').write_text('{"custom": true}')
            for account, enabled in (('11111', True), ('22222', False)):
                servers = [{'name': 'maibot', 'port': 3001, 'enable': True}] if enabled else []
                (live / f'config/onebot11_{account}.json').write_text(json.dumps({'network': {'websocketServers': servers}, 'custom': 'keep'}))
            for _ in range(2):
                account = configure_napcat(live, app, defaults, home, 'new-ui-token', 'internal-token')
                self.assertEqual(account, '11111')
            data = json.loads((live / 'config/onebot11_11111.json').read_text())
            self.assertEqual(data['custom'], 'keep')
            self.assertEqual(data['network']['websocketServers'][0]['host'], '127.0.0.1')
            self.assertEqual(data['network']['websocketServers'][0]['token'], 'internal-token')
            self.assertEqual((home / '.config/QQ/login.db').read_bytes(), b'precious login')
            self.assertEqual(json.loads((live / 'config/webui.json').read_text())['port'], 6099)


class SnapshotV2Tests(unittest.TestCase):
    def test_maibot_host_settings_and_registry_survive_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'live/host').mkdir(parents=True)
            (root / 'live/.initialized').touch()
            (root / 'live/host/registry.sqlite3').write_bytes(b'host registry')
            (root / 'live/host/config.toml').write_text('[webui]\nport=7861\n')
            capture(root, 'maibot')
            (root / 'live').rename(root / 'original')
            self.assertTrue(restore(root, 'maibot'))
            self.assertEqual((root / 'live/host/registry.sqlite3').read_bytes(), b'host registry')
            self.assertEqual(tomlkit.parse((root / 'live/host/config.toml').read_text())['webui']['port'], 7861)

    def test_roundtrip_and_bounded_parts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            live = root / 'live'
            for directory in ('qq', 'config', 'plugins'):
                (live / directory).mkdir(parents=True)
            (live / '.initialized').touch()
            (live / 'qq/state.db').write_bytes(b'current state')
            (live / 'qq/state.db-wal').write_bytes(b'wal')
            (live / 'guild1.db').write_bytes(b'root database')
            with patch('snapshot_store.CHUNK_SIZE', 128):
                first = capture(root, 'napcat')
                self.assertTrue(all(item['size'] <= 128 for item in first['parts']))
                (live / 'qq/state.db').write_bytes(b'newer state')
                second = capture(root, 'napcat')
            names = {p['name'] for p in second['parts']}
            self.assertEqual({p.name for p in (root / 'snapshots-v2').glob('snapshot.*part*')}, names)
            source = root / 'original'
            live.rename(source)
            self.assertTrue(restore(root, 'napcat'))
            self.assertEqual((root / 'live/qq/state.db').read_bytes(), b'newer state')
            self.assertEqual((root / 'live/guild1.db').read_bytes(), b'root database')
            self.assertFalse(restore(root, 'napcat'))

    def test_corrupt_snapshot_cannot_initialize_empty_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'live/data').mkdir(parents=True)
            (root / 'live/.initialized').touch()
            (root / 'live/data/state.db').write_bytes(b'data')
            manifest = capture(root, 'maibot')
            (root / 'live').rename(root / 'original')
            (root / 'snapshots-v2' / manifest['parts'][0]['name']).write_bytes(b'bad')
            with self.assertRaisesRegex(RuntimeError, 'checksum'):
                restore(root, 'maibot')
            self.assertFalse((root / 'live').exists())


class GitHubTransportTests(unittest.TestCase):
    def test_upload_uses_existing_blobs_and_non_force_ref_update(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = b'private snapshot'
            sha = hashlib.sha256(data).hexdigest()
            name = f'snapshot.{sha}.part00000'
            (root / name).write_bytes(data)
            manifest = {'kind': 'napcat', 'sha256': sha, 'parts': [{'name': name, 'size': len(data), 'sha256': sha}]}
            (root / 'manifest.json').write_text(json.dumps(manifest))
            git_sha = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
            calls = []

            def api(method, path, value=None):
                calls.append((method, path, value))
                if path == '/git/ref/heads/main': return {'object': {'sha': 'old-head'}}
                if path == '/git/commits/old-head': return {'tree': {'sha': 'old-tree'}}
                if path.startswith('/git/trees/old-tree'): return {'tree': [{'path': 'snapshots/' + name, 'type': 'blob', 'sha': git_sha}, {'path': 'snapshots/snapshot.old.part00000', 'type': 'blob', 'sha': 'obsolete'}]}
                if method == 'POST' and path == '/git/blobs': return {'sha': 'manifest-blob'}
                if method == 'POST' and path == '/git/trees': return {'sha': 'new-tree'}
                if method == 'POST' and path == '/git/commits': return {'sha': 'new-head'}
                if method == 'PATCH': self.assertFalse(value['force']); return {}
                if path.startswith('/contents/'):
                    import base64
                    return {'content': base64.b64encode(json.dumps(manifest).encode()).decode()}
                raise AssertionError((method, path))

            store = GitHubStore('owner/private-backup', 'not-a-real-token')
            with patch.object(store, 'api', side_effect=api):
                self.assertEqual(store.upload(root), 'new-head')
            self.assertEqual(sum(1 for m, p, v in calls if p == '/git/blobs'), 1)
            tree = next(v for m, p, v in calls if m == 'POST' and p == '/git/trees')
            self.assertIn({'path': 'snapshots/snapshot.old.part00000', 'mode': '100644', 'type': 'blob', 'sha': None}, tree['tree'])
