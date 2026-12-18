import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
from default_prompts import blob_hash, sync_default_prompts


class DefaultPromptTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('MAIBOT_SOURCE'), 'Set MAIBOT_SOURCE to verify bundled memory prompts')
    def test_bundled_memory_prompts_are_installed_for_all_locales(self):
        defaults = Path(os.environ['MAIBOT_SOURCE']) / 'prompts'
        if not defaults.exists():
            defaults = Path('/opt/maibot-defaults/prompts')
        baseline = Path(__file__).resolve().parents[1] / 'deploy/maibot-prompt-baseline.json'
        if not baseline.exists():
            baseline = Path('/opt/deploy/maibot-prompt-baseline.json')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = sync_default_prompts(defaults, root / 'prompts', root / 'state.json', baseline)
            self.assertTrue(result['added'])
            for locale in ('zh-CN', 'en-US', 'ja-JP'):
                self.assertTrue(list((root / 'prompts' / locale).rglob('a_memorix_chat_summary.prompt')))
            # An open WebUI port alone does not prove the memory kernel can import.
            script = (
                'from pathlib import Path; import sys; '
                'from src.common import prompt_i18n; '
                'prompt_i18n.PROMPTS_ROOT = Path(sys.argv[1]); '
                'from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel; '
                'print("MEMORY_KERNEL_IMPORT_OK")')
            env = dict(os.environ, MAIBOT_INSTANCE_DIR=str(root),
                       PYTHONPATH=str(Path(os.environ['MAIBOT_SOURCE']).resolve()),
                       MAIBOT_STATISTICS_REPORT_PATH=str(root / 'statistics.html'))
            completed = subprocess.run([sys.executable, '-c', script, str(root / 'prompts')],
                                       cwd=root, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(completed.returncode, 0, completed.stderr[-4000:])
            self.assertIn('MEMORY_KERNEL_IMPORT_OK', completed.stdout)

    def test_missing_and_unchanged_defaults_update_but_custom_edits_survive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            defaults, live = root / 'defaults', root / 'live'
            defaults.mkdir()
            live.mkdir()
            (defaults / 'added.prompt').write_bytes(b'new template')
            (defaults / 'updated.prompt').write_bytes(b'new default')
            (defaults / 'custom.prompt').write_bytes(b'upstream default')
            (live / 'updated.prompt').write_bytes(b'old default')
            (live / 'custom.prompt').write_bytes(b'user edit')
            (live / 'obsolete.prompt').write_bytes(b'keep obsolete file')
            baseline = root / 'baseline.json'
            baseline.write_text(json.dumps({'files': {
                'updated.prompt': blob_hash(b'old default'),
                'custom.prompt': blob_hash(b'old custom default')}}))
            state = root / 'data/defaults.json'
            result = sync_default_prompts(defaults, live, state, baseline)
            self.assertEqual(result, {'added': ['added.prompt'], 'updated': ['updated.prompt'],
                                      'preserved': ['custom.prompt'], 'archived': [], 'customized': []})
            self.assertEqual((live / 'custom.prompt').read_bytes(), b'user edit')
            self.assertEqual((live / 'updated.prompt').read_bytes(), b'new default')
            self.assertEqual((live / 'obsolete.prompt').read_bytes(), b'keep obsolete file')
            (defaults / 'updated.prompt').write_bytes(b'next release')
            result = sync_default_prompts(defaults, live, state, baseline)
            self.assertEqual(result['updated'], ['updated.prompt'])
            self.assertEqual((live / 'updated.prompt').read_bytes(), b'next release')
            self.assertEqual((live / 'custom.prompt').read_bytes(), b'user edit')

    def test_relocated_prompt_names_are_unique_and_user_edits_become_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            defaults, live = root / 'defaults', root / 'prompts'
            (defaults / 'zh-CN/instructions/agent').mkdir(parents=True)
            (live / 'zh-CN').mkdir(parents=True)
            baseline = {}
            for name, content in (('default', b'old default'), ('custom', b'user edit')):
                (defaults / f'zh-CN/instructions/agent/{name}.prompt').write_bytes(b'new default')
                (live / f'zh-CN/{name}.prompt').write_bytes(content)
                baseline[f'zh-CN/{name}.prompt'] = blob_hash(b'old default')
            (root / 'baseline.json').write_text(json.dumps({'files': baseline}))
            result = sync_default_prompts(defaults, live, root / 'data/state.json', root / 'baseline.json')
            self.assertEqual(len(result['archived']), 2)
            self.assertEqual(result['customized'], ['zh-CN/instructions/agent/custom.prompt'])
            self.assertEqual(len(list(live.rglob('*.prompt'))), 2)
            self.assertEqual((root / 'data/custom_prompts/zh-CN/instructions/agent/custom.prompt').read_bytes(), b'user edit')
            self.assertEqual(len(list((root / 'data/deployment_prompt_archive').rglob('*.prompt'))), 2)

    def test_symlinks_cannot_redirect_default_writes_outside_prompt_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            defaults, live, outside = root / 'defaults', root / 'live', root / 'outside'
            defaults.mkdir()
            live.mkdir()
            outside.mkdir()
            (defaults / 'linked').mkdir()
            (defaults / 'linked/escape.prompt').write_bytes(b'new default')
            (outside / 'escape.prompt').write_bytes(b'user data')
            link = live / 'linked'
            link.symlink_to(outside, target_is_directory=True)
            self.addCleanup(link.unlink, missing_ok=True)
            baseline = root / 'baseline.json'
            baseline.write_text('{"files": {}}')
            result = sync_default_prompts(defaults, live, root / 'state.json', baseline)
            self.assertEqual(result['preserved'], ['linked/escape.prompt'])
            self.assertEqual((outside / 'escape.prompt').read_bytes(), b'user data')


if __name__ == '__main__':
    unittest.main()
