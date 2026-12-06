from __future__ import annotations

from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from keystone.protect_faces import (
    ProtectFacesClient,
    best_face_crops,
    import_known_faces,
    person_dir_name,
)


def _face(cropped_id: str, group_id: str, quality: float, *, by_label: bool = True) -> dict:
    thumb = {
        "type": "face",
        "croppedId": cropped_id,
        "labels": [f"group:{group_id}"] if by_label else [],
        "attributes": {"qualityScore": quality},
    }
    if not by_label:
        thumb["group"] = {"id": group_id}
    return thumb


def _event(*thumbs: dict) -> dict:
    return {"metadata": {"detectedThumbnails": list(thumbs)}}


def test_person_dir_name_is_one_safe_component() -> None:
    assert person_dir_name("  Dan   Raileanu ") == "Dan Raileanu"
    assert person_dir_name("../etc/passwd") == "etc passwd"
    assert person_dir_name("a\\b") == "a b"
    assert person_dir_name(" .. ") is None


def test_best_face_crops_filters_person_and_ranks_by_quality() -> None:
    events = [
        _event(
            _face("low", "g1", 40),
            _face("other-person", "g2", 99),
            {"type": "person", "croppedId": "body", "labels": ["group:g1"]},
        ),
        _event(_face("high", "g1", 90, by_label=False), _face("low", "g1", 70)),
    ]
    assert best_face_crops(events, "g1") == ["high", "low"]


@pytest.fixture
async def protect(tmp_path: Path):
    """Fake UniFi OS serving two known people, one with no face sightings."""
    state = {"logins": 0}

    async def login(request: web.Request) -> web.Response:
        body = await request.json()
        if body.get("password") != "secret":
            return web.json_response({"error": "bad"}, status=401)
        state["logins"] += 1
        response = web.json_response({"ok": True})
        response.set_cookie("TOKEN", "t")
        return response

    def authed(request: web.Request) -> None:
        if request.cookies.get("TOKEN") != "t":
            raise web.HTTPUnauthorized()

    async def groups(request: web.Request) -> web.Response:
        authed(request)
        assert request.query["labels"] == "groupType:known"
        return web.json_response(
            {"groups": [{"id": "g1", "name": "Dan Raileanu"}, {"id": "g2", "name": "Ionut"}]}
        )

    async def search(request: web.Request) -> web.Response:
        authed(request)
        group = request.query.getall("labels")[0].removeprefix("group:")
        events = [_event(*(_face(f"c{i}", "g1", i) for i in range(5)))] if group == "g1" else []
        return web.json_response({"events": events})

    async def thumbnail(request: web.Request) -> web.Response:
        authed(request)
        return web.Response(body=f"jpeg-{request.match_info['cid']}".encode(), content_type="image/jpeg")

    app = web.Application()
    app.router.add_post("/api/auth/login", login)
    app.router.add_get("/proxy/protect/api/recognition/face/groups", groups)
    app.router.add_get("/proxy/protect/api/detection-search", search)
    app.router.add_get("/proxy/protect/api/thumbnails/{cid}", thumbnail)
    async with TestServer(app) as server, aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True)
    ) as session:
        yield ProtectFacesClient(session, str(server.make_url("/"))), state


async def test_import_saves_best_crops_and_skips_existing(protect, tmp_path: Path) -> None:
    client, _ = protect
    await client.login("keystone", "secret")

    first = await import_known_faces(client, tmp_path, per_person=3)
    assert first == {
        "Dan Raileanu": {"found": 5, "existing": 0, "saved": 3},
        "Ionut": {"found": 0, "existing": 0, "saved": 0},
    }
    person = tmp_path / "Dan Raileanu"
    assert sorted(p.name for p in person.iterdir()) == ["protect-c2.jpg", "protect-c3.jpg", "protect-c4.jpg"]
    assert (person / "protect-c4.jpg").read_bytes() == b"jpeg-c4"
    assert not (tmp_path / "Ionut").exists()

    second = await import_known_faces(client, tmp_path, per_person=4)
    assert second["Dan Raileanu"] == {"found": 5, "existing": 3, "saved": 1}
    assert (person / "protect-c1.jpg").exists()


async def test_dry_run_writes_nothing(protect, tmp_path: Path) -> None:
    client, _ = protect
    await client.login("keystone", "secret")
    summary = await import_known_faces(client, tmp_path, per_person=2, dry_run=True)
    assert summary["Dan Raileanu"]["saved"] == 2
    assert list(tmp_path.iterdir()) == []


async def test_login_rejects_bad_password(protect) -> None:
    client, state = protect
    with pytest.raises(PermissionError):
        await client.login("keystone", "wrong")
    assert state["logins"] == 0
