#!/usr/bin/env python3
# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Fetch third party JavaScript assets needed by the documentation site.

The docs site serves all JavaScript from its own domain instead of a CDN.
Large vendor files are not checked into the repository; this script
downloads them from the npm registry, verifies the pinned checksums and
places them under `docs/assets/`.

Usage:

    uv run python tools/fetch_docs_assets.py [--force]

Files which are already present with the expected checksum are skipped.
"""

import argparse
import base64
import hashlib
import io
import sys
import tarfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = PROJECT_DIR / "docs" / "assets" / "javascripts"


@dataclass(frozen=True)
class NpmAsset:
    """A file taken from a pinned npm package tarball."""

    # npm package name and version
    package: str
    version: str
    # npm `dist.integrity` value of the package tarball (sha512, base64)
    integrity: str
    # Members to extract: tarball path -> target path relative to ASSETS_DIR
    members: dict[str, str]
    # sha256 hex digest of the main file (first entry in members)
    sha256: str

    @property
    def url(self) -> str:
        """Return the download URL of the package tarball."""
        name = self.package.rsplit("/", 1)[-1]
        return f"https://registry.npmjs.org/{self.package}/-/{name}-{self.version}.tgz"


ASSETS = [
    NpmAsset(
        package="mermaid",
        version="12.2.0",
        integrity=(
            "sha512-w7nr/SFrLO7BaVTs3dQTvYSV6nYSBj0Yy9DjBhsIJtAcHqRzXSq4Pg32ujHZ/"
            "AdWsAMNEvvhbm5dt9E2tOiHzw=="
        ),
        members={
            "package/dist/mermaid.min.js": "mermaid/mermaid.min.js",
            "package/LICENSE": "mermaid/LICENSE.txt",
        },
        sha256="a8a6a6f805b074a8261a2825c86f99c8054acb3b35f50bb7e24a4f9f2c3c3b9f",
    ),
]


class AssetError(Exception):
    """Raised when an asset cannot be fetched or fails verification."""


def sha256_file(path: Path) -> str:
    """Return the sha256 hex digest of the file at `path`."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_integrity(data: bytes, integrity: str) -> None:
    """Check `data` against an npm style `sha512-<base64>` integrity string.

    Raises `AssetError` on mismatch or unsupported algorithms.
    """
    algorithm, _, expected = integrity.partition("-")
    if algorithm != "sha512" or not expected:
        raise AssetError(f"unsupported integrity value: {integrity!r}")
    actual = base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")
    if actual != expected:
        raise AssetError(f"integrity mismatch: expected {expected}, got {actual}")


def extract_members(
    tarball: bytes, members: dict[str, str], target_dir: Path
) -> list[Path]:
    """Extract the given regular file `members` from a gzipped `tarball`.

    Only the listed members are read; their contents are written to the
    mapped paths below `target_dir`. Returns the written paths.
    """
    written = []
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
        for member_name, target in members.items():
            try:
                member = tar.getmember(member_name)
            except KeyError:
                raise AssetError(f"{member_name} not found in tarball") from None
            if not member.isfile():
                raise AssetError(f"{member_name} is not a regular file")
            fileobj = tar.extractfile(member)
            assert fileobj is not None  # guaranteed for regular files
            path = (target_dir / target).resolve()
            if not path.is_relative_to(target_dir.resolve()):
                raise AssetError(f"target path escapes {target_dir}: {target}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(fileobj.read())
            written.append(path)
    return written


def download(url: str) -> bytes:
    """Download `url` and return the response body."""
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def fetch_asset(asset: NpmAsset, target_dir: Path, *, force: bool = False) -> bool:
    """Fetch and install `asset` into `target_dir`.

    Returns True if files were written, False if the asset was up to date.
    """
    main_path = target_dir / next(iter(asset.members.values()))
    if not force and main_path.exists() and sha256_file(main_path) == asset.sha256:
        return False
    tarball = download(asset.url)
    verify_integrity(tarball, asset.integrity)
    extract_members(tarball, asset.members, target_dir)
    actual = sha256_file(main_path)
    if actual != asset.sha256:
        main_path.unlink()
        raise AssetError(
            f"{main_path.name}: sha256 mismatch: expected {asset.sha256}, got {actual}"
        )
    return True


def main(argv: list[str] | None = None) -> int:
    """Command line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--force", action="store_true", help="download even if files are up to date"
    )
    args = parser.parse_args(argv)
    for asset in ASSETS:
        try:
            changed = fetch_asset(asset, ASSETS_DIR, force=args.force)
        except (AssetError, OSError) as exc:
            print(f"error: {asset.package} {asset.version}: {exc}", file=sys.stderr)
            return 1
        state = "installed" if changed else "up to date"
        print(f"{asset.package} {asset.version}: {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
