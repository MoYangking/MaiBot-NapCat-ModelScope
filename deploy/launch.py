"""ModelScope 启动入口：先恢复，再运行 MaiBot、隧道和周期备份。"""
from datetime import datetime, timezone
from pathlib import Path

import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.request

import tomlkit

from default_prompts import sync_default_prompts
from snapshot import DATA_DIRS, pack_live, publish_snapshot, restore_if_missing

ROOT = Path(os.environ.get("DATA_ROOT", "/mnt/workspace/maibot"))
APP = Path("/MaiMBot")
STOP = threading.Event()
SECRETS = [os.environ.get(name, "") for name in (
    "TUNNEL_TOKEN", "R2SYNC_GITHUB_PAT", "R2SYNC_GITHUB_TOKEN", "WEBUI_TOKEN", "R2SYNC_ADMIN_PASSWORD")]


def log(message):
    text = str(message)
    for secret in SECRETS:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    print(text, flush=True)


def pipe_output(proc, name):
    for line in proc.stdout:
        log(f"[{name}] {line.rstrip()}")


def start(command, name, env=None):
    proc = subprocess.Popen(command, cwd=APP, env=env, start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
    threading.Thread(target=pipe_output, args=(proc, name), daemon=True).start()
    return proc


def stop(proc, sig=signal.SIGTERM):
    if proc is None:
        return
    try:
        os.killpg(proc.pid, signal.SIGCONT)
        os.killpg(proc.pid, sig)
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    except ProcessLookupError:
        pass


def sync():
    proc = start(["r2sync", "sync"], "r2sync")
    try:
        code = proc.wait(timeout=300)
    except subprocess.TimeoutExpired:
        stop(proc)
        raise RuntimeError("r2sync 超时")
    if code:
        raise RuntimeError(f"r2sync 退出码 {code}")
    log("[backup] GitHub synchronization completed")


def backup(bot=None):
    with tempfile.TemporaryDirectory(prefix="capture-", dir=ROOT) as temp:
        archive = Path(temp) / "snapshot.tar"
        paused = bot is not None and bot.poll() is None
        try:
            if paused:
                os.killpg(bot.pid, signal.SIGSTOP)
            pack_live(ROOT / "live", archive)
        finally:
            if paused:
                try:
                    os.killpg(bot.pid, signal.SIGCONT)
                except ProcessLookupError:
                    pass
        changed = publish_snapshot(archive, ROOT / "snapshots")
    log(f"[backup] 配置、数据及插件快照已生成 (changed={changed})")
    sync()


def prepare(sync_before_start=True):
    required = ("TUNNEL_TOKEN", "WEBUI_TOKEN", "R2SYNC_ADMIN_PASSWORD") if sync_before_start else ("WEBUI_TOKEN",)
    for name in required:
        if not os.environ.get(name):
            raise RuntimeError(f"缺少平台 Secret: {name}")
    if sync_before_start and not (os.environ.get("R2SYNC_GITHUB_PAT") or os.environ.get("R2SYNC_GITHUB_TOKEN")):
        raise RuntimeError("缺少 R2SYNC_GITHUB_PAT")
    if os.environ.get("MAIBOT_AGREEMENTS_ACCEPTED") != "1":
        raise RuntimeError("需要先确认上游 EULA 和隐私条款")
    ROOT.mkdir(parents=True, exist_ok=True)
    if sync_before_start:
        os.environ.update(R2SYNC_BASE_DIR=str(ROOT), R2SYNC_STATE_DIR=str(ROOT / ".r2sync"),
                          R2SYNC_REPO_DIR=str(ROOT / ".r2sync/repo"), R2SYNC_LISTEN_ADDR="127.0.0.1:5321")
        for attempt in range(1, 4):
            try:
                sync()
                break
            except Exception as exc:
                if attempt == 3:
                    raise
                log(f"[storage] 初始同步失败，5 秒后重试 ({attempt}/3): {exc}")
                if STOP.wait(5):
                    raise RuntimeError("同步期间收到停止请求")
    restored = restore_if_missing(ROOT)
    log(f"[storage] {'Restored GitHub snapshot' if restored else 'Using persistent local data / first initialization'}")
    live = ROOT / "live"
    if not (live / ".seeded").exists():
        for name in DATA_DIRS:
            shutil.copytree(Path("/opt/maibot-defaults") / name, live / name, dirs_exist_ok=True)
        (live / ".seeded").touch()
    prompts = sync_default_prompts(
        Path('/opt/maibot-defaults/prompts'), live / 'prompts',
        live / 'data/deployment_prompt_defaults.json',
        Path(__file__).with_name('maibot-prompt-baseline.json'))
    log('[prompts] Default templates synchronized: ' + ', '.join(
        f'{name}={len(paths)}' for name, paths in prompts.items()))
    for name in DATA_DIRS:
        target = APP / name
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            raise RuntimeError(f"检测到非软链接数据目录，拒绝覆盖: {target}")
        target.symlink_to(live / name, target_is_directory=True)
    token_path = live / "data/webui.json"
    if not token_path.exists():
        now = datetime.now(timezone.utc).isoformat()
        token_path.write_text(json.dumps({"access_token": os.environ["WEBUI_TOKEN"],
            "token_source": "configured", "first_setup_completed": False,
            "created_at": now, "updated_at": now}, indent=2), encoding="utf-8")
    # 用户已确认固定版本对应的协议；使用上游提供的非交互确认机制。
    for file, variable in (("EULA.md", "EULA_AGREE"), ("PRIVACY.md", "PRIVACY_AGREE")):
        os.environ[variable] = hashlib.md5((APP / file).read_text(encoding="utf-8").encode("utf-8")).hexdigest()


def main():
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())
    prepare()
    bot = tunnel = None
    ready = False
    code = 0
    try:
        app_env = {key: value for key, value in os.environ.items()
                   if not key.startswith("R2SYNC_") and key not in {"TUNNEL_TOKEN", "WEBUI_TOKEN"}}
        bot = start([str(APP / ".venv/bin/python"), "bot.py"], "maibot", app_env)
        tunnel_command = ["cloudflared", "tunnel", "--no-autoupdate", "--protocol", "http2",
                          "--metrics", "127.0.0.1:49312", "run"]
        tunnel = start(tunnel_command, "cloudflared")
        deadline = time.monotonic() + 300
        next_backup = float("inf")
        interval = max(60, int(os.environ.get("BACKUP_INTERVAL_SECONDS", "1800")))
        while not STOP.wait(2):
            if bot.poll() is not None:
                raise RuntimeError(f"MaiBot 已退出: {bot.returncode}")
            if tunnel.poll() is not None:
                log("[cloudflared] 隧道退出，5 秒后重启")
                if STOP.wait(5):
                    break
                tunnel = start(tunnel_command, "cloudflared")
            if not ready:
                try:
                    with urllib.request.urlopen("http://127.0.0.1:7860/", timeout=3) as response:
                        ready = response.status == 200
                    if ready:
                        log("[ready] MaiBot WebUI is listening on 0.0.0.0:7860")
                        next_backup = time.monotonic() + 60
                except Exception:
                    if time.monotonic() > deadline:
                        raise RuntimeError("MaiBot WebUI 启动超时")
            if ready and time.monotonic() >= next_backup:
                try:
                    backup(bot)
                    next_backup = time.monotonic() + interval
                except Exception as exc:
                    log(f"[backup] FAILED，60 秒后重试: {exc}")
                    next_backup = time.monotonic() + 60
    except Exception as exc:
        log(f"[fatal] {exc}")
        code = 1
    finally:
        stop(tunnel)
        stop(bot, signal.SIGINT)
        if ready:
            try:
                backup()
            except Exception as exc:
                log(f"[backup] 最终备份失败，持久化数据保留: {exc}")
    return code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f"[fatal] Startup blocked: {exc}")
        raise SystemExit(1)
