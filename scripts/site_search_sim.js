// Faithful reimplementation of the RemoteJobDaily website search JS
// (extracted from data/raw/remotejobdaily/jobs_snapshot.html; verified
// byte-identical to the live site JS as of 2026-12-18).
//
// The JS below mirrors the site's fold/terms/shardName/wordHits/matchQ/apply
// exactly for the default (unfiltered) UI state, restricted to the keyword
// matching. It reads the snapshot HTML, the local shard JSONs, and a list of
// queries from argv; prints one JSON object per query with the exact set of
// matched posting IDs (and jobs without `n`, which can only match via
// title/company substring).
//
// Usage: node site_search_sim.js <snapshot.html> <shardsDir> <query> [query...]
'use strict';
const fs = require('fs');
const path = require('path');

const [snapshotPath, shardsDir, ...queries] = process.argv.slice(2);
if (!snapshotPath || !shardsDir || !queries.length) {
  console.error('usage: node site_search_sim.js <snapshot.html> <shardsDir> <query> [query...]');
  process.exit(2);
}

// ---- extract `const D = {...};` from the snapshot HTML (same regex Python's
// extract_dataset uses: r"const\s+D\s*=\s*(\{.*?\})\s*;")
const html = fs.readFileSync(snapshotPath, 'utf8');
const m = html.match(/const\s+D\s*=\s*(\{.*?\})\s*;/s);
if (!m) throw new Error('could not locate dataset in snapshot');
const D = JSON.parse(m[1]);

// ---- site JS verbatim (lines 98-132 of the extracted site JS)
const STOP = new Set('a an and are as at be by for from in is it of on or the to with'.split(' '));
function fold(s) {
  return s.toLowerCase().normalize('NFKD').replace(/[\u0300-\u036f]/g, '');
}
function terms(q) {
  const seen = new Set(), out = [];
  for (const w of fold(q).split(/[^a-z0-9+#.]+/)) {
    const t = w.replace(/^\.+|\.+$/g, '');
    if (t && !STOP.has(t) && !seen.has(t)) { seen.add(t); out.push(t); }
  }
  return out;
}
function shardName(w) {
  let s = w.slice(0, 2).replace(/[^a-z0-9]/g, '_');
  if (s.length !== 2) s += '_';
  return s;
}

// ---- index decoding: identical algorithm to the site's wordHits()
const cache = new Map(); // shard name -> Promise<Record<string, Set<number>>>
function loadShard(name) {
  if (!cache.has(name)) {
    cache.set(name, (async () => {
      const p = path.join(shardsDir, name + '.json');
      if (!fs.existsSync(p)) return null; // site would fetch; offline -> missing shard
      const shard = JSON.parse(fs.readFileSync(p, 'utf8'));
      const out = {};
      for (const word of Object.keys(shard)) {
        let n = 0;
        const set = new Set();
        for (const x of shard[word].split(',')) {
          if (x === '') continue;
          n += parseInt(x, 36);
          set.add(n);
        }
        out[word] = set;
      }
      return out;
    })());
  }
  return cache.get(name);
}

// build j.k exactly as the site does (line 49)
for (const j of D.jobs) j.k = fold((j.t || '') + ' ' + (j.e || ''));

async function searchQuery(q) {
  const ws = terms(q);
  const Q = ws.length > 0;
  // wordHits for every token (site fetches shards per token)
  const sets = [];
  for (const w of ws) {
    if (w.length < 2) { sets.push(new Set()); continue; }
    const shard = await loadShard(shardName(w));
    const set = new Set();
    if (shard) {
      for (const word of Object.keys(shard)) {
        if (word.startsWith(w)) for (const id of shard[word]) set.add(id);
      }
    }
    sets.push(set);
  }
  // matchQ: AND across words; per word: title/company substring OR index membership.
  // Jobs without `n` can only match via j.k (site: Q && j.n !== undefined && ...).
  const ids = [];
  const noN = [];
  let total = 0;
  for (const j of D.jobs) {
    let ok = true;
    for (let i = 0; i < ws.length; i++) {
      if (!j.k.includes(ws[i]) && !(Q && j.n !== undefined && sets[i].has(j.n))) { ok = false; break; }
    }
    if (ok) {
      total += 1;
      if (j.n !== undefined) ids.push(j.n); else noN.push(j.t || '');
    }
  }
  return { query: q, terms: ws, total, ids: ids.sort((a, b) => a - b), no_n_titles: noN };
}

(async () => {
  const results = [];
  for (const q of queries) results.push(await searchQuery(q));
  process.stdout.write(JSON.stringify(results, null, 1) + '\n');
})().catch(e => { console.error(e); process.exit(1); });
