"""测试夹具：每个测试用独立临时 SQLite 文件。"""

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

_TMP_DIR = tempfile.mkdtemp(prefix="timing-test-")
os.environ["TIMING_DB_PATH"] = os.path.join(_TMP_DIR, "test.db")

from app import db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client():
    db.Base.metadata.drop_all(db.engine)
    db.Base.metadata.create_all(db.engine)
    with TestClient(app) as c:
        yield c


GUN = 1_000_000
STATIONS = [
    {"name": "cp1", "initial_offset_ms": 0},
    {"name": "cp2", "initial_offset_ms": 0},
    {"name": "finish", "initial_offset_ms": 0},
]


def setup_race(client, gun=GUN, stations=None):
    resp = client.post(
        "/admin/setup",
        json={"gun_ms": gun, "stations": stations or STATIONS},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()
