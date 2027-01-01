"""`dt-cloud quota check` (`quota_check`): each digest quota against its live source, a stale one flagged, a quota
naming no source (Hugging Face's) listed as such, never as drift."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from disky_cloud import cli
from disky_cloud import digest as E
from disky_cloud import quota_check as Q

TIB = 2**40
NOW = dt.datetime(2026, 12, 5, tzinfo=dt.timezone.utc)
#: cw's shape: a zone's buckets share its quota (one row for the zone), two lone buckets, one of them without a source
CW = {
    "template": "quota", "title": "CoreWeave usage", "site_url": "https://cw.example.org", "primary": "main",
    "buckets": {
        "main": {"label": "e02a", "quota": {"bytes": "910 TiB", "name": "1 PB", "short": "1P", "live": "coreweave:US-EAST-02A"}},
        "hero": {"label": "hero", "zone": "08a", "quota": {"bytes": "100 TiB", "name": "100 TiB", "live": "coreweave:US-EAST-08A",
                                                        "changes": [{"at": "2026-10-16", "bytes": "500 TiB", "name": "500 TiB"}]}},
        "rho": {"label": "rho", "zone": "08a", "quota": {"bytes": "100 TiB", "name": "100 TiB", "live": "coreweave:US-EAST-08A",
                                                      "changes": [{"at": "2026-10-16", "bytes": "500 TiB", "name": "500 TiB"}]}},
        "w04a": {"label": "w04a", "quota": {"bytes": "100 TiB", "name": "100 TiB", "live": "coreweave:US-WEST-04A"}},
        "mystery": {"label": "mystery", "quota": {"bytes": "50 TiB", "name": "50 TiB",
                                                  "changes": [{"at": "2027-02-10", "bytes": "1 TiB", "name": "1 TiB", "why": "a grant ends"}]}},
    },
}


class Fake:
    def __init__(self, quotas: dict[str, int] | None = None, error: str | None = None):
        self.q, self.error, self.reads = quotas, error, 0

    def quotas(self) -> dict[str, int]:
        self.reads += 1
        if self.error:
            raise Q.SourceError(self.error)
        return dict(self.q or {})


def rows(fake: Fake) -> list[Q.QuotaRow]:
    return Q.check(E.config_from_dict(CW), NOW, {}, {"coreweave": lambda env: fake})


def test_check_each_quota_against_its_source():
    # 02a agrees; the 08a zone (one row, its schedule's value now: 500 TiB) drifted to 600; 04a's zone is gone from the
    # source; a quota with no source is listed with its next change, never failing; the source is read once
    fake = Fake({"US-EAST-02A": 910 * TIB, "US-EAST-08A": 600 * TIB, "RNO2A": 100 * TIB})
    got = rows(fake)
    assert got == [
        Q.QuotaRow("e02a", "1 PB", 910 * TIB, 910 * TIB, "coreweave:US-EAST-02A", "ok"),
        Q.QuotaRow("08a", "500 TiB", 500 * TIB, 600 * TIB, "coreweave:US-EAST-08A", "drift"),
        Q.QuotaRow("w04a", "100 TiB", 100 * TIB, None, "coreweave:US-WEST-04A", "missing",
                   "coreweave states no quota for US-WEST-04A (it has RNO2A, US-EAST-02A, US-EAST-08A)"),
        Q.QuotaRow("mystery", "50 TiB", 50 * TIB, None, None, "no source", next="1 TiB from 2027-02-10"),
    ]
    assert (fake.reads, Q.exit_code(got)) == (1, 1)
    # a source that can't be read: its quotas unreadable (exit 3), the sourceless one still listed
    down = rows(Fake(error="HTTP 403 (the token needs Observability Viewer)"))
    assert [(r.pool, r.status, r.detail) for r in down] == [
        ("e02a", "unreadable", "coreweave: HTTP 403 (the token needs Observability Viewer)"),
        ("08a", "unreadable", "coreweave: HTTP 403 (the token needs Observability Viewer)"),
        ("w04a", "unreadable", "coreweave: HTTP 403 (the token needs Observability Viewer)"),
        ("mystery", "no source", ""),
    ]
    assert Q.exit_code(down) == 3
    # all agreeing (or sourceless): 0
    assert Q.exit_code(rows(Fake({"US-EAST-02A": 910 * TIB, "US-EAST-08A": 500 * TIB, "US-WEST-04A": 100 * TIB}))) == 0


def test_coreweave_reads_the_zone_quota_metric():
    calls = []

    def fetch(url: str, headers: dict) -> dict:
        calls.append((url, headers))
        return {"status": "success", "data": {"resultType": "vector", "result": [
            {"metric": {"quota_zone": "US-EAST-02A", "storage_class": "STANDARD"}, "value": [1764900000.0, "1000555581276160"]},
            {"metric": {"quota_zone": "US-EAST-08A", "storage_class": "STANDARD"}, "value": [1764900000.0, "5.49755813888e+14"]},
        ]}}
    cw = Q.CoreWeave("tok", "https://observe.example.org/", fetch)
    assert cw.quotas() == {"US-EAST-02A": 910 * TIB, "US-EAST-08A": 500 * TIB}
    [(url, headers)] = calls
    assert url == "https://observe.example.org/api/v1/query?query=" + Q.urllib.parse.quote_plus(Q.COREWEAVE_QUERY)
    assert headers == {"Authorization": "Bearer tok", "User-Agent": Q._UA}
    bad = Q.CoreWeave("tok", fetch=lambda u, h: {"status": "error"})
    with pytest.raises(Q.SourceError) as e:
        bad.quotas()
    assert str(e.value) == "the query answered status 'error', no result vector"
    with pytest.raises(Q.SourceError) as e:
        Q.coreweave({})
    assert str(e.value) == "$COREWEAVE_API_TOKEN is not set"


def test_live_must_name_a_known_source():
    bad = {**CW, "buckets": {"main": {"quota": {"bytes": "1 TiB", "name": "1 TiB", "live": "huggingface:open-athena"}}}}
    with pytest.raises(ValueError) as e:
        E.config_from_dict(bad)
    assert str(e.value) == ("digest config buckets.main.quota.live: expected `<source>:<key>`, a source one of ('coreweave',); "
                            "got 'huggingface:open-athena'")


def test_cli_table_json_and_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import yaml

    path = tmp_path / "digest.yml"
    path.write_text(yaml.safe_dump(CW))
    fake = Fake({"US-EAST-02A": 910 * TIB, "US-EAST-08A": 500 * TIB, "US-WEST-04A": 100 * TIB})
    monkeypatch.setitem(Q.SOURCES, "coreweave", lambda env: fake)
    r = CliRunner().invoke(cli.main, ["quota", "check", "-C", str(path), "-a", "2026-12-05"])
    assert (r.exit_code, r.stdout.splitlines()) == (0, [
        "pool\tquota\tdeclared\tlive\tstatus\tnext\tdetail",
        "e02a\t1 PB\t910.0 TiB\t910.0 TiB\tok\t\t",
        "08a\t500 TiB\t500.0 TiB\t500.0 TiB\tok\t\t",
        "w04a\t100 TiB\t100.0 TiB\t100.0 TiB\tok\t\t",
        "mystery\t50 TiB\t50.0 TiB\t\tno source\t1 TiB from 2027-02-10\t",
    ])
    # before 08a's raise, the config's 100 TiB is what the source is checked against: a drift, exit 1
    r = CliRunner().invoke(cli.main, ["quota", "check", "-C", str(path), "-a", "2026-10-01", "-j"])
    assert (r.exit_code, [(x["pool"], x["status"]) for x in json.loads(r.stdout)]) == (
        1, [("e02a", "ok"), ("08a", "drift"), ("w04a", "ok"), ("mystery", "no source")])
