# cf — Cloudflare resources as code (shared toolkit)

`cfn_dashboard.py` is the shared `CfnDashboard` Pulumi component: the Cloudflare surface of a `site/` deployment that `wrangler pages deploy` doesn't own. That's the Pages project shell, its custom domain + CNAME, preview-branch aliases, the D1 database, an optional `CACHE_KV` namespace, an optional R2 serving bucket (with a publish+read token whose S3 credentials are the `r2_s3_*` outputs, unless `r2Token: false`: for a deployment whose publishers and site hold R2 credentials of their own; turning it off on a deployed stack deletes the token at the next `up`), and an optional Zero Trust Access gate. It carries no account ids, zone ids or store literals. Wrangler still fills each deploy's bindings and vars from that branch's `site/wrangler.toml`; Pulumi owns the container.

`cloud` carries only the component and its environment (`../pyproject.toml`, `../uv.lock`). Each deployment branch adds its own instance wiring next to it: a `__main__.py` (its `Store`s + account/zone config), `Pulumi.yaml` and `Pulumi.<stack>.yaml`. Those are gcs (gcs.oa.dev), cw-s3 (cw-s3.oa.dev) and m3 (disk.rbw.sh).

```bash
cd infra/cf
pulumi preview -s <stack>   # read-only; `up` is a human's call
infra/cf/run preview -s <stack>   # the same, as the IaC token: `$CF_IAC_TOKEN` (trimmed) as `CLOUDFLARE_API_TOKEN`
```

`run` is `pulumi -C infra/cf "$@"` with the Cloudflare token swapped: a deployment's direnv usually exports a D1/Pages job token as `CLOUDFLARE_API_TOKEN`, which can't manage the stack, so `run` takes `CF_IAC_TOKEN` instead (and refuses to start without it).
