//! `vmd`'s `POST /v1/sync` (specs/vm-pilot.md "The box"): a tenant's request for a pack sync, signed as every tenant
//! route, recorded as a file named for the tenant under `vmd -s DIR` (which the box's `disky-pack-sync.path` watches),
//! at most one in `SYNC_EVERY_S` per tenant, and `202` either way.

use std::path::{Path, PathBuf};

use full_scan::serve::{now, request_string, sign, Server, SYNC_EVERY_S};
use serde_json::{json, Value};

const KEY_ENV: &str = "VMD_KEY_SYNC_TEST";

/// A fresh scratch dir under cargo's per-target tmp.
fn scratch(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join("sync").join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

/// A config of tenants `t1` and `t2`, keyed by `KEY_ENV` (their packs are never opened: `/v1/sync` reads none).
fn conf(d: &Path) -> PathBuf {
    std::env::set_var(KEY_ENV, "k");
    let c = d.join("vmd.json");
    let tenants: Vec<Value> = ["t1", "t2"].iter().map(|t| json!({"name": t, "pack": d.join(format!("{t}.fsb")), "key_env": KEY_ENV})).collect();
    std::fs::write(&c, json!({"tenants": tenants}).to_string()).unwrap();
    c
}

/// One request signed with `key` for `tenant`, now: its status, its body, and whether its reply is signed.
fn call(srv: &Server, path: &str, tenant: &str, key: &[u8], body: &[u8]) -> (u16, Value, bool) {
    let ts = now().to_string();
    let sig = sign(key, &request_string("POST", path, tenant, &ts, body));
    let (r, k) = srv.handle("POST", path, Some(tenant), Some(ts.as_str()), Some(sig.as_str()), body);
    (r.status, r.body, k.is_some())
}

/// A tenant's recorded request, if any.
fn record(dir: &Path, tenant: &str) -> Option<Value> {
    std::fs::read(dir.join(tenant)).ok().map(|b| serde_json::from_slice(&b).unwrap())
}

#[test]
fn sync_route() {
    let d = scratch("route");
    // Under a directory that isn't there yet: `vmd` makes it at start.
    let dir = d.join("state/sync");
    let srv = Server::with_sync(conf(&d), Some(dir.clone())).unwrap();
    assert!(dir.is_dir(), "{} made at start", dir.display());

    // Signed with the tenant's key: recorded, with the scan it names, and the reply signed.
    let (status, body, signed) = call(&srv, "/v1/sync", "t1", b"k", br#"{"scan": "2026-11-30T0700"}"#);
    let at = body["at"].as_i64().unwrap();
    assert_eq!((status, body, signed), (202, json!({"tenant": "t1", "triggered": true, "at": at}), true));
    assert_eq!(record(&dir, "t1"), Some(json!({"tenant": "t1", "at": at, "scan": "2026-11-30T0700"})));
    // Again at once: nothing recorded, the first request in effect.
    assert_eq!(call(&srv, "/v1/sync", "t1", b"k", b"{}"), (202, json!({"tenant": "t1", "triggered": false, "at": at}), true));
    assert_eq!(record(&dir, "t1"), Some(json!({"tenant": "t1", "at": at, "scan": "2026-11-30T0700"})));

    // Another key, an unknown tenant: refused before the route, nothing recorded, the reply unsigned.
    assert_eq!(
        call(&srv, "/v1/sync", "t2", b"other", b"{}"),
        (401, json!({"error": "bad-signature", "message": "signature mismatch"}), false)
    );
    assert_eq!(call(&srv, "/v1/sync", "t3", b"k", b"{}"), (404, json!({"error": "unknown-tenant", "message": "t3"}), false));
    let mut files: Vec<String> = std::fs::read_dir(&dir).unwrap().map(|e| e.unwrap().file_name().into_string().unwrap()).collect();
    files.sort();
    assert_eq!(files, ["t1"]);

    // A `vmd` without `-s`: a `404` that says so, signed (the tenant's key checked).
    let plain = Server::new(conf(&d)).unwrap();
    assert_eq!(
        call(&plain, "/v1/sync", "t2", b"k", b"{}"),
        (404, json!({"error": "no-sync", "message": "this vmd records no pack sync requests (vmd -s DIR)"}), true)
    );
}

#[test]
fn sync_window() {
    let d = scratch("window");
    let dir = d.join("sync");
    let srv = Server::with_sync(conf(&d), Some(dir.clone())).unwrap();
    let t0 = 1_800_000_000;
    let ask = |tenant: &str, at: i64| -> (u16, Value) {
        let r = srv.sync(tenant, b"", at);
        (r.status, r.body)
    };
    let yes = |t: &str, at: i64| (202u16, json!({"tenant": t, "triggered": true, "at": at}));
    let no = |t: &str, at: i64| (202u16, json!({"tenant": t, "triggered": false, "at": at}));
    assert_eq!(
        [
            ask("t1", t0),
            ask("t1", t0 + 1),
            // Each tenant its own window.
            ask("t2", t0 + 1),
            ask("t1", t0 + SYNC_EVERY_S - 1),
            ask("t1", t0 + SYNC_EVERY_S),
            ask("t1", t0 + SYNC_EVERY_S + 1),
            // A record from the future (the clock went back) holds nothing off.
            ask("t1", t0),
        ],
        [yes("t1", t0), no("t1", t0), yes("t2", t0 + 1), no("t1", t0), yes("t1", t0 + SYNC_EVERY_S), no("t1", t0 + SYNC_EVERY_S), yes("t1", t0)],
    );
    // Each file holds its tenant's last recorded request (no scan named).
    assert_eq!([record(&dir, "t1"), record(&dir, "t2")], [Some(json!({"tenant": "t1", "at": t0, "scan": null})), Some(json!({"tenant": "t2", "at": t0 + 1, "scan": null}))]);

    // The directory removed meanwhile: made again.
    std::fs::remove_dir_all(&dir).unwrap();
    assert_eq!(ask("t2", t0 + 120), yes("t2", t0 + 120));
    assert_eq!(record(&dir, "t2"), Some(json!({"tenant": "t2", "at": t0 + 120, "scan": null})));

    // A name that isn't a plain file name is refused, nothing written outside the directory.
    assert_eq!(ask("../t1", t0), (400, json!({"error": "bad-request", "message": "tenant \"../t1\": not a file name"})));
    assert_eq!(ask(".t1", t0), (400, json!({"error": "bad-request", "message": "tenant \".t1\": not a file name"})));
}
