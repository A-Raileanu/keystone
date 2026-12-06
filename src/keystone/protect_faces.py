"""Read UniFi Protect's face groups: import Known Faces, and suggest names for the rest.

Protect's Integration API has no face endpoints, so this signs in to UniFi OS with a local
user (cookie session) and reads the same private endpoints the Protect web UI uses:

* ``recognition/face/groups?labels=groupType:known`` lists named people (Known Faces).
* ``detection-search?labels=group:<id>&labels=smartDetectType:face`` lists their sightings;
  each face entry in ``metadata.detectedThumbnails`` carries a ``croppedId``.
* ``thumbnails/<croppedId>`` returns that face crop as a JPEG.

The best crops (by Protect's ``qualityScore``) land in ``<gallery_dir>/<Name>/protect-<id>.jpg``,
which the running service picks up on its next gallery refresh.

Suggestions score crops against that gallery: unnamed groups get a likely name, and faces Protect
filed under one person that match another are flagged. Only when asked, they are applied with the
web UI's own calls: ``recognition/v2/merge-group`` folds an unnamed group into the named person and
``recognition/face/assign-group`` moves a single face (by ``objectId``) to the right person.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import aiohttp

LOG = logging.getLogger(__name__)

PROTECT_API = "/proxy/protect/api"
GROUP_PAGE_SIZE = 100
SEARCH_LIMIT = 100
FILE_PREFIX = "protect-"

# Per-person gallery scores for one face crop (best first), or None if the crop has no usable face.
CropScorer = Callable[[bytes], "list[tuple[str, float]] | None"]


def person_dir_name(name: str) -> str | None:
    """Return a safe single-component directory name for a Protect person, or None."""
    cleaned = " ".join(name.replace("/", " ").replace("\\", " ").split()).lstrip(". ")
    return cleaned or None


def _thumbnails(events: Iterable[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    for event in events:
        yield from (event.get("metadata") or {}).get("detectedThumbnails") or []


def best_face_crops(events: Iterable[dict[str, Any]], group_id: str) -> list[str]:
    """Return ``croppedId``s of this person's faces, best Protect quality first, deduplicated."""
    label = f"group:{group_id}"
    scored: dict[str, float] = {}
    for thumb in _thumbnails(events):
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
        self._csrf = ""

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
            self._csrf = response.headers.get("X-CSRF-Token", "")

    async def _post(self, path: str, body: dict[str, Any]) -> None:
        async with self._session.post(
            f"{self._base}{PROTECT_API}{path}",
            json=body,
            headers={"X-CSRF-Token": self._csrf} if self._csrf else None,
            ssl=self._ssl,
            allow_redirects=False,
        ) as response:
            if response.status in (401, 403):
                raise PermissionError("UniFi OS refused the change; the user needs Protect edit rights")
            response.raise_for_status()
            self._csrf = response.headers.get("X-Updated-CSRF-Token", self._csrf)

    async def merge_groups(self, from_group_ids: list[str], to_group_id: str) -> None:
        await self._post("/recognition/v2/merge-group", {"fromGroupIds": from_group_ids, "toGroupId": to_group_id})

    async def move_faces(self, object_ids: list[str], to_group_id: str) -> None:
        await self._post("/recognition/face/assign-group", {"objectIds": object_ids, "groupId": to_group_id})

    async def face_groups(self, labels: str = "") -> list[dict[str, Any]]:
        """All face groups matching ``labels`` (``groupType:known`` for named people)."""
        groups: list[dict[str, Any]] = []
        page = 1
        while True:
            params = {
                "labels": labels,
                "orderBy": "name",
                "orderDirection": "asc",
                "pageSize": str(GROUP_PAGE_SIZE),
                "page": str(page),
            }
            async with await self._get("/recognition/face/groups", params) as response:
                batch = (await response.json()).get("groups") or []
            groups.extend(g for g in batch if g.get("id"))
            if len(batch) < GROUP_PAGE_SIZE:
                return groups
            page += 1

    async def known_people(self) -> list[dict[str, Any]]:
        groups = await self.face_groups("groupType:known")
        return [g for g in groups if (g.get("name") or "").strip()]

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


def rank_people(crop_scores: list[list[tuple[str, float]]]) -> list[tuple[str, float]]:
    """Mean score per person over several crops (a person missing from a crop counts as 0)."""
    totals: dict[str, float] = {}
    for scores in crop_scores:
        for name, score in scores:
            totals[name] = totals.get(name, 0.0) + score
    return sorted(((n, t / len(crop_scores)) for n, t in totals.items()), key=lambda x: -x[1])


async def _score_crops(
    client: ProtectFacesClient, score_crop: CropScorer, cropped_ids: Iterable[str]
) -> list[tuple[str, list[tuple[str, float]]]]:
    scored = []
    for cropped_id in cropped_ids:
        try:
            data = await client.face_crop(cropped_id)
        except aiohttp.ClientError as exc:
            LOG.warning("Skipping face %s (%s)", cropped_id, exc)
            continue
        scores = await asyncio.to_thread(score_crop, data)
        if scores:
            scored.append((cropped_id, scores))
    return scored


async def suggest_unnamed(
    client: ProtectFacesClient,
    score_crop: CropScorer,
    *,
    min_similarity: float,
    min_margin: float,
    per_group: int = 5,
) -> list[dict[str, Any]]:
    """Likely names for Protect's unnamed face groups, most confident first."""
    suggestions = []
    for group in await client.face_groups():
        if (group.get("name") or "").strip():
            continue
        crops = best_face_crops(await client.face_events(group["id"]), group["id"])[:per_group]
        scored = await _score_crops(client, score_crop, crops)
        if not scored:
            continue
        ranked = rank_people([scores for _, scores in scored])
        name, score = ranked[0]
        margin = score - (ranked[1][1] if len(ranked) > 1 else 0.0)
        if score >= min_similarity and margin >= min_margin:
            suggestions.append(
                {
                    "groupId": group["id"],
                    "name": name,
                    "score": round(score, 3),
                    "margin": round(margin, 3),
                    "facesScored": len(scored),
                    "detections": group.get("detectionsCount"),
                }
            )
    return sorted(suggestions, key=lambda s: -s["score"])


async def find_misfiled(
    client: ProtectFacesClient,
    score_crop: CropScorer,
    gallery_dir: Path,
    *,
    min_similarity: float,
    min_margin: float,
    per_person: int = 30,
) -> list[dict[str, Any]]:
    """Faces Protect filed under a named person that clearly match someone else in the gallery.

    Crops already copied into that person's gallery folder are skipped: they would match
    themselves. ``keystone faces list`` reports weak gallery references instead.
    """
    misfiled = []
    for person in await client.known_people():
        folder = person_dir_name(person["name"])
        if folder is None:
            continue
        imported = {p.stem.removeprefix(FILE_PREFIX) for p in (gallery_dir / folder).glob(f"{FILE_PREFIX}*.jpg")}
        events = await client.face_events(person["id"])
        object_ids = {t.get("croppedId"): t.get("objectId") for t in _thumbnails(events)}
        crops = [cid for cid in best_face_crops(events, person["id"]) if cid not in imported][:per_person]
        for cropped_id, scores in await _score_crops(client, score_crop, crops):
            best_name, best_score = scores[0]
            own = next((score for name, score in scores if name == folder), 0.0)
            if best_name != folder and best_score >= min_similarity and best_score - own >= min_margin:
                misfiled.append(
                    {
                        "groupId": person["id"],
                        "filedAs": folder,
                        "croppedId": cropped_id,
                        "objectId": object_ids.get(cropped_id),
                        "looksLike": best_name,
                        "score": round(best_score, 3),
                        "ownScore": round(own, 3),
                    }
                )
    return misfiled


async def apply_suggestions(client: ProtectFacesClient, report: dict[str, list[dict[str, Any]]]) -> dict[str, int]:
    """Merge suggested unnamed groups into their person and move misfiled faces; return counts."""
    person_ids = {person_dir_name(p["name"]): p["id"] for p in await client.known_people()}

    def by_person(items: list[dict[str, Any]], name_key: str, id_key: str) -> dict[str, list[str]]:
        grouped: dict[str, list[str]] = {}
        for item in items:
            target = person_ids.get(item[name_key])
            if target and item.get(id_key):
                grouped.setdefault(target, []).append(item[id_key])
        return grouped

    merges = by_person(report["unnamed"], "name", "groupId")
    moves = by_person(report["misfiled"], "looksLike", "objectId")
    for target, group_ids in merges.items():
        await client.merge_groups(group_ids, target)
    for target, object_ids in moves.items():
        await client.move_faces(object_ids, target)
    return {
        "merged": sum(len(ids) for ids in merges.values()),
        "moved": sum(len(ids) for ids in moves.values()),
    }
