import base64
import hashlib
import json
import time

from cryptography.fernet import Fernet, InvalidToken

from .errors import ReaderError


class Cursors:
    def __init__(self, secret: str):
        self.fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))

    def encode(self, scope: str, state: dict) -> str:
        return self.fernet.encrypt(
            json.dumps({"scope": scope, "state": state, "expires": time.time() + 3600}).encode()
        ).decode()

    def decode(self, cursor: str | None, scope: str) -> dict:
        if not cursor:
            return {}
        try:
            if len(cursor) > 16384:
                raise ValueError()
            data = json.loads(self.fernet.decrypt(cursor.encode(), ttl=3600))
            if data["scope"] != scope or data["expires"] < time.time():
                raise ValueError()
            return data["state"]
        except (InvalidToken, ValueError, KeyError, TypeError):
            raise ReaderError(
                "invalid_cursor", "Cursor expired or does not belong to this request."
            ) from None
