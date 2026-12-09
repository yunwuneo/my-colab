"""Control-plane operator commands."""
import argparse
import getpass
import sys

import yaml

from app.core.config import ROOT, ConfigError, Settings, config_values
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
        values = config_values(ROOT)
        settings = Settings.from_values(ROOT, values)
        presets = PresetService(settings)
    except (ConfigError, OSError, ValueError, yaml.YAMLError) as exc:
        print(f"Configuration invalid ({type(exc).__name__})", file=sys.stderr)
        return 2
    if not settings.oidc_enabled and any(key.startswith("OIDC_") and key != "OIDC_ENABLED" for key in values):
        print("Warning: OIDC_ENABLED=false with additional OIDC_* settings present", file=sys.stderr)
    methods = ", ".join(name for name, enabled in (("local", settings.local_auth_enabled), ("OIDC", settings.oidc_enabled))
                        if enabled)
    print(f"Configuration OK ({len(presets.builtins)} built-in presets, {len(presets.custom)} custom presets; auth={methods})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
