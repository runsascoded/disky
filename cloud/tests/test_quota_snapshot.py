"""`dt-cloud quota snapshot` (`quota_snapshot`, specs/fleet-quotas.md): every pool a digest config declares, measured at
one scan as the digest measures it, as the document `/api/quotas` serves and the fleet reads."""
from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from disky_cloud import cli
from disky_cloud import digest as E
from disky_cloud import quota_snapshot as QS

TIB = 2**40
TB = 10**12
#: cw's shape: the primary's own quota, a zone's two buckets sharing one (its schedule's value now), a configured bucket
#: the scans don't have (with a raise to come), and a scanned bucket the config doesn't name (no pool)
CW = {
    "template": "quota", "title": "CoreWeave usage", "site_url": "https://cw.example.org", "primary": "main",
    "buckets": {
        "main": {"label": "e02a", "quota": {"bytes": "910 TiB", "name": "1 PB", "short": "1P"}},
        "hero": {"label": "hero", "zone": "08a", "quota": {"bytes": "100 TiB", "name": "100 TiB",
                                                        "changes": [{"at": "2026-10-16", "bytes": "500 TiB", "name": "500 TiB", "short": "500Ti"}]}},
        "rho": {"label": "rho", "zone": "08a", "quota": {"bytes": "100 TiB", "name": "100 TiB",
                                                      "changes": [{"at": "2026-10-16", "bytes": "500 TiB", "name": "500 TiB", "short": "500Ti"}]}},
        "w04a": {"label": "w04a", "quota": {"bytes": "100 TiB", "name": "100 TiB", "short": "100Ti",
                                            "changes": [{"at": "2027-01-15", "bytes": "200 TiB", "name": "200 TiB", "why": "a raise"}]}},
    },
}
#: hf's shape: one bucket, two class-scoped quotas (public 1, private 5; unbilled git 6 in neither), each a schedule
HF = {
    "template": "quota", "title": "Hugging Face usage", "site_url": "https://hf.example.org", "primary": "org", "units": "TB",
    "buckets": {"org": {"label": "open-athena", "path": "", "quota": [
        {"bytes": "253 TB", "name": "253 TB public", "short": "253T public", "classes": [1], "icon": ":earth_americas:",
         "changes": [{"at": "2026-12-11", "bytes": "283 TB", "name": "283 TB public", "short": "283T public"},
                     {"at": "2027-09-07", "bytes": "38 TB", "name": "38 TB public", "short": "38T public", "why": "the add-on ends",
                      "known": "2026-09-02T14:43Z"}]},
        {"bytes": "5.1 TB", "name": "5.1 TB private", "short": "5.1T private", "classes": [5], "icon": ":lock:",
         "changes": [{"at": "2026-12-10", "bytes": "526 TB", "name": "526 TB private", "short": "526T private"},
                     {"at": "2027-12-10", "bytes": "26 TB", "name": "26 TB private", "short": "26T private", "why": "the contract ends",
                      "known": "2026-12-10"}]},
    ]}},
}


def cw_meta(main: float, hero: float, rho: float, loose: float) -> dict:
    bk = {b: {"total_bytes": round(v * TIB), "total_objects": 1} for b, v in (("main", main), ("hero", hero), ("rho", rho), ("loose", loose))}
    return {"total_bytes": sum(b["total_bytes"] for b in bk.values()), "total_objects": 4, "buckets": bk}


def hf_meta(pub: float, prv: float, git: float) -> dict:
    cb = {"1": round(pub * TB), "5": round(prv * TB), "6": round(git * TB)}
    return {"total_bytes": sum(cb.values()), "total_objects": 9, "class_bytes": cb}


CW_SCANS = [
    ("2026-12-01T1200", cw_meta(600, 100, 50, 3)),  # past every look-back the runway has (`look_back_days`): not read
    ("2026-12-17T1200", cw_meta(700, 200, 90, 3)),
    ("2026-12-18T1200", cw_meta(705, 200, 92, 3)),
    ("2026-12-19T1200", cw_meta(709, 201, 98, 3)),
]
HF_SCANS = [("2026-12-18T0800", hf_meta(96, 470, 1)), ("2026-12-19T0800", hf_meta(97, 477, 1))]


def snapshots(root: Path, scans: list[tuple[str, dict]]) -> str:
    for s, m in scans:
        (root / s).mkdir(parents=True)
        (root / s / "meta.json").write_text(json.dumps(m))
    return str(root)


CW_DOC = {
    "version": 1, "scan": "2026-12-19T1200", "at": "2026-12-19T12:00:00Z", "unit": {"name": "TiB", "bytes": TIB, "short": "Ti"},
    "pools": [
        # 709 TiB, 4.5 TiB/d since 12-17 (faster than the last day's 4): 201 TiB free in 44.7 days
        {"id": "bucket:main", "name": "e02a", "icon": None, "buckets": ["main"], "classes": [], "used": 709 * TIB,
         "quota": {"bytes": 910 * TIB, "name": "1 PB", "short": "1P"}, "next": None,
         "growth_per_day": round(4.5 * TIB), "runway_days": 44.7, "runway_span": "2d"},
        # the zone's buckets summed (201 + 98), the quota its schedule's value since 10-16; 7 TiB/d over the last day
        {"id": "zone:08a", "name": "08a", "icon": None, "buckets": ["hero", "rho"], "classes": [], "used": 299 * TIB,
         "quota": {"bytes": 500 * TIB, "name": "500 TiB", "short": "500Ti"}, "next": None,
         "growth_per_day": 7 * TIB, "runway_days": 28.7, "runway_span": "1d"},
        # in no scan: empty, not filling (no runway), its raise ahead
        {"id": "bucket:w04a", "name": "w04a", "icon": None, "buckets": ["w04a"], "classes": [], "used": 0,
         "quota": {"bytes": 100 * TIB, "name": "100 TiB", "short": "100Ti"},
         "next": {"at": "2027-01-15T00:00:00Z", "bytes": 200 * TIB, "name": "200 TiB", "short": "219.902T", "why": "a raise"},
         "growth_per_day": 0, "runway_days": None, "runway_span": "2d"},
    ],
}


def test_a_zone_its_schedule_and_a_bucket_no_scan_has(tmp_path):
    cfg = E.config_from_dict(CW)
    root = snapshots(tmp_path / "snap", CW_SCANS)
    assert QS.snapshot(cfg, QS.history(root, cfg)) == CW_DOC
    # an earlier scan by id: its own runway, from the scans before it only
    assert [(p["id"], p["used"], p["growth_per_day"], p["runway_span"]) for p in QS.snapshot(cfg, QS.history(root, cfg, "2026-12-18T1200"))["pools"]] == [
        ("bucket:main", 705 * TIB, 5 * TIB, "1d"),
        ("zone:08a", 292 * TIB, 2 * TIB, "1d"),
        ("bucket:w04a", 0, 0, "1d"),
    ]


def test_class_scoped_pools_on_one_bucket(tmp_path):
    cfg = E.config_from_dict(HF)
    root = snapshots(tmp_path / "snap", HF_SCANS)
    assert QS.snapshot(cfg, QS.history(root, cfg)) == {
        "version": 1, "scan": "2026-12-19T0800", "at": "2026-12-19T08:00:00Z", "unit": {"name": "TB", "bytes": TB, "short": "T"},
        "pools": [
            # each over its own classes (git's 1 TB in neither), the value in force since its last change, the next one
            # however far off
            {"id": "bucket:org:c1", "name": "open-athena", "icon": ":earth_americas:", "buckets": ["org"], "classes": [1], "used": 97 * TB,
             "quota": {"bytes": 283 * TB, "name": "283 TB public", "short": "283T public"},
             "next": {"at": "2027-09-07T00:00:00Z", "bytes": 38 * TB, "name": "38 TB public", "short": "38T public", "why": "the add-on ends"},
             "growth_per_day": TB, "runway_days": 186.0, "runway_span": "1d"},
            {"id": "bucket:org:c5", "name": "open-athena", "icon": ":lock:", "buckets": ["org"], "classes": [5], "used": 477 * TB,
             "quota": {"bytes": 526 * TB, "name": "526 TB private", "short": "526T private"},
             "next": {"at": "2027-12-10T00:00:00Z", "bytes": 26 * TB, "name": "26 TB private", "short": "26T private", "why": "the contract ends"},
             "growth_per_day": 7 * TB, "runway_days": 7.0, "runway_span": "1d"},
        ],
    }


def test_a_config_without_quotas_has_no_pools(tmp_path):
    cfg = E.config_from_dict({"template": "quota", "title": "GCS usage", "site_url": "https://gcs.example.org", "primary": "main",
                              "buckets": {"main": {"label": "main"}}})
    root = snapshots(tmp_path / "snap", CW_SCANS[-1:])
    assert QS.snapshot(cfg, QS.history(root, cfg)) == {
        "version": 1, "scan": "2026-12-19T1200", "at": "2026-12-19T12:00:00Z", "unit": {"name": "TiB", "bytes": TIB, "short": "Ti"}, "pools": [],
    }


def test_latest_moves_only_forward(tmp_path):
    out = tmp_path / "out"
    new, old = {"scan": "2026-12-19T1200", "pools": []}, {"scan": "2026-12-18T1200", "pools": []}
    assert (QS.write(new, str(out)), QS.write(old, str(out))) == (True, False)
    assert {p.name: json.loads(p.read_text()) for p in sorted(out.iterdir())} == {
        "2026-12-18T1200.json": old, "2026-12-19T1200.json": new, "latest.json": new,
    }


def test_cli_writes_each_out_and_prints_the_table(tmp_path):
    cfg = tmp_path / "digest.yml"
    cfg.write_text(json.dumps(CW))
    root = snapshots(tmp_path / "snap", CW_SCANS)
    outs = [tmp_path / "a", tmp_path / "b"]
    r = CliRunner().invoke(cli.main, ["quota", "snapshot", "-C", str(cfg), "-r", root, *(a for o in outs for a in ("-o", str(o)))])
    assert r.exit_code == 0, r.output
    assert r.stdout.split("\n") == [
        "pool\tused\tquota\tfree\tgrowth/day\trunway\tnext",
        "e02a\t709.0 TiB\t1 PB\t201.0 TiB\t4.5 TiB\t44.7d (2d)\t",
        "08a\t299.0 TiB\t500 TiB\t201.0 TiB\t7.0 TiB\t28.7d (1d)\t",
        "w04a\t0.0 TiB\t100 TiB\t100.0 TiB\t0.0 TiB\t\t200 TiB from 2027-01-15",
        "",
    ]
    assert [{p.name: json.loads(p.read_text()) for p in sorted(o.iterdir())} for o in outs] == [
        {"2026-12-19T1200.json": CW_DOC, "latest.json": CW_DOC}] * 2
    r = CliRunner().invoke(cli.main, ["quota", "snapshot", "-C", str(cfg), "-r", root, "-s", "2026-12-17T1200", "-j"])
    assert r.exit_code == 0, r.output
    assert [p["used"] for p in json.loads(r.stdout)["pools"]] == [700 * TIB, 290 * TIB, 0]
