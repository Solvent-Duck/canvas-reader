import os

# Must be set before canvas_reader is imported: the Canvas origin is read once at import.
os.environ["CANVAS_BASE_URL"] = "https://canvas.example.edu"

import httpx
import pytest
import pytest_asyncio

from canvas_reader.client import CanvasClient
from canvas_reader.config import Settings


@pytest.fixture
def settings(tmp_path):
    return Settings(
        canvas_access_token="test-secret",
        canvas_user_id=17,
        jwt_signing_key="fixture-signing-key-only",
        cache_path=tmp_path / "cache",
        oauth_storage_path=tmp_path / "oauth",
        github_allowed_user_id=4242,
    )


@pytest_asyncio.fixture
async def client(settings, respx_mock):
    respx_mock.get("https://canvas.example.edu/api/v1/users/self/profile").mock(
        return_value=httpx.Response(
            200,
            json={"id": 17, "name": "Test Student", "short_name": "Student", "time_zone": "America/Chicago"},
        )
    )
    client = CanvasClient(settings)
    yield client
    await client.close()
