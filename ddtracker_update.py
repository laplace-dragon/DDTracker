"""DD轨迹 Windows 免安装版的手动更新。"""

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


REPOSITORY = "laplace-dragon/DDTracker"
LATEST_RELEASE = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
DOWNLOAD_ROOT = f"https://github.com/{REPOSITORY}/releases/download/"
EXE_NAME = "DD轨迹.exe"
STAGE_PREFIX = "ddtracker-update-"
VERSION_FILE = "ddtracker-version.txt"
MAX_PACKAGE = 512 * 1024 * 1024
GITHUB_HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com",
                "objects.githubusercontent.com", "github-releases.githubusercontent.com"}


class Release(NamedTuple):
    tag: str
    notes: str
    package_url: str
    checksum_url: str


class GitHubRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        destination = urlsplit(newurl)
        if (destination.scheme != "https" or destination.netloc.lower() not in GITHUB_HOSTS):
            raise ValueError("GitHub 下载返回了不受支持的地址。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _get(url, accept="application/octet-stream"):
    request = Request(url, headers={"Accept": accept, "User-Agent": "DDTracker-Updater"})
    return build_opener(GitHubRedirects()).open(request, timeout=20)


def _version(value):
    if not re.fullmatch(r"v?[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", value):
        raise ValueError("无法识别版本号。")
    return tuple(int(number) for number in value.removeprefix("v").split("."))


def current_version():
    bundle = getattr(sys, "_MEIPASS", None)
    if not bundle:
        return None
    try:
        value = (Path(bundle) / VERSION_FILE).read_text(encoding="ascii").strip()
        _version(value)
        return value
    except (OSError, ValueError):
        return None


def check_latest(installed_version):
    with _get(LATEST_RELEASE, "application/vnd.github+json") as response:
        release = json.loads(response.read(1024 * 1024))
    tag = release["tag_name"]
    if release.get("draft") or release.get("prerelease") or _version(tag) <= _version(installed_version):
        return None
    name = f"DDTracker-Windows-{tag}.zip"
    assets = {item["name"]: item["browser_download_url"] for item in release["assets"]}
    package_url = DOWNLOAD_ROOT + f"{tag}/{name}"
    checksum_url = package_url + ".sha256"
    if assets.get(name) != package_url or assets.get(name + ".sha256") != checksum_url:
        raise ValueError("新版的 Windows 下载包和校验文件尚未齐备，请稍后再试。")
    return Release(tag, release.get("body") or "", package_url, checksum_url)


def _file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _download_package(release, folder):
    filename = f"DDTracker-Windows-{release.tag}.zip"
    with _get(release.checksum_url) as response:
        parts = response.read(1024).decode("ascii").split()
    if (len(parts) != 2 or parts[1] != filename
            or not re.fullmatch(r"[a-fA-F0-9]{64}", parts[0])):
        raise ValueError("安装包的 SHA-256 校验文件格式无效。")
    destination = folder / filename
    size = 0
    with _get(release.package_url) as response, destination.open("xb") as target:
        while block := response.read(256 * 1024):
            size += len(block)
            if size > MAX_PACKAGE:
                raise ValueError("安装包超出大小限制。")
            target.write(block)
    if not hmac.compare_digest(_file_hash(destination), parts[0].lower()):
        raise ValueError("安装包的 SHA-256 校验失败，请重新下载。")
    return destination


def prepare_update(release, executable):
    executable = Path(executable).resolve(strict=True)
    folder = Path(tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=executable.parent))
    try:
        download = _download_package(release, folder)
        staged = folder / "new.exe"
        with zipfile.ZipFile(download) as package:
            entries = [item for item in package.infolist() if item.filename == EXE_NAME]
            if len(entries) != 1 or not 2 <= entries[0].file_size <= MAX_PACKAGE:
                raise ValueError("Windows 发布包中的 DD轨迹.exe 无效。")
            with package.open(entries[0]) as source, staged.open("xb") as output:
                if source.read(2) != b"MZ":
                    raise ValueError("发布包中没有可执行的 Windows 客户端。")
                output.write(b"MZ")
                shutil.copyfileobj(source, output)
        shutil.copyfile(executable, folder / "updater.exe")
        (folder / "update.json").write_text(json.dumps({
            "filename": executable.name,
            "old_hash": _file_hash(executable),
            "new_hash": _file_hash(staged),
            "tag": release.tag,
        }), encoding="utf-8")
        download.unlink()
        return folder
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def launch_update(folder):
    _spawn(folder / "updater.exe", "--apply-update", str(os.getpid()))


def _spawn(executable, *args, hidden=False):
    return subprocess.Popen([str(executable), *args], cwd=executable.parent,
                            env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                            creationflags=subprocess.CREATE_NO_WINDOW if hidden else 0)


def _running(executable):
    import psutil

    path = os.path.normcase(str(executable))
    found = []
    for process in psutil.process_iter(["exe", "cmdline"]):
        if os.path.normcase(process.info["exe"] or "") != path:
            continue
        args = (process.info["cmdline"] or [])[1:]
        found.append((process, args))
    return found


def _stop(executable):
    import psutil

    deadline = time.monotonic() + 15
    while running := _running(executable):
        # 守护进程先退出，防止停止采集器后立即重拉。
        group = [process for process, args in running if args[:1] == ["--watchdog"]]
        if not group:
            group = [process for process, _ in running]
        for process in group:
            try:
                process.terminate()
            except psutil.NoSuchProcess:
                pass
        _, remaining = psutil.wait_procs(group, timeout=max(0, deadline - time.monotonic()))
        if remaining or time.monotonic() >= deadline:
            raise RuntimeError("旧版后台进程未能退出，文件尚未替换。")


def _resume_services(executable, previous):
    root = executable.parent
    arguments = [args for _, args in previous]
    collector = next((args for args in arguments if args[:1] == ["collect"]), None)
    watchdog = any(args[:1] == ["--watchdog"] for args in arguments)
    console = any(args[:1] == ["--ui"] for args in arguments)
    active = collector and not (root / "collector.disabled").exists()
    heartbeat = root / "collector.alive"
    if active:
        try:
            os.utime(heartbeat, (0, 0))
        except FileNotFoundError:
            pass
    if watchdog:
        _spawn(executable, "--watchdog", hidden=True)
    elif active:
        _spawn(executable, *collector, hidden=True)
    if console:
        if active:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                try:
                    if heartbeat.stat().st_mtime > 0:
                        break
                except FileNotFoundError:
                    pass
                time.sleep(0.2)
        _spawn(executable, "--ui", "--no-browser", hidden=True)


def _wait_for_new_client(executable, folder, version):
    marker = folder / "client.ready"
    process = _spawn(executable, "--update-ready", str(folder))
    deadline = time.monotonic() + 40
    while process.poll() is None and time.monotonic() < deadline:
        try:
            observed = marker.read_text(encoding="ascii")
        except FileNotFoundError:
            time.sleep(0.2)
            continue
        if observed != version:
            raise RuntimeError("启动后的版本与下载版本不一致。")
        return
    raise RuntimeError("新版客户端未能成功启动。")


def signal_ready(folder):
    folder = Path(folder).resolve()
    if folder.parent != Path(sys.executable).resolve().parent or not folder.name.startswith(STAGE_PREFIX):
        return
    version = current_version()
    if version is not None:
        pending = folder / "client.ready.tmp"
        pending.write_text(version, encoding="ascii")
        pending.replace(folder / "client.ready")


def apply_update(folder, client_pid):
    import psutil

    if not folder.name.startswith(STAGE_PREFIX):
        raise ValueError("更新工作目录无效。")
    plan = json.loads((folder / "update.json").read_text(encoding="utf-8"))
    filename = plan["filename"]
    if Path(filename).name != filename or not filename.lower().endswith(".exe"):
        raise ValueError("旧客户端的文件名无效。")
    executable = folder.parent / filename
    staged = folder / "new.exe"
    backup = folder / "previous.exe"
    if (_file_hash(executable) != plan["old_hash"] or _file_hash(staged) != plan["new_hash"]):
        raise ValueError("更新文件已变化，请重新检查更新。")

    try:
        client = psutil.Process(client_pid)
        if os.path.normcase(client.exe()) == os.path.normcase(str(executable)):
            client.wait(timeout=20)
    except psutil.NoSuchProcess:
        pass
    previous = _running(executable)
    try:
        _stop(executable)
        shutil.copyfile(executable, backup)
        os.replace(staged, executable)
    except (OSError, RuntimeError, psutil.Error):
        running_roles = {tuple(args[:1]) for _, args in _running(executable)}
        missing = [(process, args) for process, args in previous
                   if tuple(args[:1]) not in running_roles]
        _spawn(executable)
        _resume_services(executable, missing)
        raise
    try:
        _wait_for_new_client(executable, folder, plan["tag"])
    except (OSError, RuntimeError, UnicodeError):
        _stop(executable)
        os.replace(backup, executable)
        _spawn(executable)
        _resume_services(executable, previous)
        raise
    _resume_services(executable, previous)


def run_helper(client_pid):
    import ctypes
    import msvcrt

    folder = Path(sys.executable).resolve().parent
    try:
        with (folder.parent / ".ddtracker-update.lock").open("a+b") as guard:
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            apply_update(folder, int(client_pid))
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(
            None, f"{exc}\n\n更新目录\n{folder}", "DD轨迹 更新未完成", 0x10)
