-- The browser that asked for an email sign-in (`@open-athena/auth`'s `start`, its migration 0009): a hash of the random
-- value it was given in a short-lived cookie. A link opened in that browser signs in at once; anywhere else (a mail
-- scanner, another browser) it signs in only from a page the browser shows (#140). Null on rows from before this; the
-- package writes it only once the column exists (auth `7c8b520`). Apply once.
ALTER TABLE pending_auth ADD COLUMN binder_hash TEXT;
