import json
import os
from pathlib import Path
import re
from collections.abc import Mapping

import tomlkit

from snapshot_store import atomic_json


def configure_maibot(live, token, onebot_token):
    path = live / 'host/config.toml'
    config = tomlkit.parse(path.read_text())
    config['webui'].update(enabled=True, hosts=['127.0.0.1'], port=7861, trusted_proxies='127.0.0.1,::1')
    path.write_text(tomlkit.dumps(config))
    auth = live / 'host/webui.json'
    data = json.loads(auth.read_text())
    data.update(access_token=token, token_source='configured')
    atomic_json(auth, data)
    changed = []
    for base in ('config', 'plugins', 'data'):
        for path in (live / base).rglob('*'):
            if path.suffix not in {'.toml', '.json'} or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
                continue
            text = path.read_text(encoding='utf-8', errors='replace')
            if 'napcat_server' not in text and 'client_type' not in text:
                continue
            try:
                value = tomlkit.parse(text) if path.suffix == '.toml' else json.loads(text)
            except (ValueError, tomlkit.exceptions.ParseError):
                continue
            if not isinstance(value, Mapping):
                continue
            legacy = isinstance(value.get('napcat_server'), Mapping)
            client = value.get('client', {})
            unified = isinstance(client, Mapping) and client.get('client_type') in {'auto', 'onebot_v11', 'napcat', 'snowluma'}
            if not legacy and not unified:
                continue
            if legacy:
                value['napcat_server'].update(host='127.0.0.1', port=3001, token=onebot_token)
            if unified:
                client.update(server='127.0.0.1', port=3001, token=onebot_token)
            if path.suffix == '.toml':
                path.write_text(tomlkit.dumps(value))
            else:
                atomic_json(path, value)
            changed.append(str(path.relative_to(live)))
    if not changed:
        raise RuntimeError('Existing NapCat adapter configuration not found; refusing to reset user settings')
    return changed


def configure_napcat(live, appdir, defaults, home, token, onebot_token):
    for default in defaults.rglob('*'):
        destination = live / 'config' / default.relative_to(defaults)
        if default.is_file() and not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(default.read_bytes())
    webui = live / 'config/webui.json'
    config = json.loads(webui.read_text())
    config.update(host='127.0.0.1', port=6099, prefix='', token=token, disableWebUI=False)
    atomic_json(webui, config)
    active_accounts = []
    candidates = list((live / 'config').glob('onebot11_*.json'))
    for path in candidates:
        match = re.fullmatch(r'onebot11_([0-9]+)\.json', path.name)
        if not match:
            continue
        data = json.loads(path.read_text())
        network = data.setdefault('network', {})
        servers = network.setdefault('websocketServers', [])
        selected = [item for item in servers if item.get('port') == 3001 or item.get('name') in {'maibot', 'maibot-local'}]
        if any(item.get('enable') for item in selected):
            active_accounts.append(match.group(1))
        server = selected[0] if selected else {}
        server.update(enable=True, name='maibot-local', host='127.0.0.1', port=3001,
                      token=onebot_token, reportSelfMessage=False, enableForcePushEvent=True,
                      messagePostFormat='array', heartInterval=30000, debug=False)
        network['websocketServers'] = [item for item in servers if item not in selected] + [server]
        atomic_json(path, data)
    if not candidates:
        raise RuntimeError('NapCat account configuration is missing after migration')
    for source, target in ((live / 'qq', home / '.config/QQ'),
                           (live / 'config', appdir / 'napcat/config'),
                           (live / 'plugins', appdir / 'napcat/plugins')):
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            raise RuntimeError(f'Unexpected non-symlink runtime data path: {target}')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source, target_is_directory=True)
    for stale in (live / 'qq').glob('Singleton*'):
        if stale.is_file() or stale.is_symlink():
            stale.unlink()
    remembered = live / '.selected-qq-account'
    account = (os.environ.get('ACCOUNT') or config.get('autoLoginAccount')
               or (remembered.read_text().strip() if remembered.exists() else '')
               or (active_accounts[0] if len(active_accounts) == 1 else ''))
    if account:
        remembered.write_text(account)
    return account
