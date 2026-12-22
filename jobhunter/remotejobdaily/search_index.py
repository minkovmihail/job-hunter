from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from jobhunter.common.http import DomainThrottle, fetch_text


def decode_delta_base36(encoded: str) -> list[int]:
    """Decode comma-separated base36 deltas into ascending posting IDs."""
    total = 0
    result: list[int] = []
    for token in encoded.split(","):
        token = token.strip().lower()
        if not token:
            continue
        delta = int(token, 36)
        if delta < 0:
            raise ValueError(f"Negative delta: {token}")
        total += delta
        result.append(total)
    return result


def load_shard(path: Path) -> dict[str, str]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected object in index shard: {path}")
    return value


def fold(value: str) -> str:
    """Mirror the site's fold(): lowercase, NFKD, drop only U+0300-U+036F.

    The site JS is ``s.toLowerCase().normalize("NFKD").replace(/[\\u0300-\\u036f]/g, "")``.
    NFKD (not NFD) expands compatibility characters (e.g. ``…`` -> ``...``,
    ``\\xa0`` -> space, full-width forms), and only combining marks in the
    U+0300-U+036F block are removed (not every ``Mn`` character).
    """
    value = unicodedata.normalize("NFKD", value.lower())
    return "".join(ch for ch in value if not ("\u0300" <= ch <= "\u036f"))


# Same stop-word list as the site's STOP set.
STOP_WORDS = frozenset(
    "a an and are as at be by for from in is it of on or the to with".split()
)

# Politeness: keep consecutive shard downloads >= 1s apart (same stance as
# the RemoteJobDaily collector).
THROTTLE = DomainThrottle(min_interval=1.0)


def query_tokens(query: str) -> list[str]:
    """Tokenize a query exactly like the site's terms().

    Site: ``fold(q).split(/[^a-z0-9+#.]+/)`` then strip leading/trailing dots,
    drop empty/stop words, and deduplicate (first occurrence wins, order kept).
    Unlike ``[a-z0-9]+`` findall, ``+``, ``#`` and ``.`` are kept INSIDE tokens.
    """
    folded = fold(query)
    tokens: list[str] = []
    seen: set[str] = set()
    for word in re.split(r"[^a-z0-9+#.]+", folded):
        word = re.sub(r"^\.+|\.+$", "", word)
        if word and word not in STOP_WORDS and word not in seen:
            seen.add(word)
            tokens.append(word)
    return tokens


def shard_name(token: str) -> str:
    """Mirror the site's shardName(): first two chars, non-alnum -> ``_``.

    One-character tokens get a trailing ``_`` pad (e.g. ``r`` -> ``r_``) so the
    shard file name always has two characters.
    """
    name = "".join(ch if ch.isascii() and ch.isalnum() else "_" for ch in token[:2])
    return name if len(name) == 2 else name + "_"


def hits_for_prefix(shard: dict[str, str], prefix: str) -> set[int]:
    hits: set[int] = set()
    for word, encoded in shard.items():
        if word.startswith(prefix):
            hits.update(decode_delta_base36(encoded))
    return hits


def search_jobs(dataset: dict[str, Any], shard_dir: Path, query: str) -> list[dict[str, Any]]:
    """Reproduce the site's search: each token must match title/company or index.

    Mirrors the site's matchQ(): a job matches when EVERY query token matches
    the folded title+company substring (``j.k``) OR the job's posting ID is in
    that token's word-index hit set. Jobs without an ``n`` posting ID can only
    match via title/company. One-character tokens never match via the index
    (the site's wordHits() returns an empty set for them).
    """
    tokens = query_tokens(query)
    jobs = dataset.get("jobs", [])
    if not tokens:
        return jobs[:]
    shard_cache: dict[str, dict[str, str]] = {}
    hit_cache: dict[str, set[int]] = {}
    result = []
    for job in jobs:
        text = fold(f"{job.get('t', '')} {job.get('e', '')}")
        matched = True
        for token in tokens:
            if token in text:
                continue
            posting_id = job.get("n")
            if posting_id is None or len(token) < 2:
                matched = False
                break
            name = shard_name(token)
            if name not in shard_cache:
                path = shard_dir / f"{name}.json"
                shard_cache[name] = load_shard(path) if path.exists() else {}
            if token not in hit_cache:
                hit_cache[token] = hits_for_prefix(shard_cache[name], token)
            if posting_id not in hit_cache[token]:
                matched = False
                break
        if matched:
            result.append(job)
    return result


def ensure_query_shards(query: str, shard_dir: Path, refresh: bool = False) -> None:
    """Download RemoteJobDaily index shards needed by query.

    With ``refresh=False`` (default), only missing shards are downloaded and
    existing cached files are validated and reused. With ``refresh=True``,
    every needed shard is re-downloaded and overwritten, ignoring any cached
    copy — the collectors use this so a run never matches against a stale
    word index (the site's index grows as new jobs are posted).
    """
    shard_dir.mkdir(parents=True, exist_ok=True)
    names = sorted({shard_name(token) for token in query_tokens(query) if len(token) >= 2})
    for name in names:
        path = shard_dir / f"{name}.json"
        if not refresh and path.exists():
            # Validate cached files before trusting them.
            load_shard(path)
            continue
        url = f"https://remotejobdaily.com/s/{name}.json"
        body = fetch_text(url, throttle=THROTTLE)
        value = json.loads(body)
        if not isinstance(value, dict):
            raise ValueError(f"Expected JSON object from index shard: {url}")
        # Atomic write: a failed/partial download never corrupts a shard.
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        temp.replace(path)

def matching_job_keys(
    jobs: list[dict[str, Any]], queries: list[str], shard_dir: Path,
    refresh: bool = False,
) -> tuple[set[str], set[str]]:
    """Return source posting IDs and URLs for jobs matching any include query.

    URLs are essential because some current RemoteJobDaily records no longer
    expose the numeric ``n`` posting ID. Each configured query is ANDed across
    its tokens; the configured query list is ORed.

    ``refresh`` is forwarded to :func:`ensure_query_shards`: True re-downloads
    every shard (ignoring the cache), False reuses cached shards.
    """
    ids: set[str] = set()
    urls: set[str] = set()
    compact_jobs = [job.get("raw", {}) for job in jobs]
    dataset = {"jobs": compact_jobs}
    for query in queries:
        if not query_tokens(query):
            continue
        ensure_query_shards(query, shard_dir, refresh=refresh)
        for raw_job in search_jobs(dataset, shard_dir, query):
            posting_id = raw_job.get("n")
            url = str(raw_job.get("u") or "").strip().rstrip("/")
            if posting_id is not None:
                ids.add(str(posting_id))
            if url:
                urls.add(url)
    return ids, urls
