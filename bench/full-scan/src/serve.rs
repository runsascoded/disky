//! `vmd`, VM mode's query server (specs/vm-mode.md §4–5): every tenant's slim pack mapped, each view answered whole
//! (`POST /v1/view`: its shards' partial answers merged) or as one shard's partial answer (`POST /v1/shard`), every
//! call signed under the tenant's own key. `POST /v1/sync` records a tenant's request for a pack sync (`vmd -s DIR`), which
//! the host's pack sync acts on: `vmd` never pulls a pack itself.
//!
//! Tenants hot-swap: a watcher re-reads the config and each tenant's pack file(s) every few seconds; a changed pack is
//! mapped and faulted in beside the old one, then swapped in, while the old one keeps answering requests pinned to it.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicU64;
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use hmac::{Hmac, Mac};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::cell::Cell;
use crate::merge::{merge, Tree};
use crate::pack::Pack;
use crate::query::{Expr, OwnerSel, Query, Region};
use crate::shard::{cmp_js, Floor, Hits, SRoot, ShardAnswer};
use crate::slim::SlimIndex;
use crate::slim_scan::{compile, shard_pass, SCompiled, Touched};
use crate::util::{err, Result};

type HmacSha256 = Hmac<Sha256>;

/// A request's signature may be this many seconds from the server's clock.
pub const SKEW_S: i64 = 60;

/// A tenant's pack sync is recorded (`POST /v1/sync`) at most once in this many seconds: a request within it of the last
/// recorded one records nothing.
pub const SYNC_EVERY_S: i64 = 60;

#[derive(Clone, Debug, Deserialize)]
pub struct TenantConf {
    pub name: String,
    /// One pack (split into `shards` logical shards), or a physical shard pack per shard (`fsb shard`).
    #[serde(default)]
    pub pack: Option<PathBuf>,
    #[serde(default)]
    pub packs: Vec<PathBuf>,
    #[serde(default = "one")]
    pub shards: usize,
    /// The env var holding the tenant's key (shared with its Worker's `VM_KEY`).
    pub key_env: String,
    /// The deployment's search applies the hex-run rule (specs/done/static-hex-runs.md), which `vmd`'s matching doesn't:
    /// `{min, tail}` refuses exactly the queries the rule changes (`HexRule::changes`, the Worker's `hexNote`), so a
    /// Worker that sent one anyway gets a 422, never other sums; `true` (the rule not named) refuses every search.
    #[serde(default)]
    pub hex_runs: HexRuns,
    /// Fault the pack in before serving it (default true).
    #[serde(default = "yes")]
    pub prefault: bool,
}

fn one() -> usize {
    1
}
fn yes() -> bool {
    true
}

#[derive(Clone, Debug, Deserialize)]
pub struct Conf {
    #[serde(default = "listen")]
    pub listen: String,
    #[serde(default)]
    pub threads: Option<usize>,
    /// HTTP handler threads (each request's pass runs on the shared pool).
    #[serde(default = "handlers")]
    pub handlers: usize,
    /// Seconds between checks of the config and the packs.
    #[serde(default = "watch")]
    pub watch_s: u64,
    pub tenants: Vec<TenantConf>,
}

fn listen() -> String {
    "127.0.0.1:7340".into()
}
fn handlers() -> usize {
    4
}
fn watch() -> u64 {
    5
}

impl Conf {
    pub fn read(p: &Path) -> Result<Conf> {
        let c: Conf = serde_json::from_slice(&std::fs::read(p)?)?;
        for t in &c.tenants {
            if t.pack.is_some() == !t.packs.is_empty() {
                return err(format!("tenant {}: give `pack` or `packs`", t.name));
            }
            if !t.packs.is_empty() && t.shards != 1 && t.shards != t.packs.len() {
                return err(format!("tenant {}: `shards` is the number of `packs`", t.name));
            }
        }
        Ok(c)
    }
}

/// A generation's pins, as a pack records them (`fsb pack-slim`) and a request names them.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
pub struct Pins {
    #[serde(default)]
    pub gen: String,
    #[serde(default)]
    pub manifest: String,
}

/// One tenant's packs, mapped and opened.
pub struct Loaded {
    pub pins: Pins,
    /// A whole pack (logical shards) or one per physical shard.
    pub parts: Vec<SlimIndex>,
    pub shards: usize,
    pub loaded_at: i64,
    pub bytes: u64,
    pub load_s: f64,
    /// Each pack file's (path, length, mtime): what the watcher compares.
    pub stamp: Vec<(PathBuf, u64, i64)>,
    pub conf: TenantConf,
    /// Every pack's breakdowns are trivial (`brk::plain`: no owner named, every row in class 1): a view's need no pass.
    pub plain: bool,
}

impl Loaded {
    pub fn open(t: &TenantConf, threads: usize) -> Result<Loaded> {
        let t0 = Instant::now();
        let files: Vec<PathBuf> = match &t.pack {
            Some(p) => vec![p.clone()],
            None => t.packs.clone(),
        };
        let mut parts: Vec<SlimIndex> = Vec::new();
        let mut bytes = 0;
        let mut pins: Option<Pins> = None;
        for f in &files {
            let p = Pack::open(f)?;
            if t.prefault {
                p.prefault(threads)?;
            }
            bytes += p.len();
            let ix = SlimIndex::read(&p)?;
            let pi: Pins = serde_json::from_value(ix.stats.get("pins").cloned().unwrap_or(json!({})))?;
            match &pins {
                Some(x) if x != &pi => return err(format!("tenant {}: its packs hold different generations", t.name)),
                _ => pins = Some(pi),
            }
            if parts.first().is_some_and(|p| p.classes != ix.classes) {
                return err(format!("tenant {}: its packs hold different classes", t.name));
            }
            parts.push(ix);
        }
        let plain = parts.iter().all(crate::brk::plain);
        Ok(Loaded {
            plain,
            pins: pins.unwrap_or_default(),
            shards: if files.len() > 1 { files.len() } else { t.shards.max(1) },
            parts,
            loaded_at: now(),
            bytes,
            load_s: t0.elapsed().as_secs_f64(),
            stamp: stamps(&files),
            conf: t.clone(),
        })
    }

    fn scans(&self) -> Vec<String> {
        self.parts[0].scans.iter().map(|s| s.id.clone()).collect()
    }

    /// Each class slot's class (`classes.rs`): the classes a request may name.
    fn classes(&self) -> &[u8] {
        &self.parts[0].classes
    }
}

fn stamps(files: &[PathBuf]) -> Vec<(PathBuf, u64, i64)> {
    files
        .iter()
        .map(|f| {
            let m = std::fs::metadata(f).ok();
            let mt = m.as_ref().and_then(|m| m.modified().ok()).and_then(|t| t.duration_since(UNIX_EPOCH).ok()).map_or(0, |d| d.as_nanos() as i64);
            (f.clone(), m.map_or(0, |m| m.len()), mt)
        })
        .collect()
}

pub fn now() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs() as i64
}

#[derive(Default)]
pub struct TenantState {
    pub current: Option<Arc<Loaded>>,
    /// A new pack being mapped and faulted in (its files), while `current` keeps answering.
    pub loading: bool,
    pub error: Option<String>,
}

/// The server's shared state.
pub struct Server {
    pub conf_path: PathBuf,
    pub tenants: RwLock<HashMap<String, TenantState>>,
    pub pool: rayon::ThreadPool,
    pub threads: usize,
    /// Where `POST /v1/sync` records a tenant's request for a pack sync (`vmd -s`): a file named for the tenant, which
    /// the host's pack sync watches (the VM pilot's `disky-pack-sync.path`). None: the route answers `404`.
    pub sync_dir: Option<PathBuf>,
    /// Held over one request's check and write of its tenant's file, so two at once record one.
    sync_lock: Mutex<()>,
}

/// A matcher of the Worker's `QueryAst` (`site/functions/_lib/queryAst.ts`).
#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Matcher {
    pub kind: String,
    #[serde(default)]
    pub text: String,
    #[serde(default)]
    pub start: bool,
    #[serde(default)]
    pub end: bool,
}

/// `(OR of AND-groups) AND NOT (any negative)`; an empty group is true.
#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct QueryAst {
    pub alts: Vec<Vec<Matcher>>,
    #[serde(default)]
    pub neg: Vec<Matcher>,
}

/// A tenant's hex-run rule (`TenantConf::hex_runs`): absent / `false`, the full index; `true`, some rule (every search
/// refused); `{min, tail}`, the rule.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
#[serde(untagged)]
pub enum HexRuns {
    Flag(bool),
    Rule(HexRule),
}

impl Default for HexRuns {
    fn default() -> Self {
        HexRuns::Flag(false)
    }
}

/// The static name index's hex-run rule (`site/functions/_lib/hexRuns.ts`, `cloud/src/disky_cloud/hex_runs.py`).
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct HexRule {
    pub min: usize,
    pub tail: usize,
}

impl HexRule {
    /// Whether some occurrence of literal `q` can be dropped by the rule (`hexAffected`): hex throughout, or a leading
    /// hex prefix longer than the tail. Any other literal matches exactly as in the full index.
    pub fn affected(&self, q: &str) -> bool {
        if q.is_empty() {
            return false;
        }
        let l = q.to_lowercase();
        let lead = l.bytes().take_while(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(c)).count();
        lead == l.len() || lead > self.tail
    }

    /// Whether the rule changes `q`'s matches (`hexNote`): a substring matcher, not start-anchored, not a path term,
    /// whose literal is `affected`, in any group or among the negatives.
    pub fn changes(&self, q: &QueryAst) -> bool {
        q.alts.iter().flatten().chain(&q.neg).any(|m| m.kind == "sub" && !m.start && !m.text.contains('/') && self.affected(&m.text))
    }
}

impl HexRuns {
    /// Why `q` is refused under this rule, or None.
    pub fn refuses(&self, q: &QueryAst) -> Option<&'static str> {
        match self {
            HexRuns::Flag(true) => Some("this deployment's search applies the hex-run rule, which vmd doesn't"),
            HexRuns::Rule(r) if r.changes(q) => Some("a literal this deployment's hex-run rule changes (inside long hex ids), which vmd doesn't apply"),
            _ => None,
        }
    }
}

/// The `/v1/view` and `/v1/shard` body (specs/vm-mode.md §4.2).
#[derive(Clone, Debug, Deserialize)]
pub struct ViewReq {
    pub pins: Pins,
    #[serde(default)]
    pub scan: Option<String>,
    #[serde(default)]
    pub from: Option<String>,
    #[serde(default)]
    pub to: Option<String>,
    #[serde(default)]
    pub path: String,
    #[serde(default)]
    pub q: Option<QueryAst>,
    #[serde(default)]
    pub owners: Option<OwnerSel>,
    #[serde(default)]
    pub classes: Option<Vec<u8>>,
    #[serde(default)]
    pub staged: Option<Vec<String>>,
    /// The live ledger's effective bands (specs/vm-mode.md §2.1, `query.rs`): which owner a file's bytes are under.
    #[serde(default)]
    pub owner_regions: Option<Vec<Region>>,
    pub cell: Cell,
    #[serde(default)]
    pub deadline_ms: Option<u64>,
    /// A view's ages too (each node's `mtime` and `last_read`, `merge::TreeNode`); a diff has none.
    #[serde(default)]
    pub ages: bool,
    /// A view's breakdowns too (each node's `owners`, `class_bytes`, and under a class scope `cl_objects`: `brk.rs`); a
    /// diff has none. `/v1/view` only: a shard's answer carries none.
    #[serde(default)]
    pub breakdown: bool,
    /// Also answer in the bench's flat form (`answer`), for the parity checks.
    #[serde(default)]
    pub flat: bool,
    /// `/v1/shard`: which shard, and its floor.
    #[serde(default)]
    pub shard: Option<usize>,
    #[serde(default)]
    pub floor: Option<Floor>,
}

/// A request outside the language (`422`).
pub struct Unsupported(pub String);

fn matcher(m: &Matcher) -> std::result::Result<Expr, Unsupported> {
    if m.kind != "sub" {
        return Err(Unsupported(format!("a `{}` matcher (not in the indexed-only language)", m.kind)));
    }
    // Its anchors apart from its text: a `^` or `$` the Worker parsed as a character (`"a$"`, `\^x`, a bare `$`) stays one.
    Ok(Expr::Lit { text: m.text.to_lowercase(), start: m.start, end: m.end })
}

/// The Worker's AST as the engine's expression (specs/vm-mode.md §4.4).
pub fn expr_of(a: &QueryAst) -> std::result::Result<Option<Expr>, Unsupported> {
    let and = |g: &[Matcher]| -> std::result::Result<Expr, Unsupported> {
        let xs = g.iter().map(matcher).collect::<std::result::Result<Vec<_>, _>>()?;
        Ok(if xs.len() == 1 { xs.into_iter().next().unwrap() } else { Expr::And(xs) })
    };
    let pos = if a.alts.is_empty() || a.alts.iter().any(|g| g.is_empty()) {
        None
    } else {
        let gs = a.alts.iter().map(|g| and(g)).collect::<std::result::Result<Vec<_>, _>>()?;
        Some(if gs.len() == 1 { gs.into_iter().next().unwrap() } else { Expr::Or(gs) })
    };
    let neg = if a.neg.is_empty() {
        None
    } else {
        let ns = a.neg.iter().map(matcher).collect::<std::result::Result<Vec<_>, _>>()?;
        Some(Expr::Not(Box::new(if ns.len() == 1 { ns.into_iter().next().unwrap() } else { Expr::Or(ns) })))
    };
    Ok(match (pos, neg) {
        (None, None) => None,
        (Some(p), None) => Some(p),
        (None, Some(n)) => Some(n),
        (Some(p), Some(n)) => Some(Expr::And(vec![p, n])),
    })
}

/// An HTTP answer: status, JSON body, extra headers.
pub struct Reply {
    pub status: u16,
    pub body: Value,
    pub headers: Vec<(String, String)>,
}

fn reply(status: u16, body: Value) -> Reply {
    Reply { status, body, headers: Vec::new() }
}

pub(crate) fn error(status: u16, code: &str, message: impl Into<String>) -> Reply {
    reply(status, json!({"error": code, "message": message.into()}))
}

pub fn sha256_hex(b: &[u8]) -> String {
    hex::encode(Sha256::digest(b))
}

/// The request's signed string (specs/vm-mode.md §4.3).
pub fn request_string(method: &str, path: &str, tenant: &str, ts: &str, body: &[u8]) -> String {
    format!("v1\n{method}\n{path}\n{tenant}\n{ts}\n{}", sha256_hex(body))
}

pub fn response_string(tenant: &str, ts: &str, body: &[u8]) -> String {
    format!("v1-resp\n{tenant}\n{ts}\n{}", sha256_hex(body))
}

/// Replies at least this long go out gzipped to a client that accepts it.
const GZIP_MIN: usize = 1024;

/// Whether an `Accept-Encoding` value takes gzip (a `q=0` refuses it).
fn takes_gzip(accept: &str) -> bool {
    accept.split(',').any(|e| {
        let mut parts = e.split(';').map(str::trim);
        parts.next().is_some_and(|c| c.eq_ignore_ascii_case("gzip")) && !parts.any(|p| p.replace(' ', "") == "q=0")
    })
}

/// The reply's bytes as sent, and whether they are gzipped: a body of `GZIP_MIN` or more to a client that takes gzip
/// (the Worker's fetch does, and decodes it before reading: `vmd`'s full views were 220–410 KB of JSON, 250–460 ms
/// through the tunnel for 20–35 ms of compute, 2026-11-28). The signature stays over the uncompressed body.
pub fn encode(body: &[u8], accept: Option<&str>) -> (Vec<u8>, bool) {
    use std::io::Write;
    if body.len() < GZIP_MIN || !accept.is_some_and(takes_gzip) {
        return (body.to_vec(), false);
    }
    let mut z = flate2::write::GzEncoder::new(Vec::with_capacity(body.len() / 4), flate2::Compression::fast());
    match z.write_all(body).and_then(|_| z.finish()) {
        Ok(gz) => (gz, true),
        Err(_) => (body.to_vec(), false),
    }
}

/// The reply's bytes as sent (`encode`) and the headers that say what they are: `content-type`, `content-encoding` when
/// gzipped, and `x-disky-bytes`, their length: what the Worker's `vmd-bytes` timing reads, since a proxy that re-chunks
/// a reply (the Cloudflare tunnel, on large ones) drops its `content-length`.
pub fn wire(body: &[u8], accept: Option<&str>) -> (Vec<u8>, Vec<(&'static str, String)>) {
    let (sent, gz) = encode(body, accept);
    let mut h = vec![("content-type", "application/json".to_string())];
    if gz {
        h.push(("content-encoding", "gzip".to_string()));
    }
    h.push(("x-disky-bytes", sent.len().to_string()));
    (sent, h)
}

pub fn sign(key: &[u8], s: &str) -> String {
    let mut m = HmacSha256::new_from_slice(key).expect("any key length");
    m.update(s.as_bytes());
    hex::encode(m.finalize().into_bytes())
}

fn verify(key: &[u8], s: &str, sig_hex: &str) -> bool {
    let Ok(sig) = hex::decode(sig_hex) else { return false };
    let mut m = HmacSha256::new_from_slice(key).expect("any key length");
    m.update(s.as_bytes());
    m.verify_slice(&sig).is_ok()
}

/// Whether a tenant's name is safe as a file name: ASCII letters, digits, `-`, `_` and `.`, not leading with `.`.
fn file_name(s: &str) -> bool {
    !s.is_empty() && !s.starts_with('.') && s.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b'.'))
}

fn key_of(t: &TenantConf) -> Option<Vec<u8>> {
    std::env::var(&t.key_env).ok().filter(|k| !k.is_empty()).map(|k| k.into_bytes())
}

impl Server {
    pub fn new(conf_path: PathBuf) -> Result<Arc<Server>> {
        Server::with_sync(conf_path, None)
    }

    /// `new`, recording `POST /v1/sync` requests under `sync_dir` (created now when missing: a failure is logged, never
    /// fatal, and each request tries again).
    pub fn with_sync(conf_path: PathBuf, sync_dir: Option<PathBuf>) -> Result<Arc<Server>> {
        let conf = Conf::read(&conf_path)?;
        let threads = conf.threads.unwrap_or_else(|| std::thread::available_parallelism().map(|n| n.get()).unwrap_or(1));
        let pool = rayon::ThreadPoolBuilder::new().num_threads(threads).build()?;
        if let Some(d) = &sync_dir {
            if let Err(e) = std::fs::create_dir_all(d) {
                eprintln!("vmd: sync dir {}: {e}", d.display());
            }
        }
        // Tenants load once the server listens (`run`): each `loading` (503) until its pack is mapped and faulted in.
        Ok(Arc::new(Server { conf_path, tenants: RwLock::new(HashMap::new()), pool, threads, sync_dir, sync_lock: Mutex::new(()) }))
    }

    /// Map tenant `t`'s pack(s) and swap them in; errors are kept for `status`.
    fn load(&self, t: TenantConf) {
        {
            let mut ts = self.tenants.write().unwrap();
            let e = ts.entry(t.name.clone()).or_default();
            e.loading = true;
        }
        eprintln!("vmd: loading {}", t.name);
        let r = Loaded::open(&t, self.threads);
        let mut ts = self.tenants.write().unwrap();
        let e = ts.entry(t.name.clone()).or_default();
        e.loading = false;
        match r {
            Ok(l) => {
                eprintln!("vmd: {} loaded: {:?}, {} B, {:.1} s", t.name, l.pins, l.bytes, l.load_s);
                e.current = Some(Arc::new(l));
                e.error = None;
            }
            Err(x) => {
                eprintln!("vmd: {} failed to load: {x}", t.name);
                e.error = Some(x.to_string());
            }
        }
    }

    /// One pass of the watcher: tenants added, removed, or whose pack files changed.
    pub fn watch_once(self: &Arc<Server>) {
        let conf = match Conf::read(&self.conf_path) {
            Ok(c) => c,
            Err(e) => {
                eprintln!("vmd: config unreadable, keeping the last: {e}");
                return;
            }
        };
        let names: Vec<String> = conf.tenants.iter().map(|t| t.name.clone()).collect();
        self.tenants.write().unwrap().retain(|k, _| names.contains(k));
        for t in conf.tenants {
            let changed = {
                let ts = self.tenants.read().unwrap();
                match ts.get(&t.name) {
                    None => true,
                    Some(s) if s.loading => false,
                    Some(s) => match &s.current {
                        None => s.error.is_none(),
                        Some(l) => {
                            let files: Vec<PathBuf> = t.pack.clone().map_or(t.packs.clone(), |p| vec![p]);
                            l.stamp != stamps(&files) || l.conf.shards != t.shards
                        }
                    },
                }
            };
            if changed {
                // Marked before the thread starts, so the next pass never loads it twice.
                self.tenants.write().unwrap().entry(t.name.clone()).or_default().loading = true;
                let me = self.clone();
                std::thread::spawn(move || me.load(t));
            }
        }
    }

    pub fn run(self: &Arc<Server>) -> Result<()> {
        let conf = Conf::read(&self.conf_path)?;
        let http = Arc::new(tiny_http::Server::http(&conf.listen).map_err(|e| e.to_string())?);
        eprintln!("vmd: listening on {} ({} threads)", conf.listen, self.threads);
        if let Some(d) = &self.sync_dir {
            eprintln!("vmd: recording pack sync requests under {}", d.display());
        }
        self.watch_once();
        {
            let me = self.clone();
            let every = Duration::from_secs(conf.watch_s.max(1));
            std::thread::spawn(move || loop {
                std::thread::sleep(every);
                me.watch_once();
            });
        }
        let mut hs = Vec::new();
        for _ in 0..conf.handlers.max(1) {
            let (me, http) = (self.clone(), http.clone());
            hs.push(std::thread::spawn(move || loop {
                let Ok(mut rq) = http.recv() else { break };
                let mut body = Vec::new();
                let _ = rq.as_reader().read_to_end(&mut body);
                let hdr = |n: &str| rq.headers().iter().find(|h| h.field.to_string().eq_ignore_ascii_case(n)).map(|h| h.value.as_str().to_string());
                let (tenant, ts, sig) = (hdr("x-disky-tenant"), hdr("x-disky-ts"), hdr("x-disky-sig"));
                let method = rq.method().as_str().to_uppercase();
                let path = rq.url().split('?').next().unwrap_or("").to_string();
                let (r, key) = me.handle(&method, &path, tenant.as_deref(), ts.as_deref(), sig.as_deref(), &body);
                let out = serde_json::to_vec(&r.body).unwrap();
                let (sent, own) = wire(&out, hdr("accept-encoding").as_deref());
                let mut resp = tiny_http::Response::from_data(sent).with_status_code(r.status);
                for (k, v) in own {
                    resp.add_header(tiny_http::Header::from_bytes(k.as_bytes(), v.as_bytes()).unwrap());
                }
                for (k, v) in &r.headers {
                    resp.add_header(tiny_http::Header::from_bytes(k.as_bytes(), v.as_bytes()).unwrap());
                }
                if let (Some(k), Some(t), Some(ts)) = (key, tenant.as_deref(), ts.as_deref()) {
                    resp.add_header(tiny_http::Header::from_bytes("x-disky-sig", sign(&k, &response_string(t, ts, &out)).as_bytes()).unwrap());
                }
                let _ = rq.respond(resp);
            }));
        }
        for h in hs {
            let _ = h.join();
        }
        Ok(())
    }

    /// Route and authenticate one request: the reply, and the tenant's key when the request was signed with it (the
    /// reply is then signed too).
    pub fn handle(&self, method: &str, path: &str, tenant: Option<&str>, ts: Option<&str>, sig: Option<&str>, body: &[u8]) -> (Reply, Option<Vec<u8>>) {
        if path == "/healthz" {
            return (reply(200, json!("ok")), None);
        }
        let Some(tenant) = tenant else { return (error(401, "bad-signature", "no x-disky-tenant"), None) };
        let conf = match Conf::read(&self.conf_path) {
            Ok(c) => c,
            Err(e) => return (error(500, "config", e.to_string()), None),
        };
        let Some(tc) = conf.tenants.iter().find(|t| t.name == tenant) else { return (error(404, "unknown-tenant", tenant), None) };
        let Some(key) = key_of(tc) else { return (error(503, "no-key", format!("${} unset", tc.key_env)), None) };
        let (Some(ts), Some(sig)) = (ts, sig) else { return (error(401, "bad-signature", "x-disky-ts and x-disky-sig required"), None) };
        if !verify(&key, &request_string(method, path, tenant, ts, body), sig) {
            return (error(401, "bad-signature", "signature mismatch"), None);
        }
        match ts.parse::<i64>() {
            Ok(t) if (now() - t).abs() <= SKEW_S => {}
            _ => return (error(401, "stale", format!("x-disky-ts {ts}: more than {SKEW_S} s from the server's clock")), None),
        }
        let r = match (method, path) {
            ("GET", "/v1/status") => self.status(tenant),
            ("POST", "/v1/view") | ("POST", "/v1/shard") => self.view(tenant, body, path == "/v1/shard"),
            ("POST", "/v1/merge") => merge_req(tenant, body),
            ("POST", "/v1/series") => crate::series::serve(self, tenant, body),
            ("POST", "/v1/sync") => self.sync(tenant, body, now()),
            _ => error(404, "not-found", path),
        };
        (r, Some(key))
    }

    /// `POST /v1/sync`: a request that the tenant's pack be pulled now (the Worker's, when a request names a scan newer than
    /// the tenant's pack), recorded as `<sync_dir>/<tenant>` (`{"tenant", "at", "scan"}`: `scan` the body's, when it names
    /// one) for the host's pack sync to act on. At most one is recorded in `SYNC_EVERY_S` per tenant: a later request
    /// within it records nothing (a record from the future, the clock having gone back, doesn't hold one off). `202`
    /// either way, saying whether this one was recorded (`triggered`) and when the one in effect was (`at`).
    pub fn sync(&self, tenant: &str, body: &[u8], now: i64) -> Reply {
        let Some(dir) = &self.sync_dir else { return error(404, "no-sync", "this vmd records no pack sync requests (vmd -s DIR)") };
        if !file_name(tenant) {
            return error(400, "bad-request", format!("tenant {tenant:?}: not a file name"));
        }
        let scan = serde_json::from_slice::<Value>(body).ok().and_then(|v| v.get("scan").and_then(Value::as_str).map(String::from));
        let f = dir.join(tenant);
        let _held = self.sync_lock.lock().unwrap_or_else(|e| e.into_inner());
        let last = std::fs::read(&f).ok().and_then(|b| serde_json::from_slice::<Value>(&b).ok()).and_then(|v| v["at"].as_i64());
        if let Some(at) = last.filter(|&at| (0..SYNC_EVERY_S).contains(&(now - at))) {
            return reply(202, json!({"tenant": tenant, "triggered": false, "at": at}));
        }
        let rec = json!({"tenant": tenant, "at": now, "scan": scan});
        if let Err(e) = std::fs::create_dir_all(dir).and_then(|_| std::fs::write(&f, rec.to_string())) {
            return error(500, "sync", format!("{}: {e}", f.display()));
        }
        eprintln!("vmd: {tenant}: pack sync requested{}", scan.map_or(String::new(), |s| format!(" (scan {s})")));
        reply(202, json!({"tenant": tenant, "triggered": true, "at": now}))
    }

    fn status(&self, tenant: &str) -> Reply {
        let ts = self.tenants.read().unwrap();
        let Some(s) = ts.get(tenant) else { return error(404, "unknown-tenant", tenant) };
        let state = match (&s.current, s.loading) {
            (_, true) => "loading",
            (Some(_), false) => "hot",
            (None, false) => "error",
        };
        let cur = s.current.as_ref().map(|l| json!({"pins": l.pins, "scans": l.scans().len(), "newest": l.scans().last(), "classes": l.classes(), "loaded_at": l.loaded_at, "load_s": l.load_s, "pack_bytes": l.bytes, "shards": l.shards}));
        reply(200, json!({"tenant": tenant, "state": state, "current": cur, "error": s.error}))
    }

    fn view(&self, tenant: &str, body: &[u8], one_shard: bool) -> Reply {
        let t0 = Instant::now();
        let rq: ViewReq = match serde_json::from_slice(body) {
            Ok(r) => r,
            Err(e) => return error(400, "bad-request", e.to_string()),
        };
        let (l, loading) = {
            let ts = self.tenants.read().unwrap();
            match ts.get(tenant) {
                None => return error(503, "loading", "not loaded yet"),
                Some(s) => (s.current.clone(), s.loading),
            }
        };
        let Some(l) = l.filter(|l| l.pins == rq.pins) else {
            let have = {
                let ts = self.tenants.read().unwrap();
                ts.get(tenant).and_then(|s| s.current.as_ref().map(|l| l.pins.clone()))
            };
            if loading {
                let mut r = error(503, "loading", "a new pack is loading");
                r.headers.push(("retry-after".into(), "10".into()));
                return r;
            }
            let mut r = error(409, "pins", "the loaded pack's pins differ");
            r.body["have"] = json!(have);
            return r;
        };
        if let Some(why) = rq.q.as_ref().and_then(|q| l.conf.hex_runs.refuses(q)) {
            return error(422, "unsupported", why);
        }
        let q = match rq.q.as_ref().map(expr_of).transpose() {
            Ok(q) => q.flatten(),
            Err(Unsupported(m)) => return error(422, "unsupported", m),
        };
        let mut query = Query {
            id: String::new(),
            scan: rq.scan.clone(),
            from: rq.from.clone(),
            to: rq.to.clone(),
            path: rq.path.trim_end_matches('/').to_string(),
            q,
            owners: rq.owners.clone(),
            classes: rq.classes.clone(),
            staged: rq.staged.clone(),
            owner_regions: rq.owner_regions.clone(),
            depth: 0,
            min_ppm: 0,
            cell: Some(rq.cell),
            dirs: false,
            ages: rq.ages,
            breakdown: rq.breakdown && !one_shard,
            tags: Vec::new(),
        };
        let (ga, gb) = (AtomicU64::new(0), AtomicU64::new(0));
        let mut answers: Vec<ShardAnswer> = Vec::new();
        let mut touched = Touched::default();
        let mut cut = None;
        let t_pass = Instant::now();
        // Which shards this request answers: one (`/v1/shard`), or all of them.
        let which: Vec<usize> = match (one_shard, rq.shard) {
            (true, Some(i)) if i < l.shards => vec![i],
            (true, _) => return error(400, "bad-request", format!("`shard`: 0..{}", l.shards)),
            (false, _) => (0..l.shards).collect(),
        };
        // A Δ map (`cell.measure: delta`, specs/vm-mode.md §2.3): a totals round first, whose bound the shards cut against.
        let delta = if one_shard { Ok(None) } else { crate::delta::prepass(&l.parts, l.shards, &mut query, &self.pool, self.threads) };
        let delta = match delta {
            Ok(d) => d.map(|(floor, read)| {
                touched.add(&read);
                floor
            }),
            Err(e) => return error(400, "bad-request", e.to_string()),
        };
        // Each pack's compiled query (logical shards: one pack's, once) and, for a view's breakdowns, a search's counted
        // rows in it.
        let mut compiled: Vec<SCompiled> = Vec::new();
        let mut hits: Vec<Option<Hits>> = Vec::new();
        for i in which {
            let (ix, range) = if l.parts.len() > 1 {
                (&l.parts[i], (0, l.parts[i].n_o()))
            } else {
                let n = l.parts[0].n_o();
                (&l.parts[0], (n * i / l.shards, n * (i + 1) / l.shards))
            };
            // Logical shards share one pack: its query (the search's dictionary pass, the staged spans) once. The flat
            // answer (the parity checks') lists every match root, so its shards send every one.
            if l.parts.len() > 1 || compiled.is_empty() {
                compiled.push(match self.pool.install(|| compile(ix, &query, self.threads)) {
                    Ok(c) => SCompiled { all_roots: rq.flat, ..c },
                    Err(e) => return error(400, "bad-request", e.to_string()),
                });
                hits.push(None);
            }
            let c = compiled.last().unwrap();
            let floor = if one_shard { rq.floor.unwrap_or(Floor::Local) } else { delta.unwrap_or(Floor::Local) };
            match shard_pass(ix, c, range, floor, &self.pool, &ga, &gb) {
                Ok((mut a, t, _)) => {
                    touched.add(&t);
                    if let Some(more) = a.hits.take() {
                        let h = hits.last_mut().unwrap().get_or_insert_with(Hits::default);
                        h.roots.extend(more.roots);
                        h.excl.extend(more.excl);
                    }
                    answers.push(a);
                }
                Err(e) => return error(400, "bad-request", e.to_string()),
            }
            // Every shard compiles the same folder depth and rule; the merge needs them once.
            cut.get_or_insert((c.cut, c.path.clone(), c.sb.is_some()));
        }
        let pass_ms = t_pass.elapsed().as_secs_f64() * 1e3;
        if let Some(d) = rq.deadline_ms {
            if t0.elapsed().as_millis() as u64 > d {
                return error(504, "deadline", format!("{:.0} ms > deadline {d} ms", t0.elapsed().as_secs_f64() * 1e3));
            }
        }
        let (cut, path, diff) = cut.unwrap();
        let echo = json!({"pins": l.pins, "scan": rq.scan, "from": rq.from, "to": rq.to, "path": path, "cell": rq.cell});
        if one_shard {
            let a = answers.pop().unwrap();
            let mut b = json!({"v": 1, "tenant": tenant, "shard": rq.shard, "of": l.shards, "answer": a});
            merge_obj(&mut b, &echo);
            return reply(200, b);
        }
        let t_m = Instant::now();
        let mut tree = merge(answers, &cut, &path, diff);
        let merge_ms = t_m.elapsed().as_secs_f64() * 1e3;
        // A view's breakdowns: the folder's rows once more, after the merge drew its nodes (`brk.rs`).
        let t_b = Instant::now();
        if compiled.first().is_some_and(|c| c.breakdown) {
            let ps: Vec<crate::brk::Part> = compiled.iter().zip(hits).enumerate().map(|(i, (c, h))| crate::brk::Part { ix: &l.parts[i], c, hits: h }).collect();
            match crate::brk::apply(&ps, &mut tree, &self.pool, l.plain) {
                Ok(r) => touched.rows += r,
                Err(e) => return error(400, "bad-request", e.to_string()),
            }
        }
        let brk_ms = t_b.elapsed().as_secs_f64() * 1e3;
        let total = if diff {
            json!({"bytes": tree.total[0], "objects": tree.total[1], "bytes_to": tree.total[2], "objects_to": tree.total[3]})
        } else {
            json!({"bytes": tree.total[0], "objects": tree.total[1]})
        };
        let mut b = json!({
            "v": 1, "tenant": tenant, "total": total, "nodes": tree.nodes,
            "timing": {"pass_ms": pass_ms, "merge_ms": merge_ms, "brk_ms": brk_ms, "total_ms": t0.elapsed().as_secs_f64() * 1e3, "rows": touched.rows, "dirs": touched.dirs, "shards": l.shards},
        });
        merge_obj(&mut b, &echo);
        say_capped(&mut b, &rq.cell, &tree);
        say_delta(&mut b, &tree);
        let search = query.q.is_some();
        if search {
            say_matches(&mut b, &tree);
            say_rebased(&mut b);
        }
        if rq.flat {
            b["answer"] = flat_answer(&tree);
        }
        b["tree"] = serde_json::to_value(&tree.root).unwrap();
        reply(200, b)
    }
}

/// The most match roots an answer lists beyond the ones its tree draws: the Worker's `MATCH_LIST_CAP` (`view.ts`).
pub const MATCH_LIST_CAP: usize = 200;
/// The most excluded paths an answer lists (the heaviest).
pub const EXCLUDED_CAP: usize = 1000;

/// A search's lists (specs/vm-mode.md §4.2), as the index reader's filtered answers carry them (`view.ts` `matchLists`):
/// - `match_count`: every match root's count and summed bytes and objects. A view's roots are those holding a live
///   object at its scan (counted, or excluded by the negatives), each at its sums there; a diff's, those holding one on
///   either side, each at its `to` sums where it holds one there, else its `from` ones (`view.ts` `buildDiff`'s list).
/// - `matched`: every root the tree draws, then the heaviest others (bytes, then path) up to `MATCH_LIST_CAP`, heaviest
///   first; `matches_capped` when that leaves some out. A diff's carry both sides and `on` (bit 1: listed at `from`, 2:
///   at `to`).
/// - `excluded` (a view's): the excluded paths holding a live object at its scan, in path order, at most
///   `EXCLUDED_CAP` (the heaviest; `excluded_capped`).
fn say_matches(b: &mut Value, tree: &Tree) {
    let diff = tree.diff;
    let on = |r: &SRoot| -> u8 { (r.a[1] + r.x[0] > 0) as u8 | (((r.b[1] + r.x[1] > 0) as u8) << 1) };
    let mut roots: Vec<(&SRoot, bool, u8, [u64; 2])> = tree
        .roots
        .iter()
        .filter_map(|(r, drawn)| {
            let s = on(r);
            let listed = if diff { s != 0 } else { s & 1 != 0 };
            listed.then_some((r, *drawn, s, if diff && s & 2 != 0 { r.b } else { r.a }))
        })
        .collect();
    // The roots the shards counted but didn't send (none the list could need: `slim_scan` `listable`) count too.
    let count = roots.len() + tree.roots_rest[0] as usize;
    let bytes: u64 = roots.iter().map(|x| x.3[0]).sum::<u64>() + tree.roots_rest[1];
    let objects: u64 = roots.iter().map(|x| x.3[1]).sum::<u64>() + tree.roots_rest[2];
    roots.sort_by(|x, y| y.3[0].cmp(&x.3[0]).then_with(|| cmp_js(&x.0.path, &y.0.path)));
    let capped = count > MATCH_LIST_CAP;
    let mut room = MATCH_LIST_CAP;
    let list: Vec<Value> = roots
        .iter()
        .filter(|x| {
            if !capped || x.1 {
                return true;
            }
            let keep = room > 0;
            room = room.saturating_sub(1);
            keep
        })
        .map(|(r, _, s, _)| {
            if diff {
                json!({"path": r.path, "bytes": r.a[0], "objects": r.a[1], "bytes_to": r.b[0], "objects_to": r.b[1], "on": s})
            } else {
                json!({"path": r.path, "bytes": r.a[0], "objects": r.a[1]})
            }
        })
        .collect();
    b["matched"] = json!(list);
    b["match_count"] = json!({"count": count, "bytes": bytes, "objects": objects});
    if capped {
        b["matches_capped"] = json!(true);
    }
    if !diff {
        let mut ex: Vec<&SRoot> = tree.excluded.iter().filter(|r| r.a[1] > 0).collect();
        let cut = ex.len() + tree.excluded_rest as usize > EXCLUDED_CAP;
        if cut {
            ex.sort_by(|x, y| y.a[0].cmp(&x.a[0]).then_with(|| cmp_js(&x.path, &y.path)));
            ex.truncate(EXCLUDED_CAP);
        }
        ex.sort_by(|x, y| cmp_js(&x.path, &y.path));
        b["excluded"] = json!(ex.iter().map(|r| r.path.as_str()).collect::<Vec<_>>());
        if cut {
            b["excluded_capped"] = json!(true);
        }
    }
}

/// The bench's flat answer (`Tree::answer`), and a search's every match root (`[path, bytes, objects, bytes_to,
/// objects_to, excluded objects, excluded objects at to]`) and excluded path (`[path, bytes, objects, bytes_to,
/// objects_to]`) in path order, when it has any: what the oracle checks.
fn flat_answer(tree: &Tree) -> Value {
    let mut a = serde_json::to_value(tree.answer("")).unwrap();
    if !tree.roots.is_empty() {
        a["roots"] = json!(tree.roots.iter().map(|(r, _)| json!([r.path, r.a[0], r.a[1], r.b[0], r.b[1], r.x[0], r.x[1]])).collect::<Vec<_>>());
    }
    if !tree.excluded.is_empty() {
        a["excluded"] = json!(tree.excluded.iter().map(|r| json!([r.path, r.a[0], r.a[1], r.b[0], r.b[1]])).collect::<Vec<_>>());
    }
    a
}

/// A search's answer says its tree was drawn by the rule rebased at each match root (specs/vm-mode.md §2.2, `cell.rs`):
/// `q_rebased: true`. A `vmd` that predates it draws inside a root from the folder's depth, and the Worker, finding no
/// marker, falls back (`VMD_NO_REBASE`).
fn say_rebased(b: &mut Value) {
    b["q_rebased"] = json!(true);
}

/// A capped answer (`cell.max_nodes`, specs/vm-mode.md §2.2) says so: `capped: true`, and its `cell` the rule it was
/// drawn under (`Cell::at`).
fn say_capped(b: &mut Value, cell: &Cell, tree: &Tree) {
    if let Some(c) = &tree.capped {
        b["cell"] = serde_json::to_value(cell.at(c)).unwrap();
        b["capped"] = json!(true);
    }
}

/// A Δ map's answer (specs/vm-mode.md §2.3) carries its total `G`, what its shares are of: `delta_total`.
fn say_delta(b: &mut Value, tree: &Tree) {
    if let Some(g) = tree.delta_total {
        b["delta_total"] = json!(g);
    }
}

/// `/v1/merge`'s body: shards' partial answers (from `/v1/shard`, any number of machines) and the view they answer.
#[derive(Deserialize)]
pub struct MergeReq {
    pub answers: Vec<ShardAnswer>,
    #[serde(default)]
    pub path: String,
    pub cell: Cell,
    #[serde(default)]
    pub diff: bool,
    #[serde(default)]
    pub flat: bool,
    /// The view is a search: answer its lists (`say_matches`) and draw it by the search's rule and window
    /// (`Cell::cut_for`), as `/v1/view` does. Shards' answers holding match roots are a search's whether or not it says.
    #[serde(default)]
    pub search: bool,
}

/// The merge layer behind HTTP (specs/vm-mode.md §3.2): what a merging caller runs over its shards' answers. Needs no
/// pack: the folder's depth is its path's.
fn merge_req(tenant: &str, body: &[u8]) -> Reply {
    let rq: MergeReq = match serde_json::from_slice(body) {
        Ok(r) => r,
        Err(e) => return error(400, "bad-request", e.to_string()),
    };
    let path = rq.path.trim_end_matches('/').to_string();
    let dp = if path.is_empty() { 0 } else { path.split('/').count() as u8 };
    let search = rq.search || rq.answers.iter().any(|a| !a.roots.is_empty());
    let cut = match rq.cell.cut_for(dp, search) {
        Ok(c) => c,
        Err(e) => return error(400, "bad-request", e.to_string()),
    };
    let tree = merge(rq.answers, &cut, &path, rq.diff);
    let mut b = json!({"v": 1, "tenant": tenant, "path": path, "nodes": tree.nodes, "total": tree.total});
    say_capped(&mut b, &rq.cell, &tree);
    say_delta(&mut b, &tree);
    if search {
        say_matches(&mut b, &tree);
        say_rebased(&mut b);
    }
    if rq.flat {
        b["answer"] = flat_answer(&tree);
    }
    b["tree"] = serde_json::to_value(&tree.root).unwrap();
    reply(200, b)
}

fn merge_obj(b: &mut Value, from: &Value) {
    for (k, v) in from.as_object().unwrap() {
        if !v.is_null() {
            b[k] = v.clone();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The shared table (`cloud/tests/test_hex_runs.py` writes it from the Python rule; `hexRuns.test.ts` reads it too):
    /// which literals each rule affects.
    #[test]
    fn hex_rule_affects_the_shared_tables_literals() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../site/functions/_lib/fixtures/hex-runs/cases.json");
        let cases: HashMap<String, Value> = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        let rules = [("16,8", HexRule { min: 16, tail: 8 }), ("16,0", HexRule { min: 16, tail: 0 })];
        let mut checked = 0;
        for (name, rule) in rules {
            for (q, want) in cases[name]["affected"].as_object().unwrap() {
                assert_eq!((name, q.as_str(), rule.affected(q)), (name, q.as_str(), want.as_bool().unwrap()));
                checked += 1;
            }
        }
        assert!(checked > 0);
    }

    #[test]
    fn hex_runs_refuses_what_the_rule_changes() {
        let sub = |t: &str, start: bool| Matcher { kind: "sub".into(), text: t.into(), start, end: false };
        let ast = |alts: Vec<Vec<Matcher>>, neg: Vec<Matcher>| QueryAst { alts, neg };
        let rule = HexRuns::Rule(HexRule { min: 16, tail: 8 });
        let qs = [
            ast(vec![vec![sub("data", false)]], vec![]),
            ast(vec![vec![sub("cafe", false)]], vec![]),
            ast(vec![vec![sub("cafe", true)]], vec![]),
            ast(vec![vec![sub("ab/cafe", false)]], vec![]),
            ast(vec![vec![sub("data", false)]], vec![sub("deadbeef0x", false)]),
            ast(vec![vec![sub("data", false), sub("1234", false)]], vec![]),
        ];
        // Hex throughout (`cafe`, `1234`) or a hex lead past the tail (`deadbeef0x`, in a negative too) is refused; a
        // start-anchored literal or a path term isn't (the rule never drops those).
        assert_eq!(qs.iter().map(|q| rule.refuses(q).is_some()).collect::<Vec<_>>(), [false, true, false, false, true, true]);
        assert_eq!(qs.iter().map(|q| HexRuns::Flag(true).refuses(q).is_some()).collect::<Vec<_>>(), [true; 6]);
        assert_eq!(qs.iter().map(|q| HexRuns::Flag(false).refuses(q).is_some()).collect::<Vec<_>>(), [false; 6]);
        // The config's forms.
        let conf = |j: &str| serde_json::from_str::<HexRuns>(j).unwrap();
        assert_eq!([conf("true"), conf("false"), conf(r#"{"min": 16, "tail": 8}"#)], [HexRuns::Flag(true), HexRuns::Flag(false), rule]);
    }

    fn m(t: &str) -> Matcher {
        Matcher { kind: "sub".into(), text: t.into(), start: false, end: false }
    }

    #[test]
    fn ast_to_expr() {
        let lit = |t: &str, start: bool, end: bool| Expr::Lit { text: t.into(), start, end };
        let a = QueryAst { alts: vec![vec![m("Ckpt"), Matcher { start: true, ..m("a/b") }], vec![m("x")]], neg: vec![m("tmp")] };
        let e = expr_of(&a).ok().unwrap().unwrap();
        assert_eq!(
            e,
            Expr::And(vec![
                Expr::Or(vec![Expr::And(vec![lit("ckpt", false, false), lit("a/b", true, false)]), lit("x", false, false)]),
                Expr::Not(Box::new(lit("tmp", false, false))),
            ])
        );
        let only_neg = QueryAst { alts: vec![vec![]], neg: vec![m("a"), m("b")] };
        assert_eq!(expr_of(&only_neg).ok().unwrap().unwrap(), Expr::Not(Box::new(Expr::Or(vec![lit("a", false, false), lit("b", false, false)]))));
        // `$`, `"a$"`, `\^x` as the Worker parses them: characters, never anchors; `x$` its anchor apart.
        let chars = QueryAst { alts: vec![vec![m("$")], vec![m("a$")], vec![m("^x")], vec![Matcher { end: true, ..m("x") }]], neg: vec![] };
        assert_eq!(
            expr_of(&chars).ok().unwrap().unwrap(),
            Expr::Or(vec![lit("$", false, false), lit("a$", false, false), lit("^x", false, false), lit("x", false, true)])
        );
        let re = QueryAst { alts: vec![vec![Matcher { kind: "regex".into(), ..m("x") }]], neg: vec![] };
        assert!(matches!(expr_of(&re), Err(Unsupported(_))));
    }

    #[test]
    fn match_lists_cap() {
        use crate::cell::Cell;
        // 205 roots of 1..=205 B, the tree drawing the three lightest; 1003 excluded paths, two of them not live.
        let roots: Vec<SRoot> = (1..=205u64).map(|i| SRoot { path: format!("r{i:03}"), a: [i, 1], b: [0, 0], x: [0, 0] }).collect();
        let excluded: Vec<SRoot> = (1..=1003u64).map(|i| SRoot { path: format!("x{i:04}"), a: [i, (i > 2) as u64], b: [0, 0], x: [0, 0] }).collect();
        let s = ShardAnswer { total: [21115, 205, 0, 0], roots, excluded, ..Default::default() };
        let mut t = merge(vec![s], &Cell { share_log2: Some(4), ..Cell::default() }.cut(0).unwrap(), "", false);
        for (r, d) in t.roots.iter_mut() {
            *d = r.a[0] <= 3;
        }
        let mut b = json!({});
        say_matches(&mut b, &t);
        let paths = |k: &str| -> Vec<String> { b[k].as_array().unwrap().iter().map(|m| m.get("path").unwrap_or(m).as_str().unwrap().to_string()).collect() };
        // Every drawn root, then the 200 heaviest others (205 B down to 6 B), heaviest first; the count over all 205.
        let want: Vec<String> = (6..=205u64).rev().chain([3, 2, 1]).map(|i| format!("r{i:03}")).collect();
        assert_eq!((paths("matched"), &b["match_count"], &b["matches_capped"]), (want, &json!({"count": 205, "bytes": 21115, "objects": 205}), &json!(true)));
        // The 1000 heaviest of the 1001 live excluded paths, in path order.
        let want: Vec<String> = (4..=1003u64).map(|i| format!("x{i:04}")).collect();
        assert_eq!((paths("excluded"), &b["excluded_capped"]), (want, &json!(true)));
    }

    #[test]
    fn paths_compare_as_javascript() {
        // U+FF5E sorts after U+1F600 in UTF-8 / code points, before it in UTF-16 (a surrogate pair, 0xD83D…).
        assert_eq!((cmp_js("a\u{1F600}", "a\u{FF5E}"), "a\u{1F600}".cmp("a\u{FF5E}")), (std::cmp::Ordering::Less, std::cmp::Ordering::Greater));
    }

    #[test]
    fn replies_gzip_when_taken() {
        use std::io::Read;
        let big = format!("{{\"rows\":\"{}\"}}", "x".repeat(4096)).into_bytes();
        let (z, gz) = encode(&big, Some("gzip, br"));
        let mut back = Vec::new();
        flate2::read::GzDecoder::new(&z[..]).read_to_end(&mut back).unwrap();
        assert_eq!((gz, back == big, z.len() < big.len()), (true, true, true));
        assert_eq!(encode(&big, Some("br")), (big.clone(), false));
        assert_eq!(encode(&big, Some("gzip;q=0")), (big.clone(), false));
        assert_eq!(encode(&big, None), (big.clone(), false));
        assert_eq!(encode(b"{}", Some("gzip")), (b"{}".to_vec(), false));
    }

    #[test]
    fn replies_say_their_bytes() {
        let big = format!("{{\"rows\":\"{}\"}}", "x".repeat(4096)).into_bytes();
        let (z, h) = wire(&big, Some("gzip"));
        assert_eq!(h, vec![("content-type", "application/json".to_string()), ("content-encoding", "gzip".to_string()), ("x-disky-bytes", z.len().to_string())]);
        assert_eq!((z.len() < big.len(), wire(&big, Some("gzip")).0 == z), (true, true));
        assert_eq!(wire(b"{}", Some("gzip")), (b"{}".to_vec(), vec![("content-type", "application/json".to_string()), ("x-disky-bytes", "2".to_string())]));
    }

    #[test]
    fn signatures() {
        let s = request_string("POST", "/v1/view", "gcs", "1700000000", b"{}");
        assert_eq!(s, format!("v1\nPOST\n/v1/view\ngcs\n1700000000\n{}", sha256_hex(b"{}")));
        let sig = sign(b"k", &s);
        assert!(verify(b"k", &s, &sig));
        assert!(!verify(b"k2", &s, &sig));
        assert!(!verify(b"k", &s, "zz"));
    }
}
