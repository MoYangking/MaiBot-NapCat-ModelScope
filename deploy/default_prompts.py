"""Refresh bundled prompt defaults without replacing user-edited templates."""
import hashlib
import json
import os
from pathlib import Path


def blob_hash(data):
    return hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()


def sync_default_prompts(defaults, destination, state_path, baseline_path):
    defaults, destination = Path(defaults), Path(destination)
    state_path, baseline_path = Path(state_path), Path(baseline_path)
    if not defaults.is_dir():
        raise RuntimeError('Bundled prompt templates are missing')
    baseline = json.loads(baseline_path.read_text(encoding='utf-8'))['files']
    if state_path.exists():
        previous = json.loads(state_path.read_text(encoding='utf-8'))
        if previous.get('format') != 1 or not isinstance(previous.get('files'), dict):
            raise RuntimeError('Invalid deployment prompt-defaults state')
        baseline.update(previous['files'])
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    result = {'added': [], 'updated': [], 'preserved': [], 'archived': [], 'customized': []}
    current_defaults = {}
    for source in sorted(defaults.rglob('*')):
        if source.is_symlink() or not source.is_file():
            continue
        relative = source.relative_to(defaults)
        name = relative.as_posix()
        data = source.read_bytes()
        expected = blob_hash(data)
        current_defaults[name] = expected
        target = destination / relative
        if target.is_symlink() or not target.resolve().is_relative_to(root):
            result['preserved'].append(name)
            continue
        exists = target.exists()
        if exists:
            if not target.is_file():
                raise RuntimeError(f'Prompt file conflicts with a directory: {name}')
            actual = blob_hash(target.read_bytes())
            if actual == expected:
                continue
            if actual != baseline.get(name):
                result['preserved'].append(name)
                continue
        target.parent.mkdir(parents=True, exist_ok=True)
        staged = target.with_name(target.name + '.default-update')
        staged.write_bytes(data)
        os.replace(staged, target)
        result['updated' if exists else 'added'].append(name)
    relocated = {(Path(name).parts[0], Path(name).name): name for name in current_defaults
                 if name.endswith('.prompt')}
    for name in baseline.keys() - current_defaults.keys():
        old = destination / name
        replacement = relocated.get((Path(name).parts[0], Path(name).name))
        if not replacement or not old.is_file() or old.is_symlink():
            continue
        data = old.read_bytes()
        if blob_hash(data) != baseline[name]:
            custom = state_path.parent / 'custom_prompts' / replacement
            if not custom.exists():
                custom.parent.mkdir(parents=True, exist_ok=True)
                custom.write_bytes(data)
                result['customized'].append(replacement)
        archive = state_path.parent / 'deployment_prompt_archive' / blob_hash(data) / name
        archive.parent.mkdir(parents=True, exist_ok=True)
        os.replace(old, archive)
        result['archived'].append(name)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    staged = state_path.with_name(state_path.name + '.new')
    staged.write_text(json.dumps({'format': 1, 'files': current_defaults}, indent=2) + '\n', encoding='utf-8')
    os.replace(staged, state_path)
    return result
