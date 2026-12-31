"""Offline release signing. Never ship this script's private key with the app."""
import argparse
import getpass
import os
from pathlib import Path
import subprocess
import sys

import win32api
import win32crypt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from Release import NAME, VERSION, display, signed_data

PRIVATE = Path(os.environ["LOCALAPPDATA"]) / "perdstellar-signing" / "release.dpapi"
PUBLIC = ROOT / "src" / "ReleaseKey.py"
EXE = ROOT / "dist" / NAME
SIGNATURE = EXE.with_suffix(".exe.sig")


def save_key(key):
    PRIVATE.parent.mkdir(exist_ok=True)
    data = win32crypt.CryptProtectData(key.private_bytes_raw(), "perdstellar release", None, None, None, 1)
    with PRIVATE.open("xb") as f:
        f.write(data)


def check_key(key):
    from ReleaseKey import PUBLIC_KEY
    if key.public_key().public_bytes_raw() != PUBLIC_KEY:
        raise SystemExit("Key mismatch. Restore the original key before signing.")


def read_key():
    if not PRIVATE.is_file():
        raise SystemExit("Signing key unavailable. Restore your encrypted backup.")
    raw = win32crypt.CryptUnprotectData(PRIVATE.read_bytes(), None, None, None, 1)[1]
    key = Ed25519PrivateKey.from_private_bytes(raw)
    check_key(key)
    return key


def check_version():
    info = win32api.GetFileVersionInfo(str(EXE), "\\")
    ms, ls = info["FileVersionMS"], info["FileVersionLS"]
    if (ms >> 16, ms & 65535, ls >> 16, ls & 65535) != VERSION:
        raise SystemExit("EXE version differs from src/Release.py. Rebuild first.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "backup", "restore", "build", "sign", "verify"])
    parser.add_argument("file", nargs="?", type=Path)
    args = parser.parse_args()
    if args.action == "init":
        if PUBLIC.exists() or PRIVATE.exists():
            raise SystemExit("A release key already exists. Refusing to replace it.")
        key = Ed25519PrivateKey.generate()
        save_key(key)
        with PUBLIC.open("x", encoding="ascii") as f:
            f.write(f'PUBLIC_KEY = bytes.fromhex("{key.public_key().public_bytes_raw().hex()}")\n')
        print("Created signing key protected by Windows DPAPI.")
        return
    if args.action in ("backup", "restore"):
        if not args.file:
            parser.error("Supply the encrypted backup file path.")
        if args.action == "backup":
            key = read_key()
            password = getpass.getpass("Backup password: ")
            if len(password) < 12 or password != getpass.getpass("Repeat password: "):
                raise SystemExit("Use a matching password of at least 12 characters.")
            data = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.BestAvailableEncryption(password.encode()))
            with args.file.open("xb") as f:
                f.write(data)
        else:
            key = serialization.load_pem_private_key(args.file.read_bytes(), getpass.getpass("Password: ").encode())
            check_key(key)
            save_key(key)
        print("Done.")
        return
    if args.action == "build":
        read_key()
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
                        "perdstellar.spec"], cwd=ROOT, check=True)
    check_version()
    data = signed_data(VERSION, EXE)
    if args.action in ("build", "sign"):
        SIGNATURE.write_bytes(read_key().sign(data))
    from ReleaseKey import PUBLIC_KEY
    Ed25519PublicKey.from_public_bytes(PUBLIC_KEY).verify(SIGNATURE.read_bytes(), data)
    print("Verified", display(VERSION), EXE, SIGNATURE)


if __name__ == "__main__":
    main()
