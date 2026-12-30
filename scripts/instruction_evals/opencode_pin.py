"""Pinned OpenCode release used by the instruction-eval sandbox.

The lock file is the single place that names the OpenCode version and the
verified Linux assets. The container image and the Python sandbox both read it
and fail on any mismatch between lock, build arguments, labels and binary.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

PIN_FILE = "opencode.lock.json"
PIN_SCHEMA_VERSION = 1
ASSET_NAMES = {
    "arm64": "opencode-linux-arm64.tar.gz",
    "amd64": "opencode-linux-x64-baseline.tar.gz",
}
BINARY_NAME = "opencode"
BASE_URL = "https://opencode.ai/files/bin"

_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_OUTPUT_RE = re.compile(r"opencode\s+v?(\d+\.\d+\.\d+)")
_BARE_VERSION_RE = re.compile(r"^\s*v?(\d+\.\d+\.\d+)\s*$")


class OpencodePinError(ValueError):
    """The OpenCode pin file or update input is invalid."""


@dataclass(frozen=True)
class OpencodeAsset:
    arch: str
    name: str
    sha256: str
    binary_sha256: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "sha256": self.sha256, "binary_sha256": self.binary_sha256}


@dataclass(frozen=True)
class OpencodePin:
    version: str
    assets: Mapping[str, OpencodeAsset]

    def asset(self, arch: str) -> OpencodeAsset:
        try:
            return self.assets[arch]
        except KeyError as exc:
            raise OpencodePinError(f"no pinned OpenCode asset for architecture: {arch}") from exc

    def to_dict(self) -> dict[str, object]:
        return {
            "lock_version": PIN_SCHEMA_VERSION,
            "version": self.version,
            "assets": {arch: self.assets[arch].to_dict() for arch in sorted(self.assets)},
        }


def _validate_hash(value: object, label: str) -> str:
    if not isinstance(value, str) or not _HEX_RE.match(value):
        raise OpencodePinError(f"{label}: expected lowercase sha256 hex digest")
    return value


def load_opencode_pin(container_dir: Path) -> OpencodePin:
    path = Path(container_dir) / PIN_FILE
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OpencodePinError(f"{path}: cannot read OpenCode pin: {exc}") from exc
    if not isinstance(data, dict):
        raise OpencodePinError(f"{path}: OpenCode pin must be a JSON object")
    if data.get("lock_version") != PIN_SCHEMA_VERSION:
        raise OpencodePinError(f"{path}: unsupported lock_version {data.get('lock_version')!r}")
    version = data.get("version")
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        raise OpencodePinError(f"{path}: invalid OpenCode version {version!r}")
    raw_assets = data.get("assets")
    if not isinstance(raw_assets, dict):
        raise OpencodePinError(f"{path}: assets must be an object")
    if set(raw_assets) != set(ASSET_NAMES):
        raise OpencodePinError(f"{path}: assets must pin exactly {', '.join(sorted(ASSET_NAMES))}")
    assets: dict[str, OpencodeAsset] = {}
    for arch in sorted(ASSET_NAMES):
        item = raw_assets.get(arch)
        if not isinstance(item, dict):
            raise OpencodePinError(f"{path}: asset {arch} must be an object")
        name = item.get("name")
        if name != ASSET_NAMES[arch]:
            raise OpencodePinError(f"{path}: asset {arch} must be named {ASSET_NAMES[arch]}")
        assets[arch] = OpencodeAsset(
            arch=arch,
            name=name,
            sha256=_validate_hash(item.get("sha256"), f"{path}: {arch}.sha256"),
            binary_sha256=_validate_hash(item.get("binary_sha256"), f"{path}: {arch}.binary_sha256"),
        )
    return OpencodePin(version=version, assets=assets)


def save_opencode_pin(container_dir: Path, pin: OpencodePin) -> Path:
    path = Path(container_dir) / PIN_FILE
    path.write_text(json.dumps(pin.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def parse_version_output(output: str) -> str:
    match = _VERSION_OUTPUT_RE.search(output) or _BARE_VERSION_RE.match(output)
    if match is None:
        raise OpencodePinError("cannot parse OpenCode version output")
    return match.group(1)


def _binary_sha256_from_archive(data: bytes, label: str) -> str:
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            member = archive.getmember(BINARY_NAME)
            if not member.isfile():
                raise OpencodePinError(f"{label}: {BINARY_NAME} is not a regular file")
            stream = archive.extractfile(member)
            if stream is None:
                raise OpencodePinError(f"{label}: cannot read {BINARY_NAME}")
            digest = hashlib.sha256()
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
            return digest.hexdigest()
    except (KeyError, tarfile.TarError, OSError) as exc:
        raise OpencodePinError(f"{label}: cannot inspect OpenCode archive") from exc


def _http_get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=180) as response:
        return bytes(response.read())


def fetch_opencode_pin(version: str, *, fetch: Callable[[str], bytes] = _http_get) -> OpencodePin:
    """Download both Linux assets for version and build a verified pin."""
    if not _VERSION_RE.match(version):
        raise OpencodePinError(f"invalid OpenCode version: {version!r}")
    assets: dict[str, OpencodeAsset] = {}
    for arch in sorted(ASSET_NAMES):
        name = ASSET_NAMES[arch]
        url = f"{BASE_URL}/{version}/{name}"
        try:
            data = fetch(url)
        except OSError as exc:
            raise OpencodePinError(f"cannot download {url}: {exc}") from exc
        assets[arch] = OpencodeAsset(
            arch=arch,
            name=name,
            sha256=hashlib.sha256(data).hexdigest(),
            binary_sha256=_binary_sha256_from_archive(data, f"{version}/{name}"),
        )
    return OpencodePin(version=version, assets=assets)
