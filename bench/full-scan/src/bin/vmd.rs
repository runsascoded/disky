//! `vmd`: VM mode's query server (specs/vm-mode.md).
//!
//! ```text
//! vmd -c CONF [-s DIR]  serve CONF's tenants (JSON: listen, threads, handlers, watch_s, tenants[{name, pack | packs,
//!                       shards, key_env, hex_runs, prefault}]); each tenant's key from its `key_env`. `-s`: `POST
//!                       /v1/sync` records a tenant's request for a pack sync as `DIR/<tenant>`, for the host's pack sync
//!                       to act on (the VM pilot's `disky-pack-sync.path` watches DIR); without it, the route is a `404`
//! ```

use std::path::PathBuf;

use full_scan::serve::Server;
use full_scan::util::Result;

fn main() -> Result<()> {
    let mut it = std::env::args().skip(1);
    let mut conf = None;
    let mut sync = None;
    while let Some(a) = it.next() {
        match a.as_str() {
            "-c" => conf = it.next(),
            "-s" => sync = it.next().map(PathBuf::from),
            _ => return Err(format!("usage: vmd -c CONF [-s DIR] ({a}?)").into()),
        }
    }
    let conf = PathBuf::from(conf.ok_or("usage: vmd -c CONF [-s DIR]")?);
    Server::with_sync(conf, sync)?.run()
}
