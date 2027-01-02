/**
 * The chats buffer file (chats.ndjson): the one writer of it, kept free of Baileys
 * so it runs under plain Node in the test suite.
 *
 * The reader folds the file to one name and type per identity plus an alias map, so
 * a row that changes neither is never appended, and the rows an older history no
 * longer needs are dropped when the sidecar starts.
 */

import {
  appendFileSync,
  closeSync,
  copyFileSync,
  existsSync,
  fsyncSync,
  openSync,
  readFileSync,
  readSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";

const CHATS_NAME = "chats.ndjson";
const BACKUP_NAME = "chats.ndjson.before-first-compaction.bak";
// Records when the first trim happened: it stops a second backup, and tells the
// Python side which scans read the trimmed file. Read by src/connector/sidecar.py.
const MARKER_NAME = "chats-compaction.json";
const NEWLINE = 0x0a;
const CHUNK_BYTES = 1 << 20;
// A reader holding the file open blocks the swap on Windows; a full read takes a
// few seconds, so ten one-second tries outlast it.
const SWAP_ATTEMPTS = 10;
const SWAP_RETRY_MS = 1000;
// An unclean read-back keeps the backup this long, long enough to notice and recover.
const BACKUP_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;

/** Call `onLine` for every non-empty line, without loading the file whole. */
function eachLine(path, onLine) {
  const fd = openSync(path, "r");
  try {
    const chunk = Buffer.alloc(CHUNK_BYTES);
    let rest = Buffer.alloc(0);
    let read;
    while ((read = readSync(fd, chunk, 0, chunk.length, null)) > 0) {
      // Split on the newline byte, so a character cut by the chunk edge stays whole.
      const data = Buffer.concat([rest, chunk.subarray(0, read)]);
      let start = 0;
      let end;
      while ((end = data.indexOf(NEWLINE, start)) !== -1) {
        const line = data.toString("utf-8", start, end);
        if (line.trim()) onLine(line);
        start = end + 1;
      }
      rest = Buffer.from(data.subarray(start));
    }
    const last = rest.toString("utf-8");
    if (last.trim()) onLine(last);
  } finally {
    closeSync(fd);
  }
}

function parseRow(line) {
  try {
    const row = JSON.parse(line);
    return row && typeof row.jid === "string" && row.jid ? row : null;
  } catch {
    return null; // a torn line; the reader skips it too
  }
}

/**
 * The rows the reader's fold depends on, in file order: per JID the last chat row
 * (type), the last named chat row (name) and the last alias row.
 */
function scan(path) {
  const lastChat = new Map();
  const lastNamed = new Map();
  const lastAlias = new Map();
  let total = 0;
  eachLine(path, (line) => {
    const at = total++;
    const row = parseRow(line);
    if (!row) return;
    const entry = { at, line, row };
    if (row.alias_for) {
      lastAlias.set(row.jid, entry);
      return;
    }
    lastChat.set(row.jid, entry);
    if (row.name) lastNamed.set(row.jid, entry);
  });
  const kept = [...new Set([...lastChat.values(), ...lastNamed.values(), ...lastAlias.values()])];
  kept.sort((a, b) => a.at - b.at);
  return { total, kept };
}

function flushToDisk(path) {
  const fd = openSync(path, "r+");
  try {
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

function sleepSync(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

/** Rename `temp` over `target`, retrying while another process holds `target`. */
function swapIn(temp, target, rename, retryMs) {
  for (let attempt = 1; ; attempt++) {
    try {
      rename(temp, target);
      return;
    } catch (e) {
      if (attempt >= SWAP_ATTEMPTS) throw e;
      sleepSync(retryMs);
    }
  }
}

/** The backup appears under its own name only once it is complete. */
function backUpOnce(file, backup) {
  if (existsSync(backup)) return; // it already holds the untrimmed file
  const temp = `${backup}.tmp`;
  copyFileSync(file, temp);
  flushToDisk(temp);
  renameSync(temp, backup);
}

function writeMarker(marker) {
  writeFileSync(marker, JSON.stringify({ compacted_at: new Date().toISOString() }), "utf-8");
}

/**
 * Drop the backup of a trim made by an earlier start: at once when the chats file
 * reads back cleanly, otherwise after a week. An unreadable marker keeps it.
 */
function releaseBackup(bufferDir, { clean, log }) {
  const backup = join(bufferDir, BACKUP_NAME);
  if (!existsSync(backup)) return;
  try {
    const marker = JSON.parse(readFileSync(join(bufferDir, MARKER_NAME), "utf-8"));
    const age = Date.now() - Date.parse(marker.compacted_at);
    if (Number.isNaN(age) || (!clean && age < BACKUP_MAX_AGE_MS)) return;
    rmSync(backup);
    log.log(`Removed the chats backup (${clean ? "the chats file reads back cleanly" : "over 7 days old"}).`);
  } catch (e) {
    log.error("Kept the chats backup:", e?.message || e);
  }
}

/**
 * Rewrite the chats file down to the rows the reader needs. Returns those rows and
 * whether the file now holds nothing else, unreadable lines included.
 * The original is replaced only by a complete, synced copy; on any failure it stays.
 */
function compact(bufferDir, { rename, retryMs, log }) {
  const file = join(bufferDir, CHATS_NAME);
  const backup = join(bufferDir, BACKUP_NAME);
  const marker = join(bufferDir, MARKER_NAME);
  if (!existsSync(file)) return { rows: [], clean: false };
  const size = statSync(file).size;
  const { total, kept } = scan(file);
  const rows = kept.map((entry) => entry.row);
  if (total === kept.length) {
    // A backup with no marker: the sidecar stopped between the swap and the marker.
    if (existsSync(backup) && !existsSync(marker)) writeMarker(marker);
    return { rows, clean: total > 0 };
  }
  const temp = `${file}.compact.tmp`;
  let clean = false;
  try {
    if (!existsSync(marker)) backUpOnce(file, backup);
    writeFileSync(temp, kept.map((entry) => entry.line + "\n").join(""), "utf-8");
    flushToDisk(temp);
    if (statSync(file).size !== size) throw new Error("the file grew while it was being read");
    swapIn(temp, file, rename, retryMs);
    clean = scan(file).total === kept.length;
    if (!existsSync(marker)) writeMarker(marker);
    log.log(`Compacted the chats file: ${total} rows to ${kept.length}.`);
  } catch (e) {
    rmSync(temp, { force: true });
    log.error("Could not compact the chats file, left as it was:", e?.message || e);
  }
  return { rows, clean };
}

/**
 * Compact the chats file, then return the appenders that skip no-op rows.
 * `rename` and `retryMs` are replaced by tests to interrupt the swap.
 */
export function openChatsBuffer(bufferDir, { rename = renameSync, retryMs = SWAP_RETRY_MS, log = console } = {}) {
  const file = join(bufferDir, CHATS_NAME);
  const aliases = new Map();
  const known = new Map(); // identity -> { type, name } as the reader resolves it

  const identity = (jid) => {
    const seen = new Set();
    while (aliases.has(jid) && !seen.has(jid)) {
      seen.add(jid);
      jid = aliases.get(jid);
    }
    return jid;
  };

  const remember = (jid, name, type) => {
    const key = identity(jid);
    known.set(key, { type, name: name || known.get(key)?.name || null });
  };

  // Read before compacting: a start never removes the backup it has just made.
  const trimmedEarlier = existsSync(join(bufferDir, MARKER_NAME));
  const { rows, clean } = compact(bufferDir, { rename, retryMs, log });
  if (trimmedEarlier) releaseBackup(bufferDir, { clean, log });
  for (const row of rows) if (row.alias_for) aliases.set(row.jid, row.alias_for);
  for (const row of rows) if (!row.alias_for) remember(row.jid, row.name, row.type);

  const append = (row) => {
    appendFileSync(file, JSON.stringify({ ...row, ts: new Date().toISOString() }) + "\n", "utf-8");
  };

  // A file removed under a running sidecar has to be written again from nothing.
  const forgetIfRemoved = () => {
    if (existsSync(file)) return;
    aliases.clear();
    known.clear();
  };

  return {
    appendChat(jid, name, type) {
      forgetIfRemoved();
      const last = known.get(identity(jid));
      if (last && last.type === type && (!name || last.name === name)) return;
      append({ jid, name: name || null, type });
      remember(jid, name, type);
    },
    appendAlias(alias, target) {
      forgetIfRemoved();
      if (aliases.get(alias) === target) return;
      append({ jid: alias, alias_for: target });
      // Joining two identities changes which name wins, so the next event of
      // either is written again rather than compared with a stale value.
      known.delete(identity(alias));
      aliases.set(alias, target);
      known.delete(identity(target));
    },
  };
}
