"""GitHub snapshot transport using the Git Data API, without a local Git clone."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request


class GitHubStore:
    def __init__(self, repo, token, branch='main'):
        if len(repo.split('/')) != 2 or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_./' for c in repo):
            raise ValueError('Invalid backup repository')
        self.base = 'https://api.github.com/repos/' + repo
        self.token = token
        self.branch = branch

    def api(self, method, path, value=None):
        body = json.dumps(value).encode() if value is not None else None
        headers = {'Authorization': 'Bearer ' + self.token, 'User-Agent': 'MaiBot-Combined-Backup',
                   'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json'}
        for attempt in range(4):
            try:
                request = urllib.request.Request(self.base + path, data=body, headers=headers, method=method)
                with urllib.request.urlopen(request, timeout=180) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                if error.code not in (429, 500, 502, 503, 504) or attempt == 3:
                    raise RuntimeError(f'GitHub {method} {path}: HTTP {error.code}') from None
            except (OSError, TimeoutError):
                if attempt == 3:
                    raise RuntimeError(f'GitHub {method} {path}: network failure') from None
            time.sleep(2 ** attempt)

    def blob(self, data):
        return self.api('POST', '/git/blobs', {'encoding': 'base64',
                                              'content': base64.b64encode(data).decode()})['sha']

    def upload(self, directory):
        manifest = json.loads((directory / 'manifest.json').read_text())
        ref = '/git/ref/heads/' + urllib.parse.quote(self.branch, safe='')
        head = self.api('GET', ref)['object']['sha']
        commit = self.api('GET', '/git/commits/' + head)
        tree_id = commit['tree']['sha']
        tree = self.api('GET', '/git/trees/' + tree_id + '?recursive=1')
        if tree.get('truncated'):
            raise RuntimeError('Backup tree listing truncated; refusing an incomplete update')
        old = {e['path']: e for e in tree['tree'] if e['type'] == 'blob' and e['path'].startswith('snapshots/')}
        entries = []
        keep = {'snapshots/manifest.json'}
        for part in manifest['parts']:
            if not re.fullmatch(r'snapshot\.[0-9a-f]{64}\.part[0-9]{5}', part['name']):
                raise RuntimeError('Unsafe snapshot upload path')
            path = directory / part['name']
            data = path.read_bytes()
            if len(data) != part['size'] or hashlib.sha256(data).hexdigest() != part['sha256']:
                raise RuntimeError('Local snapshot changed during GitHub upload')
            name = 'snapshots/' + part['name']
            keep.add(name)
            git_sha = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
            if old.get(name, {}).get('sha') != git_sha:
                git_sha = self.blob(data)
            entries.append({'path': name, 'mode': '100644', 'type': 'blob', 'sha': git_sha})
        manifest_sha = self.blob((directory / 'manifest.json').read_bytes())
        entries.append({'path': 'snapshots/manifest.json', 'mode': '100644', 'type': 'blob', 'sha': manifest_sha})
        for name in old.keys() - keep:
            if name.startswith('snapshots/snapshot.') and '.part' in name:
                entries.append({'path': name, 'mode': '100644', 'type': 'blob', 'sha': None})
        new_tree = self.api('POST', '/git/trees', {'base_tree': tree_id, 'tree': entries})['sha']
        new_commit = self.api('POST', '/git/commits', {
            'message': f"Combined snapshot {manifest['kind']} {manifest['sha256'][:12]}",
            'tree': new_tree, 'parents': [head]})['sha']
        self.api('PATCH', '/git/refs/heads/' + urllib.parse.quote(self.branch, safe=''),
                 {'sha': new_commit, 'force': False})
        remote = self.api('GET', '/contents/snapshots/manifest.json?ref=' + urllib.parse.quote(self.branch, safe=''))
        checked = json.loads(base64.b64decode(remote['content']))
        if checked['sha256'] != manifest['sha256']:
            raise RuntimeError('Remote snapshot confirmation mismatch')
        return new_commit

    def download(self, directory, kind):
        directory.mkdir(parents=True, exist_ok=True)
        ref = urllib.parse.quote(self.branch, safe='')
        response = self.api('GET', '/contents/snapshots/manifest.json?ref=' + ref)
        raw = base64.b64decode(response['content'])
        manifest = json.loads(raw)
        if manifest.get('format') != 1 or manifest.get('kind') != kind or not manifest.get('parts'):
            raise RuntimeError('No verified combined-deployment backup available; refusing stale/empty restore')
        for index, part in enumerate(manifest['parts']):
            if (not re.fullmatch(r'[0-9a-f]{64}', part['sha256'])
                    or part['name'] != f"snapshot.{part['sha256']}.part{index:05d}"):
                raise RuntimeError('Unsafe remote backup part')
            path = directory / part['name']
            staged = path.with_name(path.name + '.download')
            url = self.base + '/contents/snapshots/' + part['name'] + '?ref=' + ref
            request = urllib.request.Request(url, headers={
                'Authorization': 'Bearer ' + self.token, 'User-Agent': 'MaiBot-Combined-Backup',
                'Accept': 'application/vnd.github.raw+json'})
            digest = hashlib.sha256()
            size = 0
            with urllib.request.urlopen(request, timeout=300) as response, staged.open('wb') as dst:
                while block := response.read(1024 * 1024):
                    size += len(block)
                    if size > part['size']:
                        raise RuntimeError('Remote backup exceeds declared size')
                    digest.update(block)
                    dst.write(block)
            if size != part['size'] or digest.hexdigest() != part['sha256']:
                raise RuntimeError('Remote backup checksum mismatch')
            os.replace(staged, path)
        staged = directory / 'manifest.json.download'
        staged.write_bytes(raw)
        os.replace(staged, directory / 'manifest.json')
        return manifest
