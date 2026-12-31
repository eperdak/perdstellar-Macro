"""Shared release identity and signed payload format."""
import hashlib
import re
from pathlib import Path

VERSION = (1, 6, 0, 0)
NAME = "perdstellar-Macro.exe"
REPO = "eperdak/perdstellar-Macro"


def version_tuple(tag):
    if not isinstance(tag, str) or not re.fullmatch(r"[vV]?[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}", tag):
        raise ValueError("Invalid version")
    parts = tuple(map(int, tag.lstrip("vV").split(".")))
    if max(parts) > 65535:
        raise ValueError("Invalid version")
    return parts + (0,) * (4 - len(parts))


def display(version):
    return "v" + ".".join(map(str, version if version[3] else version[:3]))


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def signed_data(version, path):
    return f"{NAME}\n{display(version)}\n".encode("ascii") + digest(path)
