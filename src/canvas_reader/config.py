import os
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def canvas_origin(value: str) -> str:
    """Validate a Canvas instance origin, e.g. https://canvas.example.edu."""
    value = value.strip().rstrip("/")
    p = urlsplit(value)
    if value and (
        p.scheme != "https" or not p.hostname or p.username or p.password or p.path or p.query or p.fragment
    ):
        raise ValueError("CANVAS_BASE_URL must be an HTTPS origin such as https://canvas.example.edu.")
    return value


# Read once at import: every Canvas URL, citation, and token boundary is derived from this origin.
CANVAS_ORIGIN = canvas_origin(os.environ.get("CANVAS_BASE_URL", ""))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    canvas_access_token: SecretStr = SecretStr("")
    canvas_user_id: int = Field(default=0, ge=0)
    github_client_id: str = ""
    github_client_secret: SecretStr = SecretStr("")
    github_allowed_user_id: int = Field(default=0, ge=0)
    public_url: str = ""
    jwt_signing_key: SecretStr = SecretStr("")
    storage_encryption_key: SecretStr = SecretStr("")
    oauth_storage_path: Path = Path("/data/oauth")
    cache_path: Path = Path("/tmp/canvas-reader-cache")
    cache_ttl_seconds: int = Field(default=3600, ge=1, le=3600)
    cache_max_bytes: int = Field(default=200 * 1024 * 1024, ge=1)
    download_max_bytes: int = Field(default=50 * 1024 * 1024, ge=1, le=200 * 1024 * 1024)
    processing_timeout_seconds: int = Field(default=60, ge=1, le=60)
    api_timeout_seconds: int = Field(default=20, ge=1, le=30)
    port: int = Field(default=8000, ge=1, le=65535)

    def missing_configuration(self) -> list[str]:
        names = [
            "canvas_access_token",
            "canvas_user_id",
            "github_allowed_user_id",
            "github_client_id",
            "github_client_secret",
            "public_url",
            "jwt_signing_key",
            "storage_encryption_key",
        ]
        return ([] if CANVAS_ORIGIN else ["CANVAS_BASE_URL"]) + [
            name.upper()
            for name in names
            if not (
                getattr(self, name).get_secret_value()
                if isinstance(getattr(self, name), SecretStr)
                else getattr(self, name)
            )
        ]
