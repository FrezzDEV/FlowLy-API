from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4
from types import SimpleNamespace
import base64
import json
import zlib

from app.db import SessionLocal
from app.main import app  # noqa: F401 - initialize the v1 schema for isolated test runs
from app.public_playlists import Snapshot, my_publications, publish, remove


def test_first_publication_can_be_retried_concurrently():
    uid = str(uuid4())
    ready = Barrier(2)
    raw = json.dumps([1, "Title", [["Song", "Test", 120, 42, None, None]]]).encode()
    body = Snapshot(payload=base64.urlsafe_b64encode(zlib.compress(raw)).decode().rstrip("="),
                    show_author=True)

    def put(_):
        with SessionLocal() as db:
            ready.wait(timeout=10)
            return publish(SimpleNamespace(state=SimpleNamespace(author="Test")), "same", body, uid, db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(put, range(2))
    assert first == second
    with SessionLocal() as db:
        assert len(my_publications(uid, db)) == 1
        remove("same", uid, db)
