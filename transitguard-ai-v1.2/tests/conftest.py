import os
import re
import tempfile

_tmp = tempfile.mkdtemp(prefix="tg-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/test.db")
os.environ["WEATHER_BACKGROUND_ENABLED"] = "false"
os.environ["UPLOAD_DIR"] = f"{_tmp}/uploads"
os.environ["AI_PROVIDER"] = "rules"
os.environ["ENVIRONMENT"] = "test"
os.environ["SECRET_KEY"] = "test-secret-key-0123456789-abcdefghijklmnop"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.database import Base, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.security import rate_limiter  # noqa: E402
from app.seed import DEMO_PASSWORDS, seed  # noqa: E402

BUS = "bus.driver@transitguard.demo"
TRAIN = "train.driver@transitguard.demo"
CONTROL = "control@transitguard.demo"
ADMIN = "admin@transitguard.demo"


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.drop_all(engine)
    seed()
    rate_limiter.reset()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def api_login(client: TestClient, email: str) -> dict:
    r = client.post("/api/auth/login", json={"email": email, "password": DEMO_PASSWORDS[email]})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def web_login(client: TestClient, email: str) -> str:
    """Logs in through the HTML form; returns the CSRF token for later form posts."""
    page = client.get("/login")
    token = re.search(r'name="csrf-token" content="([^"]+)"', page.text).group(1)
    r = client.post("/login", data={"email": email, "password": DEMO_PASSWORDS[email], "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return token


@pytest.fixture
def bus(client):
    return api_login(client, BUS)


@pytest.fixture
def train(client):
    return api_login(client, TRAIN)


@pytest.fixture
def control(client):
    return api_login(client, CONTROL)


@pytest.fixture
def admin(client):
    return api_login(client, ADMIN)
