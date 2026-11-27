#!/usr/bin/env python3
"""Install official SolidCraft, report its version or run solidcraft-cli."""

import argparse
import os
import sys

from cad_tools.solidcraft import VERSION, cli_path, install
from cad_tools.workspace import prepare_workspace


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install", help="Use installed SolidCraft on macOS or install the pinned Linux release")
    commands.add_parser("version", help="Report the pinned solidcraft-cli version after checking it")
    cli = commands.add_parser(
        "cli", help="Replace this process with solidcraft-cli, e.g. `cli run script.json` or `cli mcp --headless`"
    )
    cli.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    prepare_workspace()
    if args.command == "install":
        print(f"solidcraft-cli ready: {install()}")
    elif args.command == "version":
        cli_path()
        print(f"solidcraft-cli {VERSION}")
    else:
        executable = cli_path()
        os.execv(executable, [str(executable), *args.arguments])
    return 0


if __name__ == "__main__":
    sys.exit(main())
