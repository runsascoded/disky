"""A scan's quota table (`dt-cloud quota snapshot`, the `quotas` scan step; specs/fleet-quotas.md): every pool a digest
config declares, measured at one scan the way the digest measures it, as a small JSON document the site serves at
`/api/quotas` and the fleet (disky.oa.dev) reads beside every other deployment's.

The pools are the config's, not the scan's: a zone's (its buckets share its quota) once, under the zone's name, and each
other bucket's quotas under its label (`quota_check`'s naming), in config order. A pool's ``used`` counts what the digest
counts (`digest_quota._group_used`): a zone's buckets summed, a lone primary bucket over its quota's storage classes,
any other bucket whole; a bucket the scan doesn't have holds 0. Sizes are the scan's exact bytes (`meta.json`), where the
digest's text rounds them. The quota is the one in force at the scan (`Quota.at`), ``next`` its next known change however
far off, and the runway the digest's own (`digest_quota._quota_runway`) over the scans within its look-backs. A config
with no quotas gives no pools, so a deployment without storage quotas says so rather than leaving it to be inferred."""
from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import dataclass
from typing import Any

from . import digest_quota as D
from .digest import DigestConfig, Quota, iso_at, list_scans, read_metas, scan_ts

#: The document's format; the site and the fleet read it (`site/functions/api/quotas.ts`, the fleet's `fleetTypes.ts`).
VERSION = 1
#: Where the documents go under the data store (and the R2 archive, which the site reads under `SERVED_R2`), beside the
#: scans' `snapshots/<subdir>/` (`quotas` is never a scan id): `<scan>.json` per scan, and `latest.json`, the newest's.
PREFIX = "snapshots/quotas"
LATEST = "latest.json"


@dataclass(frozen=True)
class Pool:
    """One configured quota: its stable ``id`` (`zone:<zone>`, `bucket:<name>`, `bucket:<name>:c<classes>` where a
    bucket has several), its ``name`` (the zone, else the bucket's label), the ``buckets`` it counts, and the ``quota``
    as configured (its whole schedule)."""

    id: str
    name: str
    buckets: tuple[str, ...]
    quota: Quota


def pools(cfg: DigestConfig) -> list[Pool]:
    """Every quota ``cfg`` declares, once, in config order (a zone at its first bucket's place)."""
    out: list[tuple[str, str, list[str], Quota]] = []
    zones: dict[str, list[str]] = {}
    for name, b in cfg.buckets.items():
        if b.zone is not None:
            if b.quota is None:
                continue
            if b.zone in zones:
                zones[b.zone].append(name)
                continue
            zones[b.zone] = [name]
            out.append((f"zone:{b.zone}", b.zone, zones[b.zone], b.quota))
            continue
        qs = b.quotas
        for i, q in enumerate(qs):
            pid = f"bucket:{name}"
            if len(qs) > 1:
                pid += f":c{'+'.join(map(str, q.classes))}" if q.classes else f":{i}"
            out.append((pid, b.label or name, [name], q))
    ids = [p[0] for p in out]
    if len(set(ids)) != len(ids):
        raise ValueError(f"digest config: two quotas of one bucket count the same storage classes ({sorted({i for i in ids if ids.count(i) > 1})})")
    return [Pool(pid, name, tuple(members), q) for pid, name, members, q in out]


def _bucket_bytes(m: dict, bucket: str, primary: str | None) -> int:
    """A bucket's bytes in a scan's meta: its `buckets` entry, else, for the primary, the flat total (`primary_totals`:
    single-bucket scans named no buckets); 0 when the scan doesn't have it."""
    bk = m.get("buckets") or {}
    if bucket in bk:
        return int(bk[bucket]["total_bytes"])
    return int(m["total_bytes"]) if bucket == primary else 0


def used_bytes(p: Pool, q: Quota, m: dict, cfg: DigestConfig) -> int:
    """What ``q`` counts of pool ``p`` in a scan's meta ``m``, in bytes, as `digest_quota._group_used` counts it: a
    zone's buckets summed whole, a lone primary bucket over ``q``'s classes (its `class_bytes`), any other bucket
    whole."""
    if len(p.buckets) > 1 or p.buckets[0] != cfg.primary or not q.classes:
        return sum(_bucket_bytes(m, b, cfg.primary) for b in p.buckets)
    bk = m.get("buckets") or {}
    cb = bk[cfg.primary].get("class_bytes") if cfg.primary in bk else m.get("class_bytes")
    if cb is None:
        raise ValueError(f"quota {q.name!r} counts storage classes {list(q.classes)}, but the scan's meta.json has no class_bytes")
    return sum(int(cb.get(str(c), 0)) for c in q.classes)


def look_back_days(cfg: DigestConfig) -> float:
    """How far before a scan its runway reads (`digest_quota._growth`'s reach, `_bursts`' repeat window), plus a day."""
    r = cfg.runway
    return max(r.reach_days, r.repeat_days or 0) + 1


def _quota_json(q: Quota) -> dict[str, Any]:
    return {"bytes": q.bytes, "name": q.name, "short": q.short or D._qlabel(q.bytes)}


def snapshot(cfg: DigestConfig, dated_meta: list[tuple[str, dict]]) -> dict[str, Any]:
    """The quota table at the last of ``dated_meta`` (``(scan id, meta.json)`` in scan order, those before it its runway's
    history)."""
    scan, meta = dated_meta[-1]
    t = scan_ts(scan)
    rows = D.rows_from_meta(dated_meta, cfg.primary, now=t, unit=cfg.unit.bytes)
    day = D._row(scan[:10], rows[-1], None, seen=rows)
    u = cfg.unit
    out = []
    for p in pools(cfg):
        q = p.quota.at(t)
        r = D._quota_runway(list(p.buckets), day, q, cfg)
        nxt = q.changes[0] if q.changes else None
        out.append({
            "id": p.id,
            "name": p.name,
            "icon": q.icon,
            "buckets": list(p.buckets),
            "classes": list(q.classes),
            "used": used_bytes(p, q, meta, cfg),
            "quota": _quota_json(q),
            "next": None if nxt is None else {"at": iso_at(nxt.at), **_quota_json(Quota(nxt.bytes, nxt.name, nxt.short)), "why": nxt.why},
            "growth_per_day": None if r.growth is None else round(r.growth * u.bytes),
            "runway_days": None if math.isinf(r.days) else round(r.days, 1),
            "runway_span": r.span,
        })
    return {"version": VERSION, "scan": scan, "at": iso_at(t), "unit": {"name": u.name, "bytes": u.bytes, "short": u.short}, "pools": out}


def history(root: str, cfg: DigestConfig, scan: str | None = None) -> list[tuple[str, dict]]:
    """``(scan id, meta.json)`` for ``scan`` (default the newest under ``root``) and the scans its runway reads
    (`look_back_days`), in scan order."""
    scans = list_scans(root)
    if not scans:
        raise ValueError(f"{root}: no scans (no <id>/meta.json)")
    scan = scan or scans[-1]
    if scan not in scans:
        raise ValueError(f"{root}: no scan {scan} (the newest is {scans[-1]})")
    since = scan_ts(scan) - dt.timedelta(days=look_back_days(cfg))
    return read_metas(root, [s for s in scans if since <= scan_ts(s) and s <= scan])


def write(doc: dict[str, Any], out: str) -> bool:
    """``doc`` as ``<out>/<scan>.json``, and as ``<out>/latest.json`` unless that names a later scan (a resumed older
    run never hides a newer table). Whether ``latest.json`` moved."""
    from disk_tree import blobfs

    text = json.dumps(doc, indent=1) + "\n"
    out = out.rstrip("/")
    blobfs.write_text(f"{out}/{doc['scan']}.json", text)
    latest = f"{out}/{LATEST}"
    if blobfs.exists(latest) and json.loads(blobfs.read_text(latest)).get("scan", "") > doc["scan"]:
        return False
    blobfs.write_text(latest, text)
    return True


def table(doc: dict[str, Any]) -> str:
    """The pools as a tab-separated table in the document's unit, a header line first."""
    u = doc["unit"]

    def size(b: int | None) -> str:
        return "" if b is None else f"{b / u['bytes']:,.1f} {u['name']}"
    lines = ["pool\tused\tquota\tfree\tgrowth/day\trunway\tnext"]
    for p in doc["pools"]:
        q, n = p["quota"], p["next"]
        runway = "" if p["runway_days"] is None else f"{p['runway_days']:g}d ({p['runway_span']})"
        nxt = "" if n is None else f"{n['name']} from {n['at'][:10]}"
        lines.append(f"{p['name']}\t{size(p['used'])}\t{q['name']}\t{size(q['bytes'] - p['used'])}\t{size(p['growth_per_day'])}\t{runway}\t{nxt}")
    return "\n".join(lines) + "\n"
