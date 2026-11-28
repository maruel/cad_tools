"""Install official SolidCraft releases, locate the headless solidcraft-cli and save designs to publish.

Linux release tarballs carry a statically linked solidcraft-cli that renders
snapshots without a display. The macOS app bundles solidcraft-cli beside its
GUI executable.
"""

import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path

from cad_tools.download import download_verified, published_sha256
from cad_tools.workspace import workspace_root

VERSION = "0.50.0"
RELEASES = "https://github.com/tangency-labs/solidcraft/releases/download"
LINUX_MACHINES = ("aarch64", "x86_64")


def install_root() -> Path:
    cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return cache.expanduser().resolve() / "cad-tools" / "solidcraft"


def _linux_name() -> str:
    if platform.system() != "Linux" or platform.machine() not in LINUX_MACHINES:
        raise ValueError(f"SolidCraft installation requires macOS or Linux {' or '.join(LINUX_MACHINES)}")
    return f"solidcraft-{VERSION}-linux-{platform.machine()}"


def cli_path() -> Path:
    """Return the pinned solidcraft-cli after checking its reported version."""
    executable = (
        Path("/Applications/SolidCraft.app/Contents/MacOS/solidcraft-cli")
        if platform.system() == "Darwin"
        else install_root() / _linux_name() / "bin" / "solidcraft-cli"
    )
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise FileNotFoundError(
            f"solidcraft-cli not found at {executable}; run your project's preparation command or solidcraft.py install"
        )
    _check_version(executable)
    return executable


def _check_version(executable: Path) -> None:
    banner = subprocess.run(
        [str(executable), "--version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout
    versions = re.findall(r"^solidcraft-cli (\S+)$", banner, re.MULTILINE)
    if versions != [VERSION]:
        raise ValueError(f"Expected solidcraft-cli {VERSION}, found {banner.strip()!r} at {executable}")


def install() -> Path:
    """Use the installed macOS app or cache the pinned Linux release."""
    if platform.system() == "Darwin":
        return cli_path()
    name = _linux_name()
    destination = install_root() / name
    if not destination.exists():
        staging = workspace_root() / "install-solidcraft"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        archive_name = f"{name}.tar.gz"
        archive_path = staging / archive_name
        base_url = f"{RELEASES}/v{VERSION}"
        download_verified(
            f"{base_url}/{archive_name}",
            archive_path,
            published_sha256(f"{base_url}/SHA256SUMS.txt", archive_name),
        )
        with tarfile.open(archive_path) as archive:
            archive.extractall(staging, filter="data")
        extracted = staging / name
        _check_version(extracted / "bin" / "solidcraft-cli")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(extracted, destination)
        shutil.rmtree(staging)
    return cli_path()


def _document(design: Path) -> tuple[dict, set[str]]:
    """Return a design's document and, for a container, the names of its entries."""
    if not zipfile.is_zipfile(design):
        return json.loads(design.read_text(encoding="utf-8")), set()
    with zipfile.ZipFile(design) as archive:
        container = json.loads(archive.read("container.json"))
        if container.get("format") != "solidcraft-container/1":
            raise ValueError(f"{design}: unknown container format {container.get('format')!r}")
        return json.loads(archive.read("document.json")), set(archive.namelist())


def save_design(design: Path, destination: Path) -> None:
    """Save a design without its geometry cache, for publication.

    `solidcraft-cli run --save` keeps each body's B-rep in the container: 44 MB
    for a textured part whose timeline is 48 KB. Without it, opening rebuilds the
    timeline. The saved document must match the source's, except the name, which
    SolidCraft takes from the file name.
    """
    with tempfile.TemporaryDirectory(dir=workspace_root()) as scratch:
        script = Path(scratch) / "save.json"
        save = {"command": "file.save", "params": {"path": str(destination.resolve()), "cache": False}}
        script.write_text(json.dumps({"commands": [save]}), encoding="utf-8")
        result = subprocess.run(
            [str(cli_path()), "run", str(script), "--in", str(design), "--quiet"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
    if result.returncode:
        raise ValueError(f"Saving {design} as {destination} failed:\n{result.stdout}{result.stderr}")
    source, _ = _document(design)
    saved, entries = _document(destination)
    if entries != {"container.json", "document.json"}:
        raise ValueError(f"{destination}: expected only the design document, found {sorted(entries)}")
    if {**source, "name": saved.get("name")} != saved:
        raise ValueError(f"{destination}: the saved design differs from {design}")
