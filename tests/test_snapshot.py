from pathlib import Path
from unittest.mock import patch

import io
import json
import os
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from snapshot import pack_live, publish_snapshot, restore_if_missing


class SnapshotTests(unittest.TestCase):
    def make_backup(self, root):
        source = root / "source"
        for relative, content in {"config/bot_config.toml": b"config",
                "data/MaiBot.db": bytes(range(256)) * 100, "data/MaiBot.db-wal": b"WAL",
                "data/plugins/example/state.json": b"plugin-state",
                "plugins/example/plugin.py": b"plugin-source",
                "plugins/example/.git/config": b"plugin-git-metadata"}.items():
            path = source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        pack_live(source, root / "copy.tar")
        publish_snapshot(root / "copy.tar", root / "snapshots", chunk_size=128)
        return source

    def test_plugins_data_wal_and_local_priority(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_backup(root)
            self.assertTrue(restore_if_missing(root))
            for path in source.rglob("*"):
                if path.is_file():
                    self.assertEqual(path.read_bytes(), (root / "live" / path.relative_to(source)).read_bytes())
            (root / "live/data/MaiBot.db").write_bytes(b"new local state")
            self.assertFalse(restore_if_missing(root))
            self.assertEqual((root / "live/data/MaiBot.db").read_bytes(), b"new local state")

    def test_corruption_blocks_empty_start(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_backup(root)
            manifest = json.loads((root / "snapshots/manifest.json").read_text())
            (root / "snapshots" / manifest["parts"][0]["name"]).write_bytes(b"broken")
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                restore_if_missing(root)
            self.assertFalse((root / "live").exists())

    def test_interrupted_publish_keeps_previous_plugins(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_backup(root)
            (source / "plugins/example/plugin.py").write_bytes(b"updated-plugin")
            pack_live(source, root / "copy.tar")
            replace = os.replace

            def interrupt(src, dst):
                if Path(dst).name == "manifest.json":
                    raise OSError("interruption")
                return replace(src, dst)

            with patch("snapshot.os.replace", side_effect=interrupt):
                with self.assertRaisesRegex(OSError, "interruption"):
                    publish_snapshot(root / "copy.tar", root / "snapshots", chunk_size=128)
            self.assertTrue(restore_if_missing(root))
            self.assertEqual((root / "live/plugins/example/plugin.py").read_bytes(), b"plugin-source")

    def test_unsafe_archive_path_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with tarfile.open(root / "unsafe.tar", "w") as tar:
                info = tarfile.TarInfo("plugins/../../escape")
                info.size = 1
                tar.addfile(info, io.BytesIO(b"x"))
            publish_snapshot(root / "unsafe.tar", root / "snapshots")
            with self.assertRaisesRegex(RuntimeError, "Unsafe"):
                restore_if_missing(root)
            self.assertFalse((root / "live").exists())


if __name__ == "__main__":
    unittest.main()
