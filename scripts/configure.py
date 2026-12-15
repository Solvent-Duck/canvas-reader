"""Interactive secret setup. Values are read without echo and written only to an ignored dotenv file."""

import argparse
import getpass
import json
import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet

from canvas_reader.config import canvas_origin


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("/setup/.env"))
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit(
            "Refusing to overwrite existing secret configuration. Choose a different --output path."
        )
    try:
        canvas_url = canvas_origin(input("Canvas origin (e.g. https://canvas.example.edu): "))
    except ValueError as error:
        raise SystemExit(str(error)) from None
    github_user = input("Your numeric GitHub user ID (see https://api.github.com/users/<login>): ").strip()
    if not github_user.isdigit() or int(github_user) <= 0:
        raise SystemExit("The GitHub user ID must be a positive number, not a login name.")
    public_url = input("Public HTTPS origin of this deployment (without /mcp): ").strip().rstrip("/")
    parsed = urlsplit(public_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise SystemExit("Use an HTTPS origin without a path, credentials, query, or fragment.")
    github_client = input("GitHub OAuth App client ID: ").strip()
    github_secret = getpass.getpass("GitHub OAuth App client secret (hidden): ").strip()
    canvas_token = getpass.getpass("New Canvas personal access token (hidden): ").strip()
    if not all((canvas_url, public_url, github_client, github_secret, canvas_token)):
        raise SystemExit("All fields are required; nothing was saved.")
    try:
        with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as client:
            response = client.get(
                canvas_url + "/api/v1/users/self/profile",
                headers={"Authorization": "Bearer " + canvas_token},
            )
            response.raise_for_status()
            identity = response.json()
            if not isinstance(identity.get("id"), int) or identity["id"] <= 0:
                raise ValueError("Missing Canvas identity")
    except (httpx.HTTPError, ValueError):
        raise SystemExit(
            "Canvas authentication failed. No token or response body was logged; nothing was saved."
        ) from None
    values = {
        "CANVAS_BASE_URL": canvas_url,
        "CANVAS_ACCESS_TOKEN": canvas_token,
        "CANVAS_USER_ID": str(identity["id"]),
        "GITHUB_CLIENT_ID": github_client,
        "GITHUB_CLIENT_SECRET": github_secret,
        "GITHUB_ALLOWED_USER_ID": github_user,
        "PUBLIC_URL": public_url,
        "JWT_SIGNING_KEY": secrets.token_urlsafe(48),
        "STORAGE_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "OAUTH_STORAGE_PATH": "/data/oauth",
        "CACHE_PATH": "/tmp/canvas-reader-cache",
        "PORT": "8000",
        "RAILWAY_RUN_UID": "0",
    }
    descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as output:
        output.write("\n".join(f"{name}={json.dumps(value)}" for name, value in values.items()) + "\n")
    print(
        "Verified the Canvas account and saved private configuration. Do not paste this file into chat or commit it."
    )


if __name__ == "__main__":
    main()
