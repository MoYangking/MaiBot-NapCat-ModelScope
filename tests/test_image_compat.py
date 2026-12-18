from pathlib import Path
from unittest.mock import patch

import asyncio
import importlib
import io
import logging
import os
import shutil
import sys
import tempfile
import unittest

UPSTREAM_SOURCE = os.environ.get("MAIBOT_SOURCE")
if UPSTREAM_SOURCE:
    from PIL import Image, ImageSequence
    from sqlmodel import Session, create_engine, select


@unittest.skipUnless(UPSTREAM_SOURCE, "Set MAIBOT_SOURCE to the source tree being verified")
class ImageCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = Path(UPSTREAM_SOURCE).resolve()
        cls.work = tempfile.TemporaryDirectory(prefix="maibot-image-tests-")
        cls.addClassCleanup(cls.work.cleanup)
        cls.root = Path(cls.work.name)
        cls.project = cls.root / "MaiMBot"
        cls.storage = cls.root / "workspace/maibot/live/data"
        cls.storage.mkdir(parents=True)
        shutil.copytree(cls.source / "src", cls.project / "src")
        cls.link = cls.project / "data"
        cls.link.symlink_to(cls.storage, target_is_directory=True)
        cls.addClassCleanup(cls.link.unlink)
        cls.previous_cwd = Path.cwd()
        os.chdir(cls.project)
        cls.addClassCleanup(os.chdir, cls.previous_cwd)
        sys.path.insert(0, str(cls.project))
        cls.addClassCleanup(sys.path.remove, str(cls.project))
        cls.paths = importlib.import_module("src.common.utils.image_path")
        cls.images = importlib.import_module("src.common.utils.utils_image").ImageUtils
        models = importlib.import_module("src.common.database.database_model")
        cls.ImageRecord = models.Images
        cls.MaiEmoji = importlib.import_module("src.common.data_models.image_data_model").MaiEmoji
        cls.addClassCleanup(logging.shutdown)

    def setUp(self):
        self.logical = self.project / "data/emoji/sample.jpeg"
        self.logical.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (16, 16), "red").save(self.logical)
        self.actual = self.logical.resolve()

    @staticmethod
    def make_gif(frames):
        output = io.BytesIO()
        frames[0].save(
            output,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            optimize=False,
            disposal=2,
            duration=100,
        )
        return output.getvalue()

    def test_persistent_image_round_trip_and_aliases(self):
        for path in (self.logical, self.actual):
            stored = self.paths.serialize_stored_image_path(path)
            self.assertEqual(stored, "data/emoji/sample.jpeg")
            self.assertEqual(self.paths.resolve_stored_image_path(stored).read_bytes(), self.actual.read_bytes())
            self.assertTrue(self.paths.stored_image_paths_equal(stored, path))
        internal = self.project / "inside.jpeg"
        internal.write_bytes(self.actual.read_bytes())
        self.assertEqual(self.paths.serialize_stored_image_path(internal), "inside.jpeg")
        self.assertEqual(self.paths.resolve_stored_image_path("inside.jpeg"), internal.resolve())

    def test_ordinary_data_directory_round_trip(self):
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            project = Path(temp).resolve()
            image = project / "data/emoji/local.jpeg"
            image.parent.mkdir(parents=True)
            image.write_bytes(self.actual.read_bytes())
            with patch.object(self.paths, "PROJECT_ROOT", project):
                stored = self.paths.serialize_stored_image_path(image)
                self.assertEqual(stored, "data/emoji/local.jpeg")
                self.assertEqual(self.paths.resolve_stored_image_path(stored), image.resolve())

    def test_escape_paths_and_nested_symlinks_are_rejected(self):
        outside = self.storage.parent / "data-other/secret.jpeg"
        outside.parent.mkdir(exist_ok=True)
        outside.write_bytes(b"private")
        escape = self.storage / "emoji/escape.jpeg"
        escape.symlink_to(outside)
        self.addCleanup(escape.unlink)
        candidates = (outside, "../outside.jpeg", "data/../../../../outside.jpeg", "data/emoji/escape.jpeg", escape)
        if os.name != "nt":
            candidates += ("data/../data-other/secret.jpeg",)
        for candidate in candidates:
            for operation in (self.paths.resolve_stored_image_path, self.paths.serialize_stored_image_path):
                with self.subTest(path=str(candidate), operation=operation.__name__):
                    with self.assertRaises(self.paths.StoredImagePathError):
                        operation(candidate)
        for blank in ("", "   "):
            with self.assertRaises(self.paths.StoredImagePathError):
                self.paths.resolve_stored_image_path(blank)
            with self.assertRaises(self.paths.StoredImagePathError):
                self.paths.serialize_stored_image_path(blank)

    def test_emoji_registration_record_survives_database_reload(self):
        emoji = self.MaiEmoji(self.logical)
        self.assertTrue(asyncio.run(emoji.calculate_hash_format()))
        emoji.description = "搞笑,调侃"
        record = emoji.to_db_instance()
        record.is_registered = True
        record.vlm_processed = True
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.ImageRecord.__table__.create(engine)
        with Session(engine) as session:
            session.add(record)
            session.commit()
        with Session(engine) as session:
            persisted = session.exec(select(self.ImageRecord)).one()
            self.assertEqual(persisted.full_path, "data/emoji/sample.jpeg")
            self.assertTrue(persisted.is_registered)
            self.assertTrue(persisted.vlm_processed)
            loaded = self.MaiEmoji.from_db_instance(persisted)
            self.assertEqual(loaded.read_image_bytes(loaded.full_path), self.actual.read_bytes())
            self.assertEqual(loaded.description, emoji.description)

    def test_startup_maintenance_preserves_persistent_records(self):
        maintenance = importlib.import_module("src.services.image_path_maintenance_service")
        database = importlib.import_module("src.common.database.database")
        self.addCleanup(database.engine.dispose)
        with database.get_db_session() as session:
            session.add(self.ImageRecord(image_hash="persistent", description="keep", full_path=str(self.actual)))
            session.add(self.ImageRecord(image_hash="relative", description="keep", full_path="data/emoji/sample.jpeg"))
            session.add(
                self.ImageRecord(image_hash="outside", description="reject", full_path=str(self.root / "secret.jpeg"))
            )
        maintenance.run_image_path_maintenance_batch()
        with database.get_db_session(auto_commit=False) as session:
            records = session.exec(select(self.ImageRecord)).all()
            self.assertEqual({record.image_hash for record in records}, {"persistent", "relative"})
            for record in records:
                self.assertEqual(record.full_path, "data/emoji/sample.jpeg")
                self.assertEqual(
                    self.paths.resolve_stored_image_path(record.full_path).read_bytes(), self.actual.read_bytes()
                )

    def test_expanding_gif_canvas_retains_both_distinct_frames(self):
        gif = self.make_gif([Image.new("RGB", (88, 88), "black"), Image.new("RGB", (88, 89), "white")])
        with Image.open(io.BytesIO(gif)) as decoded:
            self.assertEqual([frame.size for frame in ImageSequence.Iterator(decoded)], [(88, 88), (88, 89)])
        with Image.open(io.BytesIO(self.images.gif_2_static_image(gif))) as result:
            self.assertEqual(result.format, "JPEG")
            self.assertEqual(result.size, (400, 200))
            self.assertLess(max(result.getpixel((100, 100))), 10)
            self.assertGreater(min(result.getpixel((300, 100))), 245)

    def test_similarity_filter_skips_near_identical_but_keeps_bright_frame(self):
        gif = self.make_gif([Image.new("RGB", (32, 32), color) for color in ((0, 0, 0), (1, 1, 1), (255, 255, 255))])
        with Image.open(io.BytesIO(self.images.gif_2_static_image(gif))) as result:
            self.assertEqual(result.size, (400, 200))
            self.assertLess(max(result.getpixel((100, 100))), 10)
            self.assertGreater(min(result.getpixel((300, 100))), 245)

    def test_frame_limit_one_stops_after_first_frame(self):
        gif = self.make_gif([Image.new("RGB", (32, 32), color) for color in ("black", "white")])
        with Image.open(
            io.BytesIO(self.images.gif_2_static_image(gif, max_frames=1, similarity_threshold=0))
        ) as result:
            self.assertEqual(result.size, (200, 200))
            self.assertLess(max(result.getpixel((100, 100))), 10)


if __name__ == "__main__":
    unittest.main()
