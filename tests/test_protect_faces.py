from __future__ import annotations

from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from keystone.protect_faces import (
    ProtectFacesClient,
    apply_suggestions,
    best_face_crops,
    find_misfiled,
    import_known_faces,
    person_dir_name,
    rank_people,
    suggest_unnamed,
)


def _face(cropped_id: str, group_id: str, quality: float, *, by_label: bool = True) -> dict:
    thumb = {
        "type": "face",
        "croppedId": cropped_id,
        "objectId": f"obj-{cropped_id}",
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


def test_rank_people_averages_over_crops() -> None:
    ranked = rank_people([[("Dan", 0.8), ("Ionut", 0.4)], [("Dan", 0.6)]])
    assert ranked == [("Dan", 0.7), ("Ionut", 0.2)]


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
    state = {"logins": 0, "posts": []}

    async def login(request: web.Request) -> web.Response:
        body = await request.json()
        if body.get("password") != "secret":
            return web.json_response({"error": "bad"}, status=401)
        state["logins"] += 1
        response = web.json_response({"ok": True}, headers={"X-CSRF-Token": "csrf-1"})
        response.set_cookie("TOKEN", "t")
        return response

    def authed(request: web.Request) -> None:
        if request.cookies.get("TOKEN") != "t":
            raise web.HTTPUnauthorized()

    async def groups(request: web.Request) -> web.Response:
        authed(request)
        known = [{"id": "g1", "name": "Dan Raileanu"}, {"id": "g2", "name": "Ionut"}]
        unnamed = [{"id": "u1", "name": None, "detectionsCount": 3}, {"id": "u2", "name": ""}]
        assert request.query["labels"] in ("groupType:known", "")
        return web.json_response({"groups": known if request.query["labels"] else known + unnamed})

    async def search(request: web.Request) -> web.Response:
        authed(request)
        group = request.query.getall("labels")[0].removeprefix("group:")
        crops = {"g1": [f"c{i}" for i in range(5)], "u1": ["u1a", "u1b"], "u2": ["u2a"]}.get(group, [])
        return web.json_response({"events": [_event(*(_face(c, group, i) for i, c in enumerate(crops)))]})

    async def thumbnail(request: web.Request) -> web.Response:
        authed(request)
        return web.Response(body=f"jpeg-{request.match_info['cid']}".encode(), content_type="image/jpeg")

    async def change(request: web.Request) -> web.Response:
        authed(request)
        if request.headers.get("X-CSRF-Token") != "csrf-1":
            raise web.HTTPForbidden()
        state["posts"].append((request.path.rsplit("/", 1)[-1], await request.json()))
        return web.json_response({})

    app = web.Application()
    app.router.add_post("/proxy/protect/api/recognition/v2/merge-group", change)
    app.router.add_post("/proxy/protect/api/recognition/face/assign-group", change)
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


# Crop bytes are "jpeg-<croppedId>"; scores per crop for the suggestion tests.
CROP_SCORES = {
    "u1a": [("Dan Raileanu", 0.7), ("Ionut", 0.2)],
    "u1b": [("Dan Raileanu", 0.6), ("Ionut", 0.3)],
    "u2a": [("Dan Raileanu", 0.5), ("Ionut", 0.45)],  # too close to call
    "c4": [("Ionut", 0.8), ("Dan Raileanu", 0.3)],  # filed under Dan, looks like Ionut
}


def _score_crop(data: bytes) -> list[tuple[str, float]] | None:
    return CROP_SCORES.get(data.decode().removeprefix("jpeg-"), [("Dan Raileanu", 0.9)])


async def test_suggest_unnamed_keeps_confident_matches(protect) -> None:
    client, _ = protect
    await client.login("keystone", "secret")
    suggestions = await suggest_unnamed(client, _score_crop, min_similarity=0.45, min_margin=0.1)
    assert suggestions == [
        {"groupId": "u1", "name": "Dan Raileanu", "score": 0.65, "margin": 0.4, "facesScored": 2, "detections": 3}
    ]


async def test_find_misfiled_flags_faces_matching_someone_else(protect, tmp_path: Path) -> None:
    client, _ = protect
    await client.login("keystone", "secret")
    misfiled = await find_misfiled(client, _score_crop, tmp_path, min_similarity=0.45, min_margin=0.1)
    assert misfiled == [
        {
            "groupId": "g1",
            "filedAs": "Dan Raileanu",
            "croppedId": "c4",
            "objectId": "obj-c4",
            "looksLike": "Ionut",
            "score": 0.8,
            "ownScore": 0.3,
        }
    ]

    (tmp_path / "Dan Raileanu").mkdir()
    (tmp_path / "Dan Raileanu" / "protect-c4.jpg").write_bytes(b"x")
    assert await find_misfiled(client, _score_crop, tmp_path, min_similarity=0.45, min_margin=0.1) == []


async def test_apply_merges_groups_per_person_and_moves_faces(protect) -> None:
    client, state = protect
    await client.login("keystone", "secret")
    report = {
        "unnamed": [
            {"groupId": "u1", "name": "Dan Raileanu"},
            {"groupId": "u3", "name": "Dan Raileanu"},
            {"groupId": "u4", "name": "Someone Not In Protect"},
        ],
        "misfiled": [{"objectId": "obj-c4", "looksLike": "Ionut"}],
    }
    assert await apply_suggestions(client, report) == {"merged": 2, "moved": 1}
    assert state["posts"] == [
        ("merge-group", {"fromGroupIds": ["u1", "u3"], "toGroupId": "g1"}),
        ("assign-group", {"objectIds": ["obj-c4"], "groupId": "g2"}),
    ]
