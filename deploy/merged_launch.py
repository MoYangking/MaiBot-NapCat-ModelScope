"""Supervise MaiBot, NapCat, their local link, management proxy and backups."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from merged_config import configure_maibot, configure_napcat
from github_store import GitHubStore
from snapshot_store import restore

BASE = Path('/mnt/workspace')
STOP = threading.Event()
STATUS = {'mode': 'combined', 'maibot_ready': False, 'napcat_ready': False,
          'adapter_connected': False, 'onebot_listening': False, 'ready': False}
SECRETS = [v for k, v in os.environ.items() if v and any(x in k for x in ('TOKEN', 'PASSWORD', 'GITHUB_PAT'))]


def log(text):
    for secret in SECRETS:
        text = text.replace(secret, '[REDACTED]')
    print(text, flush=True)


def app_env():
    return {k: v for k, v in os.environ.items() if not any(x in k for x in (
        'TUNNEL_TOKEN', 'MIGRATION_', 'WEBUI_TOKEN', 'R2SYNC_', 'ONEBOT_ACCESS_TOKEN'))}


class Service:
    def __init__(self, name, command, cwd=None, env=None):
        self.name, self.command, self.cwd, self.env = name, command, cwd, env
        self.process = None
        self.restart_at = 0
        self.failures = 0

    def start(self):
        self.process = subprocess.Popen(self.command, cwd=self.cwd, env=self.env, start_new_session=True,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, encoding='utf-8', errors='replace')
        log(f'[supervisor] Started {self.name}: pid={self.process.pid}')
        threading.Thread(target=self.output, args=(self.process,), daemon=True).start()

    def output(self, process):
        for line in process.stdout:
            if self.name == 'maibot':
                if 'NapCat 适配器已连接: ws://127.0.0.1:3001' in line:
                    STATUS['adapter_connected'] = True
                elif 'NapCat 适配器连接已断开' in line or 'NapCat 适配器连接失败' in line:
                    STATUS['adapter_connected'] = False
            log(f'[{self.name}] {line.rstrip()}')

    def check(self):
        if self.process is not None and self.process.poll() is not None:
            log(f'[supervisor] {self.name} exited with {self.process.returncode}; restarting independently')
            if self.name == 'maibot':
                STATUS['adapter_connected'] = False
            self.process = None
            self.failures += 1
            self.restart_at = time.monotonic() + min(30, 2 ** min(self.failures, 5))
        if self.process is None and time.monotonic() >= self.restart_at and not STOP.is_set():
            self.start()

    def stop(self):
        if self.process is None or self.process.poll() is not None:
            return
        try:
            os.killpg(self.process.pid, signal.SIGCONT)
            os.killpg(self.process.pid, signal.SIGTERM)
            self.process.wait(timeout=20)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()


def available(url):
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def listening(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=.5):
            return True
    except OSError:
        return False


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        value = dict(STATUS)
        value['backups'] = {}
        for kind in ('maibot', 'napcat'):
            path = BASE / kind / 'backup-status.json'
            if path.exists():
                try:
                    value['backups'][kind] = json.loads(path.read_text())
                except (OSError, ValueError):
                    pass
        body = json.dumps(value).encode()
        self.send_response(200 if value['ready'] else 503)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def prepare():
    required = ('MAIBOT_WEBUI_TOKEN', 'NAPCAT_WEBUI_TOKEN', 'ONEBOT_ACCESS_TOKEN',
                'TUNNEL_TOKEN', 'NAPCAT_TUNNEL_TOKEN', 'R2SYNC_GITHUB_PAT', 'BACKUP_OWNER')
    for name in required:
        if not os.environ.get(name):
            raise RuntimeError(f'Required combined secret missing: {name}')
    for kind in ('maibot', 'napcat'):
        root = BASE / kind
        if not (root / 'live').exists():
            log(f'[restore] Missing local {kind} data; downloading a verified application backup')
            store = GitHubStore(f"{os.environ['BACKUP_OWNER']}/{kind}-data", os.environ['R2SYNC_GITHUB_PAT'])
            store.download(root / 'snapshots-v2', kind)
            restore(root, kind)
        if not (BASE / kind / 'live/.initialized').exists():
            raise RuntimeError(f'{kind} migration data is missing; refusing empty startup')
    receipt_path = BASE / 'napcat/migration-import.json'
    if not receipt_path.exists() and (BASE / 'napcat/live/.migration-import.json').exists():
        receipt_path.write_bytes((BASE / 'napcat/live/.migration-import.json').read_bytes())
    receipt = json.loads(receipt_path.read_text())
    STATUS['migration_sha256'] = receipt['sha256']
    import launch as legacy
    legacy.prepare(sync_before_start=False)
    subprocess.run(
        ['/MaiMBot/.venv/bin/python', '-c',
         'from pathlib import Path; from src.host.layout import open_workspace; '
         'open_workspace(Path("/mnt/workspace/maibot/live"))'],
        cwd='/MaiMBot', env=dict(os.environ, MAIBOT_INSTANCE_DIR=str(BASE / 'maibot/live')), check=True)
    changed = configure_maibot(BASE / 'maibot/live', os.environ['MAIBOT_WEBUI_TOKEN'],
                               os.environ['ONEBOT_ACCESS_TOKEN'])
    log('[config] Local NapCat adapter configuration: ' + ', '.join(changed))
    account = configure_napcat(BASE / 'napcat/live', Path('/opt/napcat'), Path('/opt/napcat-defaults'),
                               Path('/app'), os.environ['NAPCAT_WEBUI_TOKEN'], os.environ['ONEBOT_ACCESS_TOKEN'])
    STATUS['napcat_version'] = json.loads(Path('/opt/napcat/release.json').read_text())['tag']
    log('[version] Combined deployment with NapCat AppImage ' + STATUS['napcat_version'])
    return account


def main():
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())
    account = prepare()
    health = ThreadingHTTPServer(('127.0.0.1', 7999), Health)
    threading.Thread(target=health.serve_forever, daemon=True).start()
    env = app_env()
    napcat_env = dict(env, HOME='/app', NAPCAT_WEBUI_PREFERRED_PORT='6099')
    command = ['/opt/napcat/AppRun', '--disable-dev-shm-usage']
    if account:
        command.extend(['-q', account])
    maibot = Service('maibot', ['/MaiMBot/.venv/bin/python', 'bot.py'], '/MaiMBot',
                     dict(env, MAIBOT_INSTANCE_DIR=str(BASE / 'maibot/live'), HTTP_HOST='127.0.0.1'))
    napcat = Service('napcat', command, str(BASE / 'napcat/live'), napcat_env)
    nginx = Service('gateway', ['nginx', '-c', '/opt/deploy/nginx.conf'], env=env)
    services = [nginx, napcat, maibot]
    for index, token in enumerate((os.environ['TUNNEL_TOKEN'], os.environ['NAPCAT_TUNNEL_TOKEN'])):
        services.append(Service(f'tunnel-{index + 1}',
                                ['cloudflared', 'tunnel', '--no-autoupdate', '--protocol', 'http2',
                                 '--metrics', f'127.0.0.1:{49312 + index}', 'run'],
                                env=dict(env, TUNNEL_TOKEN=token)))
    backup = None
    next_backup = time.monotonic() + 180
    next_kind = 'napcat'
    active_backup_kind = None
    backed_up = set()
    next_probe = 0
    was_ready = False
    try:
        for service in services:
            service.start()
        while not STOP.wait(1):
            for service in services:
                service.check()
            if time.monotonic() >= next_probe:
                STATUS['maibot_ready'] = available('http://127.0.0.1:7861/')
                STATUS['napcat_ready'] = available('http://127.0.0.1:6099/webui/')
                STATUS['onebot_listening'] = listening(3001)
                STATUS['ready'] = STATUS['maibot_ready'] and STATUS['napcat_ready']
                next_probe = time.monotonic() + 10
                if STATUS['ready'] and not was_ready:
                    log('[ready] Both services healthy; all bot traffic uses ws://127.0.0.1:3001')
                was_ready = STATUS['ready']
            if backup and backup.poll() is not None:
                log(f'[backup] Worker finished with status {backup.returncode}')
                if backup.returncode == 0:
                    backed_up.add(active_backup_kind)
                backup = None
                delay = int(os.environ.get('BACKUP_INTERVAL_SECONDS', '1800')) / 2 if len(backed_up) == 2 else 60
                next_backup = time.monotonic() + delay
            if backup is None and STATUS['ready'] and time.monotonic() >= next_backup:
                service = napcat if next_kind == 'napcat' else maibot
                if service.process is not None and service.process.poll() is None:
                    backup_env = dict(env, R2SYNC_GITHUB_PAT=os.environ['R2SYNC_GITHUB_PAT'])
                    backup = subprocess.Popen([sys.executable, '/opt/deploy/backup_worker.py', next_kind,
                                               '--pid', str(service.process.pid)], env=backup_env,
                                              start_new_session=True)
                    active_backup_kind = next_kind
                    next_kind = 'maibot' if next_kind == 'napcat' else 'napcat'
    finally:
        if backup and backup.poll() is None:
            os.killpg(backup.pid, signal.SIGTERM)
            try:
                backup.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(backup.pid, signal.SIGKILL)
        for service in reversed(services):
            service.stop()
        health.shutdown()


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        log(f'[fatal] Combined startup stopped safely: {type(error).__name__}: {error}')
        raise
