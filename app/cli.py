"""Control-plane operator commands."""
import argparse
import getpass
import sys

import yaml

from app.core.config import ConfigError, Settings
from app.core.security import hash_password


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    hash_parser = commands.add_parser("hash-password", help="Generate a scrypt password hash")
    hash_parser.add_argument("--stdin", action="store_true", help="Read one password from stdin")
    commands.add_parser("check-config", help="Validate local settings and preset files")
    args = parser.parse_args()
    if args.command == "hash-password":
        password = sys.stdin.readline().rstrip("\r\n") if args.stdin else getpass.getpass("Password: ")
        if not password or len(password) > 1024:
            parser.error("password must contain 1 to 1024 characters")
        if not args.stdin and password != getpass.getpass("Confirm password: "):
            parser.error("passwords do not match")
        print(hash_password(password))
        return 0

    from app.services.preset_service import PresetService
    try:
        settings = Settings.load()
        presets = PresetService(settings)
    except (ConfigError, OSError, ValueError, yaml.YAMLError) as exc:
        print(f"Configuration invalid ({type(exc).__name__})", file=sys.stderr)
        return 2
    print(f"Configuration OK ({len(presets.builtins)} built-in presets, {len(presets.custom)} custom presets)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
