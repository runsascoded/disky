-- HELD (#135): not in `site/schema.sql` and not a pending recipe, since a pending recipe holds every deployment's
-- site release (`oa-release seal`) until it's applied, and applying it waits on Ryan's go per database. The code reads
-- a database without the table as before. With the go: `git mv` it to `site/migrations/`, regenerate `schema.sql`
-- (`dt-cloud d1-schema dump`), drop the tests' `withAcceptedIssues`, then each deployment applies it and `git rm`s it.
-- Accepted issues (specs/accepted-issues.md): a known gap in one phase of a store's scan runs, stated once as a range.
-- A row covers its phase's issues in the store's runs that started at or after `since_ts` and before `ended_ts`; those
-- runs grade `known` (☑️), not ⚠️. It ends on its own (`ended_run`: the first run whose phase did its work again; for
-- `schedule`, the first scheduled scan after `since_ts`), or by hand (`ended_by`). At most one open row per
-- `(store, phase)`, which the writes enforce.
CREATE TABLE IF NOT EXISTS accepted_issues (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  store TEXT NOT NULL,
  phase TEXT NOT NULL,          -- a step's phase name (or family, e.g. `list`), or `schedule`
  since_ts INTEGER NOT NULL,    -- the gap's start, epoch s (may be dated back)
  why TEXT NOT NULL,
  ref TEXT,                     -- a spec path or URL
  accepted_by TEXT NOT NULL,    -- who (an address, or a grant's name); `by` is an SQL keyword
  created_ts INTEGER NOT NULL,
  ended_ts INTEGER,             -- auto: the ending run's started_ts; by hand: when it was ended
  ended_run TEXT,               -- auto: the run whose phase worked again
  ended_by TEXT                 -- by hand: who ended it
);
CREATE INDEX IF NOT EXISTS accepted_issues_store ON accepted_issues (store, phase);
