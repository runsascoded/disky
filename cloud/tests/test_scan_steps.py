"""`dt-cloud scan step`: each step's commands (a fake runner records them), its skip-if-done, its gates, and the
dispatcher's fake / fail / soft semantics."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from disky_cloud import scan_steps as S
from disky_cloud.cli import main
from disky_cloud.scan_profile import ProfileError, parse


def profile(tmp_path: Path, **kw):
    d = {"deployment": "fix", "executor": {"kind": "local"}, "work": str(tmp_path / "nf"), "data": str(tmp_path / "data"),
         "layout": {"layer2": "l2/{scan}/", "snapshots": "sub"},
         "sources": [{"uri": "s3://a", "endpoint": "https://s3.example.org", "procs": 4}, "s3://b"],
         "options": {"list": {"import": True, "bulk_args": ["-a"], "threads": 8},
                     "index": {"webdata": ["python", "web.py", "{web}", "{sources}", "-a", "{date}"], "mem": "16GB", "threads": 2},
                     "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}}}
    d.update(kw)
    return parse(d)


class Runner:
    """A fake `subprocess.run`: records each argv (this interpreter as `<python>`, tmp paths as `<tmp>`), and plays the
    commands' side effects."""

    def __init__(self, tmp: Path, fail: tuple[str, ...] = (), stdout: dict[str, str] | None = None, codes: dict[str, int] | None = None):
        self.tmp, self.fail, self.stdout, self.codes, self.calls, self.envs = tmp, fail, stdout or {}, codes or {}, [], []

    def __call__(self, argv, env, stdout=None, text=True):
        cmd = " ".join(argv).replace(sys.executable, "<python>").replace(str(self.tmp), "<tmp>")
        self.calls.append(cmd)
        self.envs.append(env)
        key = " ".join(argv[:3])
        if argv[:4] == [*S.ENGINE, "import"]:
            scans = Path(env["DISKY_ROOT"]) / "scans"
            scans.mkdir(parents=True)
            (scans / "u1.parquet").write_text(f"l2 of {argv[argv.index('-b') + 1]}")
        if argv[:2] == ["dt-cloud", "index-write"]:
            out = Path(argv[argv.index("-o") + 1])
            out.mkdir(parents=True)
            for n in ("path-index.parquet", "path-index-bysize.parquet", "age-pyramid-1.parquet"):
                (out / n).write_text(n)
        if argv[:3] == ["dt-cloud", "path-index", "-d"] and "-P" not in argv:  # snapshot JSONs only (hf's webdata)
            out = Path(argv[argv.index("-o") + 1])
            out.mkdir(parents=True, exist_ok=True)
            (out / "meta.json").write_text("{}")
        if argv[:2] == ["dt-cloud", "dups"] and key not in self.fail:
            out = Path(argv[argv.index("-o") + 1])
            out.mkdir(parents=True, exist_ok=True)
            for n in ("dups.parquet", "dups.json"):
                (out / n).write_text(n)
        if argv[:2] == ["python", "web.py"]:
            Path(argv[2]).mkdir(parents=True, exist_ok=True)
            (Path(argv[2]) / "meta.json").write_text("{}")
        return subprocess.CompletedProcess(argv, self.codes.get(key, 1 if key in self.fail else 0), self.stdout.get(key, ""), None)


#: A step with R2 credentials runs as a Batch task, the only place `r2_profile` writes the job's registry. Only those
#: tests set it: in `os.environ` it also turns on `log_job_stamp` (once per process), which a stderr assertion would see.
BATCH = {"BATCH_TASK_INDEX": "0"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("SCAN_RUNS_PROFILE", raising=False)
    return {"SNAP_ID": "2026-10-16T1200", "GEN": "G1", "DT_JOB_START": "1", "TMPDIR": str(tmp_path / "t"),
            "HOME": str(tmp_path / "home")}


def ctx(tmp_path, env, runner=None, **kw) -> S.Ctx:
    (tmp_path / "t").mkdir(exist_ok=True)
    c = S.make_ctx(profile(tmp_path, **kw), env)
    c.sh_impl = runner or Runner(tmp_path)
    return c


def test_list_imports_and_skips_when_done(tmp_path, env, monkeypatch):
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 16))
    c = ctx(tmp_path, env)
    S.list_source(c, "s3://a")
    assert c.sh_impl.calls == [
        "<python> -m disky bulk-list -a s3://a -E https://s3.example.org -o <tmp>/t/dt-scan/2026-10-16T1200/listing/a -P 4 -w 8 -x clear",
        "<python> -m disky import -e stream -j 16 -m -s s3 -t 2026-10-16T00:00:00+00:00 -l <tmp>/t/dt-scan/2026-10-16T1200/listing/a/shard-*.parquet -b a",
    ]
    assert (tmp_path / "data/l2/2026-10-16T1200/a.parquet").read_text() == "l2 of a"
    again = ctx(tmp_path, env)
    S.list_source(again, "s3://a")
    assert again.sh_impl.calls == []


def test_index_passes_the_age_floor_to_the_pyramids_writer(tmp_path, env, monkeypatch):
    """`options.index.age_floor` reaches `index-write` (which writes the age pyramids) as `-F`."""
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 16))
    l2 = tmp_path / "data/l2/2026-10-16T1200"
    l2.mkdir(parents=True)
    for b in ("a", "b"):
        (l2 / f"{b}.parquet").write_text(f"l2 of {b}")
    c = ctx(tmp_path, env)
    c.profile.options["index"] = {**c.profile.opts("index"), "age_floor": "64MiB"}
    S.index(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    assert c.sh_impl.calls[-1] == f"dt-cloud index-write -m 16GB -F 64MiB -t 2 -o {w}/index a={w}/l2-in/a.parquet b={w}/l2-in/b.parquet"


def test_index_layer2_webdata_tiers_then_skip(tmp_path, env, monkeypatch):
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 16))
    l2 = tmp_path / "data/l2/2026-10-16T1200"
    l2.mkdir(parents=True)
    for b in ("a", "b"):
        (l2 / f"{b}.parquet").write_text(f"l2 of {b}")
    c = ctx(tmp_path, env)
    S.index(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    assert c.sh_impl.calls == [
        f"python web.py {w}/web a={w}/l2-in/a.parquet b={w}/l2-in/b.parquet -a 2026-10-16",
        f"dt-cloud index-write -m 16GB -t 2 -o {w}/index a={w}/l2-in/a.parquet b={w}/l2-in/b.parquet",
    ]
    assert sorted(p.relative_to(tmp_path / "data").as_posix() for p in (tmp_path / "data").rglob("*") if p.is_file()) == [
        "l2/2026-10-16T1200/a.parquet",
        "l2/2026-10-16T1200/b.parquet",
        "l2/2026-10-16T1200/index/G1/age-pyramid-1.parquet",
        "l2/2026-10-16T1200/index/G1/path-index-bysize.parquet",
        "l2/2026-10-16T1200/index/G1/path-index.parquet",
        "snapshots/sub/2026-10-16T1200/meta.json",
    ]
    again = ctx(tmp_path, env)
    S.index(again, None)
    assert again.sh_impl.calls == [f"python web.py {w}/web a={w}/l2-in/a.parquet b={w}/l2-in/b.parquet -a 2026-10-16"]


def test_index_names_a_lost_input(tmp_path, env):
    c = ctx(tmp_path, env)
    with pytest.raises(S.StepFailed) as e:
        S.index(c, None)
    assert str(e.value) == (f"missing input {tmp_path}/data/l2/2026-10-16T1200/a.parquet (from `list`): a cached task's output "
                            "was lost; rerun the head with -F")


def test_index_imports_listings_when_list_does_not(tmp_path, env, monkeypatch):
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 2))
    for b in ("a", "b"):
        (tmp_path / f"data/lst/2026-10-16T1200/{b}").mkdir(parents=True)
    c = ctx(tmp_path, env, layout={"layer2": "l2/{scan}/", "snapshots": "sub", "listing": "lst/{scan}/"},
            options={"static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}})
    S.index(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    assert c.sh_impl.calls == [
        "<python> -m disky import -e stream -j 2 -m -s s3 -t 2026-10-16T00:00:00+00:00 -l <tmp>/data/lst/2026-10-16T1200/a/shard-*.parquet -b a",
        "<python> -m disky import -e stream -j 2 -m -s s3 -t 2026-10-16T00:00:00+00:00 -l <tmp>/data/lst/2026-10-16T1200/b/shard-*.parquet -b b",
        f"dt-cloud index-write -t 2 -o {w}/index a={w}/l2/a/scans/u1.parquet b={w}/l2/b/scans/u1.parquet",
    ]


def test_serving_steps_gate_on_credentials(tmp_path, env):
    """Without the site's, R2's or Slack's credentials no serving step runs a command; the probe's static lag check needs
    none of them (the static-names profile reads the data bucket)."""
    c = ctx(tmp_path, env)
    for f in (S.publish_r2, S.index_rows, S.index_sync, S.over_time, S.index_gc, S.warm_cache, S.probe, S.digest):
        f(c, None)
    assert c.sh_impl.calls == ["dt-cloud static-names runs lag 2026-10-16T1200"]


def test_serving_steps_commands(tmp_path, env):
    env.update(**BATCH, CLOUDFLARE_API_TOKEN=" tok\n", CLOUDFLARE_ACCOUNT_ID="acct", R2_ENDPOINT="https://r2.example.org",
               R2_BUCKET="r2b", R2_ACCESS_KEY_ID="k", R2_SECRET_ACCESS_KEY="s", SITE_TOKEN="st", SITE_URL="https://site.example.org",
               SLACK_BOT_TOKEN="x", SLACK_CHANNEL="C1")
    c = ctx(tmp_path, env, secrets={"CLOUDFLARE_API_TOKEN": "cf-token"})
    assert env["CLOUDFLARE_API_TOKEN"] == "tok"
    for f in (S.static_names, S.publish_r2, S.index_rows, S.index_sync, S.over_time, S.index_gc, S.warm_cache, S.probe, S.digest):
        f(c, None)
    k = "l2/2026-10-16T1200/index/G1"
    assert c.sh_impl.calls == [
        "dt-cloud static-names runs add -c 2026-10-16T1200",
        "dt-cloud static-names runs lag 2026-10-16T1200",
        "dt-cloud publish-r2 -b <tmp>/data -a 2026-10-16T1200",
        f"dt-cloud index-sync -r -b r2://r2b -d <tmp>/data/{k} -g G1 -k {k} 2026-10-16T1200",
        f"dt-cloud index-sync -p -b r2://r2b -d <tmp>/data/{k} -g G1 -k {k} -M <tmp>/data/snapshots/sub 2026-10-16T1200",
        "dt-cloud index-gc 2026-10-16T1200",
        "dt-cloud over-time-groups -g G1 -o <tmp>/t/dt-scan/2026-10-16T1200/over-time -p r2://r2b",
        "dt-cloud index-gc -R -m 2d -F <tmp>/data -F r2",
        "dt-cloud warm-cache -d 2026-10-16T1200 -r r2://r2b/snapshots/sub",
        "dt-cloud probe -c -u https://site.example.org -o <tmp>/data/probes/sub/ -j",
        "dt-cloud static-names runs lag 2026-10-16T1200",
        "dt-cloud digest -T t -C c.yml -P slack -r <tmp>/data/snapshots/sub",
    ]
    assert (tmp_path / "home/.config/disk-tree/buckets.yml").read_text() == (
        "buckets:\n  - uri: r2://r2b\n    endpoint_url: https://r2.example.org\n    profile: r2\n")
    assert (Path(env["AWS_SHARED_CREDENTIALS_FILE"]).read_text(), env["LAYER2_PREFIX"], env["SCAN_ID"]) == (
        "[r2]\naws_access_key_id = k\naws_secret_access_key = s\n", "l2/{scan}/", "2026-10-16T1200")


R2_ENV = {"R2_ENDPOINT": "https://r2.example.org", "R2_BUCKET": "r2b", "R2_ACCESS_KEY_ID": "k", "R2_SECRET_ACCESS_KEY": "s"}


def test_r2_profile_writes_only_a_job_registry(tmp_path):
    """Off Batch, with no root but `~/.config/disk-tree` (a laptop sourcing `job/r2-env.sh`), it writes nothing; a
    root of its own gets the registry and the key beside it."""
    home = tmp_path / "home"
    env = {**R2_ENV, "HOME": str(home), "TMPDIR": str(tmp_path / "t")}
    refused = (f"r2_profile: not a Batch task ($BATCH_TASK_INDEX, $AWS_BATCH_JOB_ID unset) and no disk-tree root but {home}/.config/disk-tree: "
               "writing buckets.yml there would replace this machine's own registry; set DISKY_ROOT to a scratch dir")
    for e in (dict(env), {**env, "DISKY_ROOT": str(home / ".config/disk-tree")}):
        with pytest.raises(RuntimeError) as err:
            S.r2_profile(e)
        assert str(err.value) == refused
    assert sorted(tmp_path.rglob("*")) == []
    root = tmp_path / "root"
    e = {**env, "DISKY_ROOT": str(root)}
    S.r2_profile(e)
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == [Path("root"), Path("root/buckets.yml"), Path("root/r2-credentials")]
    assert (e["AWS_SHARED_CREDENTIALS_FILE"], e["R2_ARCHIVE"], (root / "buckets.yml").read_text()) == (
        str(root / "r2-credentials"), "r2://r2b", "buckets:\n  - uri: r2://r2b\n    endpoint_url: https://r2.example.org\n    profile: r2\n")


@pytest.mark.parametrize("task", [{"BATCH_TASK_INDEX": "0"}, {"AWS_BATCH_JOB_ID": "j"}], ids=["gcp", "aws"])
def test_r2_profile_on_batch_writes_the_container_registry(tmp_path, task):
    """A Batch task, GCP's or AWS's, owns its container's `~/.config/disk-tree`: the registry goes there, the key in
    `$TMPDIR`."""
    home, tmp = tmp_path / "home", tmp_path / "t"
    tmp.mkdir()
    e = {**R2_ENV, "HOME": str(home), "TMPDIR": str(tmp), **task}
    S.r2_profile(e)
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file()) == [
        Path("home/.config/disk-tree/buckets.yml"), Path("t/r2-credentials")]
    assert (e["AWS_SHARED_CREDENTIALS_FILE"], e["R2_ARCHIVE"]) == (str(tmp / "r2-credentials"), "r2://r2b")


def test_reproc_skips_side_effects(tmp_path, env):
    env.update(REPROC="1", SITE_TOKEN="st", SITE_URL="https://site.example.org", R2_ARCHIVE="r2://x")
    c = ctx(tmp_path, env)
    for f in (S.static_names, S.interval_store, S.warm_cache, S.probe):
        f(c, None)
    assert (c.sh_impl.calls, env["DT_RECORD"]) == ([], "off")


def test_static_names_failure_records_failed_phase_and_the_run_goes_on(tmp_path, env, monkeypatch):
    c = ctx(tmp_path, env, runner=Runner(tmp_path, fail=("dt-cloud static-names runs",)))
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    monkeypatch.setattr(S, "load_profile_env", lambda *a: c.profile)
    monkeypatch.setattr(S, "make_ctx", lambda *a: c)
    assert S.run_step("static-names", None, env) == 0
    assert phases == [("begin", "static-names"), ("end", "static-names", 1, {
        "warn": True, "msg": "static-names runs add failed for 2026-10-16T1200", "note": "overlapped"})]
    assert c.sh_impl.calls == ["dt-cloud static-names runs add -c 2026-10-16T1200", "dt-cloud static-names runs lag 2026-10-16T1200"]


PASSED_OVER = "passed over: the store's append order is past this scan, or its path sort isn't published; no later run appends it"


def test_static_names_not_next_is_passed_over(tmp_path, env, monkeypatch):
    """Exit 3: the append refused the scan (a newer one is already in, or its path sort isn't published), and no later
    run's append takes it. The phase fails with a `passed over:` clause, which /scans never reads as recovered."""
    c = ctx(tmp_path, env, runner=Runner(tmp_path, codes={"dt-cloud static-names runs": 3}))
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    monkeypatch.setattr(S, "load_profile_env", lambda *a: c.profile)
    monkeypatch.setattr(S, "make_ctx", lambda *a: c)
    assert S.run_step("static-names", None, env) == 0
    assert phases == [("begin", "static-names"), ("end", "static-names", 3, {
        "warn": True, "msg": "static-names runs add failed for 2026-10-16T1200", "note": PASSED_OVER})]


def test_static_names_busy_is_not_a_failure(tmp_path, env, monkeypatch):
    """Exit 4: another coordinator holds the store's lease (a catch-up, or an earlier scan's run) and appends this scan."""
    c = ctx(tmp_path, env, runner=Runner(tmp_path, codes={"dt-cloud static-names runs": 4}))
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    monkeypatch.setattr(S, "load_profile_env", lambda *a: c.profile)
    monkeypatch.setattr(S, "make_ctx", lambda *a: c)
    c.run.alert = lambda level, msg: phases.append(("alert", level, msg))
    assert S.run_step("static-names", None, env) == 0
    assert phases == [
        ("begin", "static-names"),
        ("end", "static-names", 0, {"note": f"overlapped, skipped (busy): {BUSY_REASON}"}),
        ("alert", "warn", f"static-names skipped (busy): {BUSY_REASON}"),
    ]
    assert c.sh_impl.calls == ["dt-cloud static-names runs add -c 2026-10-16T1200", "dt-cloud static-names runs lag 2026-10-16T1200"]


class BusyRunner(Runner):
    """`Runner`, whose `prefix` command exits `BUSY` after writing `rec` where `$DT_BUSY_OUT` says (`append_runner.exit_on`)."""

    def __init__(self, tmp: Path, prefix: str, rec: dict):
        super().__init__(tmp, codes={prefix: 4})
        self.prefix, self.rec = prefix, rec

    def __call__(self, argv, env, stdout=None, text=True):
        if " ".join(argv[:3]) == self.prefix:
            Path(env["DT_BUSY_OUT"]).write_text(json.dumps(self.rec) + "\n")
        return super().__call__(argv, env, stdout, text)


COMPACTION_HOLDER = {"lease": "compaction", "holder": "sn-compact-2026-11-25-1800-215800", "since": "2026-11-25T21:58:00+00:00",
                     "gen": "2026-10-15cw.c003", "to": "2026-10-15cw.c004", "region": "us-east1", "project": "proj"}
COMPACTION_REASON = ("compaction 2026-10-15cw.c003 → c004 (job sn-compact-2026-11-25-1800-215800 in us-east1, since 11-25 21:58Z) "
                     "holds the static-names store; search for this scan comes with the first append after it publishes")


@pytest.mark.parametrize("site, link", [
    ("https://site.example.org", "https://site.example.org/scans?job=sn-compact-2026-11-25-1800-215800&region=us-east1"),
    (None, "https://console.cloud.google.com/batch/jobsDetail/regions/us-east1/jobs/sn-compact-2026-11-25-1800-215800/details?project=proj"),
])
def test_static_names_busy_names_and_links_its_holder(tmp_path, env, monkeypatch, site, link):
    """Exit 4 with the holder written (`$DT_BUSY_OUT`): the skip names the compaction, its generations, its job, region and
    start; the alert links the job: its run on /scans by name (the site resolves it), else, without a site, its Batch
    console page. The record's file is the step's own, fresh each run."""
    if site:
        env["SITE_URL"] = site
    c = ctx(tmp_path, env, runner=BusyRunner(tmp_path, "dt-cloud static-names runs", COMPACTION_HOLDER))
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    c.run.alert = lambda level, msg, links=(): phases.append(("alert", level, msg, links))
    monkeypatch.setattr(S, "load_profile_env", lambda *a: c.profile)
    monkeypatch.setattr(S, "make_ctx", lambda *a: c)
    assert S.run_step("static-names", None, env) == 0
    assert phases == [
        ("begin", "static-names"),
        ("end", "static-names", 0, {"note": f"overlapped, skipped (busy): {COMPACTION_REASON}"}),
        ("alert", "warn", f"static-names skipped (busy): {COMPACTION_REASON}", (("compaction job", link),)),
    ]
    assert c.sh_impl.envs[0]["DT_BUSY_OUT"] == str(c.work / "static-names.busy.json")


def test_busy_reason_names_what_the_record_says():
    """`busy_reason`: a start on the scan's own UTC day is a time alone; a coordinator outside Batch (`host:pid`) is named
    bare, without a link; a record without a start or region leaves them out."""
    from datetime import datetime, timezone

    now = datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc)
    same_day = {**COMPACTION_HOLDER, "since": "2026-11-26T01:05:00+00:00"}
    host = {"lease": "coordinator", "holder": "cw-usage-snapshot-group0-0:4211", "since": "2026-11-26T02:10:00+00:00"}
    bare = {"lease": "coordinator", "holder": "cw-sn-catchup-20261126-020000"}
    assert [S.busy_reason(r, "static-names", **S.STATIC_NAMES_AFTER, now=now) for r in (same_day, host, bare)] == [
        "compaction 2026-10-15cw.c003 → c004 (job sn-compact-2026-11-25-1800-215800 in us-east1, since 01:05Z) holds the static-names "
        "store; search for this scan comes with the first append after it publishes",
        "another coordinator (cw-usage-snapshot-group0-0:4211, since 02:10Z) holds the static-names store's lease; search for this "
        "scan comes with its append or the next run",
        "another coordinator (job cw-sn-catchup-20261126-020000) holds the static-names store's lease; search for this scan comes "
        "with its append or the next run",
    ]
    assert [S.busy_links({"SITE_URL": "https://s.test"}, r) for r in (host, bare, None)] == [
        (), (("coordinator job", "https://s.test/scans?job=cw-sn-catchup-20261126-020000"),), ()]
    assert S.busy_links({}, bare) == ()


@pytest.mark.parametrize("episode, alerts", [
    ("start", [("warn", "static name index lags: its newest scan is 2026-10-15T1200, 2 published scans behind "
                        "(2026-10-15T1800 … 2026-10-16T1200, 18.0 h); search refuses them until the catch-up appends them")]),
    ("end", []), (None, []),
])
def test_static_names_alerts_once_when_the_index_starts_lagging(tmp_path, env, monkeypatch, episode, alerts):
    """`runs lag` after the append: a lag episode's start is one warn alert; its end and the runs between say nothing."""
    import json

    lag = {"gen": "g", "scan": "2026-10-16T1200", "newest": "2026-10-15T1200", "behind": ["2026-10-15T1800", "2026-10-16T1200"],
           "s": 18 * 3600, "lagging": episode == "start", "episode": episode}
    c = ctx(tmp_path, env, runner=Runner(tmp_path, stdout={"dt-cloud static-names runs": json.dumps(lag)}))
    posted = []
    c.run.alert = lambda level, msg: posted.append((level, msg))
    S.static_names(c, None)
    assert posted == alerts


def test_the_probe_checks_the_lag_when_the_deployment_skips_static_names(tmp_path, env):
    """A deployment skipping its static-names step (cw since 10-22) still gets the lag alert, from the probe, naming the
    skip."""
    lag = {"gen": "g", "scan": "2026-10-16T1200", "newest": "2026-10-15T1200", "behind": ["2026-10-15T1800", "2026-10-16T1200"],
           "s": 18 * 3600, "lagging": True, "episode": "start"}
    c = ctx(tmp_path, env, runner=Runner(tmp_path, stdout={"dt-cloud static-names runs": json.dumps(lag)}), skip=["static-names"],
            options={"list": {"import": True, "bulk_args": ["-a"], "threads": 8}, "index": {"webdata": ["python", "web.py", "{web}", "{sources}", "-a", "{date}"], "mem": "16GB", "threads": 2},
                     "digest": {"template": "t", "config": "c.yml"}})
    c.env["STATIC_NAMES_PROFILE"] = "sn.json"
    posted = []
    c.run.alert = lambda level, msg: posted.append((level, msg))
    S.probe(c, None)
    assert c.sh_impl.calls == ["dt-cloud static-names runs lag 2026-10-16T1200"]
    assert posted == [("warn", "static name index lags: its newest scan is 2026-10-15T1200, 2 published scans behind (2026-10-15T1800 … "
                               "2026-10-16T1200, 18.0 h) (this deployment skips its static-names step); search refuses them until the "
                               "catch-up appends them")]


def test_the_lag_alert_names_a_recorded_skip_by_its_kind(tmp_path, env):
    """A lag after this run's static-names step was skipped names the skip once, by its kind: the skip's own alert carries
    its reason (cw 2026-11-27: `(static-names skipped: static-names skipped (busy): …)` repeated the whole of it)."""
    import json

    lag = {"gen": "g", "scan": "2026-10-16T1200", "newest": "2026-10-15T1200", "behind": ["2026-10-15T1800", "2026-10-16T1200"],
           "s": 18 * 3600, "lagging": True, "episode": "start"}
    c = ctx(tmp_path, env, runner=Runner(tmp_path, stdout={"dt-cloud static-names runs": json.dumps(lag)}))
    c.env["STATIC_NAMES_PROFILE"] = "sn.json"
    c.run.phases = lambda: [{"phase": "static-names", "status": "done", "seq": 3,
                             "note": "skipped (busy): another coordinator holds the static-names store's lease; search comes later"}]
    posted = []
    c.run.alert = lambda level, msg: posted.append((level, msg))
    S.static_lag(c)
    assert posted == [("warn", "static name index lags: its newest scan is 2026-10-15T1200, 2 published scans behind (2026-10-15T1800 … "
                               "2026-10-16T1200, 18.0 h) (static-names skipped: busy); search refuses them until the catch-up "
                               "appends them")]
    assert [S.skip_kind(s) for s in ("static-names skipped (busy): a: b", "static-names skipped: no profile")] == [
        "static-names skipped: busy", "static-names skipped"]


UNMERGED_ALERT = ("warn",f"static name index: 37 unmerged runs above its base (levels 4 4{' 0' * 35}), more than the binary counter "
                          "leaves: its carries aren't running, and search declines most literals over that many tiers; run "
                          "`dt-cloud static-names runs merge`")


@pytest.mark.parametrize("code, probe, skip, alerts", [
    (5, False, [], [UNMERGED_ALERT]),
    (5, True, [], []),
    (5, True, ["static-names"], [UNMERGED_ALERT]),
    (0, False, [], []),
])
def test_unmerged_runs_alert_on_every_scan(tmp_path, env, code, probe, skip, alerts):
    """`runs lag` exits `UNMERGED` (cw 10-24 → 10-29: `merge: false`, 37 runs, search refusing every scan): a warn alert
    each scan, from the static-names step, or from the probe's call only when the deployment skips that step; the
    record still comes back."""
    lag = {"gen": "g", "scan": "2026-10-16T1200", "newest": "2026-10-16T1200", "behind": [], "s": 0, "lagging": False, "episode": None,
           "runs": 37, "levels": [4, 4, *[0] * 35]}
    c = ctx(tmp_path, env, runner=Runner(tmp_path, stdout={"dt-cloud static-names runs": json.dumps(lag)}, codes={"dt-cloud static-names runs": code}),
            skip=skip, options={"list": {"import": True, "bulk_args": ["-a"], "threads": 8}, "index": {"webdata": ["python", "web.py", "{web}", "{sources}", "-a", "{date}"], "mem": "16GB", "threads": 2},
                                "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}})
    posted = []
    c.run.alert = lambda level, msg: posted.append((level, msg))
    assert (S.static_lag(c, probe=probe), posted, c.failure) == (lag, alerts, None)
    assert c.sh_impl.calls == ["dt-cloud static-names runs lag 2026-10-16T1200"]


def test_a_probe_refused_on_an_indexed_scan_fails(tmp_path, env):
    """Failed requests that are `scan-not-indexed` on scans the index lists (`refused_indexed`, not `lag`): the phase
    fails with the verdict, never `search behind`."""
    env.update(SITE_TOKEN="st", SITE_URL="https://site.example.org")
    line = ("6 passed, 0 skipped, 3 failed (3 scan-not-indexed refused on an indexed scan (over the tiers' row budget? check the "
            "static index's unmerged runs))")
    rec = json.dumps({"results": [], "summary": {"passed": 6, "skipped": 0, "failed": 3, "lag": 0, "refused_indexed": 3, "line": line}})
    c = ctx(tmp_path, env, runner=Runner(tmp_path, stdout={"dt-cloud probe -c": rec}, codes={"dt-cloud probe -c": 1}))
    calls = []
    c.run.phases = lambda: [{"phase": "static-names", "seq": 0, "status": "done", "note": "overlapped"}]
    c.run.begin = lambda name: calls.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: calls.append(("end", name, rc, kw))
    S.probe(c, None)
    assert calls == [("begin", "probe"), ("end", "probe", 1, {"warn": True, "msg": f"serving probe failed for 2026-10-16T1200: {line}", "note": line})]


@pytest.mark.parametrize("merge, argv", [(None, "-c 2026-10-16T1200"), (True, "-c 2026-10-16T1200"), (False, "-c -M 2026-10-16T1200")])
def test_static_names_merge_off_leaves_the_due_carries_to_their_own_schedule(tmp_path, env, merge, argv):
    """`options.static-names.merge: false`: the scan's `runs add` skips the merge stage (`-M`), so a due carry or
    compaction never runs inside a scan's task; unset or true, as before."""
    opts = {"profile": "sn.json", **({} if merge is None else {"merge": merge})}
    c = ctx(tmp_path, env, options={"list": {"import": True, "bulk_args": ["-a"], "threads": 8},
                                     "index": {"webdata": ["python", "web.py", "{web}", "{sources}", "-a", "{date}"], "mem": "16GB", "threads": 2},
                                     "static-names": opts, "digest": {"template": "t", "config": "c.yml"}})
    S.static_names(c, None)
    assert c.sh_impl.calls == [f"dt-cloud static-names runs add {argv}", "dt-cloud static-names runs lag 2026-10-16T1200"]


@pytest.mark.parametrize("deferred, after", [("level 5", ["bash job/cw-static-submit.sh"]), (None, [])])
def test_static_names_compact_cmd_runs_a_deferred_compaction_apart(tmp_path, env, deferred, after):
    """`options.static-names.compact_cmd`: the scan's `runs add` submits the due carries but defers a due compaction (`-D`),
    whose hours-long fold would otherwise run inside the scan's task (cw 10-24: `merge: false` instead left the carries to
    nothing, and search refused every scan by 10-27); the step runs the command only when `runs add` reports one deferred."""
    # one stdout for both `runs add` and `runs lag` (the fake keys on the first three words): each reads its own fields
    out = {"gen": "g", "scan": "2026-10-16T1200", "appended": ["2026-10-16T1200"], "dry_run": False, "compaction": deferred,
           "deferred": deferred, "newest": "2026-10-16T1200", "behind": [], "s": 0, "lagging": False, "episode": None}
    opts = {"profile": "sn.json", "compact_cmd": ["bash", "job/cw-static-submit.sh"]}
    c = ctx(tmp_path, env, runner=Runner(tmp_path, stdout={"dt-cloud static-names runs": json.dumps(out)}),
            options={"list": {"import": True, "bulk_args": ["-a"], "threads": 8},
                     "index": {"webdata": ["python", "web.py", "{web}", "{sources}", "-a", "{date}"], "mem": "16GB", "threads": 2},
                     "static-names": opts, "digest": {"template": "t", "config": "c.yml"}})
    S.static_names(c, None)
    assert c.sh_impl.calls == ["dt-cloud static-names runs add -c -D 2026-10-16T1200", *after, "dt-cloud static-names runs lag 2026-10-16T1200"]
    assert c.failure is None


HANDED_OFF_REASON = ("2 scans pending (2026-10-16T0800 … 2026-10-16T1200), handed to a catch-up coordinator of their own; "
                     "search for this scan comes with its append")


@pytest.mark.parametrize("handoff, codes, after, ended", [
    # a backlog: handed to the command, the phase skipped (done) with the scans pending, and alerted
    (["2026-10-16T0800", "2026-10-16T1200"], {}, ["bash job/cw-static-submit.sh 2026-10-16T1200"],
     [("end", "static-names", 0, {"note": f"overlapped, skipped (handed off): {HANDED_OFF_REASON}"}),
      ("alert", "warn", f"static-names skipped (handed off): {HANDED_OFF_REASON}")]),
    # its submit failed: the phase fails (warn), not a skip
    (["2026-10-16T0800", "2026-10-16T1200"], {"bash job/cw-static-submit.sh 2026-10-16T1200": 1}, ["bash job/cw-static-submit.sh 2026-10-16T1200"],
     [("end", "static-names", 1, {"warn": True, "msg": "static-names catch-up submit failed for 2026-10-16T1200", "note": "overlapped"})]),
    # this scan alone: `runs add` appended it, nothing handed off
    (None, {}, [], [("end", "static-names", 0, {"note": "overlapped"})]),
])
def test_static_names_catchup_cmd_hands_a_backlog_off(tmp_path, env, monkeypatch, handoff, codes, after, ended):
    """`options.static-names.catchup_cmd`: `runs add -H 1` appends nothing when any scan is pending before this one, and
    the step hands the backlog to the command (this scan's id appended), so the scan's task never waits it out (cw 12-28:
    two scans' stages ran the head past its 6 h, killed before its post steps)."""
    out = {"gen": "g", "scan": "2026-10-16T1200", "appended": [] if handoff else ["2026-10-16T1200"], "dry_run": False, "compaction": None,
           "deferred": None, "handoff": handoff, "newest": "2026-10-16T0400", "behind": [], "s": 0, "lagging": False, "episode": None}
    opts = {"profile": "sn.json", "compact_cmd": ["bash", "job/cw-static-submit.sh"], "catchup_cmd": ["bash", "job/cw-static-submit.sh"]}
    c = ctx(tmp_path, env, runner=Runner(tmp_path, stdout={"dt-cloud static-names runs": json.dumps(out)}, codes=codes),
            options={"list": {"import": True, "bulk_args": ["-a"], "threads": 8},
                     "index": {"webdata": ["python", "web.py", "{web}", "{sources}", "-a", "{date}"], "mem": "16GB", "threads": 2},
                     "static-names": opts, "digest": {"template": "t", "config": "c.yml"}})
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    c.run.alert = lambda level, msg, **kw: phases.append(("alert", level, msg))
    monkeypatch.setattr(S, "load_profile_env", lambda *a: c.profile)
    monkeypatch.setattr(S, "make_ctx", lambda *a: c)
    assert S.run_step("static-names", None, env) == 0
    assert c.sh_impl.calls == ["dt-cloud static-names runs add -c -D -H 1 2026-10-16T1200", *after, "dt-cloud static-names runs lag 2026-10-16T1200"]
    assert phases == [("begin", "static-names"), *ended]


def test_static_names_catchup_cmd_is_the_staged_paths():
    """`catchup_cmd` hands a backlog to a coordinator of the staged path's (`runs add`): not with `gen`."""
    from disky_cloud.scan_profile import ProfileError

    d = hf_profile()
    with pytest.raises(ProfileError) as e:
        parse({"deployment": "fix", "executor": {"kind": "local"}, "work": "/w", "data": "/d",
               **d, "options": {**d["options"], "static-names": {"gen": "g", "catchup_cmd": ["bash", "c.sh"]}}})
    assert str(e.value) == "profile: options.static-names.catchup_cmd: not with gen (the one-machine path)"


BUSY_REASON = ("another coordinator or a compaction holds the static-names store's lease; search for this scan comes "
               "with its append or the next run")


def probe_ctx(tmp_path, env, stored, code=0, summary="3 passed, 0 skipped, 0 failed"):
    """A probe step whose run's record holds the phases `stored` (`(phase, note)`), its probe exiting `code` with
    `summary` as the record's verdict line."""
    env.update(SITE_TOKEN="st", SITE_URL="https://site.example.org")
    rec = json.dumps({"results": [], "summary": {"line": summary}})
    c = ctx(tmp_path, env, runner=Runner(tmp_path, stdout={"dt-cloud probe -c": rec}, codes={"dt-cloud probe -c": code}))
    calls = []
    c.run.phases = lambda: [{"phase": p, "seq": i, "status": "done", "note": n} for i, (p, n) in enumerate(stored)]
    c.run.begin = lambda name: calls.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: calls.append(("end", name, rc, kw))
    return c, calls


def test_probe_skip_reason_comes_from_the_record(tmp_path, env):
    """The run's own static-names phase record says it was skipped: the probe gets that reason (`-i`), so the scan's
    `scan-not-indexed` refusals count as skipped; the phase's note is the verdict, skips named; the phase is not failed."""
    skip = f"skipped (busy): {BUSY_REASON}"
    verdict = f"2 passed, 2 skipped (static-names {skip}), 0 failed"
    c, calls = probe_ctx(tmp_path, env, [("list", None), ("static-names", f"overlapped, {skip}")], summary=verdict)
    S.probe(c, None)
    assert c.sh_impl.calls == [
        f"dt-cloud probe -c -u https://site.example.org -o <tmp>/data/probes/sub/ -j -i static-names {skip}",
        "dt-cloud static-names runs lag 2026-10-16T1200",
    ]
    assert calls == [("begin", "probe"), ("end", "probe", 0, {"note": verdict})]


def test_probe_without_a_recorded_skip_fails_on_a_refusal(tmp_path, env):
    """static-names ran (its `overlapped` lane note is no skip): no `-i`, so a `scan-not-indexed` refusal fails the
    probe, and the phase fails with the verdict."""
    verdict = "2 passed, 0 skipped, 2 failed"
    c, calls = probe_ctx(tmp_path, env, [("static-names", "overlapped")], code=1, summary=verdict)
    S.probe(c, None)
    assert c.sh_impl.calls == ["dt-cloud probe -c -u https://site.example.org -o <tmp>/data/probes/sub/ -j", "dt-cloud static-names runs lag 2026-10-16T1200"]
    assert calls == [("begin", "probe"), ("end", "probe", 1, {
        "warn": True, "msg": f"serving probe failed for 2026-10-16T1200: {verdict}", "note": verdict})]


def test_a_probe_failing_only_on_the_index_lag_is_search_behind_not_a_failure(tmp_path, env):
    """Every failed request was the search's `scan-not-indexed` refusal: the phase ends done (no warn), its note
    `search behind: …` in plain words from `runs lag`; the lag's own alert is `static_lag`'s, once."""
    lag = {"gen": "g", "scan": "2026-10-16T1200", "newest": "2026-10-15T1200", "behind": ["2026-10-15T1800", "2026-10-16T1200"],
           "s": 18 * 3600, "lagging": True, "episode": "continue"}
    env.update(SITE_TOKEN="st", SITE_URL="https://site.example.org")
    rec = json.dumps({"results": [], "summary": {"passed": 6, "skipped": 0, "failed": 3, "lag": 3, "line": "6 passed, 0 skipped, 3 failed (3 scan-not-indexed: …)"}})
    c = ctx(tmp_path, env, runner=Runner(tmp_path, stdout={"dt-cloud probe -c": rec, "dt-cloud static-names runs": json.dumps(lag)},
                                         codes={"dt-cloud probe -c": 1}),
            options={"list": {"import": True, "bulk_args": ["-a"], "threads": 8}, "digest": {"template": "t", "config": "c.yml"},
                     "index": {"webdata": ["python", "web.py", "{web}", "{sources}", "-a", "{date}"], "mem": "16GB", "threads": 2},
                     "static-names": {"profile": "sn.json"}})
    calls = []
    c.run.phases = lambda: [{"phase": "static-names", "seq": 0, "status": "done", "note": "overlapped"}]
    c.run.begin = lambda name: calls.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: calls.append(("end", name, rc, kw))
    S.probe(c, None)
    assert c.sh_impl.calls == ["dt-cloud probe -c -u https://site.example.org -o <tmp>/data/probes/sub/ -j", "dt-cloud static-names runs lag 2026-10-16T1200"]
    assert calls == [("begin", "probe"), ("end", "probe", 0, {"note": "search behind: the static name index covers scans through 2026-10-15T1200, "
                                                                     "2 published scans behind (18.0 h); 3 of 9 probe requests refused as not indexed yet"})]


def test_interval_store_without_a_generation(tmp_path, env):
    env["R2_ARCHIVE"] = "r2://x"
    c = ctx(tmp_path, env, runner=Runner(tmp_path, stdout={"dt-cloud interval-store current": "\n"}))
    S.interval_store(c, None)
    assert c.sh_impl.calls == ["dt-cloud interval-store current -o r2://x"]


class FakeS3:
    def __init__(self, buckets: dict[str, int | Exception]):
        self.buckets = buckets

    def list_buckets(self):
        return {"Buckets": [{"Name": n} for n in self.buckets]}

    def list_objects_v2(self, Bucket, MaxKeys):
        v = self.buckets[Bucket]
        if isinstance(v, Exception):
            raise v
        return {"KeyCount": v}


def test_unscanned():
    s3 = FakeS3({"scanned": 5, "empty": 0, "new": 3, "denied": PermissionError("no")})
    assert S.unscanned(s3, {"scanned"}) == S.BucketDiscovery(["new"], ["ListObjectsV2 denied: PermissionError: no"])


def test_run_step_fake_fail_unknown(tmp_path, monkeypatch):
    marks = tmp_path / "marks"
    env = {S.FAKE_ENV: str(marks), S.FAIL_ENV: "index"}
    assert [S.run_step("list", "s3://a", env), S.run_step("post-it", None, env), S.run_step("index", None, env),
            S.run_step("list", None, env), S.run_step("index-sync", None, env)] == [0, 2, 1, 2, 0]
    assert marks.read_text().split("\n") == ["list s3://a", "index-sync", ""]


def test_soft_step_failure_is_a_warning(tmp_path, env, monkeypatch):
    p = tmp_path / "p.yml"
    p.write_text(f"deployment: fix\nexecutor: {{kind: local}}\nwork: {tmp_path}/nf\ndata: {tmp_path}/data\n"
                 "layout: {layer2: 'l2/{scan}/', snapshots: ''}\nsources: [s3://a]\nskip: [static-names, digest]\n"
                 "options: {list: {import: true}}\n")

    def boom(c, a):
        raise RuntimeError("D1 down")

    monkeypatch.setitem(S.STEPS, "index-sync", S.Step("index-sync", boom, soft=True))
    monkeypatch.setitem(S.STEPS, "index", S.Step("index", boom))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    (tmp_path / "t").mkdir()
    soft = CliRunner().invoke(main, ["scan", "step", "-p", str(p), "index-sync"])
    assert (soft.exit_code, soft.stderr.rstrip().split("\n")) == (0, [
        "scan step index-sync: RuntimeError: D1 down",
        "WARN: index-sync failed (exit 1); soft step, the scan goes on",
    ])
    hard = CliRunner().invoke(main, ["scan", "step", "-p", str(p), "index"])
    assert (hard.exit_code, type(hard.exception)) == (1, RuntimeError)


def test_identity_is_required(tmp_path):
    p = profile(tmp_path)
    with pytest.raises(S.StepFailed) as e:
        S.make_ctx(p, {"SNAP_ID": "2026-10-16"})
    assert str(e.value) == "the scan's identity is stamped by the head: $GEN, $DT_JOB_START unset"


def gcs_ctx(tmp_path, env, monkeypatch, **opts):
    """A gcs-shaped profile: `gs://` sources listed into the data bucket (FUSE-mounted at `<tmp>/mnt`), indexed by
    `path-index`."""
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 32))
    (tmp_path / "t").mkdir(exist_ok=True)
    p = parse({"deployment": "fix", "executor": {"kind": "google-batch", "project": "p", "region": "r", "image": "i"},
               "work": "gs://dvx/nf", "data": "gs://dvx",
               "layout": {"layer2": "listing/{scan}/", "snapshots": "", "listing": "listing/{scan}/"},
               "sources": ["gcs://east", "gcs://eu"], "steps": ["access-ingest", "healthcheck"],
               "options": {"list": {"weights": True, "threads": 10},
                           "index": {"mode": "path-index", "attribution": ["attr/a.parquet"], "access": "access/agg/*/*.parquet",
                                     "args": ["-u", "bysize"], "lifecycle": True, "rules": True},
                           "static-names": {"profile": "sn.json"},
                           "digest": {"template": "cost", "config": "d.yml", "platforms": ["slack", "discord"]}, **opts}})
    c = S.make_ctx(p, {**env, "DT_DATA_MOUNT": str(tmp_path / "mnt")})
    c.sh_impl = Runner(tmp_path)
    return c


def test_list_weights_from_the_newest_earlier_listing(tmp_path, env, monkeypatch):
    root = tmp_path / "mnt/dvx/listing"
    for scan, done in (("2026-10-15T0701", True), ("2026-10-16T0701", True), ("2026-10-16T0900", False), ("2026-10-17T0701", True)):
        (root / scan / "east").mkdir(parents=True)
        if done:
            (root / scan / "east/_SUCCESS.json").write_text("{}")
    c = gcs_ctx(tmp_path, env, monkeypatch)
    S.list_source(c, "gcs://east")
    S.list_source(c, "gcs://eu")
    assert c.sh_impl.calls == [
        "<python> -m disky bulk-list gcs://east -o gs://dvx/listing/2026-10-16T1200/east -P 32 -w 10 -x clear "
        "-W <tmp>/mnt/dvx/listing/2026-10-16T0701/east/*.parquet",
        "<python> -m disky bulk-list gcs://eu -o gs://dvx/listing/2026-10-16T1200/eu -P 32 -w 10 -x clear",
    ]


def test_path_index_stages_aggregates_uploads_and_publishes(tmp_path, env, monkeypatch):
    mnt = tmp_path / "mnt/dvx"
    for b in ("east", "eu"):
        (mnt / f"listing/2026-10-16T1200/{b}").mkdir(parents=True)
        (mnt / f"listing/2026-10-16T1200/{b}/_SUCCESS.json").write_text("{}")
    (mnt / "access/agg/2026-10-15").mkdir(parents=True)
    (mnt / "access/agg/2026-10-15/x.parquet").write_text("")
    uploads = []

    def upload(files, dest):
        uploads.append(([f.name for f in files], dest))
        d = mnt / dest.removeprefix("gs://dvx/")
        d.mkdir(parents=True, exist_ok=True)
        for f in files:
            (d / f.name).write_text(f.read_text())

    monkeypatch.setattr(S, "upload", upload)
    c = gcs_ctx(tmp_path, env, monkeypatch)
    runner = c.sh_impl

    def run(argv, env, stdout=None, text=True):
        r = runner(argv, env, stdout, text)
        if argv[:2] == ["dt-cloud", "path-index"]:
            assert env["DUCKDB_TMP"] == f"{tmp_path}/t/dt-scan/2026-10-16T1200/stage/.duckdb-tmp"
            pi = Path(argv[argv.index("-P") + 1]).parent
            for n in ("path-index.parquet", "path-index-bysize.parquet", "path-index-bysize-by-user.parquet"):
                (pi / n).write_text(n)
            out = Path(argv[argv.index("-o") + 1])
            out.mkdir(parents=True)
            (out / "meta.json").write_text("{}")
        if argv[:3] == ["dt-cloud", "rules", "-o"]:
            Path(argv[3]).write_text("{}")
        return r

    c.sh_impl, calls = run, runner.calls
    S.index(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    st = f"{w}/stage/dvx"
    assert calls == [
        f"dt-cloud stage -o {w}/stage /gcs/dvx/listing/2026-10-16T1200/east/*.parquet /gcs/dvx/listing/2026-10-16T1200/eu/*.parquet "
        "/gcs/dvx/listing/2026-10-16T1200/east/_SUCCESS.json /gcs/dvx/listing/2026-10-16T1200/eu/_SUCCESS.json "
        "/gcs/dvx/attr/a.parquet /gcs/dvx/access/agg/*/*.parquet",
        f"dt-cloud path-index -d 2026-10-16T1200 -l {st}/listing/2026-10-16T1200/east/*.parquet -l {st}/listing/2026-10-16T1200/eu/*.parquet "
        f"-a {st}/attr/a.parquet -x {st}/access/agg/*/*.parquet -o {w}/snap -c <tmp>/mnt/dvx/listing/2026-10-16T1200/dir-cache "
        f"-P {w}/path-index/path-index.parquet -u bysize",
        "dt-cloud lifecycle pull -k -b gs://east -b gs://eu -o <tmp>/mnt/dvx/snapshots/2026-10-16T1200/lifecycle.json",
        f"dt-cloud rules -o {w}/rules.json",
    ]
    assert uploads == [(["path-index-bysize-by-user.parquet", "path-index-bysize.parquet", "path-index.parquet"],
                        "gs://dvx/listing/2026-10-16T1200/index/G1")]
    assert sorted(p.relative_to(mnt).as_posix() for p in (mnt / "snapshots").rglob("*") if p.is_file()) == [
        "snapshots/2026-10-16T1200/meta.json",
        "snapshots/rules.json",
    ]
    calls.clear()
    S.index(c, None)
    assert calls == []


def test_gcs_extra_steps(tmp_path, env, monkeypatch):
    c = gcs_ctx(tmp_path, env, monkeypatch, **{"access-ingest": {"args": ["-j", "8"]}, "index-sync": {"retain": 30}})
    c.env.update(SITE_TOKEN="t", SITE_URL="https://site.example.org", SLACK_BOT_TOKEN="s", SLACK_CHANNEL="C1",
                 CLOUDFLARE_API_TOKEN="cf", CLOUDFLARE_ACCOUNT_ID="acct")
    S.access_ingest(c, None)
    S.index_sync(c, None)
    S.healthcheck(c, None)
    S.digest(c, None)
    k = "listing/2026-10-16T1200/index/G1"
    assert c.sh_impl.calls == [
        "dt-cloud access ingest -j 8",
        f"dt-cloud index-sync -p -d <tmp>/mnt/dvx/{k} -g G1 -k {k} -M <tmp>/mnt/dvx/snapshots 2026-10-16T1200",
        "dt-cloud index-gc -r 30 2026-10-16T1200",
        "dt-cloud healthcheck -d 2026-10-16T1200",
        "dt-cloud digest -T cost -C d.yml -P slack -r gs://dvx/snapshots",
    ]


def test_index_sync_without_d1_rows(tmp_path, env, monkeypatch):
    """`index-sync.d1_rows: false`: both halves pass `-R` (the cold footer files and the pointers, no row group in D1);
    retention's `index-gc` is unchanged (it retires the rows earlier scans hold)."""
    c = gcs_ctx(tmp_path, env, monkeypatch, **{"index-sync": {"retain": 30, "d1_rows": False}})
    c.env.update(CLOUDFLARE_API_TOKEN="cf", CLOUDFLARE_ACCOUNT_ID="acct")
    S.index_rows(c, None)
    S.index_sync(c, None)
    k = "listing/2026-10-16T1200/index/G1"
    assert c.sh_impl.calls == [
        f"dt-cloud index-sync -r -d <tmp>/mnt/dvx/{k} -g G1 -k {k} -R 2026-10-16T1200",
        f"dt-cloud index-sync -p -d <tmp>/mnt/dvx/{k} -g G1 -k {k} -R -M <tmp>/mnt/dvx/snapshots 2026-10-16T1200",
        "dt-cloud index-gc -r 30 2026-10-16T1200",
    ]
    assert S._sync_check(c.profile) == []


def test_d1_rows_off_is_for_the_primary(tmp_path, env, monkeypatch):
    p = gcs_ctx(tmp_path, env, monkeypatch, **{"index-sync": {"d1_rows": False}}).profile
    assert S._sync_check(replace(p, store="meta")) == [
        "store meta: options.index-sync.d1_rows: false is for the primary store (a secondary store never reads the "
        "interval store: every read of it would plan from cold footers)",
    ]
    on = gcs_ctx(tmp_path, env, monkeypatch, **{"index-sync": {"d1_rows": True}}).profile
    assert S._sync_check(replace(on, store="meta")) == []


def test_publish_r2_barrier(tmp_path, env, monkeypatch):
    opts = {"publish-r2": {"args": ["-S"], "require": ["{snapshots}/{scan}/meta.json", "{index}/attr.tsv"],
                           "keys": ["snapshots/rules.json"], "barrier": True}}
    c = gcs_ctx(tmp_path, env, monkeypatch, **opts)
    c.env.update(R2_ENDPOINT="https://r2.example.org", R2_BUCKET="idx")
    S.publish_r2(c, None)
    assert c.sh_impl.calls == [
        "dt-cloud publish-r2 -S -a -R snapshots/2026-10-16T1200/meta.json -R listing/2026-10-16T1200/index/G1/attr.tsv 2026-10-16T1200",
        "dt-cloud publish-r2 -a -p snapshots/rules.json -R snapshots/rules.json 2026-10-16T1200",
    ]
    failing = gcs_ctx(tmp_path, env, monkeypatch, **opts)
    failing.env.update(R2_ENDPOINT="https://r2.example.org", R2_BUCKET="idx")
    failing.sh_impl = Runner(tmp_path, fail=("dt-cloud publish-r2 -S",))
    with pytest.raises(S.StepFailed) as e:
        S.publish_r2(failing, None)
    assert (e.value.hard, failing.sh_impl.calls) == (True, [
        "dt-cloud publish-r2 -S -a -R snapshots/2026-10-16T1200/meta.json -R listing/2026-10-16T1200/index/G1/attr.tsv 2026-10-16T1200",
    ])


def test_a_hard_failure_fails_a_soft_step(tmp_path, monkeypatch):
    def boom(ctx, arg):
        raise S.StepFailed(3, "barrier", hard=True)

    monkeypatch.setitem(S.STEPS, "boom", S.Step("boom", boom, soft=True))
    monkeypatch.setattr(S, "load_profile_env", lambda env, path=None: profile(tmp_path))
    (tmp_path / "t").mkdir()
    env = {"SNAP_ID": "2026-10-16T1200", "GEN": "G1", "DT_JOB_START": "1", "TMPDIR": str(tmp_path / "t"), "HOME": str(tmp_path / "home")}
    assert S.run_step("boom", None, env) == 3


def test_soft_steps_declare_what_a_failure_leaves_and_hard_steps_nothing():
    """A soft step's failure leaves the run succeeded, so /scans has to say what's short: every soft step says it
    (`leaves`), and only a soft step can (a hard step's failure fails the run)."""
    assert [n for n, s in S.STEPS.items() if s.soft and not s.leaves] == []
    assert [n for n, s in S.STEPS.items() if not s.soft and (s.leaves or s.side or s.converges or s.checks)] == []


def test_step_refuses_a_soft_step_without_leaves_and_failure_fields_on_a_hard_one(monkeypatch):
    monkeypatch.setattr(S, "STEPS", {})

    def declare(**kw):
        with pytest.raises(ValueError) as e:
            S.step("x", **kw)(lambda ctx, arg: None)
        return str(e.value)

    hard = "step x: `leaves` / `side` / `converges` / `checks` describe a soft step's failure (a hard step's fails the run)"
    assert [declare(soft=True), declare(leaves="nothing"), declare(side=True), declare(converges=True), declare(checks=True),
            declare(soft=True, side=True), declare(soft=True, leaves="nothing", checks=True, converges=True)] == [
        "step x: a soft step says what its failure leaves short (`leaves`)",
        hard,
        hard,
        hard,
        hard,
        "step x: a soft step says what its failure leaves short (`leaves`)",
        "step x: a check does no work for a later run to do (`checks` with `converges`)",
    ]
    assert S.STEPS == {}


def test_failure_table_rows():
    """The kinds /scans tells apart: a side step nothing redoes, a side step a later run converges, a serving step (the
    scan is short until a later run appends it), and a check (nothing redoes it; a later run's passes or doesn't)."""
    table = S.failure_table()
    assert list(table) == [*(n for n, s in S.STEPS.items() if s.soft), "lifecycle", "rules"]
    assert {k: table[k] for k in ("warm-cache", "digest", "interval-store", "probe")} == {
        "warm-cache": {"leaves": "cache not pre-warmed: this scan's first views load cold", "side": True, "converges": False, "checks": False},
        "digest": {"leaves": "usage digest not posted", "side": True, "converges": True, "checks": False},
        "interval-store": {"leaves": "the interval store doesn't hold this scan", "side": False, "converges": True, "checks": False},
        "probe": {"leaves": "the serving probe failed: some of this scan's views may not load", "side": False, "converges": False, "checks": True},
    }


def test_soft_steps_classification():
    """Every soft step's failure class, in registry order: `side` (the scan's data and serving are whole without it),
    `converges` (a later run's same step does this run's work too), `checks` (a check: nothing redoes it)."""
    assert {n: " ".join(k for k in ("side", "converges", "checks") if f[k]) for n, f in S.failure_table().items()} == {
        "bucket-check": "side",
        "access-ingest": "converges",
        "access-r2": "converges",
        "access-r2-receipt": "side converges",
        "static-names": "converges",
        "publish-r2": "",
        "interval-store": "converges",
        "index-rows": "",
        "index-sync": "",
        "over-time": "side converges",
        "index-gc": "side converges",
        "dups": "side",
        "wandb-attr": "side converges",
        "age-store": "converges",
        "retire": "side converges",
        "store-gc": "side converges",
        "non-live": "side",
        "healthcheck": "checks",
        "warm-cache": "side",
        "probe": "checks",
        "staged-card": "side converges",
        "digest": "side converges",
        "cf-usage": "side converges",
        "gcp-cost": "side",
        "soft-delete": "side",
        "quota-check": "side checks",
        "quotas": "side",
        "access-requesters": "side",
        "access-jobs": "side converges",
        "egress": "side converges",
        "vm-pack": "side converges",
        "run-cost": "side",
        "lifecycle": "side",
        "rules": "side",
    }


def test_receipt_step_uses_a_durable_checkpoint_and_separate_writer_binding(tmp_path, env):
    from disky.env import name as env_name

    env.update(R2_ENDPOINT='https://index.example.org')
    opts = {**NL_OPTS, 'access-r2': {'state': 'r2://archive/state.json'},
            'access-r2-receipt': {'checkpoint': 'gs://data/closed.parquet', 'publish': 'r2://receipts/r2-read.json',
                                  'endpoint': 'https://receipts.example.org',
                                  'secrets': {'RECEIPT_ACCESS_KEY_ID': 'receipt-writer'}}}
    c = ctx(tmp_path, env, steps=['access-r2-receipt'], secrets={'AWS_ACCESS_KEY_ID': 'source-reader'}, options=opts)
    assert c.profile.secrets_for('access-r2')['AWS_ACCESS_KEY_ID'] == 'source-reader'
    assert c.profile.secrets_for('access-r2-receipt')['RECEIPT_ACCESS_KEY_ID'] == 'receipt-writer'
    S.access_r2_receipt(c, None)
    work = '<tmp>/t/dt-scan/2026-10-16T1200/access-r2-receipt'
    assert c.sh_impl.calls == [f'dt-cloud access r2-receipt -c gs://data/closed.parquet -o {work}/receipt.json -p r2://receipts/r2-read.json -w {work}/readback']
    assert c.sh_impl.envs[-1][env_name('R2_ENDPOINT_URL')] == 'https://receipts.example.org'


def test_the_sites_step_table_is_the_registrys():
    """`site/src/scanSteps.json` (what /scans classifies a failed phase by) is `dt-cloud scan steps`' output, byte for
    byte: regenerate it with `dt-cloud scan steps > site/src/scanSteps.json` after changing a step's failure fields."""
    out = CliRunner().invoke(main, ["scan", "steps"])
    assert (out.exit_code, out.stdout) == (0, S.failure_json())
    assert (Path(__file__).parents[2] / "site" / "src" / "scanSteps.json").read_text() == S.failure_json()
    assert json.loads(S.failure_json()) == S.failure_table()


def test_interval_store_staged_append(tmp_path, env, monkeypatch):
    from disky_cloud import scan_runs

    ran = []

    def run_grouped(cmd, timeout, grace, session=None, signal_grace=None, env=None, tail=None):
        ran.append((cmd, timeout, env["INTERVAL_STORE_PROFILE"], env["INTERVAL_STORE_IMAGE"]))
        return scan_runs.Ran(0, False, None)

    monkeypatch.setattr(scan_runs, "run_grouped", run_grouped)
    c = gcs_ctx(tmp_path, env, monkeypatch, **{"interval-store": {"profile": "/app/job/interval-store.json", "merge_wait": 1800, "timeout": "60m"}})
    c.env["JOB_IMAGE"] = "img@sha256:abc"
    S.interval_store(c, None)
    assert ran == [(["dt-cloud", "interval-store", "append", "-c", "-w", "1800", "2026-10-16T1200"], 3600.0,
                    "/app/job/interval-store.json", "img@sha256:abc")]


def test_interval_store_busy_is_a_skip(tmp_path, env, monkeypatch):
    """Exit 4: another coordinator holds the store's lease, and this run appended nothing. The phase is done with a
    skip clause, so /scans reads the scan short until an append holds it, and never takes this run's step for one that
    did an earlier run's work."""
    from disky_cloud import scan_runs

    monkeypatch.setattr(scan_runs, "run_grouped", lambda cmd, timeout, grace, **kw: scan_runs.Ran(4, False, None))
    c = gcs_ctx(tmp_path, env, monkeypatch, **{"interval-store": {"profile": "/app/job/interval-store.json"}})
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    S.interval_store(c, None)
    note = "skipped (busy): another coordinator holds the interval store's lease; this scan comes with its append or the next run"
    assert phases == [("begin", "interval-store"), ("end", "interval-store", 0, {"note": note})]
    assert scan_runs.phase_skip(note) == note


def test_interval_store_busy_names_its_holder(tmp_path, env, monkeypatch):
    """Exit 4 with the holder written (`$DT_BUSY_OUT`): the skip clause names the coordinator's job, region and start."""
    from disky_cloud import scan_runs

    rec = {"lease": "coordinator", "holder": "iv-catchup-x", "since": "2026-11-25T21:58:00+00:00", "region": "us-east1"}

    def busy(cmd, timeout, grace, **kw):
        Path(kw["env"]["DT_BUSY_OUT"]).write_text(json.dumps(rec) + "\n")
        return scan_runs.Ran(4, False, None)

    monkeypatch.setattr(scan_runs, "run_grouped", busy)
    c = gcs_ctx(tmp_path, env, monkeypatch, **{"interval-store": {"profile": "/app/job/interval-store.json"}})
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    S.interval_store(c, None)
    note = ("skipped (busy): another coordinator (job iv-catchup-x in us-east1, since 11-25 21:58Z) holds the interval store's "
            "lease; this scan comes with its append or the next run")
    assert phases == [("begin", "interval-store"), ("end", "interval-store", 0, {"note": note})]
    assert scan_runs.phase_skip(note) == note


DEFERRED_NOTE = ("deferred: generation g3.c001 is being compacted by iv-compact-x (since 2026-11-21T04:36:00+00:00); the next "
                 "run's append, after it publishes, catches this scan up")


@pytest.mark.parametrize(("episode", "stuck", "compacting", "note", "alerts"), [
    # the run's own scan only: deferred, no alert
    (None, [], True, DEFERRED_NOTE, []),
    # an earlier run's scan is still out: one alert, at the episode's start
    ("start", ["2026-10-15T1200"], True, DEFERRED_NOTE, [("warn",
     "interval store: 1 earlier scan (2026-10-15T1200) still not appended: generation g3.c001's compaction (iv-compact-x, "
     "since 2026-11-21T04:36:00+00:00) has held appends across a scan; the first append after it publishes catches them up. "
     "A compaction job that ended without publishing leaves its lease to lapse (~15 min), after which the next append "
     "catches up on the old generation")]),
    # the same episode a scan later: alerted already
    (None, ["2026-10-14T1200", "2026-10-15T1200"], True, DEFERRED_NOTE, []),
    # the compaction let go between the append's refusal and the read: no compaction to name, no alert
    ("start", ["2026-10-15T1200"], False,
     "deferred: a compaction holds the interval store's generation; the next run's append, after it publishes, catches this scan up", []),
])
def test_interval_store_compacting_is_deferred(tmp_path, env, monkeypatch, episode, stuck, compacting, note, alerts):
    """Exit 6 (`COMPACTING`): a live compaction holds the generation. Not a skip nor a failure: the phase is done with a
    `deferred:` clause naming the compaction (`interval-store deferral`), and an earlier run's scan still out behind it
    is one warn alert per episode, the scans themselves the trigger."""
    from disky_cloud import scan_runs

    monkeypatch.setattr(scan_runs, "run_grouped", lambda cmd, timeout, grace, **kw: scan_runs.Ran(6, False, None))
    c = gcs_ctx(tmp_path, env, monkeypatch, **{"interval-store": {"profile": "/app/job/interval-store.json"}})
    d = {"gen": "g3.c001", "scan": "2026-10-16T1200",
         "compacting": {"holder": "iv-compact-x", "since": "2026-11-21T04:36:00+00:00"} if compacting else None,
         "newest": "2026-10-13T1200", "pending": [*stuck, "2026-10-16T1200"], "stuck": stuck, "episode": episode}
    c.sh_impl = Runner(tmp_path, stdout={"dt-cloud interval-store deferral": json.dumps(d)})
    phases, posted = [], []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    c.run.alert = lambda level, msg: posted.append((level, msg))
    S.interval_store(c, None)
    assert (c.sh_impl.calls, phases, posted) == (
        ["dt-cloud interval-store deferral 2026-10-16T1200"],
        [("begin", "interval-store"), ("end", "interval-store", 0, {"note": note})], alerts)
    assert (scan_runs.phase_skip(note), scan_runs.phase_status(note)) == (None, "done")


def test_interval_store_deferral_unread_is_still_deferred(tmp_path, env, monkeypatch):
    """`deferral` failing leaves only the note's detail out: the phase is still done and deferred, never failed."""
    from disky_cloud import scan_runs

    monkeypatch.setattr(scan_runs, "run_grouped", lambda cmd, timeout, grace, **kw: scan_runs.Ran(6, False, None))
    c = gcs_ctx(tmp_path, env, monkeypatch, **{"interval-store": {"profile": "/app/job/interval-store.json"}})
    c.sh_impl = Runner(tmp_path, codes={"dt-cloud interval-store deferral": 1})
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    S.interval_store(c, None)
    assert (phases, c.failure) == ([("begin", "interval-store"), ("end", "interval-store", 0, {
        "note": "deferred: a compaction holds the interval store's generation; the next run's append, after it publishes, catches this scan up"})], None)


def test_interval_store_not_next_is_passed_over(tmp_path, env, monkeypatch):
    """Exit 3: the staged append refused the scan, as static-names' does: failed, with the `passed over:` clause."""
    from disky_cloud import scan_runs

    monkeypatch.setattr(scan_runs, "run_grouped", lambda cmd, timeout, grace, **kw: scan_runs.Ran(3, False, None))
    c = gcs_ctx(tmp_path, env, monkeypatch, **{"interval-store": {"profile": "/app/job/interval-store.json"}})
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    S.interval_store(c, None)
    assert phases == [("begin", "interval-store"), ("end", "interval-store", 3, {
        "warn": True, "msg": "the scan reads per-scan: the store's append passed it over", "note": PASSED_OVER, "timed_out": None, "terminated": None})]


def _compact_job_ctx(tmp_path, env, monkeypatch, run_grouped):
    """The one-machine append (`interval-store add`) with `compact_job`, over an R2 store whose generation is `g`."""
    from disky_cloud import scan_runs

    monkeypatch.setattr(scan_runs, "run_grouped", run_grouped)
    c = gcs_ctx(tmp_path, env, monkeypatch, **{"interval-store": {"store": "r2://x", "timeout": "150m",
                                                                  "compact_job": {"profile": "/app/job/interval-compact.json"}}})
    c.sh_impl = Runner(tmp_path, stdout={"dt-cloud interval-store current": "g\n"})
    c.env["JOB_IMAGE"] = "img@sha256:abc"
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    return c, phases


def test_interval_store_hands_a_due_compaction_to_a_job(tmp_path, env, monkeypatch):
    """`compact_job`: the append is `add -J` with the job's profile, this task's image over the profile's; when `add`
    submitted the generation's compaction (`$DT_COMPACT_OUT`), the phase's note names the job, whose run and outcome are
    its own (`/scans`, `batch-events`), and the step is done without waiting on it."""
    from disky_cloud import scan_runs

    doc = {"job": "iv-compact-fix-g-2026-10-16t1200-m001", "region": "us-east1", "gen": "g", "manifest": "manifests/2026-10-16T1200.m001.json",
           "why": "level 5: two runs at level 4 (deltas/a, deltas/b)", "submitted": True}
    ran = []

    def run_grouped(cmd, timeout, grace, **kw):
        ran.append((cmd, timeout, kw["env"]["INTERVAL_STORE_IMAGE"]))
        Path(kw["env"]["DT_COMPACT_OUT"]).write_text(json.dumps(doc) + "\n")
        return scan_runs.Ran(0, False, None)

    c, phases = _compact_job_ctx(tmp_path, env, monkeypatch, run_grouped)
    S.interval_store(c, None)
    assert ran == [(["dt-cloud", "interval-store", "add", "-L", "listing/{id}/index/{gen}/path-index.parquet", "-s", "r2://x", "-o", "r2://x",
                     "-w", str(c.work / "interval-store"), "-p", "32", "-J", "/app/job/interval-compact.json"], 9000.0, "img@sha256:abc")]
    assert phases == [("begin", "interval-store"), ("end", "interval-store", 0, {
        "warn": True, "msg": "the scan reads per-scan until a later run appends it", "timed_out": None, "terminated": None,
        "note": "compaction g → c001 submitted: job iv-compact-fix-g-2026-10-16t1200-m001 in us-east1 (level 5: two runs at level 4 "
                "(deltas/a, deltas/b)); its run and outcome are its own"})]


def test_interval_store_compaction_job_not_submitted_is_a_warning(tmp_path, env, monkeypatch):
    """Exit 7 from `add -J`: the scan is appended and published, but its compaction's job couldn't be submitted. The
    phase is done (no `publish_on_failure` copy, no failed scan), with a note and a warning naming the error."""
    from disky_cloud import scan_runs

    doc = {"job": "iv-compact-fix-g-2026-10-16t1200-m001", "region": "us-east1", "gen": "g", "manifest": "manifests/2026-10-16T1200.m001.json",
           "why": "level 5: two runs at level 4 (deltas/a, deltas/b)", "submitted": False, "error": "SubmitFailed: 503 past 300 s"}

    def not_submitted(cmd, timeout, grace, **kw):
        Path(kw["env"]["DT_COMPACT_OUT"]).write_text(json.dumps(doc) + "\n")
        return scan_runs.Ran(7, False, None)

    c, phases = _compact_job_ctx(tmp_path, env, monkeypatch, not_submitted)
    alerts = []
    c.run.alert = lambda level, message, links=(): alerts.append((level, message))
    S.interval_store(c, None)
    note = ("compaction g → c001 due, job iv-compact-fix-g-2026-10-16t1200-m001 not submitted (SubmitFailed: 503 past 300 s); the scan is "
            "appended, the next due append submits it")
    assert (phases, alerts, c.sh_impl.calls) == ([("begin", "interval-store"), ("end", "interval-store", 0, {"note": note})],
                                                 [("warn", f"interval store: {note}")], ["dt-cloud interval-store current -o r2://x"])


def test_interval_store_compaction_job_defers_the_append(tmp_path, env, monkeypatch):
    """Exit 6 from `add -J`: a live compaction job holds the generation (its holder in `$DT_BUSY_OUT`), nothing was
    appended. Deferred, not failed: the next run's append catches the scan up on the successor."""
    from disky_cloud import scan_runs

    rec = {"lease": "compaction", "holder": "iv-compact-fix-g-x", "since": "2026-12-03T20:31:06+00:00", "gen": "g", "to": "g.c001",
           "region": "us-east1", "project": "p"}

    def compacting(cmd, timeout, grace, **kw):
        Path(kw["env"]["DT_BUSY_OUT"]).write_text(json.dumps(rec) + "\n")
        return scan_runs.Ran(6, False, None)

    c, phases = _compact_job_ctx(tmp_path, env, monkeypatch, compacting)
    S.interval_store(c, None)
    assert phases == [("begin", "interval-store"), ("end", "interval-store", 0, {
        "note": "deferred: generation g is being compacted by iv-compact-fix-g-x (since 2026-12-03T20:31:06+00:00); the next run's append, "
                "after it publishes, catches this scan up"})]


@pytest.mark.parametrize(("rc", "opts", "published"), [
    (1, {"publish_on_failure": True}, ["dt-cloud publish-r2 -a 2026-10-16T1200"]),
    (0, {"publish_on_failure": True}, []),
    (1, {}, []),
])
def test_interval_store_failure_publishes_the_scans_sorts_when_asked(tmp_path, env, monkeypatch, rc, opts, published):
    from disky_cloud import scan_runs

    monkeypatch.setattr(scan_runs, "run_grouped", lambda cmd, timeout, grace, **kw: scan_runs.Ran(rc, False, None))
    env["R2_ARCHIVE"] = "r2://idx"
    c = gcs_ctx(tmp_path, dict(env), monkeypatch, **{"interval-store": opts})
    c.sh_impl = Runner(tmp_path, stdout={"dt-cloud interval-store current": "g1\n"})
    S.interval_store(c, None)
    assert [x for x in c.sh_impl.calls if x.startswith("dt-cloud publish-r2")] == published


@pytest.mark.parametrize(("rc", "token", "warmed"), [(0, True, True), (1, True, False), (0, False, False)])
def test_interval_store_warms_the_series_once_its_append_lands(tmp_path, env, monkeypatch, rc, token, warmed):
    """A landed append changes every size-over-time series' cache key: the step warms them then (`warm-cache -S`, two at a
    time), not hours later at `warm-cache`; only with the site's token, never after a failed append."""
    from disky_cloud import scan_runs

    monkeypatch.setattr(scan_runs, "run_grouped", lambda cmd, timeout, grace, **kw: scan_runs.Ran(rc, False, None))
    env["R2_ARCHIVE"] = "r2://idx"
    if token:
        env.update(SITE_TOKEN="st", SITE_URL="https://site.example.org")
    c = gcs_ctx(tmp_path, dict(env), monkeypatch)
    c.sh_impl = Runner(tmp_path, stdout={"dt-cloud interval-store current": "g1\n"})
    S.interval_store(c, None)
    warm = [x for x in c.sh_impl.calls if x.startswith("dt-cloud warm-cache")]
    assert warm == ([f"dt-cloud warm-cache -S -j 2 -d 2026-10-16T1200 -r {S._snap_root(c)}"] if warmed else [])


def test_interval_store_adds_from_the_store_or_the_data_store(tmp_path, env, monkeypatch):
    """The one-machine `add` reads the scans' sorts from the store by default, and from the data store with
    `source: data` (so `publish-r2 -S` needn't copy them; specs/lean-scans.md §1.1); `compact` passes the policy (`-C`);
    a bad `source` is refused."""
    from disky_cloud import scan_runs

    ran = []
    monkeypatch.setattr(scan_runs, "run_grouped", lambda cmd, timeout, grace, env=None, **kw: (ran.append(" ".join(cmd)), scan_runs.Ran(0, False, None))[1])
    env["R2_ARCHIVE"] = "r2://idx"
    for source in ({}, {"source": "data"}, {"compact": "none"}):
        c = gcs_ctx(tmp_path, dict(env), monkeypatch, **{"interval-store": {"mem": "12GB", **source}})
        c.sh_impl = Runner(tmp_path, stdout={"dt-cloud interval-store current": "g1\n"})
        S.interval_store(c, None)
    add = "dt-cloud interval-store add -L listing/{id}/index/{gen}/path-index.parquet -s {src} -o r2://idx -w <tmp>/t/dt-scan/2026-10-16T1200/interval-store -M 12GB -p 32"
    assert [r.replace(str(tmp_path), "<tmp>") for r in ran] == [add.replace("{src}", "r2://idx"), add.replace("{src}", "gs://dvx"),
                                                                add.replace("{src}", "r2://idx") + " -C none"]
    with pytest.raises(ValueError) as e:
        gcs_ctx(tmp_path, dict(env), monkeypatch, **{"interval-store": {"source": "r2"}})
    assert str(e.value) == "profile: options.interval-store.source: 'r2' (one of store, data)"


@pytest.mark.parametrize("fail,ends", [
    ((), [("begin", "publish"), ("end", "publish", 0, False, None), ("begin", "lifecycle"), ("end", "lifecycle", 0, False, None),
          ("begin", "rules"), ("end", "rules", 0, False, None)]),
    (("dt-cloud lifecycle pull",), [("begin", "publish"), ("end", "publish", 0, False, None),
                                    ("begin", "lifecycle"), ("end", "lifecycle", 1, True, "lifecycle pull failed"),
                                    ("begin", "rules"), ("end", "rules", 0, False, None)]),
])
def test_publish_side_outputs_are_phases_of_their_own(tmp_path, env, fail, ends):
    """The lifecycle pull and the attribution rules run as phases of their own after `publish` (`SOFT_PHASES`): a failed
    pull is `lifecycle`'s, a side issue (cw's key that can't read bucket settings, 2026-12-09: `incomplete · publish`
    on scans that were whole), and `publish` stays done."""
    c = ctx(tmp_path, env, Runner(tmp_path, fail=fail))
    c.profile.options["index"] = {**c.profile.opts("index"), "lifecycle": True, "rules": True}
    c.run = Ends()
    web = tmp_path / "web"
    web.mkdir()
    S._publish(c, web)
    assert c.run.calls == ends
    assert {p: S.failure_table()[p]["side"] for p in ("lifecycle", "rules")} == {"lifecycle": True, "rules": True}


def test_lifecycle_pull_takes_the_s3_sources_endpoint(tmp_path, env, monkeypatch):
    """The publish step's `lifecycle pull` passes the S3 sources' `endpoint` (`-E`), not the sweep's `$SWEEP_S3_ENDPOINT`."""
    (tmp_path / "t").mkdir(exist_ok=True)
    p = parse({"deployment": "fix", "executor": {"kind": "local"}, "work": str(tmp_path / "w"), "data": str(tmp_path / "d"),
               "layout": {"layer2": "l2/{scan}/", "snapshots": ""},
               "sources": [{"uri": "s3://a", "endpoint": "https://s3.example"}, {"uri": "s3://b", "endpoint": "https://s3.example"}],
               "skip": ["static-names", "digest"], "options": {"list": {"import": True}, "index": {"lifecycle": True}}})
    c = S.make_ctx(p, env)
    c.sh_impl = runner = Runner(tmp_path)
    web = tmp_path / "web"
    web.mkdir()
    S._publish(c, web)
    assert runner.calls == [f"dt-cloud lifecycle pull -k -E https://s3.example -b a -b b -o {tmp_path}/d/snapshots/2026-10-16T1200/lifecycle.json"
                            .replace(str(tmp_path), "<tmp>")]


def hf_profile(**kw):
    """hf's shape: one `hf://` source listed to the data store (its snapshot JSONs come from the listing), the one-machine
    static names on R2, and a Pages token beside the D1 one."""
    return dict(sources=[{"uri": "hf://ns", "threads": 3}],
                layout={"layer2": "listing/{scan}/", "snapshots": "hf", "listing": "raw/{scan}/"},
                options={"list": {"import_args": ["-e", "duckdb", "-n", "{nproc}", "-m", "-p", "storage_class_id"]},
                         "index": {"webdata": ["dt-cloud", "path-index", "-d", "{scan}", "-l", "{data}/raw/{scan}/ns/*.parquet", "-o", "{web}"],
                                   "args": ["-T", "{work}/duckdb-tmp"]},
                         "static-names": {"gen": "2026-10-15hf", "mem": "8GB", "build_args": ["-x", "16,8"]},
                         "digest": {"template": "quota", "config": "d.yml"}}, **kw)


def test_hf_list_then_index(tmp_path, env, monkeypatch):
    """The Hub lister takes no `-P`; `index` imports the listing from the data store, and the snapshot JSONs read it
    there (`{data}`)."""
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 4))
    c = ctx(tmp_path, env, **hf_profile())
    S.list_source(c, "hf://ns")
    (tmp_path / "data/raw/2026-10-16T1200/ns").mkdir(parents=True)
    S.index(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    assert c.sh_impl.calls == [
        "<python> -m disky bulk-list hf://ns -o <tmp>/data/raw/2026-10-16T1200/ns -w 3 -x clear",
        "<python> -m disky import -e duckdb -n 4 -m -p storage_class_id -s hf -t 2026-10-16T00:00:00+00:00 -l <tmp>/data/raw/2026-10-16T1200/ns/shard-*.parquet -b ns",
        f"dt-cloud path-index -d 2026-10-16T1200 -l <tmp>/data/raw/2026-10-16T1200/ns/*.parquet -o {w}/web",
        f"dt-cloud index-write -t 4 -o {w}/index -T {w}/duckdb-tmp ns={w}/l2/ns/scans/u1.parquet",
    ]
    assert sorted(p.relative_to(tmp_path / "data").as_posix() for p in (tmp_path / "data").rglob("*") if p.is_file()) == [
        "listing/2026-10-16T1200/index/G1/age-pyramid-1.parquet",
        "listing/2026-10-16T1200/index/G1/path-index-bysize.parquet",
        "listing/2026-10-16T1200/index/G1/path-index.parquet",
        "listing/2026-10-16T1200/ns.parquet",
        "snapshots/hf/2026-10-16T1200/meta.json",
    ]


@pytest.mark.parametrize("option, earlier, args, logged", [
    ({}, True, " -l <tmp>/data/raw/2026-10-15T0800/ns", []),
    ({}, False, "", ["no earlier completed listing of ns: not checking for buckets/repos the token no longer sees"]),
    ({"last": False}, True, "", []),
])
def test_hf_lists_against_the_last_listing(tmp_path, env, monkeypatch, capsys, option, earlier, args, logged):
    """`-l`: the source's newest earlier listing that completed, which the lister checks what it no longer sees against."""
    for scan, done in (("2026-10-14T0800", earlier), ("2026-10-15T0800", earlier), ("2026-10-16T0800", False)):
        (tmp_path / f"data/raw/{scan}/ns").mkdir(parents=True)
        if done:
            (tmp_path / f"data/raw/{scan}/ns/_SUCCESS.json").write_text("{}")
    p = hf_profile()
    p["options"]["list"].update(option)
    c = ctx(tmp_path, env, **p)
    S.list_source(c, "hf://ns")
    assert c.sh_impl.calls == [f"<python> -m disky bulk-list hf://ns -o <tmp>/data/raw/2026-10-16T1200/ns -w 3 -x clear{args}"]
    assert [line for line in capsys.readouterr().err.splitlines() if "earlier completed listing" in line] == logged


@pytest.mark.parametrize("has_gen, has_successor, pointer, sub, threads", [
    (True, False, None, ["add"], None),
    (False, False, None, ["build"], None),
    (False, True, "static-names/main-CURRENT.json", ["add"], None),
    (True, False, None, ["add"], 2),
])
def test_static_names_one_machine(tmp_path, env, monkeypatch, has_gen, has_successor, pointer, sub, threads):
    """`options.static-names.gen`: `static-names add` in the task, the scans into R2's generation; `build` (+
    `build_args`) when R2 has none. On a local data dir (this one's), which holds only this scan, the scans are read
    from R2 itself, where publish-r2 put this one first. DuckDB's threads (`-p`): `threads`, else `Ctx.nproc`."""
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 4))
    asked = []
    monkeypatch.setattr(S.Ctx, "store_has", lambda self, root, key: asked.append((root, key)) or (has_gen if key.endswith("scans.json") else has_successor))
    env.update(**BATCH, R2_ENDPOINT="https://r2.example.org", R2_BUCKET="r2b", R2_ACCESS_KEY_ID="k", R2_SECRET_ACCESS_KEY="s")
    profile = hf_profile()
    if pointer:
        profile["options"]["static-names"]["current_key"] = pointer
    if threads:
        profile["options"]["static-names"]["threads"] = threads
    c = ctx(tmp_path, env, **profile)
    S.static_names(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    tail = ["-x", "16,8"] if sub == ["build"] else []
    keys = ["static-names/2026-10-15hf/successor.json", *([] if has_successor else ["static-names/2026-10-15hf/scans.json"])]
    current = f" -u {pointer}" if pointer else ""
    assert (asked, c.sh_impl.calls) == ([("r2://r2b", key) for key in keys], [" ".join([
        "dt-cloud static-names", *sub, "-g 2026-10-15hf -L listing/{id}/index/{gen}/path-index.parquet -s r2://r2b",
        f"-o r2://r2b -w {w}/static-names -p {threads or 4}{current} -M 8GB", *tail])])


STRANDED = S.STATIC_PIN_STRANDED.format(gen="2026-10-15hf")


@pytest.mark.parametrize("store, pointer, before, after, ended", [
    # a secondary lineage with no pointer: the run whose compaction forwards `gen` alerts, and every later one notes it
    ("meta", None, False, True, [("alert", "warn", f"store meta: {STRANDED}"), ("end", "static-names", 0, {"note": STRANDED})]),
    ("meta", None, True, True, [("end", "static-names", 0, {"note": STRANDED})]),
    ("meta", None, False, False, [("end", "static-names", 0, {"note": "overlapped"})]),
    # its own pointer (`current_key`), or the primary's lineage (`static-names/CURRENT.json`): a compaction strands nothing
    ("meta", "static-names/meta-CURRENT.json", False, True, [("end", "static-names", 0, {"note": "overlapped"})]),
    ("primary", None, False, True, [("end", "static-names", 0, {"note": "overlapped"})]),
])
def test_static_names_one_machine_alerts_a_stranded_pin(tmp_path, env, monkeypatch, store, pointer, before, after, ended):
    """A secondary store's lineage without `current_key` is served by a `STATIC_GEN` pin on `gen`: once `gen` has a
    `successor.json` the pin serves a generation nothing appends to (r2 till 2026-10-29, gcs and cw till their meta
    stores took `current_key`). The run that forwards it warns; later runs' notes say so."""
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 4))
    def store_has(self, root, key):
        return True if key.endswith("scans.json") else after if self.sh_impl.calls else before
    monkeypatch.setattr(S.Ctx, "store_has", store_has)
    env.update(**BATCH, R2_ENDPOINT="https://r2.example.org", R2_BUCKET="r2b", R2_ACCESS_KEY_ID="k", R2_SECRET_ACCESS_KEY="s")
    profile = hf_profile()
    if pointer:
        profile["options"]["static-names"]["current_key"] = pointer
    c = ctx(tmp_path, env, **({"store": store, "skip": ["interval-store", "warm-cache", "probe"]} if store != "primary" else {}), **profile)
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    c.run.alert = lambda level, msg: phases.append(("alert", level, msg))
    S.static_names(c, None)
    assert [x.split()[2] for x in c.sh_impl.calls] == ["add"]
    assert phases == [("begin", "static-names"), *ended]


def test_static_names_profile_checks():
    """One path or the other: the staged profile, or the one-machine `gen`; their keys don't mix."""
    from disky_cloud.scan_profile import ProfileError

    def problems(opts: dict) -> str:
        d = hf_profile()
        with pytest.raises(ProfileError) as e:
            parse({"deployment": "fix", "executor": {"kind": "local"}, "work": "/w", "data": "/d",
                   **d, "options": {**d["options"], "static-names": opts}})
        return str(e.value)
    assert [problems(o) for o in ({"gen": "g", "profile": "p.json"}, {"profile": "p.json", "mem": "8GB"}, {"profile": "p.json", "threads": 2}, {})] == [
        "profile: options.static-names.profile: not with gen (the one-machine path)",
        "profile: options.static-names.mem: only with gen (the one-machine path)",
        "profile: options.static-names.threads: only with gen (the one-machine path)",
        "profile: options.static-names.profile: required (the deployment's static-names profile; or env STATIC_NAMES_PROFILE, "
        "or gen: the one-machine path, or skip: [static-names])",
    ]


def test_digest_uploads_with_the_pages_token(tmp_path, env):
    """A deployment whose D1 token can't deploy Pages (hf) passes `CF_PAGES_TOKEN`: the digest's wrangler gets it as
    `CLOUDFLARE_API_TOKEN`; without it, the ambient one."""
    env.update(SLACK_BOT_TOKEN="x", SLACK_CHANNEL="C1", CLOUDFLARE_API_TOKEN="d1", CF_PAGES_TOKEN="pages\n")
    c = ctx(tmp_path, env, secrets={"CF_PAGES_TOKEN": "pages-secret"}, **hf_profile())
    S.digest(c, None)
    del env["CF_PAGES_TOKEN"]
    S.digest(c, None)
    assert [(cmd, e["CLOUDFLARE_API_TOKEN"]) for cmd, e in zip(c.sh_impl.calls, c.sh_impl.envs)] == [
        ("dt-cloud digest -T quota -C d.yml -P slack -r <tmp>/data/snapshots/hf", "pages"),
        ("dt-cloud digest -T quota -C d.yml -P slack -r <tmp>/data/snapshots/hf", "d1"),
    ]


def test_digest_root_from_the_profile(tmp_path, env):
    """`options.digest.root` (`{snapshots}` filled) is the snapshots root the digest reads and keeps its thread state
    beside (r2's live state is on R2, its data store on GCS); unset, the data store's."""
    env.update(SLACK_BOT_TOKEN="x", SLACK_CHANNEL="C1")
    hf = hf_profile()
    c = ctx(tmp_path, env, **{**hf, "options": {**hf["options"], "digest": {**hf["options"]["digest"], "root": "r2://idx/{snapshots}"}}})
    S.digest(c, None)
    assert c.sh_impl.calls == ["dt-cloud digest -T quota -C d.yml -P slack -r r2://idx/snapshots/hf"]


class Ends:
    """A fake run: records each phase's begin and end (name, rc, warn, msg)."""

    def __init__(self):
        self.calls = []

    def begin(self, name, began=None, gen=None):
        self.calls.append(("begin", name))

    def end(self, name, rc=0, warn=False, msg=None, note=None, **kw):
        self.calls.append(("end", name, rc, warn, msg))
        return 0 if warn else rc


@pytest.mark.parametrize("name,prefix,message", [
    ("warm_cache", "dt-cloud warm-cache -d", "cache warm-up failed for 2026-10-16T1200"),
    ("probe", "dt-cloud probe -c", "serving probe failed for 2026-10-16T1200 (an HTTP or transport error; data is fine)"),
    ("healthcheck", "dt-cloud healthcheck -d", "the live site's health check failed for 2026-10-16T1200 (data is fine; serving may be degraded)"),
    ("staged_card", "dt-cloud staged-card", "staged card refresh failed for 2026-10-16T1200 (it stays at the scan before)"),
    ("index_gc", "dt-cloud index-gc -R", "index-gc -F failed (superseded generations stay until the next run)"),
    ("over_time", "dt-cloud over-time-groups -g", "over-time groups failed (the series uses its configured path store)"),
])
def test_optional_command_failure_records_a_failed_phase(tmp_path, env, name, prefix, message):
    env.update(SITE_TOKEN="test", SITE_URL="https://site.test", CLOUDFLARE_API_TOKEN="test", CLOUDFLARE_ACCOUNT_ID="account")
    c = ctx(tmp_path, env, Runner(tmp_path, fail=(prefix,)))
    c.run = Ends()
    getattr(S, name)(c, None)
    phase = name.replace("_", "-")
    assert c.run.calls == [("begin", phase), ("end", phase, 1, True, message)]


def test_staged_card_pings_the_site_only_with_its_token(tmp_path, env):
    c = ctx(tmp_path, env)
    S.staged_card(c, None)
    assert c.sh_impl.calls == []
    c.env.update(SITE_TOKEN="t", SITE_URL="https://site.example.org")
    S.staged_card(c, None)
    assert c.sh_impl.calls == ["dt-cloud staged-card"]


@pytest.mark.parametrize("name,prefix,warn", [
    ("index_rows", "dt-cloud index-sync -r", "index-sync -r failed (the pointer flip will refuse)"),
    ("index_sync", "dt-cloud index-sync -p", "index-sync failed (the site keeps serving the previous generation)"),
])
def test_d1_publication_failure_records_a_failed_phase(tmp_path, env, monkeypatch, name, prefix, warn):
    env.update(CLOUDFLARE_API_TOKEN="test", CLOUDFLARE_ACCOUNT_ID="account")
    c = ctx(tmp_path, env, Runner(tmp_path, fail=(prefix,)))
    c.run = Ends()
    monkeypatch.setattr(S, "load_profile_env", lambda *a: c.profile)
    monkeypatch.setattr(S, "make_ctx", lambda *a: c)
    assert S.run_step(name.replace("_", "-"), None, env) == 0
    phase = name.replace("_", "-")
    assert c.run.calls == [("begin", phase), ("end", phase, 1, True, warn)]


@pytest.mark.parametrize("code,recorded,warn,message", [
    (1, 0, False, None),
    (2, 2, True, "rules command failed"),
])
def test_expected_findings_do_not_hide_other_command_errors(tmp_path, env, code, recorded, warn, message):
    c = ctx(tmp_path, env)
    c.sh_impl = lambda argv, **kw: subprocess.CompletedProcess(argv, code, "", None)
    c.run = Ends()
    with c.phase("findings"):
        c.sh(["dt-cloud", "rules", "-o", "rules.json"], fatal=False, allowed_codes=(1,), warn="rules command failed")
    assert c.run.calls == [("begin", "findings"), ("end", "findings", recorded, warn, message)]


def test_interval_current_failure_records_failed_phase(tmp_path, env):
    env["R2_ARCHIVE"] = "r2://index"
    c = ctx(tmp_path, env, Runner(tmp_path, fail=("dt-cloud interval-store current",)))
    c.run = Ends()
    S.interval_store(c, None)
    assert c.run.calls == [
        ("begin", "interval-store"),
        ("end", "interval-store", 1, True, "interval-store current failed: not appending 2026-10-16T1200"),
    ]


def test_bucket_check_findings_leave_notification_to_the_phase_alert(tmp_path, env, monkeypatch):
    env["SITE_URL"] = "https://site.test"
    c = ctx(tmp_path, env, Runner(tmp_path, fail=("disk-tree notify -t",)), sources=["s3://a"])
    c.run = Ends()
    c.run.run_id = "head"
    monkeypatch.setattr(S, "s3_client", lambda endpoint: FakeS3({"a": 1, "b": 1, "new": 3}))
    S.bucket_check(c, None)
    assert c.run.calls == [
        ("begin", "bucket-check"),
        ("end", "bucket-check", 1, True, "non-empty buckets outside the profile's sources: b new"),
    ]
    assert c.sh_impl.calls == []


def test_bucket_discovery_failure_is_not_a_nonempty_bucket(tmp_path, env, monkeypatch):
    class BrokenListing:
        def list_buckets(self):
            raise RuntimeError("provider unavailable")

    client = BrokenListing()
    assert S.unscanned(client, {"a"}) == S.BucketDiscovery([], ["ListBuckets: RuntimeError: provider unavailable"])
    c = ctx(tmp_path, env, Runner(tmp_path), sources=["s3://a"])
    c.run = Ends()
    monkeypatch.setattr(S, "s3_client", lambda endpoint: client)
    S.bucket_check(c, None)
    assert c.run.calls == [
        ("begin", "bucket-check"),
        ("end", "bucket-check", 1, True, "bucket discovery incomplete: ListBuckets: RuntimeError: provider unavailable"),
    ]
    assert c.sh_impl.calls == []



def test_optional_step_initialization_failure_fails_task(tmp_path, env, monkeypatch):
    def fail(profile, env):
        raise S.StepFailed(3, "missing scan identity")

    monkeypatch.setattr(S, "load_profile_env", lambda *args: profile(tmp_path))
    monkeypatch.setattr(S, "make_ctx", fail)
    assert S.run_step("probe", None, env) == 3


def test_digest_failure_fails_its_phase(tmp_path, env):
    """A failed digest (cw's under Nextflow: its plot path resolved under the task's cwd) never fails the run, but its
    phase ends failed with a warn alert, not done: /scans showed it done and the missed digest went unnoticed. The
    next platform still runs, and a clean run ends the phase done."""
    env.update(SLACK_BOT_TOKEN="x", SLACK_CHANNEL="C1", DISCORD_GCS_USAGE_WEBHOOK="w", DISCORD_BOT_TOKEN="b")
    hf = hf_profile()
    kw = {**hf, "options": {**hf["options"], "digest": {**hf["options"]["digest"], "platforms": ["slack", "discord"]}}}
    c = ctx(tmp_path, env, Runner(tmp_path, fail=("dt-cloud digest -T",)), **kw)
    c.run = Ends()
    S.digest(c, None)
    c.sh_impl, ok = Runner(tmp_path), c.run
    S.digest(c, None)
    assert (ok.calls, c.sh_impl.calls, c.failure) == ([
        ("begin", "digest"), ("end", "digest", 1, True, "slack usage-digest step failed"),
        ("begin", "digest"), ("end", "digest", 0, False, None),
    ], [
        "dt-cloud digest -T quota -C d.yml -P slack -r <tmp>/data/snapshots/hf",
        "dt-cloud digest -T quota -C d.yml -P discord -r <tmp>/data/snapshots/hf",
    ], None)


CONVERGED = (["dt-cloud digest -T quota -C d.yml -P slack -r <tmp>/data/snapshots/hf"],
             [("begin", "digest"), ("end", "digest", 0, False, None)], [("digest", None)])
NOT_LANDED = "this run's interval-store append didn't land, so the scan is on the map once index-sync lists it"
HANDED_OFF = ([], [("begin", "digest"), ("end", "digest", 0, False, None)], [("digest", S.HANDED_OFF + NOT_LANDED)])
NOTHING = ([], [], [])
#: A failed early call's note in the record: its exit code, then its command's last output line.
REFUSED = "failed (exit 1), digest-cfn: j1 failed: chat.update: invalid_blocks, image https://r2.example.org/a/ab.png"
AFTER_REFUSED = "after `digest early` failed (exit 1); digest-cfn: j1 failed: chat.update: invalid_blocks; image https://r2.example.org/a/ab.png"
RECOVERED = (*CONVERGED[:2], [("digest", f"converged {AFTER_REFUSED}")])


class Noted(Ends):
    """`Ends`, and each phase's closing note."""

    def __init__(self):
        super().__init__()
        self.notes = []

    def end(self, name, rc=0, warn=False, msg=None, note=None, **kw):
        self.notes.append((name, note))
        return super().end(name, rc, warn, msg, note, **kw)


@pytest.mark.parametrize("arg, stored, want", [
    # its own task (`early`), the append landed (and no site to ask: `on_map`): the thread converges now
    ("early", [("interval-store", "done", None)], CONVERGED),
    ("early", [("interval-store", "done", "compaction g.c001 → c002 submitted: job j in r (due); its run and outcome are its own")], CONVERGED),
    # the append didn't land, or nothing says it did: the phase closes handed off, the post task's call converges
    ("early", [("interval-store", "done", S.deferred_note(None))], HANDED_OFF),
    ("early", [("interval-store", "done", S.INTERVAL_STORE_BUSY)], HANDED_OFF),
    ("early", [("interval-store", "done", "skipped: no current generation")], HANDED_OFF),
    ("early", [("interval-store", "failed", "failed (exit 124)")], HANDED_OFF),
    ("early", [("interval-store", "running", "appending")], HANDED_OFF),
    ("early", [], HANDED_OFF),
    # the post task's (`late`): the early call converged, so nothing more this run (nothing posts twice)
    ("late", [("interval-store", "done", None), ("digest", "done", None)], NOTHING),
    # it failed: this call converges, its phase (which replaces the early one's) saying both
    ("late", [("interval-store", "done", None), ("digest", "failed", REFUSED)], RECOVERED),
    # it handed off (its phase says so), never ran, or died mid-converge (its phase left running): this call converges
    ("late", [("interval-store", "done", S.deferred_note(None)), ("digest", "done", S.HANDED_OFF + NOT_LANDED)], CONVERGED),
    ("late", [("interval-store", "done", S.deferred_note(None))], CONVERGED),
    ("late", [("interval-store", "done", None), ("digest", "running", "posting")], CONVERGED),
    # no argument: a DAG without the digest's own task (no interval store), as ever
    (None, [], CONVERGED),
], ids=["early-appended", "early-compaction-submitted", "early-deferred", "early-busy", "early-no-generation", "early-failed",
        "early-running", "early-no-record", "late-after-early", "late-after-early-failed", "late-after-handoff",
        "late-no-digest-phase", "late-early-died", "post-step"])
def test_digest_converges_once_the_append_lands_else_after_index_sync(tmp_path, env, arg, stored, want):
    """#115: where the interval store is on, the digest's own task converges the thread right after the append, which puts
    the scan on the map (its links, its plot's diff map); a run whose append didn't land has it on the map only once
    index-sync lists it, so the early call closes its phase `handed off: <why>` and the post task's call converges
    instead. Exactly one of them converges, read from the run's record: the late one too when the early call failed."""
    env.update(SLACK_BOT_TOKEN="x", SLACK_CHANNEL="C1")
    c = ctx(tmp_path, env, **hf_profile())
    c.run = Noted()
    c.run.phases = lambda: [{"phase": p, "seq": i, "status": s, "note": n} for i, (p, s, n) in enumerate(stored)]
    S.digest(c, arg)
    assert (c.sh_impl.calls, c.run.calls, c.run.notes) == want


@pytest.mark.parametrize("arg, stored, fails, want", [
    ("early", [], True, (1, "digest-cfn: j2 failed: why", "failed")),
    ("late", [("digest", "failed", REFUSED)], True, (1, f"digest-cfn: j2 failed: why, {AFTER_REFUSED}", "failed")),
    ("late", [("digest", "failed", REFUSED)], False, (0, f"converged {AFTER_REFUSED}", "done")),
], ids=["early-fails", "late-fails-too", "late-recovers"])
def test_a_failed_digests_note_says_why(tmp_path, env, monkeypatch, arg, stored, fails, want):
    """A failed converge's phase keeps its command's last output line, so the record says why (r2 2026-12-09T2118 said
    only `failed (exit 1)`), and the late call's says how both ended; a recovery's note reads as done, not failed."""
    from contextlib import nullcontext

    from disky_cloud.heartbeat import Tail
    from disky_cloud.scan_runs import phase_status

    env.update(SLACK_BOT_TOKEN="x", SLACK_CHANNEL="C1")
    monkeypatch.setattr(S, "digest_handoff", lambda ctx: None)
    c = ctx(tmp_path, env, Runner(tmp_path, fail=("dt-cloud digest -T",) if fails else ()), **hf_profile())
    tail = Tail()
    tail.feed("digest-cfn: j2 failed: why\n")
    c.run = Noted()
    c.run.phases = lambda: [{"phase": p, "seq": i, "status": s, "note": n} for i, (p, s, n) in enumerate(stored)]
    c.run.heartbeat = lambda name: nullcontext(tail)
    S.digest(c, arg)
    [(_, _, rc, *_)] = [x for x in c.run.calls if x[0] == "end"]
    [(_, note)] = c.run.notes
    assert (rc, note, phase_status(f"failed (exit {rc}), {note}" if rc else note)) == want


def test_digest_early_hands_off_when_the_site_doesnt_have_the_scan(tmp_path, env, monkeypatch):
    """The append landed, but the site doesn't serve the scan to every reader yet (`on_map`, given when it ended): the
    early call hands off with the site's reason."""
    env.update(SLACK_BOT_TOKEN="x", SLACK_CHANNEL="C1")
    monkeypatch.setattr(S, "on_map", lambda ctx, landed: f"not listed (appended at {landed})")
    c = ctx(tmp_path, env, **hf_profile())
    c.run = Noted()
    c.run.phases = lambda: [{"phase": "interval-store", "seq": 0, "status": "done", "note": None, "finished_ts": 500}]
    S.digest(c, "early")
    assert (c.sh_impl.calls, c.run.calls, c.run.notes) == (
        [], [("begin", "digest"), ("end", "digest", 0, False, None)], [("digest", S.HANDED_OFF + "not listed (appended at 500)")])


class Clock:
    """A fake clock whose `sleep` moves it."""

    def __init__(self, t: float):
        self.t, self.slept = t, []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


LISTED, OLD = ["2026-10-16T1200", "2026-10-16T0600"], ["2026-10-16T0600"]


@pytest.mark.parametrize("landed, answers, slept, why", [
    # the append ended 200 s ago, past every cache of the site's state: its list names the scan, converge now
    (800.0, [LISTED], [], None),
    # 30 s ago: wait out the caches (90 s more), then ask
    (970.0, [LISTED], [90.0], None),
    # no end time recorded: the whole TTL from now
    (None, [LISTED], [120.0], None),
    # named on the third ask
    (800.0, [OLD, OLD, LISTED], [15, 15], None),
    # never named, or never readable, within the wait: hand off, saying what the list showed
    (800.0, [OLD] * 17, [15] * 16,
     "the site's scan list didn't name 2026-10-16T1200 240 s on (newest 2026-10-16T0600): it serves the scan once index-sync lists it"),
    (800.0, [None] * 17, [15] * 16,
     "the site's scan list didn't name 2026-10-16T1200 240 s on (unreadable): it serves the scan once index-sync lists it"),
], ids=["past-ttl", "within-ttl", "no-end-time", "third-ask", "never-named", "unreadable"])
def test_on_map_waits_out_the_sites_caches_then_asks_its_scan_list(tmp_path, env, monkeypatch, landed, answers, slept, why):
    """The early digest converges only once every reader of the site has the scan: `SITE_STATE_TTL_S` (120) past the
    append's end (the site's interval-store state is cached 60 s at the colo and 60 s more in an isolate, and
    `/api/digest-image` draws a scan it lacks as an empty diff), then its scan list (`site_scans`) naming the scan, asked
    every 15 s for at most 240 s."""
    env.update(SITE_URL="https://site.example.org", SITE_TOKEN="st")
    c = ctx(tmp_path, env, **hf_profile())
    it = iter(answers)
    monkeypatch.setattr(S, "site_scans", lambda ctx: next(it))
    clock = Clock(1000.0)
    assert (S.on_map(c, landed, now=clock.now, sleep=clock.sleep), clock.slept) == (why, slept)


def test_on_map_without_a_site_has_nothing_to_ask(tmp_path, env):
    clock = Clock(1000.0)
    assert (S.on_map(ctx(tmp_path, env, **hf_profile()), 990.0, now=clock.now, sleep=clock.sleep), clock.slept) == (None, [])


def test_digest_refuses_an_unknown_argument(tmp_path, env):
    c = ctx(tmp_path, env, **hf_profile())
    with pytest.raises(S.StepFailed) as e:
        S.digest(c, "soon")
    assert (str(e.value), c.sh_impl.calls) == ("digest soon: the argument is early or late (scan_dag), or none", [])


def meta_ctx(tmp_path, env, **opts):
    """A second store's profile (`store: meta`): the steps that serve it, and the ones that can't skipped."""
    return ctx(tmp_path, env, store="meta", skip=["interval-store", "warm-cache", "probe"],
               options={"list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}, **opts})


def test_store_passes_through(tmp_path, env):
    """`store: meta`: every command that files rows per store gets `-s meta` (both index-sync halves, the per-scan and
    the files index-gc, the over-time groups); `index-sync.variants` reach both halves; `index-gc.dry` lists only."""
    env.update(**BATCH, CLOUDFLARE_API_TOKEN="tok", CLOUDFLARE_ACCOUNT_ID="acct", R2_ENDPOINT="https://r2.example.org", R2_BUCKET="r2b",
               R2_ACCESS_KEY_ID="k", R2_SECRET_ACCESS_KEY="s")
    c = meta_ctx(tmp_path, env, **{"index-sync": {"variants": ["path", "age-pyramid-1h"], "retain": 7}, "index-gc": {"dry": True, "grace": "36h"}})
    for f in (S.index_rows, S.index_sync, S.over_time, S.index_gc):
        f(c, None)
    k = "l2/2026-10-16T1200/index/G1"
    assert c.sh_impl.calls == [
        f"dt-cloud index-sync -r -s meta -b r2://r2b -d <tmp>/data/{k} -g G1 -k {k} -v path -v age-pyramid-1h 2026-10-16T1200",
        f"dt-cloud index-sync -p -s meta -b r2://r2b -d <tmp>/data/{k} -g G1 -k {k} -v path -v age-pyramid-1h -M <tmp>/data/snapshots/sub 2026-10-16T1200",
        "dt-cloud index-gc -s meta -r 7 2026-10-16T1200",
        "dt-cloud over-time-groups -s meta -g G1 -o <tmp>/t/dt-scan/2026-10-16T1200/over-time -p r2://r2b",
        "dt-cloud index-gc -s meta -R -n -m 36h -F <tmp>/data -F r2",
    ]


def test_index_gc_dry_on_the_primary(tmp_path, env):
    env.update(CLOUDFLARE_API_TOKEN="tok", CLOUDFLARE_ACCOUNT_ID="acct")
    c = ctx(tmp_path, env, options={"list": {"import": True}, "static-names": {"profile": "sn.json"},
                                    "digest": {"template": "t", "config": "c.yml"}, "index-gc": {"dry": True}})
    S.index_gc(c, None)
    assert c.sh_impl.calls == ["dt-cloud index-gc -R -n -m 2d -F <tmp>/data"]


def test_the_run_records_into_the_profiles_store(tmp_path, env, monkeypatch):
    """A task's phases upsert the head's run row, store included: a second store's profile names it, over the scan-runs
    profile's default; the primary's leaves that profile's as is."""
    runs = tmp_path / "scan-runs.json"
    runs.write_text('{"store": "primary"}')
    monkeypatch.setenv("SCAN_RUNS_PROFILE", str(runs))
    env.update(SCAN_RUNS_PROFILE=str(runs), DT_RUN_ID="run-1")
    assert (meta_ctx(tmp_path, dict(env)).run.profile.store, ctx(tmp_path, dict(env)).run.profile.store) == ("meta", "primary")


def test_every_bound_secret_is_stripped(tmp_path, env):
    """A step's env strips each ENV any call binds (profile, step, source), not only the profile-wide ones."""
    env.update(AWS_ACCESS_KEY_ID=" src\n", PAGES="p\n", OTHER=" kept\n")
    c = ctx(tmp_path, env, secrets={"CLOUDFLARE_API_TOKEN": "cf"},
            sources=[{"uri": "s3://a", "secrets": {"AWS_ACCESS_KEY_ID": "src-key"}}, "s3://b"],
            options={"list": {"import": True}, "static-names": {"profile": "sn.json"},
                     "digest": {"template": "t", "config": "c.yml", "secrets": {"PAGES": "pages-token"}}})
    assert {k: c.env[k] for k in ("AWS_ACCESS_KEY_ID", "PAGES", "OTHER")} == {"AWS_ACCESS_KEY_ID": "src", "PAGES": "p", "OTHER": " kept\n"}


def test_path_index_age_pyramids_and_verify(tmp_path, env, monkeypatch):
    """`options.index.age_pyramids` + `verify` under path-index: the age tiers from the `path` sort (checked), then the
    index checked against the staged listings, `verification.json` beside the tiers; all uploaded with
    `path-index.parquet` last."""
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 8))
    (tmp_path / "t").mkdir(exist_ok=True)
    mnt = tmp_path / "mnt/dvx"
    for b in ("east", "eu"):
        (mnt / f"listing/2026-10-16T1200/{b}").mkdir(parents=True)
        (mnt / f"listing/2026-10-16T1200/{b}/_SUCCESS.json").write_text("{}")
    uploads = []
    monkeypatch.setattr(S, "upload", lambda files, dest: uploads.append(([f.name for f in files], dest)))
    p = parse({"deployment": "fix", "executor": {"kind": "google-batch", "project": "p", "region": "r", "image": "i"},
               "work": "gs://dvx/nf", "data": "gs://dvx", "store": "meta", "skip": ["interval-store", "warm-cache", "probe"],
               "layout": {"layer2": "meta-l2/{scan}/", "snapshots": "meta", "listing": "listing/{scan}/"},
               "sources": ["gcs://east", "gcs://eu"],
               "options": {"index": {"mode": "path-index", "args": ["-U"], "mem": "12GB", "age_pyramids": True, "age_floor": "8MiB", "verify": True},
                           "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "d.yml"}}})
    c = S.make_ctx(p, {**env, "DT_DATA_MOUNT": str(tmp_path / "mnt")})
    runner = Runner(tmp_path)

    def run(argv, env, stdout=None, text=True):
        r = runner(argv, env, stdout, text)
        if argv[:2] == ["dt-cloud", "path-index"]:
            pi = Path(argv[argv.index("-P") + 1]).parent
            for n in ("path-index.parquet", "path-index-bysize.parquet"):
                (pi / n).write_text(n)
            out = Path(argv[argv.index("-o") + 1])
            out.mkdir(parents=True)
            (out / "meta.json").write_text("{}")
        if argv[:2] == ["dt-cloud", "age-pyramid"]:
            (Path(argv[argv.index("-o") + 1]) / "age-pyramid-1h.parquet").write_text("1h")
        if argv[:2] == ["dt-cloud", "index-verify"]:
            Path(argv[argv.index("-o") + 1]).write_text("{}")
        return r

    c.sh_impl = run
    S.index(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    st = f"{w}/stage/dvx/listing/2026-10-16T1200"
    assert runner.calls == [
        f"dt-cloud stage -o {w}/stage /gcs/dvx/listing/2026-10-16T1200/east/*.parquet /gcs/dvx/listing/2026-10-16T1200/eu/*.parquet "
        "/gcs/dvx/listing/2026-10-16T1200/east/_SUCCESS.json /gcs/dvx/listing/2026-10-16T1200/eu/_SUCCESS.json",
        f"dt-cloud path-index -d 2026-10-16T1200 -l {st}/east/*.parquet -l {st}/eu/*.parquet -o {w}/snap "
        f"-c <tmp>/mnt/dvx/listing/2026-10-16T1200/dir-cache -P {w}/path-index/path-index.parquet -U",
        f"dt-cloud age-pyramid -c -F 8MiB -m 12GB -t 8 -o {w}/path-index {w}/path-index/path-index.parquet",
        f"dt-cloud index-verify -m 12GB -t 8 -d 2026-10-16T1200 -g G1 -b east -b eu -l {st}/east/*.parquet -l {st}/eu/*.parquet "
        f"-s {w}/snap -o {w}/path-index/verification.json {w}/path-index/path-index.parquet",
    ]
    assert uploads == [(["age-pyramid-1h.parquet", "path-index-bysize.parquet", "verification.json", "path-index.parquet"],
                        "gs://dvx/meta-l2/2026-10-16T1200/index/G1")]


def test_store_has_reads_with_the_steps_credentials(tmp_path, env, monkeypatch):
    """An in-process store read sees the step's `AWS_*` (`r2_profile`'s credentials file) as `ctx.sh`'s subprocesses do,
    and `os.environ` is restored after (r2, 2026-10-17T0311: `ProfileNotFound: … (r2)` from `static-names`)."""
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
    monkeypatch.setenv("AWS_PROFILE", "outer")
    seen = []

    class Store:
        def __init__(self, root):
            self.root = root

        def exists(self, key):
            seen.append((self.root, key, os.environ.get("AWS_SHARED_CREDENTIALS_FILE"), os.environ.get("AWS_PROFILE")))
            return True

    import disky_cloud.blobstore as B
    monkeypatch.setattr(B, "Store", Store)
    c = ctx(tmp_path, {**env, "AWS_SHARED_CREDENTIALS_FILE": "/t/r2-credentials", "AWS_PROFILE": "step"})
    assert c.store_has("r2://idx", "static-names/G/scans.json") is True
    assert seen == [("r2://idx", "static-names/G/scans.json", "/t/r2-credentials", "step")]
    assert (os.environ.get("AWS_SHARED_CREDENTIALS_FILE"), os.environ.get("AWS_PROFILE")) == (None, "outer")


def test_list_r2_source_defaults_to_the_deployments_endpoint(tmp_path, env, monkeypatch):
    """An `r2://` source without `endpoint` lists through `$R2_ENDPOINT` (the deployment's own R2, a secret where the
    profile is public: hf's meta store lists its serving bucket); an explicit `endpoint` wins."""
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 2))
    sources = [{"uri": "r2://idx"}, {"uri": "r2://other", "endpoint": "https://other.example"}]
    c = ctx(tmp_path, {**env, "R2_ENDPOINT": "https://r2.example"}, sources=sources)
    S.list_source(c, "r2://idx")
    S.list_source(c, "r2://other")
    assert c.sh_impl.calls == [
        "<python> -m disky bulk-list -a r2://idx -E https://r2.example -o <tmp>/t/dt-scan/2026-10-16T1200/listing/idx -P 2 -w 8 -x clear",
        "<python> -m disky import -e stream -j 2 -m -s r2 -t 2026-10-16T00:00:00+00:00 -l <tmp>/t/dt-scan/2026-10-16T1200/listing/idx/shard-*.parquet -b idx",
        "<python> -m disky bulk-list -a r2://other -E https://other.example -o <tmp>/t/dt-scan/2026-10-16T1200/listing/other -P 2 -w 8 -x clear",
        "<python> -m disky import -e stream -j 2 -m -s r2 -t 2026-10-16T00:00:00+00:00 -l <tmp>/t/dt-scan/2026-10-16T1200/listing/other/shard-*.parquet -b other",
    ]


def test_retire_dry_run_by_default_then_each_copy(tmp_path, env):
    """`retire` (listed in `steps`): the data store with D1 (when the CF creds are set) and the backup, then each copy
    without either; a dry run unless `execute`. The layout is the other steps' `<layer2>index/{gen}/path-index.parquet`."""
    env.update(CLOUDFLARE_API_TOKEN="tok", CLOUDFLARE_ACCOUNT_ID="acct", R2_ARCHIVE="r2://idx")
    opts = {"list": {"import": True}, "static-names": {"gen": "s1"}, "digest": {"template": "t", "config": "c.yml"}}
    c = ctx(tmp_path, env, data="gs://d", steps=["retire"], options={**opts, "retire": {"keep": 3, "layer2": True, "copies": ["r2"], "backup": "gs://bak"}})
    S.retire(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200/retire"
    common = f"-G s1 -k 3 -L l2/{{id}}/index/{{gen}}/path-index.parquet -l l2/{{id}}/*.parquet -o r2://idx -S r2://idx -w {w}"
    assert c.sh_impl.calls == [
        f"dt-cloud scan retire -b gs://bak {common} -s gs://d",
        f"dt-cloud scan retire {common} -R -D -s r2://idx",
    ]
    x = ctx(tmp_path, env, data="gs://d", steps=["retire"], options={**opts, "retire": {"keep": 2, "execute": True, "markers_only": True, "store": "gs://iv"}})
    S.retire(x, None)
    assert x.sh_impl.calls == [f"dt-cloud scan retire -G s1 -k 2 -L l2/{{id}}/index/{{gen}}/path-index.parquet -m -o gs://iv -S r2://idx -w {w} -x -s gs://d"]


def test_retire_local_data_retires_the_archive(tmp_path, env):
    """A local data store (m3's: the task's ephemeral disk, R2 the store of record) holds only this scan: the archive is
    the first root, with D1, and a `copies: [r2]` is that same root, not a second pass."""
    env.update(CLOUDFLARE_API_TOKEN="tok", CLOUDFLARE_ACCOUNT_ID="acct", R2_ARCHIVE="r2://idx")
    opts = {"list": {"import": True}, "static-names": {"gen": "s1"}, "digest": {"template": "t", "config": "c.yml"}, "retire": {"keep": 7, "copies": ["r2"]}}
    c = ctx(tmp_path, env, steps=["retire"], options=opts)
    S.retire(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200/retire"
    assert c.sh_impl.calls == [f"dt-cloud scan retire -G s1 -k 7 -L l2/{{id}}/index/{{gen}}/path-index.parquet -o r2://idx -S r2://idx -w {w} -s r2://idx"]


def test_age_store_local_data_reads_the_archive(tmp_path, env):
    """Local task scratch holds only this scan; history inputs and retirement use the archive."""
    env.update(R2_ARCHIVE="r2://idx")
    opts = {**NL_OPTS, "age-store": {"store": "r2://idx/history/age", "gen": "a1", "execute": True}}
    c = ctx(tmp_path, env, steps=["age-store"], options=opts)
    S.age_store(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200/age-store"
    assert c.sh_impl.calls == [
        f"dt-cloud age-store -g a1 -L l2/{{id}}/index/{{gen}}/age-pyramid-1h.parquet -o r2://idx/history/age -s r2://idx -T {c.profile.store} -t 2026-10-16T1200 -w {w} -k 2 -r r2://idx -x",
        "dt-cloud store-gc -t interval-store -l -x -o r2://idx/history/age",
    ]


NL_OPTS = {"list": {"import": True}, "static-names": {"gen": "s1"}, "digest": {"template": "t", "config": "c.yml"}}


def test_non_live_measures_each_bucket_source(tmp_path, env):
    """`non-live` (listed in `steps`): `dt-cloud non-live` per bucket source with the profile's classes, into
    `<layer2>non-live/<bucket>.parquet`; an `r2://` source through `$R2_ENDPOINT`; an `hf://` one skipped (its held bytes
    are in its listing); no classes, nothing run."""
    sources = [{"uri": "s3://a", "endpoint": "https://s3.example.org"}, "r2://b", "hf://ns"]
    c = ctx(tmp_path, {**env, "R2_ENDPOINT": "https://r2.example"}, steps=["non-live"], sources=sources,
            options={"non-live": {"classes": ["mpu"]}, **NL_OPTS})
    S.non_live(c, None)
    out = "<tmp>/data/l2/2026-10-16T1200/non-live"
    snap = "<tmp>/data/snapshots/sub/2026-10-16T1200/non-live.json"
    assert c.sh_impl.calls == [
        f"dt-cloud non-live -c mpu -E https://s3.example.org -j {snap} -o {out}/{{bucket}}.parquet s3://a",
        f"dt-cloud non-live -c mpu -E https://r2.example -j {snap} -o {out}/{{bucket}}.parquet r2://b",
    ]
    n = ctx(tmp_path, env, steps=["non-live"], options={"non-live": {"classes": []}, **NL_OPTS})
    S.non_live(n, None)
    assert n.sh_impl.calls == []


def test_non_live_passes_each_source_its_providers_classes(tmp_path, env):
    """A mixed deployment (hf's meta: a GCS data bucket + an R2 bucket) lists the union: each source measures only the
    classes its provider has, and one with none (R2 asked for `soft-deleted` only) is skipped, never refused per run."""
    sources = ["gcs://data", "r2://idx", {"uri": "s3://v", "endpoint": "https://s3.example.org"}]
    c = ctx(tmp_path, {**env, "R2_ENDPOINT": "https://r2.example"}, steps=["non-live"], sources=sources,
            options={"non-live": {"classes": ["soft-deleted", "delete-marker"]}, **NL_OPTS})
    S.non_live(c, None)
    out = "<tmp>/data/l2/2026-10-16T1200/non-live"
    snap = "<tmp>/data/snapshots/sub/2026-10-16T1200/non-live.json"
    assert c.sh_impl.calls == [
        f"dt-cloud non-live -c soft-deleted -j {snap} -o {out}/{{bucket}}.parquet gcs://data",
        f"dt-cloud non-live -c delete-marker -E https://s3.example.org -j {snap} -o {out}/{{bucket}}.parquet s3://v",
    ]


def test_non_live_measures_a_providers_buckets_in_one_call(tmp_path, env):
    """Sources sharing classes and endpoint (gcs's GCS buckets) go in one `dt-cloud non-live` call, measured `-P` at
    once, the JSON merged once; a different endpoint is its own call."""
    sources = ["gcs://a", "gcs://b", "gcs://c", {"uri": "s3://v", "endpoint": "https://s3.example.org"}]
    c = ctx(tmp_path, env, steps=["non-live"], sources=sources, options={"non-live": {"classes": ["soft-deleted", "delete-marker"]}, **NL_OPTS})
    S.non_live(c, None)
    out = "<tmp>/data/l2/2026-10-16T1200/non-live"
    snap = "<tmp>/data/snapshots/sub/2026-10-16T1200/non-live.json"
    assert c.sh_impl.calls == [
        f"dt-cloud non-live -c soft-deleted -j {snap} -o {out}/{{bucket}}.parquet gcs://a gcs://b gcs://c",
        f"dt-cloud non-live -c delete-marker -E https://s3.example.org -j {snap} -o {out}/{{bucket}}.parquet s3://v",
    ]


def test_non_live_metric_source_measures_every_gcs_bucket_in_one_call(tmp_path, env):
    """`source: metric`: every `gs://` source in one `dt-cloud non-live -s metric` call (other sources aren't the
    metric's), the history to `snapshots/non-live/series.json` in the data store and the R2 archive (`history` days when
    set); a class the metric lacks is refused at the step; an unknown source too."""
    env["R2_ARCHIVE"] = "r2://idx"
    sources = ["gcs://a", "gcs://b", "r2://c"]
    c = ctx(tmp_path, env, steps=["non-live"], sources=sources,
            options={"non-live": {"classes": ["soft-deleted", "mpu"], "source": "metric", "history": 400}, **NL_OPTS})
    S.non_live(c, None)
    out = "<tmp>/data/l2/2026-10-16T1200/non-live"
    snap = "<tmp>/data/snapshots/sub/2026-10-16T1200/non-live.json"
    assert c.sh_impl.calls == [
        f"dt-cloud non-live -s metric -c soft-deleted,mpu -H 400 -j {snap} -o {out}/{{bucket}}.parquet "
        "-S <tmp>/data/snapshots/non-live/series.json -S r2://idx/snapshots/non-live/series.json gcs://a gcs://b",
    ]
    bad = ctx(tmp_path, env, steps=["non-live"], sources=sources,
              options={"non-live": {"classes": ["delete-marker"], "source": "metric"}, **NL_OPTS})
    with pytest.raises(ValueError) as e:
        S.non_live(bad, None)
    assert str(e.value) == "non-live: source metric has no delete-marker (it has soft-deleted, noncurrent, mpu)"
    odd = ctx(tmp_path, env, steps=["non-live"], sources=sources,
              options={"non-live": {"classes": ["mpu"], "source": "api"}, **NL_OPTS})
    with pytest.raises(ValueError) as e:
        S.non_live(odd, None)
    assert str(e.value) == "non-live: source 'api': listing or metric"


@pytest.mark.parametrize("code, msg", [
    (3, "non-live (metric): Cloud Monitoring refused the read (403) on the buckets' project: nothing measured (the scan's "
        "other outputs stand)"),
    (1, "non-live (metric) failed on gcs://a, gcs://b (the scan's other outputs stand)"),
])
def test_non_live_metric_says_when_monitoring_refuses_the_read(tmp_path, env, code, msg):
    """`dt-cloud non-live -s metric`'s exit 3 (`REFUSED`): the step's warning says Monitoring refused the read, not which
    buckets failed (gcs's six, every scan from 2026-12-08); any other failure still names them."""
    c = ctx(tmp_path, env, runner=Runner(tmp_path, codes={"dt-cloud non-live -s": code}), steps=["non-live"],
            sources=["gcs://a", "gcs://b"], options={"non-live": {"classes": ["mpu"], "source": "metric"}, **NL_OPTS})
    calls = []
    c.run.begin = lambda name: calls.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: calls.append(("end", name, rc, kw))
    S.non_live(c, None)
    assert calls == [("begin", "non-live"), ("end", "non-live", code, {"warn": True, "msg": msg, "note": None})]


def test_dups_reads_the_size_sort_and_writes_beside_the_index(tmp_path, env):
    """`dups` (listed in `steps`): `dt-cloud dups` over the scan's `bysize` sort (else its `path` sort) with the
    profile's options, both files copied beside the index (`dups.json` the skip mark); a second run skips."""
    key = tmp_path / "data/l2/2026-10-16T1200/index/G1"
    key.mkdir(parents=True)
    (key / "path-index.parquet").write_text("p")
    (key / "path-index-bysize.parquet").write_text("b")
    c = ctx(tmp_path, env, steps=["dups"], options={**NL_OPTS, "dups": {"floor": 1024, "check": 50, "mem": "8GB"}})
    S.dups(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    assert c.sh_impl.calls == [f"dt-cloud dups -d 2026-10-16T1200 -f 1024 -g 50 -m 8GB -T {w}/dups-tmp -o {w}/dups "
                               "<tmp>/data/l2/2026-10-16T1200/index/G1/path-index-bysize.parquet"]
    assert sorted(f.name for f in key.iterdir()) == ["dups.json", "dups.parquet", "path-index-bysize.parquet", "path-index.parquet"]
    again = ctx(tmp_path, env, steps=["dups"], options=NL_OPTS)
    S.dups(again, None)
    assert again.sh_impl.calls == []


def test_dups_listing_passes_each_sources_shards(tmp_path, env):
    """`options.dups.listing`: `-l` each source's raw listing shards (this scan's, under `layout.listing` in the data
    store), so copies are proven by their objects' crc32c; without a `layout.listing` (an importing profile), none."""
    key = tmp_path / "data/l2/2026-10-16T1200/index/G1"
    key.mkdir(parents=True)
    (key / "path-index.parquet").write_text("p")
    opts = {"static-names": {"gen": "s1"}, "digest": {"template": "t", "config": "c.yml"}, "dups": {"listing": True}}
    c = ctx(tmp_path, env, steps=["dups"], layout={"layer2": "l2/{scan}/", "snapshots": "sub", "listing": "listing/{scan}/"}, options=opts)
    S.dups(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    l1 = "<tmp>/data/listing/2026-10-16T1200"
    idx = "<tmp>/data/l2/2026-10-16T1200/index/G1/path-index.parquet"
    assert c.sh_impl.calls == [f"dt-cloud dups -d 2026-10-16T1200 -l {l1}/a/shard-*.parquet -l {l1}/b/shard-*.parquet "
                               f"-T {w}/dups-tmp -o {w}/dups {idx}"]
    (key / "dups.json").unlink()
    n = ctx(tmp_path, env, steps=["dups"], options={**opts, "list": {"import": True}})
    S.dups(n, None)
    assert n.sh_impl.calls == [f"dt-cloud dups -d 2026-10-16T1200 -T {w}/dups-tmp -o {w}/dups {idx}"]


def test_dups_falls_back_to_the_path_sort_and_never_fails_the_run(tmp_path, env):
    key = tmp_path / "data/l2/2026-10-16T1200/index/G1"
    key.mkdir(parents=True)
    (key / "path-index.parquet").write_text("p")
    c = ctx(tmp_path, env, Runner(tmp_path, fail=("dt-cloud dups -d",)), steps=["dups"], options=NL_OPTS)
    S.dups(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    assert c.sh_impl.calls == [f"dt-cloud dups -d 2026-10-16T1200 -T {w}/dups-tmp -o {w}/dups <tmp>/data/l2/2026-10-16T1200/index/G1/path-index.parquet"]
    assert sorted(f.name for f in key.iterdir()) == ["path-index.parquet"]


WB_OPTS = {"static-names": {"gen": "s1"}, "digest": {"template": "t", "config": "c.yml"},
           "wandb-attr": {"dir": "attr/wandb", "out": "attr/attribution-wandb.parquet", "entities": ["ent"], "run_roots": ["checkpoints", "grug"]}}
WB_LAYOUT = {"layer2": "l2/{scan}/", "snapshots": "sub", "listing": "listing/{scan}/"}
WB_ENV = {"DT_CLOUD_IDENTITIES": "gs://cfg/identities.yaml"}
WB_FILES = ["attr/attribution-wandb.parquet", "attr/wandb/refresh.json", "attr/wandb/runs-parts/ent/p__lo__hi.parquet", "attr/wandb/runs.parquet"]


class WandbRunner(Runner):
    """`Runner`, with `wandb-mine` writing `runs` rows (and a part, in the parts dir beside its `-o`) and `wandb-attr`
    writing `rows` rows, each to its `-o`; `fail_attr`: the join exits 1."""

    def __init__(self, tmp: Path, runs: int = 3, rows: int = 2, fail_attr: bool = False, **kw):
        super().__init__(tmp, **kw)
        self.runs, self.rows, self.fail_attr = runs, rows, fail_attr

    def __call__(self, argv, env, stdout=None, text=True):
        import pyarrow as pa
        import pyarrow.parquet as pq

        r = super().__call__(argv, env, stdout, text)
        cmd = argv[5] if argv[4:5] == ["dt-cloud"] else None
        if cmd == "wandb-attr" and self.fail_attr:
            return subprocess.CompletedProcess(argv, 1, "", None)
        if r.returncode == 0 and cmd in ("wandb-mine", "wandb-attr"):
            out = Path(argv[argv.index("-o") + 1])
            pq.write_table(pa.table({"id": list(range(self.runs if cmd == "wandb-mine" else self.rows))}), out)
            if cmd == "wandb-mine":
                (out.parent / "runs-parts" / "ent").mkdir(parents=True, exist_ok=True)
                (out.parent / "runs-parts" / "ent" / "p__lo__hi.parquet").write_text("part")
        return r


def wb_ctx(tmp_path, env, runner=None, scan="2026-10-16T1200", key=True, **kw):
    """A `wandb-attr` step's context at `scan` (`$WANDB_API_KEY` set unless not `key`), `kw` over its options."""
    (tmp_path / "t").mkdir(exist_ok=True)
    p = profile(tmp_path, steps=["wandb-attr"], layout=WB_LAYOUT, env=WB_ENV, options={**WB_OPTS, **kw})
    c = S.make_ctx(p, {**env, "SNAP_ID": scan, **({"WANDB_API_KEY": "k"} if key else {})})
    c.sh_impl = runner or WandbRunner(tmp_path)
    c.run = Ends()
    return c


def wb_calls(scan: str) -> list[str]:
    w, l1 = f"<tmp>/t/dt-scan/{scan}/wandb", f"<tmp>/data/listing/{scan}"
    return [f"timeout -k 60 60m dt-cloud wandb-mine -e ent -j 8 -o {w}/runs.parquet",
            f"timeout -k 60 60m dt-cloud wandb-attr -r {w}/runs.parquet -l {l1}/a/*.parquet -l {l1}/b/*.parquet -p checkpoints "
            f"-p grug -o {w}/attribution-wandb.parquet"]


def data_files(tmp_path) -> dict[str, bytes]:
    return {p.relative_to(tmp_path / "data").as_posix(): p.read_bytes() for p in sorted((tmp_path / "data").rglob("*")) if p.is_file()}


def wb_record(tmp_path) -> dict:
    """`refresh.json` without its timings."""
    return {k: v for k, v in json.loads((tmp_path / "data/attr/wandb/refresh.json").read_text()).items() if not k.endswith("_s")}


def test_wandb_attr_mines_joins_and_replaces_the_parquet_weekly(tmp_path, env):
    """`wandb-attr` (listed in `steps`): `wandb-mine` with its parts in `<dir>/runs-parts/` in the data store (through a
    link beside its output), `wandb-attr` over this scan's listings and run roots, the result copied over `out`, then
    `<dir>/runs.parquet` and `<dir>/refresh.json`; a scan under `every_days` later runs nothing, one at it runs again."""
    c = wb_ctx(tmp_path, env)
    S.wandb_attr(c, None)
    assert c.sh_impl.calls == wb_calls("2026-10-16T1200")
    assert (tmp_path / "t/dt-scan/2026-10-16T1200/wandb/runs-parts").resolve() == (tmp_path / "data/attr/wandb/runs-parts").resolve()
    assert list(data_files(tmp_path)) == WB_FILES
    assert wb_record(tmp_path) == {"scan": "2026-10-16T1200", "runs": 3, "runs_before": 0, "rows": 2}
    assert c.run.calls == [("begin", "wandb-attr"), ("end", "wandb-attr", 0, False, None)]
    soon = wb_ctx(tmp_path, env, scan="2026-10-22T1200")
    S.wandb_attr(soon, None)
    assert (soon.sh_impl.calls, soon.run.calls) == ([], [])
    week = wb_ctx(tmp_path, env, WandbRunner(tmp_path, runs=5), scan="2026-10-23T0700")
    S.wandb_attr(week, None)
    assert week.sh_impl.calls == wb_calls("2026-10-23T0700")
    assert wb_record(tmp_path) == {"scan": "2026-10-23T0700", "runs": 5, "runs_before": 3, "rows": 2}


def test_wandb_attr_keeps_the_parquet_when_the_mine_fails_or_is_short(tmp_path, env):
    """A failed mine, a mine holding fewer runs than `WANDB_FLOOR` of the last refresh's, or a failed join fails the
    phase (a warning, not the run) and leaves `out`, `runs.parquet` and `refresh.json` as they were."""
    S.wandb_attr(wb_ctx(tmp_path, env, WandbRunner(tmp_path, runs=100)), None)
    before = data_files(tmp_path)
    week = "2026-10-23T0700"
    failed = wb_ctx(tmp_path, env, WandbRunner(tmp_path, fail=("timeout -k 60",)), scan=week)
    S.wandb_attr(failed, None)
    assert failed.sh_impl.calls == wb_calls(week)[:1]
    assert failed.run.calls == [("begin", "wandb-attr"), ("end", "wandb-attr", 1, True, "W&B mine failed (the W&B attribution stays as it is)")]
    short = wb_ctx(tmp_path, env, WandbRunner(tmp_path, runs=98), scan=week)
    S.wandb_attr(short, None)
    assert short.sh_impl.calls == wb_calls(week)[:1]
    assert short.run.calls == [("begin", "wandb-attr"), ("end", "wandb-attr", 1, True, "W&B mine short (98 runs, the last refresh's 100)")]
    joins = wb_ctx(tmp_path, env, WandbRunner(tmp_path, runs=100, fail_attr=True), scan=week)
    S.wandb_attr(joins, None)
    assert joins.sh_impl.calls == wb_calls(week)
    assert joins.run.calls == [("begin", "wandb-attr"), ("end", "wandb-attr", 1, True, "W&B attribution join failed (the W&B attribution stays as it is)")]
    assert data_files(tmp_path) == before


def test_wandb_attr_needs_the_key_entities_and_its_options(tmp_path, env):
    """No `$WANDB_API_KEY`, no entities (neither `entities` nor `$WANDB_ENTITY`), or REPROC: nothing run."""
    bare = {k: v for k, v in WB_OPTS["wandb-attr"].items() if k != "entities"}
    for extra in ({}, {"REPROC": "1", "WANDB_ENTITY": "e"}):
        c = wb_ctx(tmp_path, {**env, **extra}, **{"wandb-attr": bare})
        S.wandb_attr(c, None)
        assert (c.sh_impl.calls, c.run.calls) == ([], [])
    nokey = wb_ctx(tmp_path, env, key=False)
    S.wandb_attr(nokey, None)
    assert (nokey.sh_impl.calls, nokey.run.calls) == ([], [])


def test_wandb_attr_profile_needs_dir_out_listing_and_identities(tmp_path):
    """`dir`, `out`, `layout.listing` and `env.DT_CLOUD_IDENTITIES` (`wandb-attr -i`'s roster) are required of a profile
    listing the step: it fails to load without them, not a week later in a soft step."""
    with pytest.raises(ProfileError) as e:
        profile(tmp_path, steps=["wandb-attr"], options={**WB_OPTS, "wandb-attr": {}})
    assert e.value.problems == [
        "layout.listing: required unless options.list.import is true (index reads the listings from the data store)",
        "options.wandb-attr.dir: required",
        "options.wandb-attr.out: required",
        "wandb-attr: needs layout.listing (it joins the runs to this scan's listings in the data store)",
        "wandb-attr: needs env.DT_CLOUD_IDENTITIES (the roster `wandb-attr` maps W&B users to owners by)",
    ]
    assert S.STEPS["wandb-attr"].requires(profile(tmp_path, steps=["wandb-attr"], layout=WB_LAYOUT, env=WB_ENV, options=WB_OPTS)) == []


def test_retire_layer1_passes_the_listing_layouts_shards(tmp_path, env):
    """`layer1: true`: the raw listing shards under `layout.listing` (`-1`); without a `layout.listing`, none (warned)."""
    opts = {"static-names": {"gen": "s1"}, "digest": {"template": "t", "config": "c.yml"}, "retire": {"keep": 2, "layer1": True, "store": "gs://iv"}}
    c = ctx(tmp_path, env, steps=["retire"], layout={"layer2": "l2/{scan}/", "snapshots": "sub", "listing": "listing/{scan}/"}, options=opts)
    S.retire(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200/retire"
    assert c.sh_impl.calls == [f"dt-cloud scan retire -G s1 -k 2 -L l2/{{id}}/index/{{gen}}/path-index.parquet -1 listing/{{id}}/*/shard-*.parquet "
                               f"-o gs://iv -S gs://iv -w {w} -R -s <tmp>/data"]
    n = ctx(tmp_path, env, steps=["retire"], options={**opts, "list": {"import": True}})
    S.retire(n, None)
    assert n.sh_impl.calls == [f"dt-cloud scan retire -G s1 -k 2 -L l2/{{id}}/index/{{gen}}/path-index.parquet -o gs://iv -S gs://iv -w {w} -R -s <tmp>/data"]


def test_retire_verify_jobs_passes_J(tmp_path, env):
    """`verify_jobs: N`: the scans needing verify in N shares at once (`-J N`)."""
    opts = {"list": {"import": True}, "static-names": {"gen": "s1"}, "digest": {"template": "t", "config": "c.yml"},
            "retire": {"keep": 2, "verify_jobs": 3, "store": "gs://iv"}}
    c = ctx(tmp_path, env, steps=["retire"], options=opts)
    S.retire(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200/retire"
    assert c.sh_impl.calls == [f"dt-cloud scan retire -G s1 -k 2 -L l2/{{id}}/index/{{gen}}/path-index.parquet -J 3 -o gs://iv -S gs://iv -w {w} -R -s <tmp>/data"]


def test_retire_cache_passes_the_listings_dir_cache(tmp_path, env):
    """`cache: true`: the rollup cache `path-index -c` writes under `layout.listing` (`dir-cache/`, one dir per index part
    when sharded) as `-c` templates."""
    opts = {"static-names": {"gen": "s1"}, "digest": {"template": "t", "config": "c.yml"}, "retire": {"keep": 2, "cache": True, "store": "gs://iv"}}
    c = ctx(tmp_path, env, steps=["retire"], layout={"layer2": "l2/{scan}/", "snapshots": "sub", "listing": "listing/{scan}/"}, options=opts)
    S.retire(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200/retire"
    assert c.sh_impl.calls == [f"dt-cloud scan retire -G s1 -k 2 -L l2/{{id}}/index/{{gen}}/path-index.parquet "
                               f"-c listing/{{id}}/dir-cache/*.parquet -c listing/{{id}}/dir-cache/*/*.parquet -o gs://iv -S gs://iv -w {w} -R -s <tmp>/data"]


def test_store_gc_collects_the_interval_stores_lineage_on_each_copy(tmp_path, env):
    """`store-gc` (listed in `steps`): `store-gc -t interval-store -l` on the interval store and on `$R2_ARCHIVE` when
    that's another copy; a dry run unless `execute`."""
    opts = {**NL_OPTS, "interval-store": {"store": "gs://iv"}}
    c = ctx(tmp_path, {**env, "R2_ARCHIVE": "r2://idx"}, steps=["store-gc"], options={**opts, "store-gc": {"grace": 60}})
    S.store_gc(c, None)
    assert c.sh_impl.calls == ["dt-cloud store-gc -t interval-store -l -G 60 -o gs://iv", "dt-cloud store-gc -t interval-store -l -G 60 -o r2://idx"]
    x = ctx(tmp_path, env, steps=["store-gc"], options={**opts, "store-gc": {"execute": True}})
    S.store_gc(x, None)
    assert x.sh_impl.calls == ["dt-cloud store-gc -t interval-store -l -x -o gs://iv"]


def test_store_gc_coordinates_static_copies_and_declares_secondary_pins(tmp_path, env):
    c = ctx(tmp_path, env, steps=['store-gc'], options={**NL_OPTS, 'store-gc': {
        'store': 'r2://idx', 'copies': [], 'static_store': 'gs://data', 'static_copies': ['r2://idx'],
        'static_gens': ['meta'], 'scratch': 'scratch', 'grace': 259200, 'execute': True,
    }})
    S.store_gc(c, None)
    assert c.sh_impl.calls == [
        'dt-cloud store-gc -t interval-store -l -G 259200 -x -o r2://idx',
        'dt-cloud generation-gc -t static-names -o gs://data -k meta -c r2://idx -s scratch -G 259200 -x',
    ]


def test_store_gc_collects_a_secondary_lineage_by_its_own_pointer(tmp_path, env):
    """A meta store's profile: `static_current_key` is its lineage's pointer (`generation-gc -u`), and with no interval
    store of its own named, only the static lineage is collected: `$R2_ARCHIVE` holds the primary's interval store."""
    c = ctx(tmp_path, {**env, "R2_ARCHIVE": "r2://idx"}, store="meta", skip=["interval-store", "warm-cache", "probe"], steps=['store-gc'], options={**NL_OPTS, 'store-gc': {
        'static_store': 'r2://idx', 'static_current_key': 'static-names/meta-CURRENT.json', 'static_gens': ['2026-01-01meta'],
        'scratch': 'scratch', 'execute': True,
    }})
    S.store_gc(c, None)
    assert c.sh_impl.calls == [
        'dt-cloud generation-gc -t static-names -o r2://idx -k 2026-01-01meta -u static-names/meta-CURRENT.json -s scratch -x',
    ]


def test_store_gc_executes_a_leaseless_static_lineage_without_scratch(tmp_path, env):
    """r2's primary profile: its static lineage's builder (a one-machine `static-names add`, in this scan's job) holds no
    lease, so `no_lease` executes its cleanup with `generation-gc -L` and no scratch bucket."""
    c = ctx(tmp_path, {**env, "R2_ARCHIVE": "r2://idx"}, steps=['store-gc'], options={**NL_OPTS, 'store-gc': {
        'static_store': 'r2://idx', 'static_current_key': 'static-names/primary-CURRENT.json', 'static_gens': ['2026-10-15r2b'],
        'no_lease': True, 'execute': True,
    }})
    S.store_gc(c, None)
    assert c.sh_impl.calls == [
        'dt-cloud store-gc -t interval-store -l -x -o r2://idx',
        'dt-cloud generation-gc -t static-names -o r2://idx -k 2026-10-15r2b -u static-names/primary-CURRENT.json -L -x',
    ]


def test_store_gc_defers_static_cleanup_while_a_builder_holds_the_store(tmp_path, env):
    """`generation-gc` exit `BUSY` (2026-11-14T0604: that scan's own compaction held the lease): the phase ends done with a
    note, no failure and no alert; the next scan retries."""
    c = ctx(tmp_path, env, runner=Runner(tmp_path, codes={"dt-cloud generation-gc -t": 4}), steps=['store-gc'], options={**NL_OPTS, 'store-gc': {
        'store': 'r2://idx', 'copies': [], 'static_store': 'gs://data', 'static_gens': ['meta'], 'scratch': 'scratch', 'execute': True,
    }})
    phases = []
    c.run.begin = lambda name: phases.append(("begin", name))
    c.run.end = lambda name, rc=0, **kw: phases.append(("end", name, rc, kw))
    c.run.alert = lambda level, msg: phases.append(("alert", level, msg))
    S.store_gc(c, None)
    assert phases == [("begin", "store-gc"), ("end", "store-gc", 0, {"note": S.STATIC_GC_DEFERRED})]


def test_retire_failure_warns_and_needs_its_keep(tmp_path, env):
    c = ctx(tmp_path, env, runner=Runner(tmp_path, fail=("dt-cloud scan retire",)), steps=["retire"],
            options={"list": {"import": True}, "static-names": {"gen": "s1", "store": "r2://idx"}, "digest": {"template": "t", "config": "c.yml"},
                     "retire": {"keep": 2, "store": "r2://idx"}})
    # what the verify downloaded before failing (2026-10-21: the served store filled post's disk, failing every step after)
    served = c.work / "retire" / "verify" / "served" / "path.parquet"
    served.parent.mkdir(parents=True)
    served.write_bytes(b"x")
    S.retire(c, None)
    assert c.sh_impl.calls == ["dt-cloud scan retire -G s1 -k 2 -L l2/{id}/index/{gen}/path-index.parquet -o r2://idx -S r2://idx "
                               "-w <tmp>/t/dt-scan/2026-10-16T1200/retire -R -s <tmp>/data"]
    assert not (c.work / "retire").exists()
    with pytest.raises(ValueError) as e:
        profile(tmp_path, steps=["retire"], options={"list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}, "retire": {}})
    assert str(e.value).splitlines()[1:] == [
        "  options.retire.keep: required, ≥ 1 (the newest scans never retired)",
        "  options.retire.static_gen: required unless options.static-names.gen names the static index's generation",
    ]


class AggRunner(Runner):
    """`Runner`, and `access r2-agg` writes its `-o` (unless `empty`: a collector with no reads before the scan)."""

    def __init__(self, tmp: Path, empty: bool = False, **kw):
        super().__init__(tmp, **kw)
        self.empty = empty

    def __call__(self, argv, env, stdout=None, text=True):
        if argv[:2] == ["dt-cloud", "access"] and argv[2] in ("r2-agg", "r2-sync") and not self.empty:
            out = Path(argv[argv.index("-o") + 1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(f"agg as of {argv[argv.index('-d') + 1]}")
        return super().__call__(argv, env, stdout, text)


R2_BASE = {"list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}}


def r2_ctx(tmp_path, env, runner=None):
    c = ctx(tmp_path, env, runner or AggRunner(tmp_path), steps=["access-r2"], options={
        **R2_BASE, "access-r2": {"state": "r2://logs/state.json"}})
    c.env["R2_ENDPOINT"] = "https://acct.r2.example.org"
    return c


def test_access_r2_aggregates_the_collectors_hours_to_the_scan_into_one_key(tmp_path, env):
    """`r2-agg -s` (the collector's state names each hour's current aggregate) cut at the scan, written to the task's
    work dir and then over the data store's one key (the aggregate is cumulative: every read before the scan)."""
    c = r2_ctx(tmp_path, env)
    S.access_r2(c, None)
    assert c.sh_impl.calls == ["dt-cloud access r2-agg -d 2026-10-16T1200 -o <tmp>/t/dt-scan/2026-10-16T1200/access-r2/agg.parquet -s r2://logs/state.json"]
    assert c.sh_impl.envs[0]["DISK_TREE_R2_ENDPOINT_URL"] == "https://acct.r2.example.org"
    assert sorted(p.relative_to(tmp_path / "data").as_posix() for p in (tmp_path / "data").rglob("*") if p.is_file()) == ["access/r2/agg.parquet"]
    assert (tmp_path / "data/access/r2/agg.parquet").read_text() == "agg as of 2026-10-16T1200"


def test_access_r2_keeps_the_last_aggregate_when_there_is_nothing_new_or_it_fails(tmp_path, env):
    """No reads before the scan (nothing written), or a failure: the earlier aggregate stays (valid as of its scan), and
    the step never fails the run."""
    key = tmp_path / "data/access/r2/agg.parquet"
    key.parent.mkdir(parents=True)
    key.write_text("agg as of 2026-10-15T1200")
    S.access_r2(r2_ctx(tmp_path, env, AggRunner(tmp_path, empty=True)), None)
    S.access_r2(r2_ctx(tmp_path, env, AggRunner(tmp_path, fail=("dt-cloud access r2-agg",))), None)
    assert key.read_text() == "agg as of 2026-10-15T1200"


def test_access_r2_needs_the_state(tmp_path):
    with pytest.raises(ValueError) as e:
        profile(tmp_path, steps=["access-r2"], options={**R2_BASE, "access-r2": {}})
    assert str(e.value) == "profile: options.access-r2.state: required (the collector archive's `state.json`, e.g. `r2://<archive>/state.json`)"


def test_cpu_quota_reads_cgroup_v2_then_v1(tmp_path) -> None:
    v2, v1, none, unlimited = (tmp_path / d for d in ("v2", "v1", "none", "max"))
    (v1 / "cpu").mkdir(parents=True)
    for d in (v2, none, unlimited):
        d.mkdir()
    (v2 / "cpu.max").write_text("150000 100000\n")
    (unlimited / "cpu.max").write_text("max 100000\n")
    (v1 / "cpu/cpu.cfs_quota_us").write_text("200000\n")
    (v1 / "cpu/cpu.cfs_period_us").write_text("100000\n")
    assert [S.cpu_quota(d) for d in (v2, v1, none, unlimited)] == [2, 2, None, None]


def test_nproc_is_capped_by_the_cgroup_quota(tmp_path, monkeypatch) -> None:
    (tmp_path / "cpu.max").write_text("200000 100000\n")
    monkeypatch.setattr(S.os, "sched_getaffinity", lambda _: set(range(8)), raising=False)
    capped = S.Ctx.__new__(S.Ctx)
    capped.env = {"DT_CGROUP": str(tmp_path)}
    free = S.Ctx.__new__(S.Ctx)
    free.env = {"DT_CGROUP": str(tmp_path / "absent")}
    assert [capped.nproc, free.nproc] == [2, 8]


def test_nproc_env_overrides_affinity_and_quota(tmp_path, monkeypatch) -> None:
    """`$DT_NPROC` wins over the affinity and the quota (Fargate: `cpu.max` reads `max`, the affinity lists the host's
    CPUs); anything but a positive integer is the step's failure."""
    (tmp_path / "cpu.max").write_text("max 100000\n")
    monkeypatch.setattr(S.os, "sched_getaffinity", lambda _: set(range(8)), raising=False)

    def ctx_with(**env: str) -> S.Ctx:
        c = S.Ctx.__new__(S.Ctx)
        c.env = {"DT_CGROUP": str(tmp_path), **env}
        return c

    assert [ctx_with().nproc, ctx_with(DT_NPROC="2").nproc, ctx_with(DT_NPROC=" 3\n").nproc, ctx_with(DT_NPROC="").nproc] == [8, 2, 3, 8]
    for bad in ("0", "two", "-1", "1.5"):
        with pytest.raises(S.StepFailed) as e:
            ctx_with(DT_NPROC=bad).nproc
        assert (e.value.rc, str(e.value)) == (2, f"$DT_NPROC={bad!r}: not a positive integer")


def test_path_index_reproc_rebuilds_a_missing_listing_from_the_layer_2(tmp_path, env, monkeypatch):
    """REPROC (`scan head -R`) of a scan whose listing is gone but whose layer-2 is kept (a meta store's older scans):
    that bucket's listing is rebuilt from the layer-2 (`dt-cloud l2-listing`) on local disk and read from there, not
    staged; a bucket with its listing reads it as always. Not under REPROC, a missing listing still fails."""
    mnt = tmp_path / "mnt/dvx"
    (mnt / "listing/2026-10-16T1200/east").mkdir(parents=True)
    (mnt / "listing/2026-10-16T1200/east/_SUCCESS.json").write_text("{}")
    (mnt / "listing/2026-10-16T1200/eu.parquet").write_text("l2 of eu")
    monkeypatch.setattr(S, "upload", lambda files, dest: None)
    c = gcs_ctx(tmp_path, {**env, "REPROC": "1"}, monkeypatch, index={"mode": "path-index"})
    runner = c.sh_impl

    def run(argv, env, stdout=None, text=True):
        r = runner(argv, env, stdout, text)
        if argv[:2] == ["dt-cloud", "path-index"]:
            (Path(argv[argv.index("-P") + 1]).parent / "path-index.parquet").write_text("")
            out = Path(argv[argv.index("-o") + 1])
            out.mkdir(parents=True)
            (out / "meta.json").write_text("{}")
        return r

    c.sh_impl = run
    S.index(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    assert runner.calls == [
        f"dt-cloud l2-listing -b eu <tmp>/mnt/dvx/listing/2026-10-16T1200/eu.parquet {w}/l2-listing/eu/shard-00000.parquet",
        f"dt-cloud stage -o {w}/stage /gcs/dvx/listing/2026-10-16T1200/east/*.parquet /gcs/dvx/listing/2026-10-16T1200/east/_SUCCESS.json",
        f"dt-cloud path-index -d 2026-10-16T1200 -l {w}/stage/dvx/listing/2026-10-16T1200/east/*.parquet -l {w}/l2-listing/eu/*.parquet "
        f"-o {w}/snap -c <tmp>/mnt/dvx/listing/2026-10-16T1200/dir-cache -P {w}/path-index/path-index.parquet",
    ]
    fresh = gcs_ctx(tmp_path, env, monkeypatch, index={"mode": "path-index"})
    with pytest.raises(S.StepFailed):
        S.index(fresh, None)


def test_path_index_on_a_local_data_dir_reads_in_place_and_copies_out(tmp_path, env, monkeypatch):
    """The local executor's shape (one machine, no FUSE): `data:` a dir, read in place (no `stage`), the snapshot
    annotated (`options.index.annotate`), the tiers copied into it, `path-index.parquet` last."""
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 2))
    (tmp_path / "t").mkdir(exist_ok=True)
    data = tmp_path / "data"
    p = parse({"deployment": "fix", "executor": {"kind": "local"}, "work": str(tmp_path / "work"), "data": str(data),
               "layout": {"layer2": "listing/laptop/{scan}/", "snapshots": "laptop", "listing": "capture/{scan}/"},
               "sources": ["r2://disk-tree"], "skip": ["static-names", "digest"],
               "options": {"index": {"mode": "path-index", "args": ["-g"], "age_pyramids": True,
                                     "annotate": ["disk-tree", "capture-meta", "-c", "r2://disk-tree/snapshots/laptop/{scan}/meta.json",
                                                  "{listing}/_SUCCESS.json", "{snap}/meta.json"]}}})
    (data / "capture/2026-10-16T1200/disk-tree").mkdir(parents=True)
    (data / "capture/2026-10-16T1200/disk-tree/_SUCCESS.json").write_text("{}")
    c = S.make_ctx(p, env)
    runner = Runner(tmp_path)
    copied = []
    real_copy = S.copy_atomic
    monkeypatch.setattr(S, "copy_atomic", lambda src, dst: (copied.append(dst.relative_to(data).as_posix()), real_copy(src, dst)))

    def run(argv, env, stdout=None, text=True):
        r = runner(argv, env, stdout, text)
        if argv[:2] == ["dt-cloud", "path-index"]:
            pi = Path(argv[argv.index("-P") + 1]).parent
            for n in ("path-index.parquet", "path-index-bysize.parquet"):
                (pi / n).write_text(n)
            out = Path(argv[argv.index("-o") + 1])
            out.mkdir(parents=True)
            (out / "meta.json").write_text("{}")
        if argv[:2] == ["dt-cloud", "age-pyramid"]:
            (Path(argv[argv.index("-o") + 1]) / "age-pyramid-1d.parquet").write_text("")
        return r

    c.sh_impl = run
    S.index(c, None)
    w = "<tmp>/t/dt-scan/2026-10-16T1200"
    assert runner.calls == [
        f"dt-cloud path-index -d 2026-10-16T1200 -l <tmp>/data/capture/2026-10-16T1200/disk-tree/*.parquet -o {w}/snap "
        f"-c <tmp>/data/capture/2026-10-16T1200/dir-cache -P {w}/path-index/path-index.parquet -g",
        f"disk-tree capture-meta -c r2://disk-tree/snapshots/laptop/2026-10-16T1200/meta.json "
        f"<tmp>/data/capture/2026-10-16T1200/disk-tree/_SUCCESS.json {w}/snap/meta.json",
        f"dt-cloud age-pyramid -c -t 2 -o {w}/path-index {w}/path-index/path-index.parquet",
    ]
    assert copied == [
        "listing/laptop/2026-10-16T1200/index/G1/age-pyramid-1d.parquet",
        "listing/laptop/2026-10-16T1200/index/G1/path-index-bysize.parquet",
        "listing/laptop/2026-10-16T1200/index/G1/path-index.parquet",
        "snapshots/laptop/2026-10-16T1200/meta.json",
    ]
    runner.calls.clear()
    S.index(c, None)
    assert runner.calls == []


def test_list_adopts_a_sources_listing_from_the_env(tmp_path, env, monkeypatch):
    """`sources[].listing`: `list` fetches that listing (`{env:…}` filled) instead of listing the bucket, the deployment's
    R2 endpoint handed to the reader; an unset variable fails the step."""
    (tmp_path / "t").mkdir(exist_ok=True)
    p = parse({"deployment": "fix", "executor": {"kind": "local"}, "work": str(tmp_path / "work"), "data": str(tmp_path / "data"),
               "layout": {"layer2": "listing/laptop/{scan}/", "snapshots": "laptop", "listing": "capture/{scan}/"},
               "sources": [{"uri": "r2://disk-tree", "listing": "{env:DT_CAPTURE}"}], "skip": ["static-names", "digest"],
               "options": {"index": {"mode": "path-index"}}})
    seen = []
    runner = Runner(tmp_path)

    def run(argv, env, stdout=None, text=True):
        seen.append(env.get("DISKY_R2_ENDPOINT_URL"))
        return runner(argv, env, stdout, text)

    c = S.make_ctx(p, {**env, "DT_CAPTURE": "r2://disk-tree/captures/m3/root/2026-10-16T12-00-01Z", "R2_ENDPOINT": "https://r2.example"})
    c.sh_impl = run
    S.list_source(c, "r2://disk-tree")
    assert (runner.calls, seen) == (
        ["dt-cloud fetch-listing -o <tmp>/data/capture/2026-10-16T1200/disk-tree r2://disk-tree/captures/m3/root/2026-10-16T12-00-01Z"],
        ["https://r2.example"],
    )
    unset = S.make_ctx(p, env)
    unset.sh_impl = run
    with pytest.raises(S.StepFailed) as e:
        S.list_source(unset, "r2://disk-tree")
    assert str(e.value) == "{env:DT_CAPTURE}: $DT_CAPTURE unset"


def test_cf_usage_snapshots_to_the_data_store_and_r2(tmp_path, env):
    c = ctx(tmp_path, env)
    S.cf_usage(c, None)
    assert c.sh_impl.calls == []  # no token: skipped
    env.update(**BATCH, CF_ANALYTICS_TOKEN="t", R2_ENDPOINT="https://r2.example.org", R2_BUCKET="r2b", R2_ACCESS_KEY_ID="k", R2_SECRET_ACCESS_KEY="s")
    c = ctx(tmp_path, env, options={"cf-usage": {"days": 14, "config": "/app/site/wrangler.toml"},
                                     "list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}})
    S.cf_usage(c, None)
    assert c.sh_impl.calls == [
        "dt-cloud cf-usage -c /app/site/wrangler.toml -d 14 -o <tmp>/data/snapshots/usage -o r2://r2b/snapshots/usage",
    ]
    c = ctx(tmp_path, {**env, "REPROC": "1"})
    S.cf_usage(c, None)
    assert c.sh_impl.calls == []


def test_cf_usage_failure_fails_its_phase_not_the_run(tmp_path, env):
    env.update(CF_ANALYTICS_TOKEN="t")
    c = ctx(tmp_path, env, runner=Runner(tmp_path, fail=("dt-cloud cf-usage -c",)))
    c.run = Ends()
    S.cf_usage(c, None)
    assert (c.run.calls, c.sh_impl.calls) == (
        [("begin", "cf-usage"), ("end", "cf-usage", 1, True, "cf-usage snapshots failed (the scan's outputs stand; the next run backfills)")],
        ["dt-cloud cf-usage -c site/wrangler.toml -d 7 -o <tmp>/data/snapshots/usage"],
    )


def test_soft_delete_reads_each_gcs_source_to_the_data_store_and_r2(tmp_path, env):
    """`soft-delete` (listed in `steps`): `dt-cloud soft-delete` over every `gs://` and `s3://` source's bucket (or
    `options.soft-delete.buckets`), the day's document under `snapshots/soft-delete/` in the data store and the R2
    archive; no such bucket, or REPROC: nothing run."""
    sources = ["gs://g1", "gcs://g2", {"uri": "s3://a", "endpoint": "https://s3.example.org"}]
    c = ctx(tmp_path, env, steps=["soft-delete"], sources=sources)
    S.soft_delete(c, None)
    assert c.sh_impl.calls == ["dt-cloud soft-delete -b g1 -b g2 -b s3://a -E https://s3.example.org -o <tmp>/data/snapshots/soft-delete"]
    r2 = {**env, **BATCH, "R2_ENDPOINT": "https://r2.example.org", "R2_BUCKET": "r2b", "R2_ACCESS_KEY_ID": "k", "R2_SECRET_ACCESS_KEY": "s"}
    c = ctx(tmp_path, r2, steps=["soft-delete"], sources=sources, options={
        "soft-delete": {"buckets": ["x", "y"]},
        "list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"},
    })
    S.soft_delete(c, None)
    assert c.sh_impl.calls == ["dt-cloud soft-delete -b x -b y -E https://s3.example.org -o <tmp>/data/snapshots/soft-delete -o r2://r2b/snapshots/soft-delete"]
    for none in (ctx(tmp_path, env, steps=["soft-delete"], sources=[{"uri": "r2://r", "endpoint": "https://r2.example.org"}]), ctx(tmp_path, {**env, "REPROC": "1"}, steps=["soft-delete"], sources=sources)):
        S.soft_delete(none, None)
        assert none.sh_impl.calls == []


def test_access_requesters_rolls_up_the_days_before_the_scan(tmp_path, env):
    """`access-requesters` (listed in `steps`): `dt-cloud access requesters -s` over the data store's access logs, for
    the `days` (default 2) UTC days before the scan's, oldest first, with the depth and DuckDB limits it's given;
    REPROC: nothing run."""
    c = ctx(tmp_path, env, steps=["access-requesters"])
    S.access_requesters(c, None)
    assert c.sh_impl.calls == ["dt-cloud access requesters -s -r <tmp>/data/access -D2 2026-10-14 2026-10-15"]
    c = ctx(tmp_path, env, steps=["access-requesters"], options={**NL_OPTS, "access-requesters": {"days": 1, "depth": 3, "mem": "48GB", "threads": 8}})
    S.access_requesters(c, None)
    assert c.sh_impl.calls == ["dt-cloud access requesters -s -r <tmp>/data/access -D3 -M 48GB -p 8 2026-10-15"]
    c = ctx(tmp_path, env, steps=["access-requesters"], options={**NL_OPTS, "access-requesters": {"mem": "48GB", "hourly": 3, "attribute": True}})
    S.access_requesters(c, None)
    assert c.sh_impl.calls == [
        "dt-cloud access requesters -s -r <tmp>/data/access -D2 -M 48GB 2026-10-14 2026-10-15",
        "dt-cloud access requesters -s -H -r <tmp>/data/access -D3 -M 48GB 2026-10-14 2026-10-15",
        "dt-cloud access attribute -s -r <tmp>/data/access 2026-10-14 2026-10-15",
    ]
    none = ctx(tmp_path, {**env, "REPROC": "1"}, steps=["access-requesters"])
    S.access_requesters(none, None)
    assert none.sh_impl.calls == []


def test_access_jobs_submits_the_deployments_image_for_the_days_before_the_scan(tmp_path, env):
    """`access-jobs` (listed in `steps`): `dt-cloud access jobs` under the data store's `access/jobs`, for the `days`
    (default 2) UTC days before the scan's, with `batch`'s options as its flags; REPROC: nothing run."""
    batch = {"image": "r/finelog:latest", "region": "us-central1", "cross_region": True, "env": {"MARIN_MIRROR_BUDGET_GB": "5"}}
    c = ctx(tmp_path, env, steps=["access-jobs"], options={**NL_OPTS, "access-jobs": {"batch": batch}})
    S.access_jobs(c, None)
    assert c.sh_impl.calls == ["dt-cloud access jobs -r <tmp>/data/access/jobs -i r/finelog:latest -L us-central1 -X "
                               "-e MARIN_MIRROR_BUDGET_GB=5 2026-10-14 2026-10-15"]
    none = ctx(tmp_path, {**env, "REPROC": "1"}, steps=["access-jobs"], options={**NL_OPTS, "access-jobs": {"batch": batch}})
    S.access_jobs(none, None)
    assert none.sh_impl.calls == []


def test_egress_reads_and_attributes_the_days_before_the_scan(tmp_path, env):
    """`egress` (listed in `steps`): `dt-cloud egress hosts -s` from each of `projects`, then `egress attribute -s`
    against the job tables `access-jobs` writes, both under the data store, for the `days` (default 2) UTC days before
    the scan's; a profile naming no project is refused; REPROC: nothing run."""
    c = ctx(tmp_path, env, steps=["egress"], options={**NL_OPTS, "egress": {"projects": ["p1", "p2"]}})
    S.egress(c, None)
    assert c.sh_impl.calls == [
        "dt-cloud egress hosts -s -r <tmp>/data/egress -p p1 -p p2 2026-10-14 2026-10-15",
        "dt-cloud egress attribute -s -r <tmp>/data/egress -j <tmp>/data/access/jobs 2026-10-14 2026-10-15",
    ]
    c = ctx(tmp_path, env, steps=["egress"], options={**NL_OPTS, "egress": {"projects": ["p1"], "days": 1}})
    S.egress(c, None)
    assert c.sh_impl.calls == [
        "dt-cloud egress hosts -s -r <tmp>/data/egress -p p1 2026-10-15",
        "dt-cloud egress attribute -s -r <tmp>/data/egress -j <tmp>/data/access/jobs 2026-10-15",
    ]
    bare = ctx(tmp_path, env, options=NL_OPTS).profile  # not enabling it: a profile that does is refused at parse
    assert S.STEPS["egress"].requires(bare) == [f"store {bare.store}: egress: options.egress.projects names no project to read"]
    none = ctx(tmp_path, {**env, "REPROC": "1"}, steps=["egress"], options={**NL_OPTS, "egress": {"projects": ["p1"]}})
    S.egress(none, None)
    assert none.sh_impl.calls == []


def test_quotas_writes_the_scans_table_to_the_data_store_and_r2(tmp_path, env):
    """`quotas` (listed in `steps`): `dt-cloud quota snapshot` over the digest's config and snapshots root at this scan,
    written under `snapshots/quotas/` in the data store and the R2 archive; `options.quotas.config` wins over the
    digest's; no config, or REPROC: nothing run."""
    c = ctx(tmp_path, env, steps=["quotas"], skip=["digest"], options={"list": {"import": True}, "static-names": {"profile": "sn.json"}})
    S.quotas(c, None)
    assert c.sh_impl.calls == []
    r2 = {**env, **BATCH, "R2_ENDPOINT": "https://r2.example.org", "R2_BUCKET": "r2b", "R2_ACCESS_KEY_ID": "k", "R2_SECRET_ACCESS_KEY": "s"}
    opts = {"list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "quota", "config": "d.yml"}}
    c = ctx(tmp_path, r2, steps=["quotas"], options=opts)
    S.quotas(c, None)
    c2 = ctx(tmp_path, env, steps=["quotas"], options={**opts, "quotas": {"config": "q.yml"}})
    S.quotas(c2, None)
    snap = "<tmp>/data/snapshots/quotas"
    assert c.sh_impl.calls + c2.sh_impl.calls == [
        f"dt-cloud quota snapshot -C d.yml -r <tmp>/data/snapshots/sub -s 2026-10-16T1200 -o {snap} -o r2://r2b/snapshots/quotas",
        f"dt-cloud quota snapshot -C q.yml -r <tmp>/data/snapshots/sub -s 2026-10-16T1200 -o {snap}",
    ]
    c = ctx(tmp_path, {**env, "REPROC": "1"}, steps=["quotas"], options=opts)
    S.quotas(c, None)
    assert c.sh_impl.calls == []


def test_soft_delete_failure_fails_its_phase_not_the_run(tmp_path, env):
    c = ctx(tmp_path, env, steps=["soft-delete"], sources=["gs://g1"], runner=Runner(tmp_path, fail=("dt-cloud soft-delete -b",)))
    c.run = Ends()
    S.soft_delete(c, None)
    assert (c.run.calls, c.sh_impl.calls) == (
        [("begin", "soft-delete"), ("end", "soft-delete", 1, True, "soft-delete reading failed (the scan's outputs stand; the site keeps the last one, dated)")],
        ["dt-cloud soft-delete -b g1 -o <tmp>/data/snapshots/soft-delete"],
    )


def test_gcp_cost_skipped_without_anything_to_measure(tmp_path, env):
    c = ctx(tmp_path, env)
    S.gcp_cost(c, None)
    assert c.sh_impl.calls == []  # no options, no $DISKY_LABELS: a deployment without GCP (the r2 demo)
    c = ctx(tmp_path, {**env, "DISKY_LABELS": "app=disky"})
    S.gcp_cost(c, None)
    assert c.sh_impl.calls == []  # labels without a deployment select no jobs
    c = ctx(tmp_path, {**env, "DISKY_LABELS": "app=disky,deployment=fix", "REPROC": "1"})
    S.gcp_cost(c, None)
    assert c.sh_impl.calls == []


def test_gcp_cost_snapshot_to_the_data_store_and_r2(tmp_path, env):
    env.update(DISKY_LABELS="app=disky,deployment=fix,team=t")
    c = ctx(tmp_path, env)
    S.gcp_cost(c, None)
    assert c.sh_impl.calls == [
        "dt-cloud cost -n fix -w 30d -H 1y,2y -J app=disky,deployment=fix -o <tmp>/data/snapshots/cost/gcp",
    ]
    env.update(**BATCH, R2_ENDPOINT="https://r2.example.org", R2_BUCKET="r2b", R2_ACCESS_KEY_ID="k", R2_SECRET_ACCESS_KEY="s")
    c = ctx(tmp_path, env, options={
        "gcp-cost": {"buckets": ["b1", "b2"], "bucket-labels": "deployment=fix", "job-labels": "app=disky,deployment=fix|old",
                     "locations": ["us-central1"], "project": "proj", "window": "14d", "horizons": "6m,1y", "prices": "/app/prices.yml"},
        "list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"},
    })
    S.gcp_cost(c, None)
    assert c.sh_impl.calls == [
        "dt-cloud cost -n fix -w 14d -H 6m,1y -p proj -b b1 -b b2 -l deployment=fix -J app=disky,deployment=fix|old "
        "-L us-central1 -P /app/prices.yml -o <tmp>/data/snapshots/cost/gcp -o r2://r2b/snapshots/cost/gcp",
    ]


def test_gcp_cost_failure_fails_its_phase_not_the_run(tmp_path, env):
    env.update(DISKY_LABELS="app=disky,deployment=fix")
    c = ctx(tmp_path, env, runner=Runner(tmp_path, fail=("dt-cloud cost -n",)))
    c.run = Ends()
    S.gcp_cost(c, None)
    assert (c.run.calls, c.sh_impl.calls) == (
        [("begin", "gcp-cost"), ("end", "gcp-cost", 1, True, "gcp-cost snapshot failed (the scan's outputs stand; the next run writes its day)")],
        ["dt-cloud cost -n fix -w 30d -H 1y,2y -J app=disky,deployment=fix -o <tmp>/data/snapshots/cost/gcp"],
    )


@pytest.mark.parametrize("files, want", [
    ({}, "38GB"),                                          # no cgroup files: the machine's 64 GiB
    ({"memory.max": "max\n"}, "38GB"),                     # v2 without a limit
    ({"memory.max": f"{16 * 2**30}\n"}, "9GB"),            # v2 limit below the machine
    ({"memory/memory.limit_in_bytes": f"{2**63 - 4096}\n"}, "38GB"),  # v1's unlimited
    ({"memory/memory.limit_in_bytes": f"{8 * 2**30}\n"}, "4GB"),      # v1 limit
])
def test_mem_budget(tmp_path, monkeypatch, files, want):
    """60% of the smaller of the machine's RAM and the cgroup's limit, in whole GB (DuckDB's size syntax)."""
    monkeypatch.setattr(os, "sysconf", lambda k: {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": 64 * 2**30 // 4096}[k])
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    assert S.mem_budget(tmp_path) == want


def test_mem_budget_follows_dt_mem(tmp_path, monkeypatch):
    """`$DT_MEM` stands in for the machine's RAM (Fargate's microVM reports more than the task has), still capped by a
    lower cgroup limit; a bad value is the step's failure."""
    monkeypatch.setattr(os, "sysconf", lambda k: {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": 64 * 2**30 // 4096}[k])
    (tmp_path / "memory.max").write_text("max\n")

    def ctx_with(**env: str) -> S.Ctx:
        c = S.Ctx.__new__(S.Ctx)
        c.env = {"DT_CGROUP": str(tmp_path), **env}
        return c

    assert [ctx_with().mem, ctx_with(DT_MEM="16GiB").mem, S.mem_budget(tmp_path, env={"DT_MEM": "14GiB"})] == ["38GB", "9GB", "8GB"]
    with pytest.raises(S.StepFailed) as e:
        ctx_with(DT_MEM="lots").mem
    assert (e.value.rc, str(e.value)) == (2, "$DT_MEM='lots': not a memory size (e.g. 16GiB)")


def test_import_args_mem(tmp_path, env, monkeypatch):
    """`{mem}` in `import_args` is the task machine's DuckDB budget (a profile shared by machines of every size)."""
    monkeypatch.setattr(S.Ctx, "nproc", property(lambda self: 4))
    monkeypatch.setattr(S.Ctx, "mem", property(lambda self: "9GB"))
    c = ctx(tmp_path, env, options={"list": {"import": True, "import_args": ["-e", "stream", "-j", "{nproc}", "-M", "{mem}"]},
                                    "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}})
    assert c.expand(c.opt("list", "import_args")) == ["-e", "stream", "-j", "4", "-M", "9GB"]


def test_access_r2_checkpoint_is_explicit_and_runs_in_task_scratch(tmp_path, env):
    c = ctx(tmp_path, env, AggRunner(tmp_path), steps=['access-r2'], options={
        **R2_BASE, 'access-r2': {'state': 'r2://logs/state.json', 'checkpoint': 'gs://data/access/r2/closed.parquet',
                               'verify': True, 'mem': '3GB', 'threads': 4},
    })
    S.access_r2(c, None)
    assert c.sh_impl.calls == [
        'dt-cloud access r2-sync -d 2026-10-16T1200 -o <tmp>/t/dt-scan/2026-10-16T1200/access-r2/agg.parquet -s r2://logs/state.json -c gs://data/access/r2/closed.parquet -w <tmp>/t/dt-scan/2026-10-16T1200/access-r2/checkpoint -M 3GB -p 4 -v',
    ]
    assert (tmp_path / 'data/access/r2/agg.parquet').read_text() == 'agg as of 2026-10-16T1200'


class Notes(Ends):
    """A fake run that also keeps each phase's note and alerts."""

    def end(self, name, rc=0, warn=False, msg=None, note=None, **kw):
        self.calls.append(("end", name, rc, warn, msg, note))
        return 0 if warn else rc

    def alert(self, level, message):
        self.calls.append(("alert", level, message))


def test_vm_pack_on_another_store_needs_its_own_store(tmp_path):
    """Another store's `vm-pack` writes beside its own interval store (its own pointer, a vmd tenant of its own), so its
    profile names that store; one that doesn't would write over the primary's `R2_ARCHIVE` pointer and is refused."""
    from disky_cloud.scan_profile import ProfileError

    skip = ["bucket-check", "over-time", "warm-cache", "probe", "digest"]
    base = {"list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}}
    p = profile(tmp_path, store="meta", skip=skip, steps=["vm-pack"], options={**base, "interval-store": {"store": "r2://idx/meta"}})
    assert (p.store, p.primary, p.opts("interval-store")["store"]) == ("meta", False, "r2://idx/meta")
    with pytest.raises(ProfileError) as e:
        profile(tmp_path, store="meta", skip=skip, steps=["vm-pack"], options=base)
    assert [x for x in e.value.problems if "vm-pack" in x] == [
        "store meta: vm-pack needs its own store (options.vm-pack.store or options.interval-store.store; R2_ARCHIVE is the primary's)"]


def test_vm_pack_builds_beside_the_interval_store(tmp_path, env):
    """`vm-pack` (listed in `steps`): `dt-cloud vm-pack build` over `options.vm-pack.store`, else the interval store's
    store, else `R2_ARCHIVE`; skipped (and said so) without a store or an `fsb`; nothing on REPROC."""
    fsb = {**env, "FSB": "/usr/local/bin/fsb"}
    opts = {"list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}}
    w = "<tmp>/t/dt-scan/2026-10-16T1200/vm-pack"
    runs = []
    for e, o in ((fsb, {"vm-pack": {"store": "gs://packs", "keep": 3}}), (fsb, {"interval-store": {"store": "gs://iv"}}),
                 ({**fsb, "R2_ARCHIVE": "r2://arch"}, {})):
        c = ctx(tmp_path, e, steps=["vm-pack"], options={**opts, **o})
        c.run = Notes()
        S.vm_pack(c, None)
        runs.append((c.sh_impl.calls, c.run.calls))
    done = [("begin", "vm-pack"), ("end", "vm-pack", 0, False, None, None)]
    assert runs == [
        ([f"dt-cloud vm-pack build -o gs://packs -w {w} -k 3"], done),
        ([f"dt-cloud vm-pack build -o gs://iv -w {w} -k 2"], done),
        ([f"dt-cloud vm-pack build -o r2://arch -w {w} -k 2"], done),
    ]
    skips = []
    for e in (fsb, {**env, "PATH": str(tmp_path / "empty"), "R2_ARCHIVE": "r2://arch"}):
        c = ctx(tmp_path, e, steps=["vm-pack"], options=opts)
        c.run = Notes()
        S.vm_pack(c, None)
        skips.append((c.sh_impl.calls, c.run.calls))
    no_store = "skipped (unconfigured): no store (options.vm-pack.store, options.interval-store.store or R2_ARCHIVE)"
    no_fsb = "skipped (unconfigured): no fsb in this image ($FSB or PATH)"
    assert skips == [
        ([], [("begin", "vm-pack"), ("end", "vm-pack", 0, False, None, no_store), ("alert", "warn", f"vm-pack {no_store}")]),
        ([], [("begin", "vm-pack"), ("end", "vm-pack", 0, False, None, no_fsb), ("alert", "warn", f"vm-pack {no_fsb}")]),
    ]
    c = ctx(tmp_path, {**fsb, "REPROC": "1", "R2_ARCHIVE": "r2://arch"}, steps=["vm-pack"], options=opts)
    c.run = Notes()
    S.vm_pack(c, None)
    assert (c.sh_impl.calls, c.run.calls) == ([], [])


def test_vm_pack_warms_the_vm_views_it_built(tmp_path, env):
    """A pack built here, with the job's `SITE_TOKEN`: phase `warm-vm`, `warm-cache -b vm` waiting `VM_WARM_WAIT_S` for
    the VM to serve it; `options.vm-pack.warm: false` turns it off; no warm-up after a failed build."""
    fsb = {**env, "FSB": "/usr/local/bin/fsb", "SITE_TOKEN": "tok"}
    opts = {"list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}}
    w = "<tmp>/t/dt-scan/2026-10-16T1200/vm-pack"
    build = f"dt-cloud vm-pack build -o gs://packs -w {w} -k 2"
    runs = []
    for o in ({"store": "gs://packs"}, {"store": "gs://packs", "warm": False}):
        c = ctx(tmp_path, fsb, steps=["vm-pack"], options={**opts, "vm-pack": o})
        c.run = Notes()
        S.vm_pack(c, None)
        runs.append((c.sh_impl.calls, [x[:2] for x in c.run.calls]))
    warm = f"dt-cloud warm-cache -d 2026-10-16T1200 -r {S._snap_root(c)} -b vm -v {S.VM_WARM_WAIT_S}".replace(str(tmp_path), "<tmp>")
    assert runs == [
        ([build, warm], [("begin", "vm-pack"), ("end", "vm-pack"), ("begin", "warm-vm"), ("end", "warm-vm")]),
        ([build], [("begin", "vm-pack"), ("end", "vm-pack")]),
    ]
    c = ctx(tmp_path, fsb, Runner(tmp_path, fail=("dt-cloud vm-pack build",)), steps=["vm-pack"], options={**opts, "vm-pack": {"store": "gs://packs"}})
    c.run = Notes()
    S.vm_pack(c, None)
    assert c.sh_impl.calls == [build]


def test_vm_pack_submits_its_own_batch_job(tmp_path, env):
    """`options.vm-pack.batch`: `dt-cloud vm-pack submit` (a Batch job of its own, not waited on) instead of building in
    this task, its keys as `submit`'s flags. The job's image is this task's (`$JOB_IMAGE`) unless named, so `fsb` must be
    here unless `batch.image` names another; no image at all is a skip."""
    opts = {"list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"},
            "interval-store": {"store": "gs://iv"}}
    img = {**env, "JOB_IMAGE": "r/img@sha256:ab", "FSB": "/usr/local/bin/fsb"}
    nofsb = {**env, "JOB_IMAGE": "r/img@sha256:ab", "PATH": str(tmp_path / "empty")}
    runs = []
    for e, batch in ((img, {}),
                     (img, {"machine": "n2-highmem-32", "spot": False, "region": "us-east1", "ssd_gb": 750, "cross_region": True,
                            "env": {"B": "2", "A": "1"}, "secrets": {"AWS_SECRET_ACCESS_KEY": "cw-key"}}),
                     (nofsb, {"image": "r/other:tag", "service_account": "sa@p.iam", "project": "p", "memory_mib": 60000}),
                     (nofsb, {}),
                     (env, {})):
        c = ctx(tmp_path, e, steps=["vm-pack"], options={**opts, "vm-pack": {"batch": batch, "keep": 3}})
        c.run = Notes()
        S.vm_pack(c, None)
        runs.append((c.sh_impl.calls, c.run.calls[-1]))
    done = ("end", "vm-pack", 0, False, None, None)
    sub = "dt-cloud vm-pack submit -o gs://iv -k 3"
    assert runs == [
        ([sub], done),
        ([f"{sub} -L us-east1 -m n2-highmem-32 -d 750 -S -X -e A=1 -e B=2 -s AWS_SECRET_ACCESS_KEY=cw-key"], done),
        ([f"{sub} -i r/other:tag -a sa@p.iam -P p -M 60000"], done),
        ([], ("alert", "warn", "vm-pack skipped (unconfigured): no fsb in this image ($FSB or PATH)")),
        ([], ("alert", "warn", "vm-pack skipped (unconfigured): no image for the vm-pack job (options.vm-pack.batch.image or JOB_IMAGE)")),
    ]


def test_vm_pack_batch_profile_check():
    """`options.vm-pack.batch`'s keys and types are checked when the profile is read."""
    from disky_cloud.scan_profile import ProfileError

    def problems(batch) -> str:
        d = hf_profile()
        with pytest.raises(ProfileError) as e:
            parse({"deployment": "fix", "executor": {"kind": "local"}, "work": "/w", "data": "/d",
                   **d, "steps": ["vm-pack"], "options": {**d["options"], "vm-pack": {"batch": batch}}})
        return str(e.value)
    assert [problems(b) for b in ({"machin": "x"}, {"spot": "no", "ssd_gb": True, "env": {"A": 1}}, ["x"])] == [
        "profile: options.vm-pack.batch.machin: unknown key (known: image, service_account, region, project, machine, spot, "
        "ssd_gb, memory_mib, env, secrets, cross_region, events_topic)",
        "profile:\n  options.vm-pack.batch.spot: true or false\n  options.vm-pack.batch.ssd_gb: an integer\n"
        "  options.vm-pack.batch.env: a mapping of strings",
        "profile: options.vm-pack.batch: a mapping",
    ]


def test_run_cost_saves_the_runs_report_beside_the_cost_snapshots(tmp_path, env):
    """`run-cost` (listed in `steps`): `dt-cloud scan-run cost -O` for the run (`$SCAN_RUN_ID`, else `$DT_RUN_ID`) into
    the data store's `snapshots/cost/runs` and the R2 archive's; skipped without a run id, nothing on REPROC."""
    opts = {"list": {"import": True}, "static-names": {"profile": "sn.json"}, "digest": {"template": "t", "config": "c.yml"}}
    runs = []
    for e, o in (({**env, "SCAN_RUN_ID": "cw-usage-1", "R2_ARCHIVE": "r2://arch"}, {}), ({**env, "DT_RUN_ID": "r2"}, {}), (env, {}),
                 ({**env, "SCAN_RUN_ID": "x", "REPROC": "1"}, {}), ({**env, "SCAN_RUN_ID": "b"}, {"run-cost": {"billing": "p.d.t", "days": 3}})):
        c = ctx(tmp_path, e, steps=["run-cost"], options={**opts, **o})
        c.run = Notes()
        S.run_cost(c, None)
        runs.append((c.sh_impl.calls, c.run.calls))
    done = [("begin", "run-cost"), ("end", "run-cost", 0, False, None, None)]
    assert runs == [
        (["dt-cloud scan-run cost -s 2026-10-16T1200 -r 7 -O <tmp>/data/snapshots/cost/runs -O r2://arch/snapshots/cost/runs cw-usage-1"], done),
        (["dt-cloud scan-run cost -s 2026-10-16T1200 -r 7 -O <tmp>/data/snapshots/cost/runs r2"], done),
        ([], []),
        ([], []),
        (["dt-cloud scan-run cost -s 2026-10-16T1200 -r 3 -O <tmp>/data/snapshots/cost/runs -B p.d.t b"], done),
    ]
