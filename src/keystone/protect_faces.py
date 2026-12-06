"""Copy named people from UniFi Protect's Known Faces into the local face gallery.

Protect's Integration API has no face endpoints, so this signs in to UniFi OS with a local
user (cookie session) and reads the same private endpoints the Protect web UI uses:

* ``recognition/face/groups?labels=groupType:known`` lists named people (Known Faces).
* ``detection-search?labels=group:<id>&labels=smartDetectType:face`` lists their sightings;
  each face entry in ``metadata.detectedThumbnails`` carries a ``croppedId``.
* ``thumbnails/<croppedId>`` returns that face crop as a JPEG.

The best crops (by Protect's ``qualityScore``) land in ``<gallery_dir>/<Name>/protect-<id>.jpg``,
which the running service picks up on its next gallery refresh.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import aiohttp

LOG = logging.getLogger(__name__)

PROTECT_API = "/proxy/protect/api"
GROUP_PAGE_SIZE = 100
SEARCH_LIMIT = 100
FILE_PREFIX = "protect-"


def person_dir_name(name: str) -> str | None:
    """Return a safe single-component directory name for a Protect person, or None."""
    cleaned = " ".join(name.replace("/", " ").replace("\\", " ").split()).lstrip(". ")
    return cleaned or None


def best_face_crops(events: Iterable[dict[str, Any]], group_id: str) -> list[str]:
    """Return ``croppedId``s of this person's faces, best Protect quality first, deduplicated."""
    label = f"group:{group_id}"
    scored: dict[str, float] = {}
    for event in events:
        for thumb in (event.get("metadata") or {}).get("detectedThumbnails") or []:
            cropped_id = thumb.get("croppedId")
            if thumb.get("type") != "face" or not isinstance(cropped_id, str):
                continue
            group = thumb.get("group") or {}
            if label not in (thumb.get("labels") or []) and group.get("id") != group_id:
                continue
            attributes = thumb.get("attributes") or {}
            score = attributes.get("qualityScore", thumb.get("confidence", 0))
            scored[cropped_id] = max(float(score or 0), scored.get(cropped_id, 0.0))
    return sorted(scored, key=lambda cid: -scored[cid])


class ProtectFacesClient:
    """Minimal UniFi OS session for reading Protect's Known Faces."""

    def __init__(self, session: aiohttp.ClientSession, base_url: str, ssl: Any = None) -> None:
        self._session = session
        self._base = base_url.rstrip("/")
        self._ssl = ssl

    async def _get(self, path: str, params: Any = None) -> aiohttp.ClientResponse:
        response = await self._session.get(
            f"{self._base}{PROTECT_API}{path}", params=params, ssl=self._ssl, allow_redirects=False
        )
        response.raise_for_status()
        return response

    async def login(self, username: str, password: str) -> None:
        async with self._session.post(
            f"{self._base}/api/auth/login",
            json={"username": username, "password": password, "rememberMe": False},
            ssl=self._ssl,
            allow_redirects=False,
        ) as response:
            if response.status in (401, 403):
                raise PermissionError("UniFi OS rejected the username or password")
            response.raise_for_status()

    async def known_people(self) -> list[dict[str, Any]]:
        people: list[dict[str, Any]] = []
        page = 1
        while True:
            params = {
                "labels": "groupType:known",
                "orderBy": "name",
                "orderDirection": "asc",
                "pageSize": str(GROUP_PAGE_SIZE),
                "page": str(page),
            }
            async with await self._get("/recognition/face/groups", params) as response:
                groups = (await response.json()).get("groups") or []
            people.extend(g for g in groups if g.get("id") and (g.get("name") or "").strip())
            if len(groups) < GROUP_PAGE_SIZE:
                return people
            page += 1

    async def face_events(self, group_id: str) -> list[dict[str, Any]]:
        params = [
            ("excludeMotion", "true"),
            ("labels", f"group:{group_id}"),
            ("labels", "smartDetectType:face"),
            ("limit", str(SEARCH_LIMIT)),
            ("orderDirection", "DESC"),
        ]
        async with await self._get("/detection-search", params) as response:
            return (await response.json()).get("events") or []

    async def face_crop(self, cropped_id: str) -> bytes:
        async with await self._get(f"/thumbnails/{cropped_id}") as response:
            return await response.read()


async def import_known_faces(
    client: ProtectFacesClient,
    gallery_dir: Path,
    *,
    per_person: int = 10,
    dry_run: bool = False,
) -> dict[str, dict[str, int]]:
    """Save up to ``per_person`` Protect face crops per named person; return per-person counts."""
    summary: dict[str, dict[str, int]] = {}
    for person in await client.known_people():
        folder = person_dir_name(person["name"])
        if folder is None:
            continue
        person_dir = gallery_dir / folder
        existing = {p.name for p in person_dir.glob(f"{FILE_PREFIX}*.jpg")}
        crops = best_face_crops(await client.face_events(person["id"]), person["id"])
        wanted = [cid for cid in crops if f"{FILE_PREFIX}{cid}.jpg" not in existing]
        wanted = wanted[: max(0, per_person - len(existing))]
        saved = 0
        for cropped_id in wanted:
            if dry_run:
                saved += 1
                continue
            try:
                data = await client.face_crop(cropped_id)
            except aiohttp.ClientError as exc:
                LOG.warning("Skipping face %s for %s (%s)", cropped_id, folder, exc)
                continue
            person_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            target = person_dir / f"{FILE_PREFIX}{cropped_id}.jpg"
            tmp = target.with_name(f".{target.name}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)
            saved += 1
        summary[folder] = {"found": len(crops), "existing": len(existing), "saved": saved}
    return summary
