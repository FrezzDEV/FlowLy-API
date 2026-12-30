import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from threading import Barrier
from uuid import uuid4

from fastapi import HTTPException, Request, Response
from sqlalchemy import select, update

from app import rooms, main as limits
from app.db import SessionLocal
from app.models import User


def test_last_place_and_reconnect():
    salt = uuid4().hex[:10]
    with SessionLocal() as db:
        users = [User(username=f"r{salt}{i}", email=f"{salt}{i}@example.invalid", password_hash="unused")
                 for i in range(21)]
        db.add_all(users)
        db.commit()
        ids = [user.id for user in users]
        code = rooms.create_room(rooms.MemberIn(name="host"), users[0], db)["code"]
        room_id = db.scalar(select(rooms.Room.id).where(rooms.Room.code == code))
        db.add_all(rooms.RoomMember(room_id=room_id, user_id=uid, name="member") for uid in ids[1:19])
        db.add_all(rooms.RoomRequest(room_id=room_id, name="guest", track_json='{"artist":"A","title":"B"}')
                   for _ in range(49))
        db.commit()

    def race(pair, action):
        ready = Barrier(2)
        def send(uid):
            with SessionLocal() as s:
                user = s.get(User, uid)
                ready.wait(timeout=10)
                try:
                    action(user, s)
                    return 200
                except HTTPException as exc:
                    return exc.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(send, pair)) == [200, 409]

    race(ids[19:], lambda user, db: rooms.join_room(code, rooms.MemberIn(name="new"), user, db))
    song = dict(title="B", artist="A", duration=120)
    race(ids[1:3], lambda user, db: rooms.request_track(code, rooms.TrackIn(track=song), user, db))

    with SessionLocal() as db:
        host = db.get(User, ids[0])
        current = rooms.read_room(code, host, db)
        assert len(current["members"]) == 20 and len(current["requests"]) == 50
        published = rooms.publish_state(code, rooms.StateIn(track=song, position_ms=1000, playing=True,
            accepted=[r["id"] for r in current["requests"]]), host, db)
        assert not published["requests"]
        old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=3)
        db.execute(update(rooms.RoomMember).where(rooms.RoomMember.room_id == room_id).values(seen_at=old))
        db.execute(update(rooms.Room).where(rooms.Room.id == room_id).values(active_at=old, state_at=old))
        db.commit()
        missing = set(ids) - set(db.scalars(select(rooms.RoomMember.user_id).where(
            rooms.RoomMember.room_id == room_id)))
        joined = rooms.join_room(code, rooms.MemberIn(name="Last"), db.get(User, missing.pop()), db)
        assert len(joined["members"]) == 2
        assert not joined["host_online"] and not joined["playing"]
        assert 0 <= joined["position_ms"] <= song["duration"] * 1000
        resumed = rooms.publish_state(code, rooms.StateIn(track=song, playing=True), host, db)
        assert resumed["host_online"] and resumed["playing"]
        rooms.leave_room(code, host, db)


def test_polling_is_bounded_separately_from_other_api_calls(monkeypatch):
    monkeypatch.setattr(limits, "_rate_buckets", {})
    monkeypatch.setattr(limits, "monotonic", lambda: 0.0)
    async def ok(_):
        return Response(status_code=200)
    async def run():
        async def call(path):
            req = Request({"type":"http", "method":"GET", "path":path,
                           "client":("192.0.2.1", 1000), "headers":[]})
            return await limits.limit_api_requests(req, ok)
        path = rooms.router.prefix + "/ABC234"
        for _ in range(600):
            assert (await call(path)).status_code == 200
        assert (await call(path)).status_code == 429
        assert (await call(rooms.router.prefix.rsplit("/", 1)[0] + "/search")).status_code == 200
    asyncio.run(run())
