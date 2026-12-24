// MaestroLauncher's friends service: a Cloudflare Worker with a D1 database.
//
// Every call is POST /v1/<action> with a JSON body and "Authorization: Bearer
// <secret>". The secret is a random value made by one launcher for one account;
// only its hash is kept. Names are whatever a launcher claims and are not
// verified. Errors are one word from a fixed list, never text to display.
//
// Privacy: a server address is only stored when the launcher sends it (the player
// opted in), only while they are online, and only accepted friends can read it.
// An invite shows it to the one friend who was invited, for a few minutes.

const TTL_SECONDS = 240;
// An unchanged heartbeat is only written down this often: every second one of a
// launcher in the background. The free plan counts written rows. Two of these and a
// lost heartbeat must fit in TTL_SECONDS.
const REWRITE_SECONDS = 90;
const INVITE_SECONDS = 300;
// Pressing Invite again this soon does not pop up a second time.
const INVITE_REPEAT_SECONDS = 30;
const MAX_INVITES = 20;
const MAX_FRIENDS = 100;
const MAX_SENT = 20;
const MAX_INBOX = 50;
const MAX_BLOCKED = 200;
const MAX_BODY = 4096;
// A list of mods waits for a friend who is not online, but not for ever.
const MODS_SECONDS = 7 * 24 * 3600;

const SECRET = /^mfs_[A-Za-z0-9_-]{43}$/;
const ID = /^[0-9a-f]{64}$/;
const CODE = /^[0-9A-HJKMNP-TV-Z]{10}$/;
const CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
const NAME = /^[A-Za-z0-9_]{1,16}$/;
const VERSION = /^[0-9][A-Za-z0-9_+. -]{0,30}[A-Za-z0-9]$/;
const PACK = /^[A-Za-z0-9_-]{1,64}$/;
// Modrinth version numbers only; the launcher checks the rest and looks them up there.
const MODS = /^MAESTRO-MODS:[0-9A-Za-z.:_+-]{10,3400}$/;
const LOADERS = ["vanilla", "fabric", "optimized", "modpack", "quilt", "forge", "neoforge"];
const KINDS = ["launcher", "playing", "singleplayer", "multiplayer"];
const STATUSES = ["online", "away", "hidden", "offline"];

class Refusal extends Error {
  constructor(status, reason) {
    super(reason);
    this.status = status;
  }
}

const reply = (status, body) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });

// ---------------------------------------------------------------- validation

// The launcher checks addresses again on arrival; this keeps bad ones from ever
// being stored, including any sent by something other than the launcher.
function publicHost(host) {
  if (typeof host !== "string" || host.length < 1 || host.length > 253) return null;
  const text = host.toLowerCase();
  const v4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(text);
  if (v4) {
    const [a, b, c, d] = v4.slice(1).map(Number);
    const canonical = [a, b, c, d].join(".") === text && Math.max(a, b, c, d) <= 255;
    const reserved =
      a === 0 || a === 10 || a === 127 || a >= 224 ||
      (a === 100 && b >= 64 && b <= 127) || (a === 169 && b === 254) ||
      (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) ||
      (a === 192 && b === 0 && (c === 0 || c === 2)) || (a === 198 && (b === 18 || b === 19)) ||
      (a === 198 && b === 51 && c === 100) || (a === 203 && b === 0 && c === 113);
    return canonical && !reserved ? text : null;
  }
  // Global unicast IPv6 only (2000::/3), without the ranges that embed IPv4.
  if (text.includes(":")) {
    if (!/^[23][0-9a-f]{3}:[0-9a-f:]{1,35}$/.test(text) || /^(2002:|2001:0{0,4}:|2001:0?db8:)/.test(text)) return null;
    try {
      return new URL(`http://[${text}]/`).hostname.slice(1, -1);
    } catch {
      return null;
    }
  }
  const name = text.endsWith(".") ? text.slice(0, -1) : text;
  const labels = name.split(".");
  if (labels.length < 2) return null;
  if (!labels.every((label) => /^[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?$/.test(label))) return null;
  if (!/^([a-z]{2,63}|xn--[a-z0-9-]{1,58}[a-z0-9])$/.test(labels[labels.length - 1])) return null;
  return /(^|\.)(local|localhost|lan|internal|intranet|home|corp|private|home\.arpa)$/.test(name) ? null : name;
}

function cleanActivity(data) {
  if (!data || typeof data !== "object" || !KINDS.includes(data.kind)) return { kind: "launcher" };
  if (data.kind === "launcher") return { kind: "launcher" };
  const clean = { kind: data.kind };
  if (typeof data.version === "string" && VERSION.test(data.version)) clean.version = data.version;
  if (LOADERS.includes(data.loader)) clean.loader = data.loader;
  if (clean.loader === "modpack" && typeof data.pack === "string" && PACK.test(data.pack)) clean.pack = data.pack;
  if (data.kind === "multiplayer" && Number.isInteger(data.port) && data.port >= 1 && data.port <= 65535) {
    const host = publicHost(data.host);
    if (host) Object.assign(clean, { host, port: data.port });
  }
  return clean;
}

const cleanName = (name) => (typeof name === "string" && NAME.test(name) ? name : "Player");

function cleanId(id, me) {
  if (typeof id !== "string" || !ID.test(id) || id === me) throw new Refusal(400, "bad_request");
  return id;
}

async function readBody(request) {
  if (Number(request.headers.get("Content-Length") || 0) > MAX_BODY) throw new Refusal(413, "bad_request");
  const text = await request.text();
  if (text.length > MAX_BODY) throw new Refusal(413, "bad_request");
  try {
    const data = JSON.parse(text);
    if (data && typeof data === "object" && !Array.isArray(data)) return data;
  } catch {
    // Falls through to the refusal below.
  }
  throw new Refusal(400, "bad_request");
}

async function hash(secret) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(secret));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function newCode() {
  // 32 letters, so the low five bits of each byte pick one without bias.
  return Array.from(crypto.getRandomValues(new Uint8Array(10)), (byte) => CODE_ALPHABET[byte & 31]).join("");
}

// -------------------------------------------------------------- rate limiting

// Per Worker instance, so approximate: it slows one noisy client down without
// spending database writes. The account's daily quota is the final limit.
const buckets = new Map();

function limit(key, perMinute, now) {
  const minute = Math.floor(now / 60);
  if (buckets.size > 10000) buckets.clear();
  const bucket = buckets.get(key);
  if (!bucket || bucket.minute !== minute) {
    buckets.set(key, { minute, count: 1 });
    return;
  }
  bucket.count += 1;
  if (bucket.count > perMinute) throw new Refusal(429, "slow_down");
}

// ------------------------------------------------------------------- actions

const actions = {
  async register({ db, me, body, now }) {
    await db
      .prepare("INSERT INTO identities (id, code, name, created_at) VALUES (?, ?, ?, ?) ON CONFLICT (id) DO NOTHING")
      .bind(me, newCode(), cleanName(body.name), now)
      .run();
    const row = await db.prepare("SELECT code FROM identities WHERE id = ?").bind(me).first();
    return { code: row.code };
  },

  async sync({ db, me, self, body, now }) {
    if (!STATUSES.includes(body.status)) throw new Refusal(400, "bad_request");
    const writes = [];
    if (body.name !== undefined && cleanName(body.name) !== self.name) {
      writes.push(db.prepare("UPDATE identities SET name = ? WHERE id = ?").bind(cleanName(body.name), me));
    }
    // Hidden and offline are stored without any activity, so nothing can leak it.
    const visible = body.status === "online" || body.status === "away";
    const activity = visible ? JSON.stringify(cleanActivity(body.activity)) : null;
    writes.push(
      db
        .prepare(
          "INSERT INTO presence (id, status, activity, seen_at) VALUES (?1, ?2, ?3, ?4) " +
            "ON CONFLICT (id) DO UPDATE SET status = ?2, activity = ?3, seen_at = ?4 " +
            // Nobody is shown when a hidden player was last here, so that is not kept up.
            `WHERE status != ?2 OR activity IS NOT ?3 OR (?2 != 'hidden' AND seen_at <= ?4 - ${REWRITE_SECONDS})`,
        )
        .bind(me, body.status, activity, now),
    );
    if (body.status === "offline") {
      writes.push(db.prepare("DELETE FROM invites WHERE sender = ?").bind(me));
      await db.batch(writes);
      return {};
    }
    const mine = db
      .prepare(
        "SELECT f.other AS id, f.state, i.name, p.status, p.activity, p.seen_at FROM friendships f " +
          "JOIN identities i ON i.id = f.other " +
          "LEFT JOIN presence p ON p.id = f.other AND f.state = 'accepted' WHERE f.owner = ?",
      )
      .bind(me);
    const inbox = db
      .prepare(
        "SELECT f.owner AS id, i.name FROM friendships f JOIN identities i ON i.id = f.owner " +
          "WHERE f.other = ?1 AND f.state = 'pending' AND NOT EXISTS " +
          "(SELECT 1 FROM friendships b WHERE b.owner = ?1 AND b.other = f.owner AND b.state = 'blocked')",
      )
      .bind(me);
    writes.push(db.prepare("DELETE FROM invites WHERE recipient = ? AND sent_at <= ?").bind(me, now - INVITE_SECONDS));
    const invited = db
      .prepare(
        "SELECT v.sender AS id, i.name, v.activity, v.sent_at FROM invites v JOIN identities i ON i.id = v.sender " +
          "JOIN friendships f ON f.owner = v.recipient AND f.other = v.sender AND f.state = 'accepted' " +
          `WHERE v.recipient = ? ORDER BY v.sent_at DESC LIMIT ${MAX_INVITES}`,
      )
      .bind(me);
    const lists = db
      .prepare(
        "SELECT m.sender AS id, i.name, m.sent_at AS at FROM modlists m JOIN identities i ON i.id = m.sender " +
          "JOIN friendships f ON f.owner = m.recipient AND f.other = m.sender AND f.state = 'accepted' " +
          `WHERE m.recipient = ? AND m.sent_at > ? ORDER BY m.sent_at DESC LIMIT ${MAX_INVITES}`,
      )
      .bind(me, now - MODS_SECONDS);
    const results = await db.batch([...writes, mine, inbox, invited, lists]);
    const [rows, requests, invites, mods] = results.slice(-4).map((result) => result.results);
    const pick = (state) => rows.filter((r) => r.state === state).map((r) => ({ id: r.id, name: r.name }));
    return {
      friends: rows
        .filter((row) => row.state === "accepted")
        .map((row) => {
          const live = row.seen_at !== null && now - row.seen_at < TTL_SECONDS;
          const shown = live && (row.status === "online" || row.status === "away");
          if (!shown) return { id: row.id, name: row.name, status: "offline" };
          return { id: row.id, name: row.name, status: row.status, activity: JSON.parse(row.activity) };
        }),
      requests,
      invites: invites.map((row) => ({ id: row.id, name: row.name, at: row.sent_at, activity: JSON.parse(row.activity) })),
      mods,
      sent: pick("pending"),
      blocked: pick("blocked"),
    };
  },

  async request({ db, me, body, now }) {
    if (typeof body.code !== "string" || !CODE.test(body.code)) throw new Refusal(400, "bad_request");
    const target = await db.prepare("SELECT id FROM identities WHERE code = ?").bind(body.code).first();
    if (!target) throw new Refusal(404, "no_such_code");
    const other = target.id;
    if (other === me) throw new Refusal(400, "self");
    const mine = await state(db, me, other);
    if (mine === "accepted") throw new Refusal(409, "already");
    if (mine === "blocked") throw new Refusal(409, "blocked");
    if (mine === "pending") return {};
    // They already asked us: both sides said yes.
    if ((await state(db, other, me)) === "pending" && (await accept(db, me, other, now))) return {};
    if ((await count(db, "owner", me, "pending")) >= MAX_SENT) throw new Refusal(409, "too_many_requests");
    if ((await count(db, "other", other, "pending")) >= MAX_INBOX) throw new Refusal(409, "inbox_full");
    // If they blocked us this waits forever, unseen, rather than revealing the block.
    await db
      .prepare("INSERT INTO friendships (owner, other, state, created_at) VALUES (?, ?, 'pending', ?) ON CONFLICT DO NOTHING")
      .bind(me, other, now)
      .run();
    return {};
  },

  async respond({ db, me, body, now }) {
    const other = cleanId(body.id, me);
    if ((await state(db, other, me)) !== "pending" || (await state(db, me, other)) === "blocked") {
      throw new Refusal(404, "gone");
    }
    if (body.accept === true) {
      if (!(await accept(db, me, other, now))) throw new Refusal(404, "gone");
      return {};
    }
    await db.prepare("DELETE FROM friendships WHERE owner = ? AND other = ? AND state = 'pending'").bind(other, me).run();
    return {};
  },

  async invite({ db, me, body, now }) {
    const other = cleanId(body.id, me);
    const activity = cleanActivity(body.activity);
    if (!activity.host) throw new Refusal(400, "bad_request");
    if ((await state(db, me, other)) !== "accepted") throw new Refusal(404, "not_friends");
    await db.batch([
      db.prepare("DELETE FROM invites WHERE sent_at <= ?").bind(now - INVITE_SECONDS),
      db
        .prepare(
          "INSERT INTO invites (recipient, sender, activity, sent_at) VALUES (?1, ?2, ?3, ?4) " +
            "ON CONFLICT (recipient, sender) DO UPDATE SET activity = ?3, sent_at = ?4 " +
            `WHERE activity != ?3 OR sent_at <= ?4 - ${INVITE_REPEAT_SECONDS}`,
        )
        .bind(other, me, JSON.stringify(activity), now),
    ]);
    return {};
  },

  // One friend gets this player's list of mods. The newest replaces the one before.
  async mods({ db, me, body, now }) {
    const other = cleanId(body.id, me);
    if (typeof body.list !== "string" || !MODS.test(body.list)) throw new Refusal(400, "bad_request");
    if ((await state(db, me, other)) !== "accepted") throw new Refusal(404, "not_friends");
    await db.batch([
      db.prepare("DELETE FROM modlists WHERE sent_at <= ?").bind(now - MODS_SECONDS),
      db
        .prepare(
          "INSERT INTO modlists (recipient, sender, list, sent_at) VALUES (?1, ?2, ?3, ?4) " +
            "ON CONFLICT (recipient, sender) DO UPDATE SET list = ?3, sent_at = ?4",
        )
        .bind(other, me, body.list, now),
    ]);
    return {};
  },

  // Read once, then gone from here.
  async takemods({ db, me, body, now }) {
    const other = cleanId(body.id, me);
    const row = await db
      .prepare("SELECT list FROM modlists WHERE recipient = ? AND sender = ? AND sent_at > ?")
      .bind(me, other, now - MODS_SECONDS)
      .first();
    if (!row || (await state(db, me, other)) !== "accepted") throw new Refusal(404, "gone");
    await db.prepare("DELETE FROM modlists WHERE recipient = ? AND sender = ?").bind(me, other).run();
    return { list: row.list };
  },

  // Both directions, but never the other side's block.
  async remove({ db, me, body }) {
    const other = cleanId(body.id, me);
    await db.batch(unlink(db, me, other));
    return {};
  },

  async block({ db, me, body, now }) {
    const other = cleanId(body.id, me);
    // Only someone we have met: ids are not otherwise guessable or useful.
    if (!(await state(db, me, other)) && !(await state(db, other, me))) throw new Refusal(404, "gone");
    if ((await count(db, "owner", me, "blocked")) >= MAX_BLOCKED) throw new Refusal(409, "too_many_requests");
    await db.batch([
      ...unlink(db, me, other),
      db
        .prepare(
          "INSERT INTO friendships (owner, other, state, created_at) VALUES (?, ?, 'blocked', ?) ON CONFLICT DO NOTHING",
        )
        .bind(me, other, now),
    ]);
    return {};
  },

  async unblock({ db, me, body }) {
    const other = cleanId(body.id, me);
    await db.prepare("DELETE FROM friendships WHERE owner = ? AND other = ? AND state = 'blocked'").bind(me, other).run();
    return {};
  },

  async code({ db, me }) {
    const code = newCode();
    await db.prepare("UPDATE identities SET code = ? WHERE id = ?").bind(code, me).run();
    return { code };
  },

  async delete({ db, me }) {
    await db.batch([
      db.prepare("DELETE FROM friendships WHERE owner = ?").bind(me),
      db.prepare("DELETE FROM friendships WHERE other = ?").bind(me),
      db.prepare("DELETE FROM invites WHERE sender = ?1 OR recipient = ?1").bind(me),
      db.prepare("DELETE FROM modlists WHERE sender = ?1 OR recipient = ?1").bind(me),
      db.prepare("DELETE FROM presence WHERE id = ?").bind(me),
      db.prepare("DELETE FROM identities WHERE id = ?").bind(me),
    ]);
    return {};
  },
};

async function state(db, owner, other) {
  const row = await db.prepare("SELECT state FROM friendships WHERE owner = ? AND other = ?").bind(owner, other).first();
  return row ? row.state : null;
}

async function count(db, column, id, wanted) {
  // column is only ever one of two literals above, never input.
  const row = await db.prepare(`SELECT COUNT(*) AS n FROM friendships WHERE ${column} = ? AND state = ?`).bind(id, wanted).first();
  return row.n;
}

// Both rows or neither, and only while the request is still there: the other player can block or
// take it back between our look and this. False when they did.
async function accept(db, me, other, now) {
  for (const id of [me, other]) {
    if ((await count(db, "owner", id, "accepted")) >= MAX_FRIENDS) throw new Refusal(409, "too_many_friends");
  }
  const both =
    "INSERT INTO friendships (owner, other, state, created_at) " +
    "SELECT a, b, 'accepted', ?3 FROM (SELECT ?1 AS a, ?2 AS b UNION ALL SELECT ?2, ?1) " +
    "WHERE EXISTS (SELECT 1 FROM friendships WHERE owner = ?2 AND other = ?1 AND state = 'pending') " +
    "AND NOT EXISTS (SELECT 1 FROM friendships WHERE owner = ?1 AND other = ?2 AND state = 'blocked') " +
    "ON CONFLICT (owner, other) DO UPDATE SET state = 'accepted' WHERE state = 'pending'";
  await db.prepare(both).bind(me, other, now).run();
  // Two clicks at once: the second changes nothing, and they are friends all the same.
  return (await state(db, me, other)) === "accepted";
}

function unlink(db, me, other) {
  return [
    db.prepare("DELETE FROM friendships WHERE owner = ? AND other = ?").bind(me, other),
    db.prepare("DELETE FROM friendships WHERE owner = ? AND other = ? AND state != 'blocked'").bind(other, me),
    db
      .prepare("DELETE FROM invites WHERE (recipient = ?1 AND sender = ?2) OR (recipient = ?2 AND sender = ?1)")
      .bind(me, other),
    db
      .prepare("DELETE FROM modlists WHERE (recipient = ?1 AND sender = ?2) OR (recipient = ?2 AND sender = ?1)")
      .bind(me, other),
  ];
}

// -------------------------------------------------------------------- routing

async function handle(request, env, now) {
  try {
    const action = /^\/v1\/([a-z]+)$/.exec(new URL(request.url).pathname)?.[1];
    if (request.method !== "POST" || !action || !Object.hasOwn(actions, action)) throw new Refusal(404, "not_found");
    const secret = (request.headers.get("Authorization") || "").replace(/^Bearer /, "");
    const ip = request.headers.get("CF-Connecting-IP") || "local";
    limit(`ip:${ip}`, 240, now);
    if (!SECRET.test(secret)) throw new Refusal(401, "unauthorized");
    const body = await readBody(request);
    const me = await hash(secret);
    limit(`id:${me}`, 60, now);
    if (action === "register") limit(`register:${ip}`, 10, now);
    if (action === "request" || action === "invite" || action === "mods") limit(`${action}:${me}`, 10, now);

    const self = action === "register" ? null : await env.DB.prepare("SELECT name FROM identities WHERE id = ?").bind(me).first();
    if (action !== "register" && !self) throw new Refusal(401, "unauthorized");
    return reply(200, await actions[action]({ db: env.DB, me, self, body, now }));
  } catch (error) {
    if (error instanceof Refusal) return reply(error.status, { error: error.message });
    // Most likely the daily quota. Say nothing about the cause to the caller.
    return reply(503, { error: "unavailable" });
  }
}

export default {
  // CLOCK is only ever set by the local test host.
  fetch: (request, env) => handle(request, env, env.CLOCK ? env.CLOCK() : Math.floor(Date.now() / 1000)),
};
