// Runs the real backend/worker.js on this PC, with SQLite standing in for D1 and
// a clock that can be moved. For scripts/test_presence_worker.py; prints its port.
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { DatabaseSync } from "node:sqlite";
import worker from "../backend/worker.js";

const sqlite = new DatabaseSync(":memory:");
sqlite.exec(readFileSync(new URL("../backend/schema.sql", import.meta.url), "utf8"));

// The small part of D1's API the Worker uses.
class Statement {
  constructor(sql, values = []) {
    this.sql = sql;
    this.values = values;
  }
  bind(...values) {
    if (values.some((value) => value === undefined)) throw new Error("D1 refuses undefined");
    return new Statement(this.sql, values);
  }
  all() {
    // D1 reuses ?1-style parameters by number, as SQLite does.
    return { results: sqlite.prepare(this.sql).all(...this.values).map((row) => ({ ...row })) };
  }
  async first() {
    return this.all().results[0] ?? null;
  }
  async run() {
    return this.all();
  }
}
// What another player does just before the next statement that starts with "INSERT INTO friendships".
let meanwhile = null;
const DB = {
  prepare(sql) {
    if (meanwhile && sql.startsWith("INSERT INTO friendships")) {
      const first = meanwhile;
      meanwhile = null;
      for (const step of first) sqlite.prepare(step.sql).run(...step.values);
    }
    return new Statement(sql);
  },
  async batch(statements) {
    sqlite.exec("BEGIN");
    try {
      const results = statements.map((statement) => statement.all());
      sqlite.exec("COMMIT");
      return results;
    } catch (error) {
      sqlite.exec("ROLLBACK");
      throw error;
    }
  },
};

let now = 1_800_000_000;
let broken = false;
const control = {
  advance: (data) => (now += data.seconds),
  dump: () => ["identities", "presence", "friendships", "invites", "modlists"].map((table) => sqlite.prepare(`SELECT * FROM ${table}`).all()),
  writes: () => sqlite.prepare("SELECT total_changes() AS n").get().n,
  break: (data) => (broken = data.on),
  meanwhile: (data) => ((meanwhile = data.steps), null),
};

createServer(async (incoming, outgoing) => {
  const chunks = [];
  for await (const chunk of incoming) chunks.push(chunk);
  const body = Buffer.concat(chunks);
  const name = incoming.url.slice(2);
  if (incoming.url.startsWith("/_") && Object.hasOwn(control, name)) {
    outgoing.end(JSON.stringify(control[name](JSON.parse(body)) ?? null));
    return;
  }
  const request = new Request(`http://localhost${incoming.url}`, {
    method: incoming.method,
    headers: incoming.headers,
    body: ["GET", "HEAD"].includes(incoming.method) ? undefined : body,
  });
  const response = await worker.fetch(request, { DB: broken ? null : DB, CLOCK: () => now });
  outgoing.writeHead(response.status, Object.fromEntries(response.headers));
  outgoing.end(Buffer.from(await response.arrayBuffer()));
}).listen(0, "127.0.0.1", function () {
  console.log(this.address().port);
});
