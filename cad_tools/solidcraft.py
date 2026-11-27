"""Install official SolidCraft releases and locate the headless solidcraft-cli.

Linux release tarballs carry a statically linked solidcraft-cli that renders
snapshots without a display. The macOS app bundles solidcraft-cli beside its
GUI executable.
"""

import os
import platform
import re
import shutil
import subprocess
import tarfile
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
