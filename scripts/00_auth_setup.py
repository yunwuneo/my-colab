#!/opt/my-colab/.venv/bin/python
"""Headless OAuth2 setup for google-colab-cli on Linux servers without an OS keyring.

Saves an `authorized_user` JSON file at secrets/colab_adc.json (chmod 0600),
which works directly with `GOOGLE_APPLICATION_CREDENTIALS=... colab --auth=adc`
without requiring GNOME Keyring / SecretService or installing gcloud.
Also ensures a dedicated Ed25519 SSH keypair exists (Colab rejects RSA keys).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from importlib import resources
from pathlib import Path

from colab_cli.auth import PUBLIC_SCOPES, REMOTE_REDIRECT_URI
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from _common import (
    DEFAULT_SSH_KEY,
    SECRETS_DIR,
    adc_path,
    ensure_ssh_key,
    load_dotenv,
    print_usage,
    run_colab,
    write_private_file,
)

PENDING_OAUTH_PATH = SECRETS_DIR / ".oauth_pending.json"


def _load_client_config(override_path: str | None) -> dict:
    if override_path:
        return json.loads(Path(override_path).expanduser().read_text(encoding="utf-8"))
    resource = resources.files("colab_cli").joinpath("oauth_config.json")
    return json.loads(resource.read_text(encoding="utf-8"))


def _save_adc_credentials(creds: Credentials, target: Path) -> None:
    payload = json.loads(creds.to_json())
    payload["type"] = "authorized_user"
    # Verify refresh works cleanly so unattended restarts won't silently fail.
    if not payload.get("refresh_token"):
        print(
            "[warn] No refresh_token returned by Google OAuth. "
            "Revoke previous consent or re-run with prompt=consent if refresh fails.",
            file=sys.stderr,
        )
    write_private_file(target, json.dumps(payload, indent=2) + "\n")
    print(f"[ok] Saved headless ADC credentials to {target} (mode 0600).")


def _create_flow(
    client_config: dict,
    *,
    code_verifier: str | None = None,
) -> InstalledAppFlow:
    flow = InstalledAppFlow.from_client_config(
        client_config,
        PUBLIC_SCOPES,
        code_verifier=code_verifier,
        autogenerate_code_verifier=(code_verifier is None),
    )
    flow.redirect_uri = REMOTE_REDIRECT_URI
    return flow


def _exchange_code(flow: InstalledAppFlow, code: str, target: Path) -> None:
    # Match colab_cli.auth._run_remote_flow partial-consent handling.
    flow.oauth2session.scope = None
    token = flow.fetch_token(code=code.strip())
    flow.oauth2session.scope = token.get("scope")
    creds = flow.credentials
    if creds.refresh_token:
        creds.refresh(Request())
    _save_adc_credentials(creds, target)


def _show_status(public_api: bool | None) -> int:
    target = adc_path()
    print(f"ADC token path : {target} ({'present' if target.is_file() else 'MISSING'})")
    print(
        f"SSH Ed25519 key: {DEFAULT_SSH_KEY} "
        f"({'present' if DEFAULT_SSH_KEY.is_file() else 'MISSING'})"
    )
    if not target.is_file():
        return 1

    print("\n=== colab whoami ===")
    who = run_colab(["whoami"], check=False, public_api=public_api)
    print_usage("current", public_api=public_api)
    print("\n=== colab sessions ===")
    sess = run_colab(["sessions"], check=False, public_api=public_api)
    return 0 if (who.returncode == 0 and sess.returncode == 0) else 1


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "-c",
        "--client-oauth-config",
        default=None,
        help="Optional path to custom OAuth client JSON (defaults to colab-cli bundled config).",
    )
    parser.add_argument(
        "--start",
        action="store_true",
        help="Step 1 of 2-step auth: print authorization URL and save PKCE verifier.",
    )
    parser.add_argument(
        "--finish",
        action="store_true",
        help="Step 2 of 2-step auth: read authorization code from --code-file or stdin.",
    )
    parser.add_argument(
        "--code-file",
        default=None,
        help="File containing the pasted authorization code (used with --finish).",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Verify existing credentials (`whoami`, `usage`, `sessions`) without logging in.",
    )
    parser.add_argument(
        "--skip-ssh-key",
        action="store_true",
        help="Do not auto-generate secrets/id_ed25519.",
    )
    parser.add_argument(
        "--public-api",
        action="store_true",
        default=None,
        help="Pass --public-api to colab CLI verification calls.",
    )
    args = parser.parse_args()

    if args.status:
        return _show_status(args.public_api)

    target = adc_path()
    client_config = _load_client_config(args.client_oauth_config)

    if args.start:
        flow = _create_flow(client_config)
        auth_url, _ = flow.authorization_url(
            prompt="consent",
            access_type="offline",
            token_usage="remote",
        )
        write_private_file(
            PENDING_OAUTH_PATH,
            json.dumps(
                {
                    "code_verifier": flow.code_verifier,
                    "client_oauth_config": args.client_oauth_config,
                }
            ),
        )
        print("Open this URL in any browser, sign in with your Google AI Ultra account,")
        print("and copy the displayed authorization code:\n")
        print(f"  {auth_url}\n")
        print(f"Then run: {sys.executable} {__file__} --finish")
        return 0

    if args.finish:
        if not PENDING_OAUTH_PATH.is_file():
            print(
                f"[error] No pending OAuth flow found at {PENDING_OAUTH_PATH}. "
                "Run with --start first.",
                file=sys.stderr,
            )
            return 2
        pending = json.loads(PENDING_OAUTH_PATH.read_text(encoding="utf-8"))
        client_config = _load_client_config(
            args.client_oauth_config or pending.get("client_oauth_config")
        )
        if args.code_file:
            code = Path(args.code_file).read_text(encoding="utf-8").strip()
        else:
            if sys.stdin.isatty():
                code = input("Paste authorization code: ").strip()
            else:
                code = sys.stdin.read().strip()
        if not code:
            print("[error] Empty authorization code.", file=sys.stderr)
            return 2
        flow = _create_flow(client_config, code_verifier=pending["code_verifier"])
        _exchange_code(flow, code, target)
        with contextlib.suppress(OSError):
            PENDING_OAUTH_PATH.unlink()
    else:
        flow = _create_flow(client_config)
        auth_url, _ = flow.authorization_url(
            prompt="consent",
            access_type="offline",
            token_usage="remote",
        )
        print("Open this URL in any browser, sign in with your Google AI Ultra account,")
        print("and paste the authorization code below:\n")
        print(f"  {auth_url}\n")
        code = input("Enter authorization code: ").strip()
        if not code:
            print("[error] Empty authorization code.", file=sys.stderr)
            return 2
        _exchange_code(flow, code, target)

    if not args.skip_ssh_key:
        key_path = ensure_ssh_key(DEFAULT_SSH_KEY)
        print(f"[ok] Dedicated Ed25519 SSH key ready at {key_path}")

    print("\nVerifying credentials against Google Colab...")
    return _show_status(args.public_api)


if __name__ == "__main__":
    raise SystemExit(main())
