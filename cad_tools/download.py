"""Checksum-verified downloads of official tool releases."""

import hashlib
import re
import urllib.request
from pathlib import Path

CHECKSUMS_LIMIT = 64 * 1024


def _open(url: str):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "cad-tools"}), timeout=60)


def published_sha256(checksums_url: str, name: str) -> str:
    """Return the one SHA-256 that a `<digest>  <name>` checksum file lists for name."""
    with _open(checksums_url) as response:
        checksums = response.read(CHECKSUMS_LIMIT + 1)
    if len(checksums) > CHECKSUMS_LIMIT:
        raise ValueError(f"Checksum file exceeds {CHECKSUMS_LIMIT // 1024} KiB: {checksums_url}")
    matches = re.findall(rf"^([a-f0-9]{{64}})\s+{re.escape(name)}$", checksums.decode("ascii"), re.MULTILINE)
    if len(matches) != 1:
        raise ValueError(f"Expected one published checksum for {name} in {checksums_url}")
    return matches[0]


def download_verified(url: str, destination: Path, sha256: str) -> None:
    """Stream url to destination and reject content whose SHA-256 differs."""
    digest = hashlib.sha256()
    print(f"Downloading {url}", flush=True)
    with _open(url) as response, destination.open("wb") as output:
        while chunk := response.read(1024 * 1024):
            digest.update(chunk)
            output.write(chunk)
    if digest.hexdigest() != sha256:
        raise ValueError(f"Checksum of {url} does not match its official release")
