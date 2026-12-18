"""Install the latest official QQ/NapCat bundle during the image build."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import unquote, urlsplit

REPOSITORY = "NapNeko/NapCatAppImageBuild"


def select_asset(release, arch):
    if arch not in {"amd64", "arm64"}:
        raise RuntimeError(f"Unsupported AppImage architecture: {arch}")
    tag = release.get("tag_name", "")
    if not re.fullmatch(r"v[0-9]+(?:\.[0-9]+)+", tag):
        raise RuntimeError("Latest-release manifest has no valid stable version")
    if release.get("draft") or release.get("prerelease"):
        raise RuntimeError("Refusing a draft/prerelease AppImage")
    pattern = rf"QQ-[0-9]+_NapCat-{re.escape(tag)}-{arch}\.AppImage"
    candidates = [asset for asset in release.get("assets", [])
                  if re.fullmatch(pattern, asset.get("name", ""))]
    if len(candidates) != 1:
        raise RuntimeError(f"Expected exactly one {arch} AppImage in {tag}; found {len(candidates)}")
    asset = candidates[0]
    url = urlsplit(asset.get("browser_download_url", ""))
    expected = f"/{REPOSITORY}/releases/download/{tag}/{asset['name']}"
    if (url.scheme != "https" or url.netloc != "github.com"
            or unquote(url.path) != expected or url.query or url.fragment):
        raise RuntimeError("AppImage asset does not point to the official release")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", asset.get("digest") or ""):
        raise RuntimeError("Release asset has no SHA-256 digest; refusing an unverified download")
    if not isinstance(asset.get("size"), int) or asset["size"] <= 0:
        raise RuntimeError("Release asset has an invalid size")
    return asset


def verify_download(path, asset):
    digest = hashlib.sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(block)
    if path.stat().st_size != asset["size"] or f"sha256:{digest.hexdigest()}" != asset["digest"]:
        raise RuntimeError("AppImage size/SHA-256 mismatch; refusing to execute it")


def install(release, arch, destination, defaults):
    asset = select_asset(release, arch)
    print(f"[appimage] Latest release: {release['tag_name']}; asset: {asset['name']}", flush=True)
    if destination.exists() or defaults.exists():
        raise RuntimeError("AppImage installation requires empty destination/defaults paths")
    with tempfile.TemporaryDirectory(prefix="napcat-appimage-") as temp:
        stage = Path(temp)
        image = stage / "NapCat.AppImage"
        subprocess.run([
            "curl", "--fail", "--location", "--silent", "--show-error",
            "--retry", "5", "--connect-timeout", "30", "--max-time", "900",
            "--output", str(image), asset["browser_download_url"],
        ], check=True)
        verify_download(image, asset)
        image.chmod(0o755)
        # Extraction needs neither FUSE nor privileged mounts at build/runtime.
        subprocess.run([str(image), "--appimage-extract"], cwd=stage,
                       stdout=subprocess.DEVNULL, check=True)
        app = stage / "squashfs-root"
        for name in ("AppRun", "qq", "napcat/napcat.mjs", "resources/app/package.json"):
            if not (app / name).is_file():
                raise RuntimeError(f"Unsupported AppImage layout: missing {name}")
        package = json.loads((app / "resources/app/package.json").read_text())
        defaults.parent.mkdir(parents=True, exist_ok=True)
        config = app / "napcat/config"
        if config.is_dir():
            shutil.move(str(config), str(defaults))
        else:
            defaults.mkdir()
        plugins = app / "napcat/plugins"
        if plugins.exists():
            shutil.rmtree(plugins)
        info = {"repository": REPOSITORY, "tag": release["tag_name"],
                "published_at": release.get("published_at"), "architecture": arch,
                "asset": asset["name"], "digest": asset["digest"],
                "qq_version": package.get("version")}
        (app / "release.json").write_text(json.dumps(info, indent=2) + "\n")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(app), str(destination))
    print(f"[appimage] Installed {info['tag']} / QQ {info['qq_version']} (SHA-256 verified)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--defaults", type=Path, required=True)
    args = parser.parse_args()
    arch = subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip()
    install(json.loads(args.manifest.read_text()), arch, args.destination, args.defaults)


if __name__ == "__main__":
    main()
