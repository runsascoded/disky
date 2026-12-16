"""Live quota checks (`dt-cloud quota check`): each digest quota that names a live source (`Quota.live`,
`<source>:<key>`) read from that source and compared with the value the config has in force now (`Quota.at`). A drift
means the config is stale: the digest still measures against a quota the provider has since raised or cut. A quota
naming no source is reported as `no source`, never as drift: Hugging Face, for one, serves no quota API (its billing
page renders the limits for a signed-in admin only), so hf's quotas are declared, with their known ends as
`Quota.changes`.

Sources (`SOURCES`, one small interface: `quotas()` → {key: bytes}):
- `coreweave`: a zone's object-storage quota, CoreWeave's own `cwobject_quota_info` metric over its Prometheus API
  (`$COREWEAVE_OBSERVE_URL`, default `https://observe.coreweave.com`), read with `$COREWEAVE_API_TOKEN` (Observability
  Viewer); the key is the zone (`US-EAST-02A`)."""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Protocol

from .digest import DigestConfig, Quota


class SourceError(RuntimeError):
    """A live source couldn't be read (no credentials, an HTTP error, an answer of the wrong shape)."""


class QuotaSource(Protocol):
    def quotas(self) -> dict[str, int]:
        """Every quota the source states now: key → bytes."""
        ...


#: The STANDARD class's active usage-bytes quota per zone, as marin's collector reads it
#: (`scripts/ops/storage/coreweave_usage.py` `QUOTA_QUERY`).
COREWEAVE_QUERY = (
    'max by (quota_zone, storage_class) (cwobject_quota_info{active="true", '
    'measurement_type="MEASUREMENT_TYPE_USAGE_BYTES", storage_class="STANDARD"})'
)
COREWEAVE_URL = "https://observe.coreweave.com"
# CoreWeave's edge refuses urllib's default User-Agent (marin's collector sends a browser's)
_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
Fetch = Callable[[str, Mapping[str, str]], dict]


def _get_json(url: str, headers: Mapping[str, str]) -> dict:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=dict(headers)), timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise SourceError(f"HTTP {e.code}{' (the token needs Observability Viewer)' if e.code in (401, 403) else ''}") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise SourceError(f"unreadable: {e}") from None


@dataclass(frozen=True)
class CoreWeave:
    """CoreWeave's zone quotas (`COREWEAVE_QUERY`): zone → bytes."""

    token: str
    url: str = COREWEAVE_URL
    fetch: Fetch = _get_json

    def quotas(self) -> dict[str, int]:
        q = urllib.parse.urlencode({"query": COREWEAVE_QUERY})
        body = self.fetch(f"{self.url.rstrip('/')}/api/v1/query?{q}", {"Authorization": f"Bearer {self.token}", "User-Agent": _UA})
        if body.get("status") != "success" or not isinstance(result := body.get("data", {}).get("result"), list):
            raise SourceError(f"the query answered status {body.get('status')!r}, no result vector")
        out: dict[str, int] = {}
        for item in result:
            zone = (item.get("metric") or {}).get("quota_zone")
            v = item.get("value")
            if not isinstance(zone, str) or not zone or not (isinstance(v, list) and len(v) == 2):
                raise SourceError(f"a series without a zone or an instant value: {item!r}")
            b = float(v[1])
            if not math.isfinite(b) or b < 0:
                raise SourceError(f"zone {zone}: not a byte count: {v[1]!r}")
            out[zone] = round(b)
        return out


def coreweave(env: Mapping[str, str]) -> CoreWeave:
    if not (token := env.get("COREWEAVE_API_TOKEN")):
        raise SourceError("$COREWEAVE_API_TOKEN is not set")
    return CoreWeave(token, env.get("COREWEAVE_OBSERVE_URL") or COREWEAVE_URL)


#: Each source a quota's ``live`` may name (`digest.QUOTA_SOURCES`), built from the environment.
SOURCES: dict[str, Callable[[Mapping[str, str]], QuotaSource]] = {"coreweave": coreweave}

#: A row's status: `ok` (the source agrees), `drift` (it states another value), `missing` (it states none for the
#: key), `unreadable` (the source couldn't be read), `no source` (the quota names none; never a failure).
FAILING = ("drift", "missing")


@dataclass(frozen=True)
class QuotaRow:
    """One quota: its pool (the bucket's label, or the zone), its name and bytes as in force now, the source's bytes,
    and the next scheduled change (`1 TB private from 2027-02-10`; '' when none)."""

    pool: str
    quota: str
    declared: int
    live: int | None
    source: str | None
    status: str
    detail: str = ""
    next: str = ""


def _pools(cfg: DigestConfig) -> list[tuple[str, Quota]]:
    """Every configured quota once: a zone's (its buckets share it) under the zone's name, each other bucket's under
    its label."""
    out: list[tuple[str, Quota]] = []
    zones: set[str] = set()
    for name, b in cfg.buckets.items():
        if b.zone is not None:
            if b.zone not in zones and b.quota is not None:
                zones.add(b.zone)
                out.append((b.zone, b.quota))
            continue
        out.extend((b.label or name, q) for q in b.quotas)
    return out


def check(cfg: DigestConfig, now: dt.datetime, env: Mapping[str, str] = os.environ,
          sources: Mapping[str, Callable[[Mapping[str, str]], QuotaSource]] = SOURCES) -> list[QuotaRow]:
    """Each configured quota against its live source (each source read once)."""
    read: dict[str, dict[str, int] | SourceError] = {}
    rows = []
    for pool, q in _pools(cfg):
        cur = q.at(now)
        nxt = cur.changes[0] if cur.changes else None
        nxt_s = f"{nxt.name} from {nxt.at:%Y-%m-%d}" if nxt else ""
        base = dict(pool=pool, quota=cur.name, declared=cur.bytes, source=q.live, next=nxt_s)
        if q.live is None:
            rows.append(QuotaRow(**base, live=None, status="no source"))
            continue
        src, _, key = q.live.partition(":")
        if src not in read:
            try:
                read[src] = sources[src](env).quotas()
            except SourceError as e:
                read[src] = e
        got = read[src]
        if isinstance(got, SourceError):
            rows.append(QuotaRow(**base, live=None, status="unreadable", detail=f"{src}: {got}"))
        elif key not in got:
            rows.append(QuotaRow(**base, live=None, status="missing", detail=f"{src} states no quota for {key} (it has {', '.join(sorted(got)) or 'none'})"))
        else:
            rows.append(QuotaRow(**base, live=got[key], status="ok" if got[key] == cur.bytes else "drift"))
    return rows


def exit_code(rows: list[QuotaRow]) -> int:
    """1 on a drift or a missing quota, else 3 when a source was unreadable, else 0 (`no source` included)."""
    if any(r.status in FAILING for r in rows):
        return 1
    return 3 if any(r.status == "unreadable" for r in rows) else 0


def table(rows: list[QuotaRow], cfg: DigestConfig) -> str:
    """The rows as a tab-separated table in the config's unit, a header line first."""
    u = cfg.unit

    def size(b: int | None) -> str:
        return "" if b is None else f"{b / u.bytes:,.1f} {u.name}"
    lines = ["pool\tquota\tdeclared\tlive\tstatus\tnext\tdetail"]
    lines += [f"{r.pool}\t{r.quota}\t{size(r.declared)}\t{size(r.live)}\t{r.status}\t{r.next}\t{r.detail}" for r in rows]
    return "\n".join(lines) + "\n"


def rows_json(rows: list[QuotaRow]) -> str:
    return json.dumps([asdict(r) for r in rows], indent=1) + "\n"
