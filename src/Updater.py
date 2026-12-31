"""GitHub release lookup, verified downloads and Windows replacement helper."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

import requests
import win32event
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from Release import NAME, REPO, VERSION, digest, display, signed_data, version_tuple
from ReleaseKey import PUBLIC_KEY

API = f"https://api.github.com/repos/{REPO}/releases/latest"
MAX_SIZE = 200 * 1024 * 1024
SIGNATURE = NAME + ".sig"
HELPER = "apply.exe"
READY = "PERDSTALLAR_READY_EVENT"
STAGE = re.compile(r"\.perdstellar-[a-f0-9]{32}")


class UpdateError(Exception):
    pass


@dataclass(frozen=True)
class Release:
    tag: str
    notes: str
    size: int

    @property
    def version(self):
        return version_tuple(self.tag)

    def url(self, filename):
        return f"https://github.com/{REPO}/releases/download/{self.tag}/{filename}"


def latest():
    with requests.get(API, timeout=(5, 10), headers={"Accept": "application/vnd.github+json"}) as response:
        response.raise_for_status()
        data = response.json()
    if data.get("draft") or data.get("prerelease"):
        return None
    tag = data.get("tag_name")
    if version_tuple(tag) <= VERSION:
        return None
    assets = {asset["name"]: asset["size"] for asset in data["assets"] if asset["state"] == "uploaded"}
    if assets.get(SIGNATURE) != 64 or not 0 < assets.get(NAME, 0) <= MAX_SIZE:
        raise UpdateError("The release is missing a complete EXE or signature.")
    return Release(tag, (data.get("body") or "No release notes.")[:12000], assets[NAME])


def _download(url, path, size, progress):
    received = 0
    with requests.get(url, stream=True, timeout=(6, 20)) as response:
        response.raise_for_status()
        with path.open("xb") as out:
            for chunk in response.iter_content(128 * 1024):
                received += len(chunk)
                if received > size:
                    raise UpdateError("Unexpected download size.")
                out.write(chunk)
                progress(received / size)
    if received != size:
        raise UpdateError("Incomplete download.")


def verify(stage):
    version = version_tuple((stage / "version").read_text("ascii"))
    if version <= VERSION:
        raise UpdateError("Only newer releases can be installed.")
    signature = (stage / SIGNATURE).read_bytes()
    try:
        Ed25519PublicKey.from_public_bytes(PUBLIC_KEY).verify(signature, signed_data(version, stage / NAME))
    except InvalidSignature as exc:
        raise UpdateError("Invalid update signature. The download was rejected.") from exc


def discard(stage):
    # Only remove files created by the updater. Never traverse a user directory.
    if not STAGE.fullmatch(stage.name) or stage.is_symlink() or stage.is_junction():
        return
    for name in (SIGNATURE, NAME, "version", HELPER, "done", "backup.tmp"):
        (stage / name).unlink(missing_ok=True)
    stage.rmdir()


def prepare(release, target, progress):
    if target.name.casefold() != NAME.casefold():
        raise UpdateError(f"Please rename the application to {NAME} and restart.")
    if release.version <= VERSION:
        raise UpdateError("This release is not newer.")
    stage = target.parent / (".perdstellar-" + uuid.uuid4().hex)
    stage.mkdir()
    try:
        (stage / "version").write_text(release.tag, encoding="ascii")
        _download(release.url(SIGNATURE), stage / SIGNATURE, 64, lambda _: None)
        _download(release.url(NAME), stage / NAME, release.size, progress)
        verify(stage)
        shutil.copyfile(target, stage / HELPER)
        return stage
    except Exception:
        discard(stage)
        raise


def _launch(exe, *args, **env):
    # PyInstaller one-file processes must not inherit the parent's extraction folder.
    options = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    options.pop(READY, None)
    options.update(env)
    return subprocess.Popen([str(exe), *args], cwd=exe.parent, env=options)


def handoff(stage):
    _launch(stage / HELPER, "--apply-update")


def _replace(source, dest):
    # The one-file bootloader may retain the file briefly after Tk shuts down.
    deadline = time.monotonic() + 25
    while True:
        try:
            os.replace(source, dest)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.25)


def _boot(target, stage):
    name = "Local\\perdstellar_" + uuid.uuid4().hex
    event = win32event.CreateEvent(None, True, False, name)
    proc = _launch(target, **{READY: name, "PERDSTELLAR_STAGE": stage.name})
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if win32event.WaitForSingleObject(event, 250) == win32event.WAIT_OBJECT_0:
            return
        if proc.poll() is not None:
            raise UpdateError("New version exited before opening its window.")
    # Stop only the process we just launched and its one-file bootloader child.
    import psutil
    if proc.poll() is None:
        try:
            children = psutil.Process(proc.pid).children()
            for child in children:
                child.terminate()
            proc.terminate()
            proc.wait(timeout=5)
        except psutil.NoSuchProcess:
            pass
    raise UpdateError("The new version timed out.")


def install(stage):
    target = stage.parent / NAME
    helper = stage / HELPER
    if not STAGE.fullmatch(stage.name) or digest(target) != digest(helper):
        raise UpdateError("Invalid update location or another update was installed.")
    verify(stage)
    backup = target.with_suffix(".exe.bak")
    shutil.copyfile(target, stage / "backup.tmp")
    os.replace(stage / "backup.tmp", backup)
    _replace(stage / NAME, target)
    try:
        _boot(target, stage)
    except Exception:
        _replace(backup, target)
        raise


def run_helper():
    helper = Path(sys.executable).resolve()
    stage = helper.parent
    if not getattr(sys, "frozen", False) or helper.name != HELPER or not STAGE.fullmatch(stage.name):
        return 2
    try:
        install(stage)
    except Exception as exc:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            0, f"Update failed.\n{exc}\n\nCheck the application folder for the previous version.",
            "perdstellar's Macro", 0x10)
        return 1
    (stage / "done").touch()
    return 0


def cleanup_after_restart():
    token = os.environ.pop("PERDSTELLAR_STAGE", "")
    if not STAGE.fullmatch(token):
        return
    stage = Path(sys.executable).parent / token
    for _ in range(60):
        try:
            if (stage / "done").is_file():
                discard(stage)
                return
        except OSError:
            pass
        time.sleep(.5)
