"""Tests for tools/fetch_docs_assets.py (no network access)."""

import base64
import hashlib
import importlib.util
import io
import sys
import tarfile
from pathlib import Path

import pytest

TOOL_PATH = Path(__file__).resolve().parent.parent / "tools" / "fetch_docs_assets.py"


def load_tool():
    """Import the tool script as a module."""
    spec = importlib.util.spec_from_file_location("fetch_docs_assets", TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = load_tool()

JS = b"console.log('mermaid');\n"


def make_tarball(files: dict[str, bytes]) -> bytes:
    """Build a gzipped tarball in memory."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def integrity(data: bytes) -> str:
    """Return the npm integrity string for data."""
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def make_asset(tarball: bytes, sha256: str | None = None):
    """Create an asset definition matching tarball."""
    return tool.NpmAsset(
        package="mermaid",
        version="1.0.0",
        integrity=integrity(tarball),
        members={"package/dist/m.js": "m/m.js", "package/LICENSE": "m/LICENSE.txt"},
        sha256=sha256 or hashlib.sha256(JS).hexdigest(),
    )


def test_url():
    """The npm tarball URL is derived from package and version."""
    asset = make_asset(b"")
    assert asset.url == "https://registry.npmjs.org/mermaid/-/mermaid-1.0.0.tgz"


def test_verify_integrity():
    """Matching data passes, modified data and other algorithms fail."""
    tool.verify_integrity(b"abc", integrity(b"abc"))
    with pytest.raises(tool.AssetError, match="mismatch"):
        tool.verify_integrity(b"abd", integrity(b"abc"))
    with pytest.raises(tool.AssetError, match="unsupported"):
        tool.verify_integrity(b"abc", "sha1-xyz")


def test_fetch_and_skip(tmp_path, monkeypatch):
    """Assets are installed once and skipped when up to date."""
    tarball = make_tarball({"package/dist/m.js": JS, "package/LICENSE": b"MIT"})
    calls = []
    monkeypatch.setattr(tool, "download", lambda url: calls.append(url) or tarball)
    asset = make_asset(tarball)
    assert tool.fetch_asset(asset, tmp_path) is True
    assert (tmp_path / "m" / "m.js").read_bytes() == JS
    assert (tmp_path / "m" / "LICENSE.txt").read_bytes() == b"MIT"
    assert tool.fetch_asset(asset, tmp_path) is False
    assert len(calls) == 1
    assert tool.fetch_asset(asset, tmp_path, force=True) is True
    assert len(calls) == 2


def test_tampered_tarball_rejected(tmp_path, monkeypatch):
    """A tarball not matching the pinned integrity is rejected."""
    tarball = make_tarball({"package/dist/m.js": JS, "package/LICENSE": b"MIT"})
    asset = make_asset(tarball)
    evil = make_tarball({"package/dist/m.js": b"evil()", "package/LICENSE": b"MIT"})
    monkeypatch.setattr(tool, "download", lambda url: evil)
    with pytest.raises(tool.AssetError, match="integrity"):
        tool.fetch_asset(asset, tmp_path)
    assert not (tmp_path / "m").exists()


def test_file_checksum_mismatch(tmp_path, monkeypatch):
    """A main file not matching the pinned sha256 is removed again."""
    tarball = make_tarball({"package/dist/m.js": JS, "package/LICENSE": b"MIT"})
    asset = make_asset(tarball, sha256="0" * 64)
    monkeypatch.setattr(tool, "download", lambda url: tarball)
    with pytest.raises(tool.AssetError, match="sha256"):
        tool.fetch_asset(asset, tmp_path)
    assert not (tmp_path / "m" / "m.js").exists()


def test_missing_member(tmp_path):
    """Missing tarball members raise AssetError."""
    tarball = make_tarball({"package/other.js": JS})
    with pytest.raises(tool.AssetError, match="not found"):
        tool.extract_members(tarball, {"package/dist/m.js": "m.js"}, tmp_path)


def test_target_escape_rejected(tmp_path):
    """Target paths outside the target dir are rejected."""
    tarball = make_tarball({"package/dist/m.js": JS})
    with pytest.raises(tool.AssetError, match="escapes"):
        tool.extract_members(tarball, {"package/dist/m.js": "../m.js"}, tmp_path)
