"""Entity resolution over already-collected rows. Pure functions, no DB.

Rows are plain mappings shaped like ``osint_entities`` rows plus the evidence
that backs each field::

    {
      "id": "<uuid>", "platform": "instagram", "handle": "some.handle",
      "source_url": "https://www.instagram.com/some.handle/",
      "display_name": "...", "email": "...", "email_verified": True,
      "phone_e164": "+91...", "website": "...", "city": "...",
      "field_confidence": {"email": 85, "display_name": 70},
      "provenance": [{"field_name": "email", "source_url": "...",
                      "confidence": 85, "source_tier": "platform_primary"}],
      "consumer_score": 82, "first_seen_at": "2026-12-01",
    }

Natural keys (exactly the three the task names):

* ``platform_handle`` — platform + lowercased handle, from the row's
  handle fields or from Hop-0 UID extraction on its URL;
* ``canonical_url`` — :func:`collectors.enrich.canonical_url` of its URL;
* ``verified_email_platform`` — lowercased email + platform, only when the
  row marks the email verified (an unverified address shared across
  platforms is a household/shared inbox clue, not an identity proof).

Rows sharing any key cluster (union-find). Merging a cluster keeps, per
field, the highest-confidence value; ties go to the survivor row. Every
losing value is retained in ``conflicts`` with its source, and provenance
from all rows accumulates (deduped by field+url+confidence) — a merge here
never destroys evidence, it only chooses which value the golden row shows.

The survivor is deterministic: highest ``consumer_score``, then most
provenance rows, then earliest ``first_seen_at``, then smallest id. Nothing
here writes; ``worker.jobs``' nightly SQL dedupe remains the writer until
it chooses to consume these merges.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from collectors.enrich import canonical_url, extract_uid

#: Fields the golden row carries, in output order.
MERGE_FIELDS: tuple[str, ...] = (
    "display_name", "name", "company", "email", "phone_e164", "phone",
    "website", "domain", "city", "state", "pin_code", "handle", "platform",
    "source_url", "gstin", "cin",
)

_FIELD_ALIASES: Mapping[str, tuple[str, ...]] = {
    "display_name": ("display_name", "name"),
    "name": ("name", "display_name"),
}


@dataclass(frozen=True, slots=True)
class NaturalKeys:
    platform_handle: str | None = None
    canonical_url: str | None = None
    verified_email_platform: str | None = None

    def present(self) -> dict[str, str]:
        return {k: v for k, v in (("platform_handle", self.platform_handle),
                                  ("canonical_url", self.canonical_url),
                                  ("verified_email_platform", self.verified_email_platform)) if v}


def _row_platform(row: Mapping[str, Any]) -> str:
    return str(row.get("platform") or row.get("source_platform") or "").strip().lower()


def _row_handle(row: Mapping[str, Any]) -> str:
    handle = str(row.get("handle") or "").strip().lstrip("@")
    if handle:
        return handle
    for key in ("source_url", "canonical_url", "profile_url", "url"):
        found = extract_uid(row.get(key), platform_hint=_row_platform(row))
        if found is not None and found.handle:
            return found.handle
    return ""


def natural_keys(row: Mapping[str, Any]) -> NaturalKeys:
    """The three natural keys of one row; ``None`` where the row has no proof."""
    platform = _row_platform(row)
    handle = _row_handle(row)
    platform_handle = f"{platform}:{handle.lower()}" if platform and handle else None
    url = ""
    for key in ("canonical_url", "source_url", "profile_url", "url", "website"):
        if row.get(key):
            url = canonical_url(row[key], platform_hint=platform)
            if url:
                break
    email = str(row.get("email") or "").strip().lower()
    verified = bool(row.get("email_verified") or row.get("verified_email"))
    # Provenance may carry the verification: a row whose email provenance is
    # platform_primary/official_gov is treated as verified evidence.
    if not verified and email:
        for prov in row.get("provenance") or ():
            if isinstance(prov, Mapping) and prov.get("field_name") == "email" \
                    and str(prov.get("source_tier") or "") in ("platform_primary", "official_gov"):
                verified = True
                break
    verified_email_platform = f"{email}|{platform}" if email and verified and platform else None
    if not platform_handle and not url and not verified_email_platform:
        return NaturalKeys()
    return NaturalKeys(platform_handle, url or None, verified_email_platform)


@dataclass(frozen=True, slots=True)
class FieldConflict:
    field: str
    kept_value: Any
    kept_confidence: int
    kept_entity_id: str
    discarded: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "kept": {"value": self.kept_value, "confidence": self.kept_confidence,
                     "entity_id": self.kept_entity_id},
            "discarded": [dict(d) for d in self.discarded],
        }


@dataclass(frozen=True, slots=True)
class MergedEntity:
    entity: dict[str, Any]
    provenance: tuple[dict[str, Any], ...] = ()
    conflicts: tuple[FieldConflict, ...] = ()
    merged_ids: tuple[str, ...] = ()
    keys: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity": dict(self.entity),
            "provenance": [dict(p) for p in self.provenance],
            "conflicts": [c.to_dict() for c in self.conflicts],
            "merged_ids": list(self.merged_ids),
            "keys": dict(self.keys),
        }


def _field_value(row: Mapping[str, Any], field_name: str) -> Any:
    for key in _FIELD_ALIASES.get(field_name, (field_name,)):
        value = row.get(key)
        if value not in (None, ""):
            return value
    return row.get(field_name)


def _field_confidence(row: Mapping[str, Any], field_name: str) -> int:
    conf_map = row.get("field_confidence")
    if isinstance(conf_map, Mapping):
        for key in _FIELD_ALIASES.get(field_name, (field_name,)):
            if conf_map.get(key) is not None:
                try:
                    return max(0, min(100, int(conf_map[key])))
                except (TypeError, ValueError):
                    pass
    best = 0
    for prov in row.get("provenance") or ():
        if isinstance(prov, Mapping) and prov.get("field_name") == field_name:
            try:
                best = max(best, int(prov.get("confidence") or 0))
            except (TypeError, ValueError):
                continue
    if best:
        return best
    try:
        return max(0, min(100, int(row.get("confidence") or 0)))
    except (TypeError, ValueError):
        return 0


def _survivor_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    try:
        score = int(row.get("consumer_score") or 0)
    except (TypeError, ValueError):
        score = 0
    prov_count = len(row.get("provenance") or ())
    first_seen = str(row.get("first_seen_at") or "9999")
    return (-score, -prov_count, first_seen, str(row.get("id") or ""))


def merge_rows(rows: Sequence[Mapping[str, Any]]) -> MergedEntity:
    """Merge one cluster (rows already believed to be one entity)."""
    materialized = [dict(r) for r in rows if r.get("id")]
    if not materialized:
        raise ValueError("merge_rows needs at least one row with an id")
    survivor = min(materialized, key=_survivor_key)
    entity: dict[str, Any] = {"id": str(survivor["id"])}
    conflicts: list[FieldConflict] = []
    for field_name in MERGE_FIELDS:
        candidates: list[tuple[int, bool, str, Any]] = []
        for row in materialized:
            value = _field_value(row, field_name)
            if value in (None, ""):
                continue
            candidates.append((_field_confidence(row, field_name), row is survivor,
                               str(row["id"]), value))
        if not candidates:
            continue
        # Highest confidence wins; the survivor breaks ties; smallest id last.
        candidates.sort(key=lambda c: (-c[0], not c[1], c[2]))
        best_conf, _, best_id, best_value = candidates[0]
        entity[field_name] = best_value
        discarded = [
            {"value": value, "confidence": conf, "entity_id": rid}
            for conf, _is_surv, rid, value in candidates[1:] if value != best_value
        ]
        if discarded:
            conflicts.append(FieldConflict(field_name, best_value, best_conf, best_id, tuple(discarded)))
    # Canonical display_name/name coherence: one present value fills both.
    if not entity.get("display_name") and entity.get("name"):
        entity["display_name"] = entity["name"]
    if not entity.get("name") and entity.get("display_name"):
        entity["name"] = entity["display_name"]
    provenance: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for row in materialized:
        for prov in row.get("provenance") or ():
            if not isinstance(prov, Mapping):
                continue
            marker = (str(prov.get("field_name") or ""), str(prov.get("source_url") or ""),
                      str(prov.get("confidence") or ""), str(row["id"]))
            if marker in seen:
                continue
            seen.add(marker)
            entry = dict(prov)
            entry.setdefault("entity_id", str(row["id"]))
            provenance.append(entry)
    keys: dict[str, str] = {}
    for row in materialized:
        for key, value in natural_keys(row).present().items():
            keys.setdefault(key, value)
    merged_ids = tuple(sorted(str(r["id"]) for r in materialized if str(r["id"]) != str(survivor["id"])))
    return MergedEntity(entity=entity, provenance=tuple(provenance),
                        conflicts=tuple(conflicts), merged_ids=merged_ids, keys=keys)


def cluster_rows(rows: Sequence[Mapping[str, Any]]) -> list[list[dict[str, Any]]]:
    """Union-find clusters over shared natural keys. Order is deterministic."""
    materialized = [dict(r) for r in rows if r.get("id")]
    parent = list(range(len(materialized)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    by_key: dict[tuple[str, str], int] = {}
    for index, row in enumerate(materialized):
        for key, value in natural_keys(row).present().items():
            marker = (key, value)
            if marker in by_key:
                union(by_key[marker], index)
            else:
                by_key[marker] = index
    groups: dict[int, list[dict[str, Any]]] = {}
    for index, row in enumerate(materialized):
        groups.setdefault(find(index), []).append(row)
    clusters = [sorted(g, key=lambda r: str(r["id"])) for g in groups.values()]
    clusters.sort(key=lambda g: str(g[0]["id"]))
    return clusters


def dedupe_rows(rows: Sequence[Mapping[str, Any]]) -> list[MergedEntity]:
    """Cluster + merge. One :class:`MergedEntity` per real-world entity."""
    return [merge_rows(cluster) for cluster in cluster_rows(rows)]
