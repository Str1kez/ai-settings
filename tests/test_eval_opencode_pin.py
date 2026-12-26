import hashlib
import io
import tarfile
from collections.abc import Callable
from pathlib import Path

import pytest

from instruction_evals import opencode_pin
from instruction_evals.opencode_pin import (
    ASSET_NAMES,
    OpencodePinError,
    fetch_opencode_pin,
    load_opencode_pin,
    parse_version_output,
    save_opencode_pin,
)


def _archive(binary: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("opencode")
        info.size = len(binary)
        archive.addfile(info, io.BytesIO(binary))
    return buffer.getvalue()


def _fake_fetch(archives: dict[str, bytes]) -> Callable[[str], bytes]:
    def fetch(url: str) -> bytes:
        for arch, name in ASSET_NAMES.items():
            if url.endswith(f"/{name}"):
                return archives[arch]
        raise AssertionError(f"unexpected url: {url}")

    return fetch


def test_lock_file_pins_host_release_and_both_arch_hashes() -> None:
    pin = load_opencode_pin(Path("scripts/instruction_evals/container"))

    assert pin.version == "2.6.7"
    assert set(pin.assets) == {"arm64", "amd64"}
    for arch in ("arm64", "amd64"):
        asset = pin.assets[arch]
        assert asset.name == ASSET_NAMES[arch]
        assert len(asset.sha256) == 64
        assert len(asset.binary_sha256) == 64
        assert asset.sha256 == asset.sha256.lower()
        assert asset.binary_sha256 == asset.binary_sha256.lower()


def test_dockerfile_has_no_duplicate_version_or_hash_pin() -> None:
    container_dir = Path("scripts/instruction_evals/container")
    dockerfile = (container_dir / "Dockerfile").read_text(encoding="utf-8")
    pin = load_opencode_pin(container_dir)

    assert pin.version not in dockerfile
    for asset in pin.assets.values():
        assert asset.sha256 not in dockerfile
        assert asset.binary_sha256 not in dockerfile
    assert "ARG OPENCODE_VERSION\n" in dockerfile
    assert "opencode.lock.json" in dockerfile


def test_fetch_pin_hashes_archive_and_extracted_binary() -> None:
    archives = {"arm64": _archive(b"arm64-binary"), "amd64": _archive(b"amd64-binary")}

    pin = fetch_opencode_pin("9.1.2", fetch=_fake_fetch(archives))

    assert pin.version == "9.1.2"
    for arch, binary in (("arm64", b"arm64-binary"), ("amd64", b"amd64-binary")):
        asset = pin.assets[arch]
        assert asset.sha256 == hashlib.sha256(archives[arch]).hexdigest()
        assert asset.binary_sha256 == hashlib.sha256(binary).hexdigest()
    with pytest.raises(OpencodePinError):
        fetch_opencode_pin("latest", fetch=_fake_fetch(archives))


def test_save_and_load_pin_roundtrip_and_validation(tmp_path: Path) -> None:
    pin = fetch_opencode_pin(
        "9.1.2",
        fetch=_fake_fetch({"arm64": _archive(b"a"), "amd64": _archive(b"b")}),
    )
    save_opencode_pin(tmp_path, pin)

    assert load_opencode_pin(tmp_path) == pin
    data = (tmp_path / opencode_pin.PIN_FILE).read_text(encoding="utf-8")
    assert "9.1.2" in data
    (tmp_path / opencode_pin.PIN_FILE).write_text('{"version": "9.1.2"}', encoding="utf-8")
    with pytest.raises(OpencodePinError):
        load_opencode_pin(tmp_path)


def test_parse_version_output() -> None:
    assert parse_version_output("opencode v2.6.7\n") == "2.6.7"
    assert parse_version_output("2.6.7") == "2.6.7"
    with pytest.raises(OpencodePinError):
        parse_version_output("something else")
