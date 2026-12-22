-- Friends and presence. Load with:
--   npx wrangler d1 execute maestro-friends --remote --file schema.sql
-- Safe to run again: it never drops or changes existing data.

-- id is the SHA-256 of the launcher's random secret; the secret is never stored.
CREATE TABLE IF NOT EXISTS identities (
  id         TEXT PRIMARY KEY,
  code       TEXT NOT NULL UNIQUE,
  name       TEXT NOT NULL,
  created_at INTEGER NOT NULL
) WITHOUT ROWID;

-- One row per identity, rewritten by each heartbeat. No secondary index on
-- purpose: D1 bills an extra written row for every index a write touches.
CREATE TABLE IF NOT EXISTS presence (
  id       TEXT PRIMARY KEY,
  status   TEXT NOT NULL,
  activity TEXT,
  seen_at  INTEGER NOT NULL
) WITHOUT ROWID;

-- pending: owner asked other. accepted: one row each way. blocked: owner blocked other.
CREATE TABLE IF NOT EXISTS friendships (
  owner      TEXT NOT NULL,
  other      TEXT NOT NULL,
  state      TEXT NOT NULL CHECK (state IN ('pending', 'accepted', 'blocked')),
  created_at INTEGER NOT NULL,
  PRIMARY KEY (owner, other)
) WITHOUT ROWID;

-- "Come and play": at most one per pair, holding the server the sender chose to
-- show that one friend. Worthless after a few minutes, and deleted then.
CREATE TABLE IF NOT EXISTS invites (
  recipient TEXT NOT NULL,
  sender    TEXT NOT NULL,
  activity  TEXT NOT NULL,
  sent_at   INTEGER NOT NULL,
  PRIMARY KEY (recipient, sender)
) WITHOUT ROWID;

-- "Same mods as me": at most one per pair, until the friend looks or a week is over.
-- Load this file before deploying a worker.js that has the mods action.
CREATE TABLE IF NOT EXISTS modlists (
  recipient TEXT NOT NULL,
  sender    TEXT NOT NULL,
  list      TEXT NOT NULL,
  sent_at   INTEGER NOT NULL,
  PRIMARY KEY (recipient, sender)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS friendships_other ON friendships (other, state);
