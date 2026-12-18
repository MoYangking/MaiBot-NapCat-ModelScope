"""Reject image builds whose core, official adapter, and SDK do not agree."""
import importlib.metadata
import json
import os
from pathlib import Path
import tomllib
import unittest


SOURCE = os.environ.get('MAIBOT_SOURCE')
ADAPTER = os.environ.get('ADAPTER_SOURCE')


@unittest.skipUnless(SOURCE, 'Set MAIBOT_SOURCE to check the selected upstream release')
class UpstreamVersionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from packaging.version import Version
        cls.Version = Version
        cls.core = tomllib.loads((Path(SOURCE) / 'pyproject.toml').read_text(encoding='utf-8'))

    def manifest(self):
        if not ADAPTER:
            self.skipTest('Set ADAPTER_SOURCE to check the official adapter')
        return json.loads((Path(ADAPTER) / '_manifest.json').read_text(encoding='utf-8'))

    def assert_in_range(self, actual, bounds):
        self.assertGreaterEqual(self.Version(actual), self.Version(bounds['min_version']))
        self.assertLessEqual(self.Version(actual), self.Version(bounds['max_version']))

    def test_core_matches_requested_release(self):
        expected = os.environ.get('MAIBOT_EXPECTED_VERSION')
        if not expected:
            self.skipTest('Set MAIBOT_EXPECTED_VERSION to verify the release pin')
        self.assertEqual(self.core['project']['version'], expected)

    def test_official_adapter_accepts_core(self):
        manifest = self.manifest()
        self.assertEqual(manifest['id'], 'maibot-team.snowluma-adapter')
        self.assert_in_range(self.core['project']['version'], manifest['host_application'])

    def test_installed_sdk_satisfies_official_adapter(self):
        manifest = self.manifest()
        sdk = importlib.metadata.version('maibot-plugin-sdk')
        self.assert_in_range(sdk, manifest['sdk'])


if __name__ == '__main__':
    unittest.main()
