"""web_search.py — Isolated Tavily-backed Web Search similarity module.

Deliberate, bounded exception to the offline-only rule:
only invoked from `POST /api/check-web` after explicit per-scan user consent
and only ever contacts `https://api.tavily.com` (`/search`, and `/extract` to
read the full text of a matched page that `/search` returned only a snippet
for). Arbitrary URLs returned by Tavily are never fetched from this server.
"""
from __future__ import annotations

import contextlib
import hashlib
import html
import http.client
import inspect
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from . import paths
from .preprocessor import fold_text
from .reporter import _merge_spans, is_identical_text
from .similarity_index import (
    DEFAULT_MIN_MATCH_WORDS,
    _coverage_ratio,
    filter_by_word_count,
)
from .spans import _KGRAM_K, _spanned_tokens

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
DEFAULT_MAX_QUERIES = 20
MIN_MAX_QUERIES = 1
MAX_MAX_QUERIES = 30
DEFAULT_TIMEOUT_S = 10.0
#: Documents per web scan; each is searched sequentially with its own time budget.
WEB_MAX_FILES = 5
#: Wall-clock budget per document (kept well under common 60 s VPN/reverse-proxy idle timeouts).
DEFAULT_TOTAL_BUDGET_S = 45.0
#: Bounded concurrency for Tavily queries to stay well within rate limits.
MAX_CONCURRENCY = 5
#: Hard caps against huge scraped pages or excessive distinct sources.
MAX_WEB_SOURCES = 40
#: Distinct URLs kept while collecting search hits. Separate from (and larger than)
#: `MAX_WEB_SOURCES`, which caps the *reported* sources: 20 queries return ~100
#: distinct URLs, and a shared cap silently dropped every hit for the end of the
#: document and the whole follow-up round. Unmatched candidates are pruned
#: between rounds, so this bounds a single round.
MAX_CANDIDATE_SOURCES = 200
MAX_SOURCE_TEXT_CHARS = 200_000
#: Matched sources whose `/search` hits carried only a snippet are re-read in full
#: through Tavily Extract; at most this many per enrichment step (Extract's cap is 20).
MAX_EXTRACT_URLS = 10

DEFAULT_CACHE_TTL_S = 86_400.0
#: Tavily responses are cached on disk so repeating a scan yields identical results
#: (live search is non-deterministic) and does not spend API quota. Shared across
#: gunicorn workers because it lives on the filesystem.
_CACHE_DIR: str | None = None  # tests override; default is `<output dir>/web_cache`
_CACHE_VERSION = "v2"
_SEARCH_DEPTH = "basic"
_RESULTS_PER_QUERY = 8  # a basic search costs one credit whatever max_results is

_MAX_QUERY_WORDS = 28
_MAX_QUERY_CHARS = 260
_QUERY_WINDOW_STRIDE = 22
_MAX_FOLLOWUP_WORDS = 12
_MAX_FOLLOWUP_CHARS = 140
_MIN_THIN_SHARED_STEMS = 4
#: A gap this long (in words) is treated as a missed passage worth several
#: follow-up queries, not a stray unmatched sentence.
_FOLLOWUP_BIG_GAP_WORDS = 25
_FOLLOWUP_SITE_GAPS = 2
_FOLLOWUP_MAX_DOMAINS = 5
#: A sentence boundary with the space lost (`bitti.Sonra`, `İklimi:Çok`), common in
#: text pasted from web pages whose paragraphs were separate HTML elements.
_GLUED_BOUNDARY_RE = re.compile(r"(?<=[^\W\d_]{2}[.!?:])(?=[^\W\d_])")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_PARAGRAPH_SPLIT_RE = re.compile(r"\r?\n[ \t]*\r?\n+")
_LINEBREAK_HYPHEN_RE = re.compile(r"([^\W\d_])-\r?\n[ \t]*([^\W\d_])")
_WORD_RE = re.compile(r"\w+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_ZERO_WIDTH_RE = re.compile(r"[\u00ad\u200b\u200c\u200d\ufeff]")
_HTML_BLOCK_DROP_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.I | re.S)
_HTML_TAG_RE = re.compile(r"<[^>]{1,1000}>")
_CITATION_BRACKET_RE = re.compile(
    r"\[\s*(?:\d{1,4}(?:\s*[,–\-]\s*\d{1,4}){0,10}|edit|citation needed"
    r"|kaynak belirtilmeli|değiştir[^\]\n]{0,60})\s*\]",
    re.I,
)
_BULLET_LINE_RE = re.compile(r"^(?:[-•*]|\d{1,3}[.)])\s+")
_ABBREVIATIONS = frozenset({
    "a.ş.", "t.c.", "prof.", "dr.", "doç.", "yrd.", "öğr.", "gör.", "av.", "müh.",
    "vb.", "vs.", "bkz.", "örn.", "yy.", "s.", "c.", "no.", "mr.", "mrs.", "ms.",
    "st.", "jr.", "sr.", "inc.", "ltd.", "co.", "corp.", "fig.", "eq.", "vol.",
    "pp.", "al.", "e.g.", "i.e.", "u.s.", "u.k.",
})


class WebSearchError(Exception):
    """Structured error mapped to the `{error, code}` API envelope."""

    def __init__(self, message: str, code: str, status: int = 502):
        """Initialize with client-facing message, machine error code, and HTTP status."""
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def is_public_deploy() -> bool:
    """Return True when running in a public container deployment (e.g. Coolify)."""
    return os.environ.get("PLAGCHECK_PUBLIC_DEPLOY", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def is_web_search_blocked_by_missing_auth() -> bool:
    """Require `APP_PASSWORD` before enabling Web Search on public deployments."""
    return is_public_deploy() and not os.environ.get("APP_PASSWORD", "").strip()


def is_web_search_configured() -> bool:
    """Return True when `TAVILY_API_KEY` is present and public auth rules are met."""
    if is_web_search_blocked_by_missing_auth():
        return False
    return bool(os.environ.get("TAVILY_API_KEY", "").strip())


def web_search_unavailable_reason() -> str | None:
    """Machine-readable reason why Web Search is disabled, or None if enabled."""
    if is_web_search_blocked_by_missing_auth():
        return "auth_required"
    if not os.environ.get("TAVILY_API_KEY", "").strip():
        return "missing_api_key"
    return None


def default_max_queries() -> int:
    """Read `WEB_SEARCH_MAX_QUERIES` from the environment, clamped to [1, 30]."""
    raw = os.environ.get("WEB_SEARCH_MAX_QUERIES", str(DEFAULT_MAX_QUERIES))
    try:
        val = int(raw)
    except ValueError:
        return DEFAULT_MAX_QUERIES
    return max(MIN_MAX_QUERIES, min(MAX_MAX_QUERIES, val))


def default_total_budget_s() -> float:
    """Read `WEB_SEARCH_BUDGET_S`, clamped to [5, 105] seconds (< gunicorn 120 s)."""
    raw = os.environ.get("WEB_SEARCH_BUDGET_S", str(DEFAULT_TOTAL_BUDGET_S))
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_TOTAL_BUDGET_S
    return max(5.0, min(105.0, val))


def default_cache_ttl_s() -> float:
    """Read `WEB_SEARCH_CACHE_TTL_S` (seconds, default 24 h); `0` disables the cache."""
    raw = os.environ.get("WEB_SEARCH_CACHE_TTL_S", str(DEFAULT_CACHE_TTL_S))
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_CACHE_TTL_S
    return max(0.0, val)


def _cache_dir() -> str:
    return _CACHE_DIR or os.path.join(paths.output_dir(), "web_cache")


def _cache_path(query: str) -> str:
    key = f"{_CACHE_VERSION}|{query}|{_RESULTS_PER_QUERY}|{_SEARCH_DEPTH}"
    return os.path.join(_cache_dir(), hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")


def prune_cache() -> int:
    """Delete cache files older than the TTL (all of them when the cache is off).

    Each entry can hold up to ~250 kB of page text, so without this the cache
    folder would grow for as long as the server runs. Returns files removed.
    """
    ttl = default_cache_ttl_s()
    # With the cache off everything goes; no clock comparison (file mtimes on
    # Windows can land a hair after `time.time()`).
    cutoff = math.inf if ttl <= 0 else time.time() - ttl
    removed = 0
    try:
        entries = list(os.scandir(_cache_dir()))
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.endswith((".json", ".tmp")):
            continue
        try:
            if entry.stat().st_mtime <= cutoff:
                os.remove(entry.path)
                removed += 1
        except OSError:
            continue
    return removed


def _cache_get(query: str) -> list[dict] | None:
    """Return fresh cached Tavily hits for `query`, or None on miss/expiry/corruption."""
    ttl = default_cache_ttl_s()
    if ttl <= 0:
        return None
    try:
        with open(_cache_path(query), encoding="utf-8") as fh:
            entry = json.load(fh)
        if time.time() - float(entry["saved_at"]) > ttl:
            return None
        results = entry["results"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return results if isinstance(results, list) else None


def _cache_put(query: str, results: list[dict]) -> None:
    """Atomically store `results`; cache failures never break a scan."""
    if default_cache_ttl_s() <= 0:
        return
    tmp_path = None
    try:
        os.makedirs(_cache_dir(), exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=_cache_dir(), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"saved_at": time.time(), "results": results}, fh)
        os.replace(tmp_path, _cache_path(query))
        tmp_path = None
    except OSError:
        pass
    finally:
        if tmp_path:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def sanitize_http_url(url: str | None) -> str | None:
    """Accept only clean `http://` or `https://` URLs with a non-empty host."""
    if not url or not isinstance(url, str):
        return None
    cleaned = _CONTROL_CHARS_RE.sub("", url).strip()
    if not cleaned:
        return None
    try:
        parsed = urllib.parse.urlparse(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return cleaned


def canonical_url_key(url: str) -> str:
    """Normalize a sanitized URL for deduplication (case, fragment, trailing slash)."""
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"
    query = parsed.query
    return urllib.parse.urlunparse((scheme, netloc, path, "", query, ""))


def _clean_text(value: str | None, limit: int = 0) -> str:
    if not value or not isinstance(value, str):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", value).strip()
    if limit > 0 and len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _scan_balanced(
    text: str, start: int, open_ch: str, close_ch: str, max_len: int, *, no_space: bool = False
) -> int:
    """Return index of matching `close_ch` for `text[start] == open_ch`, or -1.

    Aborts on newlines (and unquoted spaces when `no_space=True`) or after
    `max_len` characters so malformed brackets on huge scraped pages stay `O(1)`.
    """
    limit = min(len(text), start + max_len)
    depth = 1
    in_quote: str | None = None
    pos = start + 1
    while pos < limit:
        ch = text[pos]
        if ch == "\n":
            return -1
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            pos += 1
            continue
        if no_space and ch in (" ", "\t"):
            # Allow optional ` "title"` before closing `)` in Markdown links.
            nxt = pos + 1
            while nxt < limit and text[nxt] in (" ", "\t"):
                nxt += 1
            if nxt < limit and text[nxt] in ('"', "'"):
                in_quote = text[nxt]
                pos = nxt + 1
                continue
            if nxt < limit and text[nxt] == close_ch and depth == 1:
                return nxt
            return -1
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return pos
        pos += 1
    return -1


def _unwrap_markdown_links(text: str, _depth: int = 0) -> str:
    """Linear-time `O(N)` unwrapper for Markdown `![alt](url)` and `[label](url)`.

    Avoids regular-expression backtracking completely so unclosed `[label](url...`
    fragments in 200 kB scraped pages cannot stall a worker thread.
    """
    if "[" not in text or "(" not in text:
        return text
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        is_img = ch == "!" and i + 1 < n and text[i + 1] == "["
        if is_img or ch == "[":
            b_start = i + 1 if is_img else i
            b_end = _scan_balanced(text, b_start, "[", "]", 400)
            if b_end != -1 and b_end + 1 < n and text[b_end + 1] == "(":
                p_end = _scan_balanced(text, b_end + 1, "(", ")", 1500, no_space=True)
                if p_end != -1:
                    if is_img:
                        out.append(" ")
                    else:
                        label = text[b_start + 1 : b_end]
                        if _depth < 2 and "[" in label and "](" in label:
                            label = _unwrap_markdown_links(label, _depth + 1)
                        out.append(label)
                    i = p_end + 1
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def normalize_web_source_text(raw: str, *, strip_citations: bool = False) -> str:
    """Clean scraped Markdown/HTML from Tavily into prose suitable for k-gram matching.

    Tavily `raw_content` embeds Markdown links (`[İstanbul](https://...)`), images,
    HTML fragments, and wiki footnote links (`[[8]](#cite_note-8)`). Left intact,
    every link injects URL tokens (`https`, `wiki`, `cite_note`) between adjacent
    words and shatters 5-gram continuity.
    """
    if not raw:
        return ""
    text = _ZERO_WIDTH_RE.sub("", raw)
    text = _HTML_BLOCK_DROP_RE.sub(" ", text)
    text = _unwrap_markdown_links(text)
    text = html.unescape(_HTML_TAG_RE.sub(" ", text))
    if strip_citations:
        text = _CITATION_BRACKET_RE.sub(" ", text)
    return text


def _trim_query(
    sentence: str, max_words: int = _MAX_QUERY_WORDS, max_chars: int = _MAX_QUERY_CHARS
) -> str:
    words = sentence.split()
    if len(words) > max_words:
        words = words[:max_words]
    trimmed = " ".join(words).strip()
    if len(trimmed) > max_chars:
        trimmed = trimmed[:max_chars].rsplit(" ", 1)[0].strip()
    return trimmed


def _ends_with_abbreviation(fragment: str) -> bool:
    tail = fragment.rstrip().rsplit(None, 1)[-1] if fragment.strip() else ""
    if not tail:
        return False
    lowered = fold_text(tail.lstrip("(\"'["))
    if lowered in _ABBREVIATIONS:
        return True
    # Single-letter initials (`A.`, `M.`) or multi-dot acronyms (`A.Ş.`, `U.S.A.`).
    return bool(re.fullmatch(r"(?:[^\W\d_]\.){1,4}", lowered))


def _unglue_boundary(match: re.Match) -> str:
    """Insert the missing space in `word.Next` (lowercase letter, then uppercase).

    Initials (`A.Ş.`), hostnames (`www.site.com`) and decimals never qualify.
    """
    text, pos = match.string, match.start()
    return " " if text[pos].isupper() and text[pos - 2].islower() else ""


def _split_prose_sentences(text: str) -> list[str]:
    """Segment prose into sentences, tolerating PDF soft line-wraps and abbreviations."""
    joined = _LINEBREAK_HYPHEN_RE.sub(r"\1\2", text)
    joined = _GLUED_BOUNDARY_RE.sub(_unglue_boundary, joined)
    sentences: list[str] = []
    for para in _PARAGRAPH_SPLIT_RE.split(joined):
        lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
        if not lines:
            continue
        logical_blocks: list[str] = [lines[0]]
        for ln in lines[1:]:
            if _BULLET_LINE_RE.match(ln):
                logical_blocks.append(ln)
            else:
                logical_blocks[-1] = f"{logical_blocks[-1]} {ln}"

        for block in logical_blocks:
            parts = _SENTENCE_SPLIT_RE.split(block)
            buf = ""
            for part in parts:
                piece = part.strip()
                if not piece:
                    continue
                if not buf:
                    buf = piece
                elif _ends_with_abbreviation(buf):
                    buf = f"{buf} {piece}"
                else:
                    sentences.append(buf)
                    buf = piece
            if buf:
                sentences.append(buf)
    return sentences


def select_distinctive_queries(
    text: str,
    preprocessor,
    max_queries: int = DEFAULT_MAX_QUERIES,
    min_match_words: int = DEFAULT_MIN_MATCH_WORDS,
) -> tuple[list[str], int, float]:
    """Select up to `max_queries` distinctive sentences/windows spread across `text`.

    Returns `(queries, candidate_sentences_total, sampled_char_ratio)`.
    """
    budget = max(MIN_MAX_QUERIES, min(MAX_MAX_QUERIES, int(max_queries)))
    min_words = max(6, min(min_match_words, 12)) if min_match_words > 0 else 6

    raw_sentences = _split_prose_sentences(text)
    expanded_units: list[str] = []
    for sent in raw_sentences:
        words = sent.split()
        if len(words) <= _MAX_QUERY_WORDS + min_words:
            expanded_units.append(sent)
            continue
        start = 0
        while start < len(words):
            window_words = words[start : start + _MAX_QUERY_WORDS]
            if len(_WORD_RE.findall(" ".join(window_words))) >= min_words:
                expanded_units.append(" ".join(window_words))
            if start + _MAX_QUERY_WORDS >= len(words):
                break
            start += _QUERY_WINDOW_STRIDE

    candidates: list[tuple[int, float, str]] = []
    seen_norm: set[str] = set()

    for idx, sent in enumerate(expanded_units):
        words = _WORD_RE.findall(sent)
        if len(words) < min_words:
            continue
        query = _trim_query(sent)
        norm = " ".join(fold_text(query).split())
        if not norm or norm in seen_norm:
            continue
        seen_norm.add(norm)

        tokens, _ = preprocessor.process(query, language="text")
        if not tokens:
            continue
        unique_tokens = set(tokens)
        avg_len = sum(len(t) for t in unique_tokens) / len(unique_tokens)
        distinctiveness = len(unique_tokens) * (1.0 + avg_len / 10.0)
        candidates.append((idx, distinctiveness, query))

    if not candidates:
        fallback = _trim_query(" ".join(text.split()))
        if not fallback:
            return [], 0, 0.0
        ratio = min(1.0, len(fallback) / max(1, len(text.strip())))
        return [fallback], 1, ratio

    total = len(candidates)
    if total <= budget:
        selected = [c[2] for c in candidates]
    else:
        selected_pairs: list[tuple[int, str]] = []
        bucket_size = total / budget
        for b in range(budget):
            lo = int(b * bucket_size)
            hi = max(lo + 1, int((b + 1) * bucket_size))
            bucket = candidates[lo:hi]
            best = max(bucket, key=lambda item: item[1])
            selected_pairs.append((best[0], best[2]))
        selected_pairs.sort(key=lambda item: item[0])
        selected = [q for _, q in selected_pairs]

    doc_len = max(1, len(text.strip()))
    sampled_chars = sum(len(q) for q in selected)
    return selected, total, min(1.0, sampled_chars / doc_len)


def _tavily_post(endpoint: str, payload: dict, api_key: str, timeout_s: float):
    """POST `payload` to a Tavily endpoint; map every failure to `WebSearchError`."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "PlagCheck/1.0",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        code = exc.code
        if code in (401, 403):
            raise WebSearchError(
                "Web search API key was rejected by Tavily.",
                "web_search_auth_error",
                502,
            ) from None
        if code in (429, 432, 433):
            raise WebSearchError(
                "Web search API rate limit or quota exceeded. Please try again later.",
                "web_search_quota_exceeded",
                429,
            ) from None
        raise WebSearchError(
            f"The web search service returned HTTP {code}.",
            "web_search_upstream_error",
            502,
        ) from None
    except TimeoutError:
        raise WebSearchError(
            "The web search service timed out. Please try again.",
            "web_search_timeout",
            504,
        ) from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise WebSearchError(
                "The web search service timed out. Please try again.",
                "web_search_timeout",
                504,
            ) from None
        raise WebSearchError(
            "Could not reach the web search service. Check your internet connection.",
            "web_search_offline",
            503,
        ) from None
    except (http.client.HTTPException, OSError):
        raise WebSearchError(
            "Connection to the web search service was interrupted.",
            "web_search_offline",
            503,
        ) from None
    except (json.JSONDecodeError, ValueError):
        raise WebSearchError(
            "Unexpected response from the web search service.",
            "web_search_upstream_error",
            502,
        ) from None

    return body


def query_tavily(
    query: str,
    api_key: str,
    *,
    max_results: int = _RESULTS_PER_QUERY,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    include_domains: list[str] | None = None,
) -> list[dict]:
    """Call `POST https://api.tavily.com/search` with `include_raw_content: true`.

    `include_domains` restricts the search to those sites (Tavily filters; this
    server still never fetches arbitrary third-party URLs).
    """
    payload: dict = {
        "query": query,
        "search_depth": _SEARCH_DEPTH,
        "include_raw_content": True,
        "max_results": max_results,
    }
    if include_domains:
        payload["include_domains"] = list(include_domains)
    body = _tavily_post(TAVILY_SEARCH_URL, payload, api_key, timeout_s)
    results = body.get("results") if isinstance(body, dict) else None
    if not isinstance(results, list):
        return []

    sanitized: list[dict] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        url = sanitize_http_url(item.get("url"))
        if not url:
            continue
        raw_content = item.get("raw_content")
        snippet = _clean_text(item.get("content"), limit=320)
        full = isinstance(raw_content, str) and bool(raw_content.strip())
        page_text = raw_content if full else (item.get("content") or "")
        if not isinstance(page_text, str) or not page_text.strip():
            continue
        title = _clean_text(item.get("title"), limit=200) or url
        sanitized.append(
            {
                "title": title,
                "url": url,
                "snippet": snippet,
                "text": page_text[:MAX_SOURCE_TEXT_CHARS],
                "full": full,
            }
        )
    return sanitized


_REAL_QUERY_TAVILY = query_tavily


def extract_tavily(
    urls: list[str], api_key: str, *, timeout_s: float = DEFAULT_TIMEOUT_S
) -> dict[str, str]:
    """Fetch full page text for `urls` via `POST https://api.tavily.com/extract`.

    `/search` sometimes returns only a ~160-char snippet for a page (no
    `raw_content`); Extract returns the whole article. Tavily fetches the page,
    so this server still never contacts a third-party URL itself. Returns
    `{url: text}` for the URLs Tavily could read; failed URLs are left out.
    """
    batch = [u for u in (sanitize_http_url(u) for u in urls) if u][:MAX_EXTRACT_URLS]
    if not batch:
        return {}
    body = _tavily_post(
        TAVILY_EXTRACT_URL, {"urls": batch, "extract_depth": "basic"}, api_key, timeout_s
    )
    results = body.get("results") if isinstance(body, dict) else None
    out: dict[str, str] = {}
    for item in results if isinstance(results, list) else []:
        if not isinstance(item, dict):
            continue
        url = sanitize_http_url(item.get("url"))
        text = item.get("raw_content")
        if url and isinstance(text, str) and text.strip():
            out[url] = text[:MAX_SOURCE_TEXT_CHARS]
    return out




def build_attributed_passages(sources: list[dict]) -> list[dict]:
    """Split overlapping source spans into disjoint passages carrying all source numbers."""
    boundaries: set[int] = set()
    for src in sources:
        for start, end in src["spans"]:
            if end > start:
                boundaries.add(start)
                boundaries.add(end)
    if len(boundaries) < 2:
        return []

    points = sorted(boundaries)
    raw_segments: list[list] = []
    for i in range(len(points) - 1):
        seg_start, seg_end = points[i], points[i + 1]
        active = [
            src["number"]
            for src in sources
            if any(s <= seg_start and seg_end <= e for s, e in src["spans"])
        ]
        if not active:
            continue
        if (
            raw_segments
            and raw_segments[-1][1] == seg_start
            and raw_segments[-1][2] == active
        ):
            raw_segments[-1][1] = seg_end
        else:
            raw_segments.append([seg_start, seg_end, active])

    return [
        {
            "id": idx,
            "start": seg[0],
            "end": seg[1],
            "source_numbers": seg[2],
        }
        for idx, seg in enumerate(raw_segments)
    ]


def merge_adjacent_passages(text: str, passages: list[dict]) -> list[dict]:
    """Fuse passages that carry the same sources and have only punctuation/space between them.

    Passages with *different* `source_numbers` (e.g. `[1]` vs `[1, 2]`) stay separate
    so per-sentence source attribution created by `build_attributed_passages` is not
    smeared across an entire paragraph.
    """
    merged: list[dict] = []
    for passage in sorted(passages, key=lambda p: (int(p["start"]), int(p["end"]))):
        start, end = int(passage["start"]), int(passage["end"])
        numbers = sorted(set(passage.get("source_numbers") or []))
        if (
            merged
            and merged[-1]["source_numbers"] == numbers
            and not _WORD_RE.search(text[merged[-1]["end"] : start])
        ):
            last = merged[-1]
            last["end"] = max(last["end"], end)
        else:
            merged.append(
                {"id": passage["id"], "start": start, "end": end, "source_numbers": numbers}
            )
    return merged


def _append_source_hit(by_url: dict[str, dict], hit: dict) -> None:
    url = sanitize_http_url(hit.get("url"))
    if not url:
        return
    text = str(hit.get("text") or "")[:MAX_SOURCE_TEXT_CHARS]
    if not text.strip():
        return
    key = canonical_url_key(url)
    existing = by_url.get(key)
    if existing is None:
        if len(by_url) >= MAX_CANDIDATE_SOURCES:
            return
        by_url[key] = {
            "title": _clean_text(hit.get("title"), limit=200) or url,
            "url": url,
            "snippet": _clean_text(hit.get("snippet"), limit=320),
            "texts": [text],
            "total_chars": len(text),
            "has_full": bool(hit.get("full")),
            "hit_count": 1,
        }
        return
    existing["hit_count"] = existing.get("hit_count", 1) + 1
    existing["has_full"] = existing.get("has_full", False) or bool(hit.get("full"))
    remaining = MAX_SOURCE_TEXT_CHARS - existing["total_chars"]
    if remaining > 0 and text not in existing["texts"]:
        clipped = text[:remaining]
        existing["texts"].append(clipped)
        existing["total_chars"] += len(clipped)
    if not existing["snippet"] and hit.get("snippet"):
        existing["snippet"] = _clean_text(hit.get("snippet"), limit=320)


@dataclass
class _RoundResult:
    """Outcome of one parallel batch of Tavily queries."""

    hits: dict[int, list[dict]] = field(default_factory=dict)
    completed: int = 0
    error: WebSearchError | None = None
    reason: str | None = None
    message: str | None = None


def _run_queries(
    queries: list,
    invoke,
    *,
    max_workers: int,
    deadline: float,
    budget_s: float,
) -> _RoundResult:
    """Run `queries` with bounded concurrency until `deadline`; never raises.

    Failures and timeouts are reported through `reason`/`message`/`error`; the
    caller decides whether they are fatal (first round) or best-effort (follow-up).
    """
    out = _RoundResult()
    if not queries:
        return out
    pool = ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(queries))))
    futures = {pool.submit(invoke, q): i for i, q in enumerate(queries)}
    try:
        remaining = max(0.01, deadline - time.monotonic())
        for fut in as_completed(futures, timeout=remaining):
            try:
                hits = fut.result()
            except WebSearchError as exc:
                err = exc
            except (http.client.HTTPException, OSError):
                err = WebSearchError(
                    "Connection to the web search service was interrupted.",
                    "web_search_offline",
                    503,
                )
            except Exception:
                err = WebSearchError(
                    "A web search query failed unexpectedly.",
                    "web_search_upstream_error",
                    502,
                )
            else:
                out.completed += 1
                out.hits[futures[fut]] = hits
                if time.monotonic() >= deadline:
                    if out.completed < len(queries):
                        out.reason = out.reason or "web_search_timeout"
                        out.message = (
                            out.message
                            or f"Time budget ({budget_s:.1f} s) reached; partial results."
                        )
                    break
                continue

            if out.error is None:
                out.error = err
            out.reason = out.reason or err.code
            out.message = out.message or err.message
            if err.code in {"web_search_auth_error", "web_search_quota_exceeded"}:
                break
    except TimeoutError:
        out.reason = out.reason or "web_search_timeout"
        out.message = (
            out.message
            or f"Time budget ({budget_s:.1f} s) reached; showing results found so far."
        )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return out


def _doc_kgram_spans(
    doc_text: str, preprocessor, k: int = _KGRAM_K
) -> list[tuple[str, int, int]]:
    """Precompute `(kgram, start, end)` once for `doc_text` across all web sources."""
    tokens = _spanned_tokens(doc_text, "text", preprocessor)
    return [
        (" ".join(t[0] for t in tokens[i : i + k]), tokens[i][1], tokens[i + k - 1][2])
        for i in range(len(tokens) - k + 1)
    ]


def _match_sources(
    by_url: dict[str, dict],
    doc_text: str,
    preprocessor,
    min_match_words: int,
    deadline: float,
    memo: dict,
    doc_kgrams: list[tuple[str, int, int]] | None = None,
) -> tuple[list[dict], bool]:
    """Score every collected source against `doc_text`.

    `memo` caches the result per `(url key, collected chars)`, so a second pass
    after the follow-up round only re-matches sources that gained text.
    Returns `(matched_sources, timed_out)`.
    """
    if doc_kgrams is None:
        doc_kgrams = _doc_kgram_spans(doc_text, preprocessor)
    matched: list[dict] = []
    for key, entry in by_url.items():
        if time.monotonic() >= deadline:
            return matched, True
        memo_key = (key, entry["total_chars"])
        if memo_key not in memo:
            memo[memo_key] = _match_one_source(
                entry, doc_text, preprocessor, min_match_words, doc_kgrams
            )
        if memo[memo_key] is not None:
            matched.append(memo[memo_key])
    return matched, False


def _match_one_source(
    entry: dict,
    doc_text: str,
    preprocessor,
    min_match_words: int,
    doc_kgrams: list[tuple[str, int, int]] | None = None,
) -> dict | None:
    combined_web_text = "\n\n".join(entry["texts"])[:MAX_SOURCE_TEXT_CHARS]
    cleaned = normalize_web_source_text(combined_web_text, strip_citations=True)
    if not cleaned.strip():
        return None

    if is_identical_text(doc_text, cleaned) or is_identical_text(doc_text, combined_web_text):
        merged = [(0, len(doc_text))]
    else:
        if doc_kgrams is None:
            doc_kgrams = _doc_kgram_spans(doc_text, preprocessor)
        if not doc_kgrams:
            return None
        web_stems = [t[0] for t in _spanned_tokens(cleaned, "text", preprocessor)]
        if len(web_stems) < _KGRAM_K:
            return None
        web_set = {
            " ".join(web_stems[i : i + _KGRAM_K]) for i in range(len(web_stems) - _KGRAM_K + 1)
        }
        raw_spans = [(s, e) for kg, s, e in doc_kgrams if kg in web_set]
        if not raw_spans:
            return None
        filtered = filter_by_word_count(doc_text, _merge_spans(raw_spans), min_match_words)
        merged = _merge_spans(filtered)

    if not merged:
        return None
    coverage = _coverage_ratio(doc_text, merged)
    if coverage <= 0.0:
        return None
    return {
        "title": entry["title"],
        "url": entry["url"],
        "snippet": entry["snippet"],
        "coverage": round(coverage, 4),
        "spans": [[s, e] for s, e in merged],
        "_chars": sum(e - s for s, e in merged),
    }


def _enrich_thin_sources(
    by_url: dict[str, dict],
    matched: list[dict],
    extract,
    attempted: set[str],
    *,
    uncovered_stems: set[str] | None = None,
    preprocessor=None,
) -> int:
    """Replace snippet-only text of matched/promising sources with full page text via `extract`.

    Best-effort: any failure leaves the sources as they were. Each URL is tried
    at most once per scan (`attempted`). When `uncovered_stems` is supplied, thin
    search hits whose snippet was chopped by `...` (so it missed an 8-word run)
    but shares distinctive vocabulary with uncovered document text are also queued.
    """
    matched_keys: set[str] = set()
    thin: list[tuple[int, int, str]] = []
    for src in matched:
        key = canonical_url_key(src["url"])
        matched_keys.add(key)
        entry = by_url.get(key)
        if entry is None or entry.get("has_full") or key in attempted:
            continue
        thin.append((1, src["_chars"], key))

    if uncovered_stems and preprocessor is not None:
        for key, entry in by_url.items():
            if key in matched_keys or entry.get("has_full") or key in attempted:
                continue
            sample = normalize_web_source_text("\n".join(entry["texts"]), strip_citations=True)
            tokens, _ = preprocessor.process(sample, language="text")
            shared_count = len(set(tokens) & uncovered_stems)
            if shared_count >= _MIN_THIN_SHARED_STEMS:
                score = shared_count * 10 + int(entry.get("hit_count", 1))
                thin.append((0, score, key))

    thin.sort(key=lambda item: (-item[0], -item[1], item[2]))
    keys = [key for _, _, key in thin[:MAX_EXTRACT_URLS]]
    if not keys:
        return 0
    attempted.update(keys)
    try:
        pages = extract([by_url[k]["url"] for k in keys])
    except Exception:  # noqa: BLE001 - enrichment must never break a scan
        return 0
    by_key = {canonical_url_key(u): t for u, t in pages.items()}
    enriched = 0
    for key in keys:
        text = by_key.get(key)
        if not text:
            continue
        entry = by_url[key]
        if len(text) >= entry["total_chars"]:
            entry["texts"] = [text]
        else:
            kept = [t for t in entry["texts"] if t not in text]
            entry["texts"] = [text, *kept]
        entry["total_chars"] = sum(len(t) for t in entry["texts"])
        entry["has_full"] = True
        enriched += 1
    return enriched


def _uncovered_gaps(text: str, covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return the `(start, end)` stretches of `text` outside every covered span."""
    gaps: list[tuple[int, int]] = []
    pos = 0
    for start, end in sorted(covered):
        if start > pos:
            gaps.append((pos, start))
        pos = max(pos, end)
    if pos < len(text):
        gaps.append((pos, len(text)))
    return gaps


def _norm_query(query: str) -> str:
    return " ".join(fold_text(query.strip('"')).split())


def _site_domain(url: str) -> str | None:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host or None


def _split_by_weight(total: int, weights: list[int]) -> list[int]:
    """Split `total` across `weights` proportionally (largest-remainder method)."""
    weight_sum = sum(weights)
    if total <= 0 or weight_sum <= 0:
        return [0] * len(weights)
    exact = [total * w / weight_sum for w in weights]
    shares = [int(x) for x in exact]
    order = sorted(range(len(weights)), key=lambda i: (-(exact[i] - shares[i]), i))
    for i in order[: total - sum(shares)]:
        shares[i] += 1
    return shares


def plan_followup_queries(
    text: str,
    covered: list[tuple[int, int]],
    budget: int,
    preprocessor,
    min_match_words: int = DEFAULT_MIN_MATCH_WORDS,
    *,
    sent: set[str] | None = None,
    domains: list[str] | None = None,
) -> list:
    """Spend the follow-up budget on the stretches of `text` no source matched.

    Returns plain query strings and `(query, domains)` pairs (search restricted to
    the sites that already matched, where a sibling article is likely). In order:
    1. one site-restricted query for each of the largest missed passages;
    2. the exact-phrase query per gap (`select_followup_queries`), up to half of
       what is left;
    3. the rest split across the missed passages by length, as distinctive
       sentences spread through each one, skipping queries already `sent`.
    """
    if budget <= 0:
        return []
    seen = set(sent or ())
    items: list = []

    def _take(query: str, scope: tuple[str, ...] = ()) -> bool:
        norm = _norm_query(query)
        if not norm or (not scope and norm in seen) or len(items) >= budget:
            return False
        if not scope:
            seen.add(norm)
        items.append((query, scope) if scope else query)
        return True

    big_gaps = [
        (start, end, n)
        for start, end in _uncovered_gaps(text, covered)
        if (n := len(_WORD_RE.findall(text[start:end]))) >= _FOLLOWUP_BIG_GAP_WORDS
    ]
    by_size = sorted(big_gaps, key=lambda g: (-g[2], g[0]))

    scope = tuple(dict.fromkeys(domains or ()))[:_FOLLOWUP_MAX_DOMAINS]
    if scope:
        for start, end, _ in by_size[:_FOLLOWUP_SITE_GAPS]:
            best, _, _ = select_distinctive_queries(
                text[start:end], preprocessor, max_queries=1, min_match_words=min_match_words
            )
            if best:
                _take(best[0], scope)

    quoted_budget = max(1, (budget - len(items)) // 2) if budget > len(items) else 0
    for query in select_followup_queries(text, covered, quoted_budget, min_match_words):
        _take(query)

    shares = _split_by_weight(budget - len(items), [n for _, _, n in big_gaps])
    for (start, end, _), share in zip(big_gaps, shares, strict=True):
        if share <= 0:
            continue
        pool, _, _ = select_distinctive_queries(
            text[start:end],
            preprocessor,
            max_queries=MAX_MAX_QUERIES,
            min_match_words=min_match_words,
        )
        fresh = [q for q in pool if _norm_query(q) not in seen]
        if not fresh:
            continue
        step = len(fresh) / share
        picks = dict.fromkeys(fresh[min(len(fresh) - 1, int(i * step))] for i in range(share))
        for query in picks:
            _take(query)
    return items


def select_followup_queries(
    text: str,
    covered: list[tuple[int, int]],
    budget: int,
    min_match_words: int = DEFAULT_MIN_MATCH_WORDS,
) -> list[str]:
    """Build concise exact-phrase queries for stretches of `text` no source has matched yet.

    Caps phrase length to `_MAX_FOLLOWUP_WORDS` (12 words) and stops at sentence
    boundaries once the minimum word count is met so search engines can match the
    exact quoted clause reliably.
    """
    if budget <= 0:
        return []
    floor = max(6, min(min_match_words, _MAX_FOLLOWUP_WORDS)) if min_match_words > 0 else 6
    gaps = _uncovered_gaps(text, covered)

    candidates: list[tuple[int, int, str]] = []
    for g_start, g_end in gaps:
        chunk = _LINEBREAK_HYPHEN_RE.sub(r"\1\2", text[g_start:g_end])
        first_word = _WORD_RE.search(chunk)
        if first_word is None:
            continue
        chunk = chunk[first_word.start() :].replace('"', " ")
        # Prefer a clean single-sentence clause if the first sentence already meets `floor`.
        clauses = _split_prose_sentences(chunk)
        selected_clause = chunk
        for clause in clauses:
            if len(_WORD_RE.findall(clause)) >= floor:
                selected_clause = clause
                break
        n_words = len(_WORD_RE.findall(chunk))
        if n_words >= floor:
            candidates.append((n_words, g_start, selected_clause))

    candidates.sort(key=lambda c: (-c[0], c[1]))
    chosen = sorted(candidates[:budget], key=lambda c: c[1])
    queries: list[str] = []
    seen: set[str] = set()
    for _, _, chunk in chosen:
        query = _trim_query(chunk, max_words=_MAX_FOLLOWUP_WORDS, max_chars=_MAX_FOLLOWUP_CHARS)
        norm = " ".join(fold_text(query).split())
        if query and norm not in seen:
            seen.add(norm)
            queries.append(f'"{query}"')
    return queries


def _accepts_keyword(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def run_web_search(
    doc_text: str,
    preprocessor,
    *,
    min_match_words: int = DEFAULT_MIN_MATCH_WORDS,
    max_queries: int | None = None,
    total_budget_s: float | None = None,
    max_workers: int = MAX_CONCURRENCY,
    query_fn=None,
    extract_fn=None,
) -> dict:
    """Search distinctive passages of `doc_text` on Tavily with bounded concurrency and time.

    If a timeout, quota, or network error occurs after at least one query has
    completed, returns the partial results collected so far with `partial=True`.
    """
    if query_fn is None:
        if is_web_search_blocked_by_missing_auth():
            raise WebSearchError(
                "Web Search is disabled on public deployments until APP_PASSWORD is set.",
                "web_search_auth_required",
                503,
            )
        api_key = os.environ.get("TAVILY_API_KEY", "").strip()
        if not api_key:
            raise WebSearchError(
                "Web Search is not configured on this server (missing TAVILY_API_KEY).",
                "web_search_unconfigured",
                503,
            )
    else:
        api_key = os.environ.get("TAVILY_API_KEY", "").strip()

    resolved_max = (
        default_max_queries()
        if max_queries is None
        else max(MIN_MAX_QUERIES, min(MAX_MAX_QUERIES, int(max_queries)))
    )
    budget_s = (
        default_total_budget_s() if total_budget_s is None else max(0.05, float(total_budget_s))
    )
    queries, total_candidates, sampled_ratio = select_distinctive_queries(
        doc_text, preprocessor, max_queries=resolved_max, min_match_words=min_match_words
    )

    caller = query_fn or query_tavily
    by_url: dict[str, dict] = {}
    memo: dict = {}
    doc_kgrams = _doc_kgram_spans(doc_text, preprocessor)
    started = time.monotonic()
    overall_deadline = started + budget_s
    query_deadline = started + (budget_s * 0.80 if budget_s > 2.0 else budget_s * 0.88)
    enrich_deadline = started + (budget_s * 0.94 if budget_s > 2.0 else budget_s * 0.95)

    def _invoke(item) -> list[dict]:
        q, scope = (item, ()) if isinstance(item, str) else item
        if caller is _REAL_QUERY_TAVILY:
            cache_key = f"{q}|site:{','.join(scope)}" if scope else q
            cached = _cache_get(cache_key)
            if cached is not None:
                return cached
            req_timeout = max(0.2, min(DEFAULT_TIMEOUT_S, query_deadline - time.monotonic()))
            fresh = query_tavily(
                q, api_key, timeout_s=req_timeout, include_domains=list(scope) or None
            )
            _cache_put(cache_key, fresh)
            return fresh
        if scope:
            return caller(q, api_key, include_domains=list(scope))
        return caller(q, api_key)

    site_search = caller is _REAL_QUERY_TAVILY or _accepts_keyword(caller, "include_domains")

    if caller is _REAL_QUERY_TAVILY:
        prune_cache()

    def _extract(urls: list[str]) -> dict[str, str]:
        if extract_fn is not None:
            return extract_fn(urls, api_key)
        out: dict[str, str] = {}
        missing: list[str] = []
        for url in urls:
            cache_key = "extract:" + canonical_url_key(url)
            cached = _cache_get(cache_key)
            if cached:
                out[url] = str(cached[0].get("text") or "")
            else:
                missing.append(url)
        if missing:
            req_timeout = max(0.2, min(DEFAULT_TIMEOUT_S * 2, enrich_deadline - time.monotonic()))
            fresh = extract_tavily(missing, api_key, timeout_s=req_timeout)
            for url, text in fresh.items():
                _cache_put("extract:" + canonical_url_key(url), [{"text": text}])
            out.update(fresh)
        return out

    can_extract = extract_fn is not None or caller is _REAL_QUERY_TAVILY
    extract_attempted: set[str] = set()
    extracted_sources = 0

    def _uncovered_stems(matched: list[dict]) -> set[str]:
        covered = _merge_spans([(int(s), int(e)) for src in matched for s, e in src["spans"]])
        if _coverage_ratio(doc_text, covered) >= 0.99:
            return set()
        pieces: list[str] = []
        pos = 0
        for start, end in covered:
            if start > pos:
                pieces.append(doc_text[pos:start])
            pos = max(pos, end)
        if pos < len(doc_text):
            pieces.append(doc_text[pos:])
        tokens, _ = preprocessor.process(" ".join(pieces), language="text")
        return set(tokens)

    def _enrich(matched: list[dict]) -> tuple[list[dict], bool]:
        nonlocal extracted_sources
        if not can_extract or time.monotonic() >= enrich_deadline:
            return matched, False
        gained = _enrich_thin_sources(
            by_url,
            matched,
            _extract,
            extract_attempted,
            uncovered_stems=_uncovered_stems(matched),
            preprocessor=preprocessor,
        )
        extracted_sources += gained
        if not gained:
            return matched, False
        return _match_sources(
            by_url, doc_text, preprocessor, min_match_words, overall_deadline, memo, doc_kgrams
        )

    def _collect(round_result: _RoundResult) -> None:
        # Merge in query order, not completion order, so repeated scans of the same
        # document combine source text identically (the char cap is order-sensitive).
        for idx in sorted(round_result.hits):
            for hit in round_result.hits[idx]:
                _append_source_hit(by_url, hit)

    first = _run_queries(
        queries, _invoke, max_workers=max_workers, deadline=query_deadline, budget_s=budget_s
    )
    _collect(first)
    queries_completed = first.completed
    partial = first.reason is not None
    partial_reason = first.reason
    partial_message = first.message

    if queries and queries_completed == 0:
        if first.error is not None:
            raise first.error
        raise WebSearchError(
            "The web search service timed out before any query completed.",
            "web_search_timeout",
            504,
        )

    matched_sources, match_timed_out = _match_sources(
        by_url, doc_text, preprocessor, min_match_words, overall_deadline, memo, doc_kgrams
    )
    if not match_timed_out:
        matched_sources, match_timed_out = _enrich(matched_sources)
    # Drop candidates that matched nothing, so the follow-up round has room and
    # memory stays bounded; a URL that turns up again is simply re-added.
    matched_keys = {canonical_url_key(src["url"]) for src in matched_sources}
    for key in [k for k in by_url if k not in matched_keys]:
        del by_url[key]

    # Follow-up round: re-search the stretches no source matched.
    followup_used = 0
    followup_completed = 0
    if not partial and not match_timed_out and time.monotonic() < query_deadline:
        covered = _merge_spans(
            [(int(s), int(e)) for src in matched_sources for s, e in src["spans"]]
        )
        ranked = sorted(matched_sources, key=lambda src: -src["coverage"])
        domains = [d for src in ranked if (d := _site_domain(src["url"]))] if site_search else []
        followups = plan_followup_queries(
            doc_text,
            covered,
            math.ceil(resolved_max / 2),
            preprocessor,
            min_match_words,
            sent={_norm_query(q) for q in queries},
            domains=domains,
        )
        followup_used = len(followups)
        if followups:
            second = _run_queries(
                followups,
                _invoke,
                max_workers=max_workers,
                deadline=query_deadline,
                budget_s=budget_s,
            )
            _collect(second)
            followup_completed = second.completed
            # Other follow-up failures are best-effort; running out of time or quota
            # means the document was not fully searched, so say so.
            if second.reason in {"web_search_timeout", "web_search_quota_exceeded"}:
                partial = True
                partial_reason = second.reason
                partial_message = second.message
            matched_sources, match_timed_out = _match_sources(
                by_url, doc_text, preprocessor, min_match_words, overall_deadline, memo
            )
            if not match_timed_out:
                matched_sources, match_timed_out = _enrich(matched_sources)

    if match_timed_out:
        partial = True
        partial_reason = partial_reason or "web_search_timeout"
        partial_message = (
            partial_message
            or f"Time budget ({budget_s:.1f} s) reached during matching; partial results."
        )

    matched_sources.sort(key=lambda s: (s["coverage"], s["_chars"], s["url"]), reverse=True)
    matched_sources = matched_sources[:MAX_WEB_SOURCES]
    sources: list[dict] = []
    all_spans: list[tuple[int, int]] = []
    for idx, src in enumerate(matched_sources, start=1):
        tuple_spans = [(int(s), int(e)) for s, e in src["spans"]]
        all_spans.extend(tuple_spans)
        sources.append(
            {
                "number": idx,
                "title": src["title"],
                "url": src["url"],
                "snippet": src["snippet"],
                "coverage": src["coverage"],
                "spans": src["spans"],
            }
        )

    union_spans = _merge_spans(all_spans)
    overall = _coverage_ratio(doc_text, union_spans)
    passages = build_attributed_passages(sources)

    return {
        "overall_similarity": round(overall, 4),
        "queries_used": len(queries),
        "queries_completed": queries_completed,
        "followup_queries_used": followup_used,
        "followup_queries_completed": followup_completed,
        "extracted_sources": extracted_sources,
        "candidate_sentences_total": total_candidates,
        "sampled_char_ratio": round(sampled_ratio, 4),
        "max_queries": resolved_max,
        "partial": partial,
        "partial_reason": partial_reason,
        "partial_message": partial_message,
        "sources": sources,
        "passages": passages,
    }
