"""配置、数据及插件的一致性快照；r2sync 负责 GitHub 传输。"""
from pathlib import Path, PurePosixPath

import gzip
import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
import time

DATA_DIRS = ("config", "data", "plugins", "prompts", "depends-data", "logs")
CHUNK_SIZE = 48 * 1024 * 1024


def archive_filter(info):
    # 可重建的依赖/浏览器缓存不进入 Git 历史，插件源码和 .git 完整保存。
    parts = PurePosixPath(info.name).parts
    if any(part in {"__pycache__", ".venv", "node_modules"} for part in parts):
        return None
    if parts[:2] == ("data", "playwright-browsers"):
        return None
    if not (info.isfile() or info.isdir()):
        return None
    return info


def pack_live(live, archive):
    """调用方在复制期间暂停主程序和插件进程组，保留 DB/WAL 的一致时间点。"""
    with tarfile.open(archive, "w") as tar:
        for name in DATA_DIRS:
            if (live / name).exists():
                tar.add(live / name, arcname=name, filter=archive_filter)


def publish_snapshot(archive, target, chunk_size=CHUNK_SIZE):
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="snapshot-", dir=target.parent) as temp:
        stage = Path(temp)
        compressed = stage / "snapshot.tar.gz"
        with archive.open("rb") as src, compressed.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        parts = []
        digest = hashlib.sha256()
        with compressed.open("rb") as src:
            while block := src.read(chunk_size):
                checksum = hashlib.sha256(block).hexdigest()
                name = f"snapshot.{checksum}.part{len(parts):05d}"
                (stage / name).write_bytes(block)
                digest.update(block)
                parts.append({"name": name, "size": len(block), "sha256": checksum})
        old_manifest = target / "manifest.json"
        if old_manifest.exists() and json.loads(old_manifest.read_text())["sha256"] == digest.hexdigest():
            return False
        manifest = {"format": 1, "created_at": int(time.time()), "sha256": digest.hexdigest(),
                    "directories": list(DATA_DIRS), "parts": parts}
        # 内容寻址分块先写完，再原子切换清单。中断时旧清单仍能还原。
        for part in parts:
            os.replace(stage / part["name"], target / part["name"])
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        os.replace(stage / "manifest.json", old_manifest)
        keep = {part["name"] for part in parts}
        for obsolete in target.glob("snapshot.*part*"):
            if obsolete.name not in keep:
                obsolete.unlink()
        return True


def restore_if_missing(root):
    live = root / "live"
    if live.exists():
        if not (live / ".initialized").is_file():
            raise RuntimeError("live 目录缺少初始化标记，拒绝覆盖现有数据")
        return False
    target = root / "snapshots"
    manifest_path = target / "manifest.json"
    with tempfile.TemporaryDirectory(prefix="restore-", dir=root) as temp:
        stage = Path(temp)
        restored = stage / "live"
        restored.mkdir()
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text())
            if manifest.get("format") != 1 or not manifest.get("parts"):
                raise RuntimeError("无效备份清单")
            archive = stage / "snapshot.tar.gz"
            digest = hashlib.sha256()
            with archive.open("wb") as dst:
                for index, part in enumerate(manifest["parts"]):
                    if (not re.fullmatch(r"[0-9a-f]{64}", part["sha256"])
                            or part["name"] != f"snapshot.{part['sha256']}.part{index:05d}"):
                        raise RuntimeError("无效分块名称或顺序")
                    block = (target / part["name"]).read_bytes()
                    if len(block) != part["size"] or hashlib.sha256(block).hexdigest() != part["sha256"]:
                        raise RuntimeError("备份分块 checksum 校验失败")
                    digest.update(block)
                    dst.write(block)
            if digest.hexdigest() != manifest["sha256"]:
                raise RuntimeError("备份归档 checksum 校验失败")
            with tarfile.open(archive, "r:gz") as tar:
                for member in tar:
                    path = PurePosixPath(member.name)
                    if (path.is_absolute() or ".." in path.parts or not path.parts
                            or path.parts[0] not in DATA_DIRS or not (member.isfile() or member.isdir())):
                        raise RuntimeError("Unsafe 备份成员路径或类型")
                    tar.extract(member, restored, filter="data")
            # 恢复后的插件集合以备份为准，包括用户删除插件的结果。
            (restored / ".seeded").touch()
        elif any(target.glob("snapshot.*part*")):
            raise RuntimeError("存在分块但缺少清单，拒绝空数据启动")
        for name in DATA_DIRS:
            (restored / name).mkdir(exist_ok=True)
        (restored / ".initialized").touch()
        os.replace(restored, live)
    return manifest_path.exists()
