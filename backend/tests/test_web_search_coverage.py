"""test_web_search_coverage.py — Edge cases of the Web Search helpers.

Complements `test_web_search.py`: environment parsing, query selection,
Tavily response sanitization, de-duplication and failure handling. No test
here touches the network; `urlopen` is always replaced.
"""
import io
import json
import urllib.error

import pytest

from src import web_search
from src.preprocessor import Preprocessor


@pytest.fixture
def pre():
    return Preprocessor(exclusions_path="__no_such_file__")


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _respond(monkeypatch, body):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    monkeypatch.setattr(
        web_search.urllib.request, "urlopen", lambda *_a, **_k: _FakeResponse(raw)
    )


def _raise(monkeypatch, exc):
    def boom(*_a, **_k):
        raise exc

    monkeypatch.setattr(web_search.urllib.request, "urlopen", boom)


# -- Environment parsing -----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("7", 7), ("0", 1), ("999", 30), ("many", web_search.DEFAULT_MAX_QUERIES)],
)
def test_default_max_queries_is_clamped(monkeypatch, raw, expected):
    monkeypatch.setenv("WEB_SEARCH_MAX_QUERIES", raw)
    assert web_search.default_max_queries() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("40", 40.0), ("1", 5.0), ("500", 105.0), ("soon", web_search.DEFAULT_TOTAL_BUDGET_S)],
)
def test_default_total_budget_is_clamped(monkeypatch, raw, expected):
    monkeypatch.setenv("WEB_SEARCH_BUDGET_S", raw)
    assert web_search.default_total_budget_s() == expected


def test_sanitize_http_url_rejects_unusable_values():
    assert web_search.sanitize_http_url(None) is None
    assert web_search.sanitize_http_url("   ") is None
    assert web_search.sanitize_http_url("http://[bad") is None
    assert web_search.sanitize_http_url("https://") is None
    assert web_search.sanitize_http_url("https://a.example/\x00x") == "https://a.example/x"


def test_clean_text_truncates_and_strips_control_characters():
    assert web_search._clean_text(None) == ""
    assert web_search._clean_text(42) == ""  # type: ignore[arg-type]
    assert web_search._clean_text("a\x00b") == "a b"
    assert web_search._clean_text("x" * 50, limit=10).endswith("…")


# -- Query selection ---------------------------------------------------------


def _sentences(count: int) -> str:
    return " ".join(
        f"Sentence number {i} discusses unique topic{i} alongside remarkable subject{i} "
        f"research material{i}."
        for i in range(count)
    )


def test_selection_samples_evenly_when_candidates_exceed_budget(pre):
    queries, total, ratio = web_search.select_distinctive_queries(
        _sentences(12), pre, max_queries=4, min_match_words=8
    )
    assert total == 12
    assert len(queries) == 4
    assert queries == sorted(queries, key=lambda q: int(q.split()[2]))
    assert 0.0 < ratio <= 1.0


def test_selection_drops_duplicates_and_short_sentences(pre):
    text = "Too short. " + "The same distinctive research sentence appears twice here today. " * 2
    queries, total, _ = web_search.select_distinctive_queries(text, pre, min_match_words=8)
    assert total == 1
    assert len(queries) == 1


def test_selection_falls_back_to_whole_text_without_sentences(pre):
    queries, total, ratio = web_search.select_distinctive_queries("tiny text", pre)
    assert queries == ["tiny text"]
    assert total == 1
    assert ratio == 1.0


def test_selection_of_blank_text_returns_nothing(pre):
    assert web_search.select_distinctive_queries("   ", pre) == ([], 0, 0.0)


def test_query_trimming_limits_words_and_characters():
    assert len(web_search._trim_query("word " * 100).split()) == web_search._MAX_QUERY_WORDS
    long_words = " ".join(["x" * 30] * 20)
    assert len(web_search._trim_query(long_words)) <= web_search._MAX_QUERY_CHARS


# -- Tavily transport --------------------------------------------------------


def _http_error(code):
    return urllib.error.HTTPError("https://api.tavily.com/search", code, "err", {}, None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (401, "web_search_auth_error"),
        (403, "web_search_auth_error"),
        (429, "web_search_quota_exceeded"),
        (500, "web_search_upstream_error"),
    ],
)
def test_query_tavily_maps_http_errors(monkeypatch, code, expected):
    _raise(monkeypatch, _http_error(code))
    with pytest.raises(web_search.WebSearchError) as info:
        web_search.query_tavily("q", "key")
    assert info.value.code == expected


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (TimeoutError(), "web_search_timeout"),
        (urllib.error.URLError(TimeoutError()), "web_search_timeout"),
        (urllib.error.URLError("dns"), "web_search_offline"),
        (ConnectionResetError(), "web_search_offline"),
    ],
)
def test_query_tavily_maps_transport_errors(monkeypatch, exc, expected):
    _raise(monkeypatch, exc)
    with pytest.raises(web_search.WebSearchError) as info:
        web_search.query_tavily("q", "key")
    assert info.value.code == expected


def test_query_tavily_rejects_malformed_json(monkeypatch):
    _respond(monkeypatch, b"<html>not json</html>")
    with pytest.raises(web_search.WebSearchError) as info:
        web_search.query_tavily("q", "key")
    assert info.value.code == "web_search_upstream_error"


def test_query_tavily_ignores_unexpected_result_shapes(monkeypatch):
    _respond(monkeypatch, {"results": "nope"})
    assert web_search.query_tavily("q", "key") == []
    _respond(monkeypatch, ["not", "a", "dict"])
    assert web_search.query_tavily("q", "key") == []


def test_query_tavily_sanitizes_and_filters_results(monkeypatch):
    _respond(
        monkeypatch,
        {
            "results": [
                "junk",
                {"url": "javascript:alert(1)", "content": "bad scheme"},
                {"url": "https://ok.example/a", "content": "", "raw_content": "  "},
                {"url": "https://ok.example/b", "content": "only snippet text", "title": ""},
                {"url": "https://ok.example/c", "raw_content": "full page", "content": "s"},
            ]
        },
    )
    hits = web_search.query_tavily("q", "key")
    assert [h["url"] for h in hits] == ["https://ok.example/b", "https://ok.example/c"]
    assert hits[0]["title"] == "https://ok.example/b"
    assert hits[0]["text"] == "only snippet text"
    assert hits[1]["text"] == "full page"


# -- Source accumulation -----------------------------------------------------


def test_append_source_hit_merges_same_url_and_respects_caps():
    by_url: dict = {}
    web_search._append_source_hit(by_url, {"url": "", "text": "x"})
    web_search._append_source_hit(by_url, {"url": "https://a.example/p", "text": "  "})
    web_search._append_source_hit(by_url, {"url": "https://a.example/p/", "text": "first"})
    web_search._append_source_hit(
        by_url, {"url": "https://a.example/p", "text": "second", "snippet": "late snippet"}
    )
    web_search._append_source_hit(by_url, {"url": "https://a.example/p", "text": "second"})
    assert len(by_url) == 1
    entry = next(iter(by_url.values()))
    assert entry["texts"] == ["first", "second"]
    assert entry["snippet"] == "late snippet"


def test_append_source_hit_stops_at_source_limit(monkeypatch):
    monkeypatch.setattr(web_search, "MAX_CANDIDATE_SOURCES", 2)
    by_url: dict = {}
    for i in range(5):
        web_search._append_source_hit(by_url, {"url": f"https://s{i}.example/", "text": "t"})
    assert len(by_url) == 2


# -- run_web_search ----------------------------------------------------------

_DOC = _sentences(3)


def test_run_web_search_requires_configuration(pre, monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    with pytest.raises(web_search.WebSearchError) as info:
        web_search.run_web_search(_DOC, pre)
    assert info.value.code == "web_search_unconfigured"

    monkeypatch.setenv("PLAGCHECK_PUBLIC_DEPLOY", "1")
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    with pytest.raises(web_search.WebSearchError) as info:
        web_search.run_web_search(_DOC, pre)
    assert info.value.code == "web_search_auth_required"


def test_run_web_search_raises_first_error_when_every_query_fails(pre):
    def failing(_q, _key):
        raise web_search.WebSearchError("quota", "web_search_quota_exceeded", 429)

    with pytest.raises(web_search.WebSearchError) as info:
        web_search.run_web_search(_DOC, pre, query_fn=failing, max_queries=3)
    assert info.value.code == "web_search_quota_exceeded"


def test_run_web_search_wraps_unexpected_query_failures(pre):
    def crashing(_q, _key):
        raise RuntimeError("boom")

    with pytest.raises(web_search.WebSearchError) as info:
        web_search.run_web_search(_DOC, pre, query_fn=crashing, max_queries=2)
    assert info.value.code == "web_search_upstream_error"


def test_run_web_search_with_no_hits_reports_zero_similarity(pre):
    result = web_search.run_web_search(_DOC, pre, query_fn=lambda *_: [], max_queries=3)
    assert result["overall_similarity"] == 0.0
    assert result["sources"] == []
    assert result["partial"] is False


def test_run_web_search_ignores_sources_that_share_no_text(pre):
    unrelated = [
        {
            "url": "https://other.example/x",
            "title": "Other",
            "snippet": "",
            "text": "Completely different gardening advice about tomatoes and soil.",
        }
    ]
    result = web_search.run_web_search(_DOC, pre, query_fn=lambda *_: unrelated, max_queries=2)
    assert result["sources"] == []
    assert result["overall_similarity"] == 0.0


# -- determinism & response cache --------------------------------------------


def test_sources_merge_in_query_order_not_completion_order(pre):
    """Slow early queries must not change how a URL's page text is combined."""
    import time

    doc = _sentences(4)
    queries, _, _ = web_search.select_distinctive_queries(doc, pre, max_queries=4)
    assert len(queries) == 4
    order = {q: i for i, q in enumerate(queries)}
    merged_texts: list[list[str]] = []

    def run(delay_for):
        def fake(q, _key):
            time.sleep(delay_for(order[q]))
            return [{"title": f"t{order[q]}", "url": "https://x.test/page",
                     "snippet": f"s{order[q]}", "text": f"{q} chunk{order[q]}"}]

        captured: dict = {}
        real = web_search._append_source_hit

        def spy(by_url, hit):
            real(by_url, hit)
            captured["by_url"] = by_url

        web_search._append_source_hit = spy
        try:
            web_search.run_web_search(doc, pre, query_fn=fake, max_queries=4)
        finally:
            web_search._append_source_hit = real
        merged_texts.append(next(iter(captured["by_url"].values()))["texts"])

    run(lambda i: 0.0)
    run(lambda i: (3 - i) * 0.05)  # first query finishes last
    assert merged_texts[0] == merged_texts[1]
    assert [t.rsplit("chunk", 1)[1] for t in merged_texts[0]] == ["0", "1", "2", "3"]


def _fake_urlopen_counter(calls):
    import io
    import json

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout=None):
        calls.append(1)
        body = {"results": [{"url": "https://x.test/a", "title": "A",
                             "content": "snippet", "raw_content": "page body text"}]}
        return _Resp(json.dumps(body).encode())

    return fake


def test_real_tavily_path_uses_disk_cache(pre, monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(web_search.urllib.request, "urlopen", _fake_urlopen_counter(calls))
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-key")
    monkeypatch.delenv("PLAGCHECK_PUBLIC_DEPLOY", raising=False)
    monkeypatch.setenv("WEB_SEARCH_CACHE_TTL_S", "3600")

    web_search.run_web_search(_DOC, pre, max_queries=2)
    first = len(calls)
    assert first >= 1
    web_search.run_web_search(_DOC, pre, max_queries=2)
    assert len(calls) == first  # second scan served entirely from cache


def test_cache_ttl_zero_disables_cache(pre, monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(web_search.urllib.request, "urlopen", _fake_urlopen_counter(calls))
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-key")
    monkeypatch.delenv("PLAGCHECK_PUBLIC_DEPLOY", raising=False)
    monkeypatch.setenv("WEB_SEARCH_CACHE_TTL_S", "0")

    web_search.run_web_search(_DOC, pre, max_queries=2)
    first = len(calls)
    web_search.run_web_search(_DOC, pre, max_queries=2)
    assert len(calls) == first * 2


def test_cache_ignores_expired_and_corrupt_entries(monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_CACHE_TTL_S", "100")
    web_search._cache_put("q", [{"url": "https://x.test"}])
    assert web_search._cache_get("q") == [{"url": "https://x.test"}]

    monkeypatch.setattr(web_search.time, "time", lambda: 10**10)
    assert web_search._cache_get("q") is None  # expired

    with open(web_search._cache_path("bad"), "w", encoding="utf-8") as fh:
        fh.write("{not json")
    assert web_search._cache_get("bad") is None


def test_merge_adjacent_passages_joins_same_source_neighbours_split_only_by_punctuation():
    text = "alpha beta. gamma delta, then a completely unrelated stretch of words epsilon zeta"
    passages = [
        {"id": 0, "start": 0, "end": 10, "source_numbers": [1, 2]},
        {"id": 1, "start": 12, "end": 24, "source_numbers": [2, 1]},
        {"id": 2, "start": 70, "end": 82, "source_numbers": [3]},
    ]
    merged = web_search.merge_adjacent_passages(text, passages)
    assert [(m["start"], m["end"], m["source_numbers"]) for m in merged] == [
        (0, 24, [1, 2]),
        (70, 82, [3]),
    ]
    assert merged[0]["id"] == 0


def test_merge_adjacent_passages_preserves_distinct_source_boundaries():
    text = "first sentence from source one. second sentence shared by one and two."
    passages = [
        {"id": 0, "start": 0, "end": 31, "source_numbers": [1]},
        {"id": 1, "start": 32, "end": 70, "source_numbers": [1, 2]},
    ]
    merged = web_search.merge_adjacent_passages(text, passages)
    assert [(m["start"], m["end"], m["source_numbers"]) for m in merged] == [
        (0, 31, [1]),
        (32, 70, [1, 2]),
    ]


def test_merge_adjacent_passages_keeps_word_separated_passages_apart():
    text = "one two three four five"
    passages = [
        {"id": 0, "start": 0, "end": 3, "source_numbers": [1]},
        {"id": 1, "start": 8, "end": 13, "source_numbers": [2]},
    ]
    assert len(web_search.merge_adjacent_passages(text, passages)) == 2


def test_prune_cache_removes_only_expired_entries(monkeypatch):
    import os

    monkeypatch.setenv("WEB_SEARCH_CACHE_TTL_S", "100")
    web_search._cache_put("old", [{"url": "https://x.test/old"}])
    web_search._cache_put("new", [{"url": "https://x.test/new"}])
    old_file = web_search._cache_path("old")
    ancient = os.path.getmtime(old_file) - 1000
    os.utime(old_file, (ancient, ancient))

    assert web_search.prune_cache() == 1
    assert not os.path.exists(old_file)
    assert web_search._cache_get("new") is not None


def test_prune_cache_clears_everything_when_the_cache_is_disabled(monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_CACHE_TTL_S", "100")
    web_search._cache_put("q", [{"url": "https://x.test"}])
    monkeypatch.setenv("WEB_SEARCH_CACHE_TTL_S", "0")
    assert web_search.prune_cache() == 1


def test_prune_cache_ignores_a_missing_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(web_search, "_CACHE_DIR", str(tmp_path / "never-created"))
    assert web_search.prune_cache() == 0


# -- follow-up round for unmatched stretches ----------------------------------


def _page(url, text):
    return [{"url": url, "title": url, "snippet": "", "text": text}]


def test_followup_round_searches_the_stretch_the_first_round_missed(pre):
    doc = _sentences(3)
    sentences = [s.strip() + "." for s in doc.split(".") if s.strip()]
    seen: list[str] = []

    def fake(q, _key):
        seen.append(q)
        if q.startswith('"'):
            return _page("https://b.test/", sentences[2])
        return _page("https://a.test/", " ".join(sentences[:2]))

    # Only the first two sentences are queried up front; the third is left for the follow-up.
    first_only = web_search.run_web_search(
        doc, pre, query_fn=lambda q, _k: _page("https://a.test/", " ".join(sentences[:2])),
        max_queries=1,
    )
    result = web_search.run_web_search(doc, pre, query_fn=fake, max_queries=1)

    quoted = [q for q in seen if q.startswith('"')]
    assert len(quoted) == 1
    assert "topic2" in quoted[0]
    assert result["followup_queries_used"] == 1
    assert result["followup_queries_completed"] == 1
    assert len(result["sources"]) == 2
    assert result["overall_similarity"] > first_only["overall_similarity"]


def test_followup_round_is_skipped_when_everything_is_covered(pre):
    doc = _sentences(3)
    seen: list[str] = []

    def fake(q, _key):
        seen.append(q)
        return _page("https://a.test/", doc)

    result = web_search.run_web_search(doc, pre, query_fn=fake, max_queries=3)
    assert result["overall_similarity"] == 1.0
    assert result["followup_queries_used"] == 0
    assert not any(q.startswith('"') for q in seen)


def test_followup_failure_keeps_first_round_results(pre):
    doc = _sentences(3)
    sentences = [s.strip() + "." for s in doc.split(".") if s.strip()]

    def fake(q, _key):
        if q.startswith('"'):
            raise web_search.WebSearchError("down", "web_search_upstream_error", 502)
        return _page("https://a.test/", " ".join(sentences[:2]))

    result = web_search.run_web_search(doc, pre, query_fn=fake, max_queries=1)
    assert result["followup_queries_used"] == 1
    assert result["followup_queries_completed"] == 0
    assert result["partial"] is False
    assert len(result["sources"]) == 1


def test_followup_quota_error_marks_the_scan_partial(pre):
    doc = _sentences(3)
    sentences = [s.strip() + "." for s in doc.split(".") if s.strip()]

    def fake(q, _key):
        if q.startswith('"'):
            raise web_search.WebSearchError("quota", "web_search_quota_exceeded", 429)
        return _page("https://a.test/", " ".join(sentences[:2]))

    result = web_search.run_web_search(doc, pre, query_fn=fake, max_queries=1)
    assert result["partial"] is True
    assert result["partial_reason"] == "web_search_quota_exceeded"
    assert len(result["sources"]) == 1


def test_select_followup_queries_picks_largest_gaps_in_document_order():
    words = lambda tag, n: " ".join(f"{tag}{i}" for i in range(n))  # noqa: E731
    parts = [words("a", 8), words("b", 20), words("c", 12), words("d", 3), words("e", 15)]
    text, covered, pos = "", [], 0
    for i, part in enumerate(parts):
        if i % 2 == 1:  # b and d are "covered", the rest are gaps
            covered.append((pos, pos + len(part)))
        text += part + " "
        pos = len(text)
    queries = web_search.select_followup_queries(text, covered, budget=2, min_match_words=6)
    assert len(queries) == 2
    # a (8 words) is smaller than c (12) and e (15), so c and e win, in document order.
    assert "c0" in queries[0] and "e0" in queries[1]
    assert all(q.startswith('"') and q.endswith('"') for q in queries)


def test_select_followup_queries_ignores_short_gaps_and_zero_budget():
    text = "one two three four. " + "x" * 5
    assert web_search.select_followup_queries(text, [], budget=3) == []
    assert web_search.select_followup_queries(_sentences(2), [], budget=0) == []


def test_select_followup_queries_strips_quotes_and_leading_punctuation():
    text = '..., say "hello there my dear friend how are you today" again'
    (query,) = web_search.select_followup_queries(text, [], budget=1, min_match_words=6)
    assert query.startswith('"say hello there')
    assert query.count('"') == 2


def test_matches_beyond_the_old_50k_char_cap_are_found(pre):
    doc = _sentences(2)
    filler = " ".join(f"filler{i}" for i in range(20_000))  # ~200k chars of unrelated text
    assert len(filler) > 120_000
    page = filler[:120_000] + " " + doc
    result = web_search.run_web_search(
        doc, pre, query_fn=lambda *_: _page("https://long.test/", page), max_queries=2
    )
    assert result["overall_similarity"] > 0.9


# -- Tavily Extract enrichment for snippet-only sources -----------------------


def _thin(url, text):
    return [{"url": url, "title": url, "snippet": "", "text": text, "full": False}]


def test_snippet_only_source_is_reread_in_full_via_extract(pre):
    doc = _sentences(4)
    first_sentence = doc.split(". ")[0] + "."
    calls: list[list[str]] = []

    def extract(urls, _key):
        calls.append(list(urls))
        return {"https://thin.test/a": doc}

    result = web_search.run_web_search(
        doc, pre, query_fn=lambda *_: _thin("https://thin.test/a", first_sentence),
        extract_fn=extract, max_queries=4,
    )
    assert calls == [["https://thin.test/a"]]
    assert result["extracted_sources"] == 1
    assert result["overall_similarity"] == 1.0
    assert result["followup_queries_used"] == 0


def test_extract_skips_full_and_unmatched_sources(pre):
    doc = _sentences(3)
    calls: list[list[str]] = []

    def fake(_q, _key):
        return [
            {"url": "https://full.test/", "title": "F", "snippet": "", "text": doc, "full": True},
            *_thin("https://other.test/", "gardening advice about tomatoes and soil today"),
        ]

    result = web_search.run_web_search(
        doc, pre, query_fn=fake, extract_fn=lambda u, _k: calls.append(u) or {}, max_queries=3
    )
    assert calls == []
    assert result["extracted_sources"] == 0


def test_extract_failure_keeps_snippet_results(pre):
    doc = _sentences(4)
    first_sentence = doc.split(". ")[0] + "."

    def boom(_urls, _key):
        raise web_search.WebSearchError("quota", "web_search_quota_exceeded", 429)

    result = web_search.run_web_search(
        doc, pre, query_fn=lambda *_: _thin("https://thin.test/a", first_sentence),
        extract_fn=boom, max_queries=4,
    )
    assert result["partial"] is False
    assert result["extracted_sources"] == 0
    assert len(result["sources"]) == 1


def test_extract_is_capped_and_each_url_tried_once():
    by_url, matched = {}, []
    for i in range(web_search.MAX_EXTRACT_URLS + 5):
        url = f"https://s{i}.test/"
        web_search._append_source_hit(by_url, _thin(url, f"text {i}")[0])
        matched.append({"url": url, "_chars": i})
    calls: list[list[str]] = []
    attempted: set[str] = set()
    extract = lambda urls: calls.append(urls) or {}  # noqa: E731
    assert web_search._enrich_thin_sources(by_url, matched, extract, attempted) == 0
    assert len(calls[0]) == web_search.MAX_EXTRACT_URLS
    assert "https://s14.test/" in calls[0]  # largest matches first
    web_search._enrich_thin_sources(by_url, matched, extract, attempted)
    assert len(calls[1]) == 5 and not set(calls[0]) & set(calls[1])


def test_extract_tavily_sanitizes_response(monkeypatch):
    _respond(monkeypatch, {"results": [
        {"url": "https://ok.test/a", "raw_content": "full page text"},
        {"url": "javascript:alert(1)", "raw_content": "x"},
        {"url": "https://empty.test/", "raw_content": "   "},
        "junk",
    ]})
    out = web_search.extract_tavily(["https://ok.test/a", "ftp://nope"], "k")
    assert out == {"https://ok.test/a": "full page text"}
    assert web_search.extract_tavily(["notaurl"], "k") == {}


@pytest.mark.parametrize(("status", "code"), [(401, "web_search_auth_error"),
                                              (429, "web_search_quota_exceeded")])
def test_extract_tavily_maps_http_errors(monkeypatch, status, code):
    _raise(monkeypatch, urllib.error.HTTPError("u", status, "x", {}, None))
    with pytest.raises(web_search.WebSearchError) as info:
        web_search.extract_tavily(["https://ok.test/"], "k")
    assert info.value.code == code


def test_query_tavily_marks_full_page_hits(monkeypatch):
    _respond(monkeypatch, {"results": [
        {"url": "https://a.test/", "title": "A", "content": "snip", "raw_content": "whole page"},
        {"url": "https://b.test/", "title": "B", "content": "only a snippet", "raw_content": None},
    ]})
    hits = web_search.query_tavily("q", "k")
    assert [(h["url"], h["full"]) for h in hits] == [("https://a.test/", True),
                                                     ("https://b.test/", False)]


def test_real_path_caches_extract_results(pre, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "k")
    monkeypatch.setenv("WEB_SEARCH_CACHE_TTL_S", "100")
    doc = _sentences(4)
    first_sentence = doc.split(". ")[0] + "."
    extract_calls: list[list[str]] = []
    monkeypatch.setattr(web_search, "query_tavily",
                        lambda *_a, **_k: _thin("https://thin.test/a", first_sentence))
    monkeypatch.setattr(web_search, "_REAL_QUERY_TAVILY", web_search.query_tavily)
    monkeypatch.setattr(web_search, "extract_tavily",
                        lambda urls, *_a, **_k: extract_calls.append(urls)
                        or {"https://thin.test/a": doc})
    for _ in range(2):
        result = web_search.run_web_search(doc, pre, max_queries=4)
        assert result["overall_similarity"] == 1.0
    assert extract_calls == [["https://thin.test/a"]]


# -- Audit regressions: Wikipedia Markdown, Turkish İ, PDF wraps, PDF clipping -


def test_wikipedia_markdown_and_turkish_dotted_i_match_near_100_percent(pre):
    user_doc = (
        "Galatasaray, İstanbul merkezli Türk profesyonel futbol takımıdır. "
        "Takım, Galatasaray Spor Kulübü'nün futbol şubesi olarak Ağustos 1911 yılında "
        "kuruldu ve 1997 tarihide kurulan Galatasaray Sportif Sınai ve Ticari "
        "Yatırımlar A.Ş. ile şirketleşti.\n"
        "Galatasaray, Türkiye'de kazandığı 26 kez Süper Lig, 19 kez Türkiye Kupası "
        "ve 17 kez Süper Kupa şampiyonluğu ile Türkiye'nin en başarılı futbol kulübü "
        "olmuştur, çünkü bu müsabakalar Türkiye Futbol Federasyonu ve UEFA tarafından "
        "belirlenen düzenlemelere uygun olarak tanınan ve muhasebe-\nleştirilen "
        "Türkiye'nin en üst düzey profesyonel ligleri ve kupalarıdır."
    )
    tavily_md = (
        "**Galatasaray**, "
        "[istanbul](https://tr.wikipedia.org/wiki/Galatasaray_(futbol_tak%C4%B1m%C4%B1)) "
        "merkezli Türk profesyonel [futbol](https://tr.wikipedia.org/wiki/Futbol) takımıdır. "
        "Takım, [Galatasaray Spor Kulübü](https://tr.wikipedia.org/wiki/Galatasaray_SK)'nün "
        "futbol şubesi olarak [Ağustos](https://tr.wikipedia.org/wiki/A%C4%9Fustos) "
        "[1911](https://tr.wikipedia.org/wiki/1911) yılında kuruldu ve "
        "[1997](https://tr.wikipedia.org/wiki/1997) tarihide kurulan Galatasaray Sportif "
        "Sınai ve Ticari Yatırımlar A.Ş. ile şirketleşti.[[6]](#cite_note-6)[[7]](#cite_note-7)\n\n"
        "Galatasaray, [Türkiye](https://tr.wikipedia.org/wiki/T%C3%BCrkiye)'de kazandığı "
        "26 kez [Süper Lig](https://tr.wikipedia.org/wiki/S%C3%BCper_Lig), 19 kez "
        "[Türkiye Kupası](https://tr.wikipedia.org/wiki/T%C3%BCrkiye_Kupas%C4%B1) ve 17 kez "
        "[Süper Kupa](https://tr.wikipedia.org/wiki/S%C3%BCper_Kupa) şampiyonluğu ile "
        "Türkiye'nin en başarılı futbol kulübü olmuştur,[[8]](#cite_note-8)[[9]](#cite_note-9) "
        "çünkü bu müsabakalar [Türkiye Futbol Federasyonu](https://tr.wikipedia.org/wiki/TFF) "
        "ve [UEFA](https://tr.wikipedia.org/wiki/UEFA)[[11]](#cite_note-11)[[11]](#cite_note-11) "
        "tarafından belirlenen düzenlemelere uygun olarak tanınan ve "
        "muhasebeleştirilen[[12]](#cite_note-12) "
        "Türkiye'nin en üst düzey profesyonel ligleri ve kupalarıdır."
    )
    res = web_search.run_web_search(
        user_doc,
        pre,
        query_fn=lambda _q, _k: _page("https://tr.wikipedia.org/wiki/Galatasaray", tavily_md),
        max_queries=6,
    )
    assert res["overall_similarity"] >= 0.95


def test_pdf_soft_line_wraps_and_abbreviations_do_not_fragment_sentences(pre):
    pdf_wrapped = (
        "Galatasaray Sportif Sınai ve Ticari\n"
        "Yatırımlar A.Ş. ile şirketleşti ve büyüdü.\n\n"
        "Prof. Dr. Ahmet Yılmaz tarafından hazırlanan\n"
        "akademik intihal tespit raporu başarıyla tamamlandı."
    )
    queries, total, _ = web_search.select_distinctive_queries(
        pdf_wrapped, pre, max_queries=5, min_match_words=8
    )
    assert total == 2
    assert any("A.Ş. ile şirketleşti" in q for q in queries)
    assert any("Prof. Dr. Ahmet Yılmaz" in q for q in queries)


def test_ellipsis_chopped_thin_snippet_is_promoted_to_extract(pre):
    doc = (
        "Distributed consensus algorithms tolerate node failures across asynchronous "
        "computer networks through replicated state machines and quorum voting."
    )
    chopped_snippet = (
        "Distributed consensus ... tolerate node failures ... replicated state machines ..."
    )
    extracted_urls: list[list[str]] = []

    def extract(urls, _key):
        extracted_urls.append(list(urls))
        return {"https://paper.test/consensus": doc}

    res = web_search.run_web_search(
        doc,
        pre,
        query_fn=lambda *_: _thin("https://paper.test/consensus", chopped_snippet),
        extract_fn=extract,
        max_queries=2,
    )
    assert extracted_urls == [["https://paper.test/consensus"]]
    assert res["extracted_sources"] == 1
    assert res["overall_similarity"] == 1.0


def test_web_pdf_export_wraps_long_paragraphs_without_clipping():
    import pymupdf

    from src.pdf_report import build_web_pdf_bytes

    long_para = (
        "Galatasaray, İstanbul merkezli Türk profesyonel futbol takımıdır. "
        "Takım, Galatasaray Spor Kulübü futbol şubesi olarak Ağustos 1911 yılında "
        "kuruldu ve şirketleşerek faaliyetlerini sürdürdü."
    )
    pdf = build_web_pdf_bytes(
        "gs.txt",
        long_para,
        {
            "overall_similarity": 1.0,
            "sources": [
                {
                    "number": 1,
                    "title": "Vikipedi",
                    "url": "https://tr.wikipedia.org/wiki/Galatasaray",
                    "coverage": 1.0,
                }
            ],
            "passages": [{"id": 0, "start": 0, "end": len(long_para), "source_numbers": [1]}],
            "queries_used": 1,
            "queries_completed": 1,
            "followup_queries_completed": 1,
            "candidate_sentences_total": 1,
        },
    )
    with pymupdf.open("pdf", pdf) as doc:
        rendered = "\n".join(page.get_text() for page in doc)
    assert "faaliyetlerini sürdürdü." in rendered
    assert "(+1 follow-up)" in rendered


def test_check_web_disambiguates_duplicate_names_and_hides_temp_paths(client, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")
    monkeypatch.setattr(web_search, "query_tavily", lambda _q, _k: [])

    # Duplicate uploaded filenames are auto-disambiguated rather than rejected with 400.
    resp = client.post(
        "/api/check-web",
        data={
            "consent": "true",
            "files": [
                (io.BytesIO(b"First document text for web search check."), "essay.txt"),
                (io.BytesIO(b"Second document text for web search check."), "essay.txt"),
            ],
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    names = [d["name"] for d in resp.get_json()["web_documents"]]
    assert names == ["essay.txt", "essay (2).txt"]

    # Empty/corrupt upload error messages must show display_name, never the sandbox path.
    bad = client.post(
        "/api/check-web",
        data={
            "consent": "true",
            "files": [(io.BytesIO(b""), "empty_doc.txt")],
        },
        content_type="multipart/form-data",
    )
    assert bad.status_code == 400
    err_msg = bad.get_json()["error"]
    assert "empty_doc.txt" in err_msg
    assert "plagcheck_web_" not in err_msg
    assert "web_0" not in err_msg


def test_normalize_web_source_text_is_linear_on_unclosed_markdown_links():
    import time

    # Pathological unclosed links that trigger exponential ReDoS in naive regexes.
    malformed = ("[read more](https://example.com/2026/12/very/long/unclosed/url/path " * 2500)
    t0 = time.perf_counter()
    cleaned = web_search.normalize_web_source_text(malformed, strip_citations=True)
    elapsed = time.perf_counter() - t0
    # Linear work is ~0.1 s (~0.3 s under coverage tracing); a ReDoS takes many seconds.
    assert elapsed < 1.0, f"Markdown normalizer took {elapsed:.2f}s (expected < 1s)"
    assert "read more" in cleaned


# -- candidate cap, follow-up planning, site-restricted search ---------------


def test_source_found_by_a_late_query_survives_many_unrelated_hits(pre):
    doc = _sentences(10)
    late = [s.strip() + "." for s in doc.split(".") if s.strip()][9]

    def fake(q, _key):
        if "topic9" in q:
            return _page("https://late.test/", late)
        tag = abs(hash(q)) % 10_000
        return [
            {"url": f"https://noise{tag}-{i}.test/", "title": "n", "snippet": "",
             "text": "completely unrelated filler words about gardening tools"}
            for i in range(8)
        ]

    result = web_search.run_web_search(doc, pre, query_fn=fake, max_queries=10)
    assert [s["url"] for s in result["sources"]] == ["https://late.test/"]
    assert result["overall_similarity"] > 0.05


def test_reported_sources_are_capped_after_ranking(pre, monkeypatch):
    monkeypatch.setattr(web_search, "MAX_WEB_SOURCES", 2)
    doc = _sentences(4)
    sentences = [s.strip() + "." for s in doc.split(".") if s.strip()]

    def fake(q, _key):
        i = next(n for n in range(4) if f"topic{n} " in q)
        text = " ".join(sentences[: i + 1])  # source i covers sentences 0..i
        return _page(f"https://s{i}.test/", text)

    result = web_search.run_web_search(doc, pre, query_fn=fake, max_queries=4)
    urls = [s["url"] for s in result["sources"]]
    assert urls == ["https://s3.test/", "https://s2.test/"]
    assert result["overall_similarity"] == result["sources"][0]["coverage"]


def _gapped_text(small: int, large: int):
    """Text = [small gap][3 covered sentences][large gap], built from `_sentences`."""
    sentences = [s.strip() + "." for s in _sentences(small + 3 + large).split(".") if s.strip()]
    first = " ".join(sentences[:small])
    middle = " ".join(sentences[small : small + 3])
    text = f"{first} {middle} " + " ".join(sentences[small + 3 :])
    start = len(first) + 1
    return text, [(start, start + len(middle))], sentences


def test_plan_followup_queries_splits_the_budget_by_gap_length(pre):
    text, covered, sentences = _gapped_text(4, 16)
    already_sent = web_search._norm_query(sentences[12])
    items = web_search.plan_followup_queries(
        text, covered, 8, pre, min_match_words=6, sent={already_sent}
    )
    assert 4 <= len(items) <= 8
    assert all(isinstance(q, str) for q in items)
    assert already_sent not in {web_search._norm_query(q) for q in items}
    in_small = sum(any(f"topic{i} " in q for i in range(4)) for q in items)
    in_large = sum(any(f"topic{i} " in q for i in range(7, 23)) for q in items)
    assert in_large > in_small >= 1
    assert len({web_search._norm_query(q) for q in items}) == len(items)


def test_plan_followup_queries_adds_site_restricted_queries(pre):
    text, covered, _ = _gapped_text(4, 16)
    items = web_search.plan_followup_queries(
        text, covered, 5, pre, min_match_words=6, domains=["a.test", "a.test", "b.test"]
    )
    scoped = [q for q in items if not isinstance(q, str)]
    assert len(scoped) == 2  # one per big gap
    assert all(scope == ("a.test", "b.test") for _, scope in scoped)
    assert len(items) <= 5
    assert web_search.plan_followup_queries(text, covered, 0, pre) == []


def test_split_by_weight_uses_largest_remainders():
    assert web_search._split_by_weight(6, [1, 3]) == [2, 4]
    assert web_search._split_by_weight(5, [2, 2, 1]) == [2, 2, 1]
    assert web_search._split_by_weight(0, [1, 2]) == [0, 0]
    assert web_search._split_by_weight(3, []) == []


def test_followup_searches_matched_sites_for_a_missed_sibling_article(pre):
    sentences = [s.strip() + "." for s in _sentences(10).split(".") if s.strip()]
    doc = " ".join(sentences)
    scoped_calls: list[list[str]] = []

    def fake(q, _key, include_domains=None):
        if include_domains:
            scoped_calls.append(include_domains)
            return _page("https://www.a.test/two", " ".join(sentences[3:]))
        return _page("https://www.a.test/one", " ".join(sentences[:3]))

    result = web_search.run_web_search(doc, pre, query_fn=fake, max_queries=2)
    assert scoped_calls and scoped_calls[0] == ["a.test"]
    assert {s["url"] for s in result["sources"]} == {
        "https://www.a.test/one",
        "https://www.a.test/two",
    }
    assert result["overall_similarity"] > 0.95


def test_site_domain_and_keyword_detection():
    assert web_search._site_domain("https://www.BirBes.com/x") == "birbes.com"
    assert web_search._site_domain("not a url") is None
    assert web_search._accepts_keyword(lambda q, k, include_domains=None: [], "include_domains")
    assert web_search._accepts_keyword(lambda q, k, **kw: [], "include_domains")
    assert not web_search._accepts_keyword(lambda q, k: [], "include_domains")
    assert not web_search._accepts_keyword(print, "include_domains")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Bu rigor mortis başlangıcıdır.Rigor mortis göz kapaklarında başlar.",
         ["Bu rigor mortis başlangıcıdır.", "Rigor mortis göz kapaklarında başlar."]),
        ("Vatanı ve İklimi:Çok eski zamanlarda bilinir.",
         ["Vatanı ve İklimi: Çok eski zamanlarda bilinir."]),  # colon: spaced, not split
        ("Şirket A.Ş. Ankara merkezlidir.", ["Şirket A.Ş. Ankara merkezlidir."]),
        ("Adres www.birbes.com ve oran 9.5 kadar.", ["Adres www.birbes.com ve oran 9.5 kadar."]),
    ],
)
def test_glued_sentence_boundaries_are_split(text, expected):
    assert web_search._split_prose_sentences(text) == expected


def test_query_tavily_sends_include_domains_only_when_given(monkeypatch):
    bodies: list[dict] = []

    def fake(req, timeout=None):
        bodies.append(json.loads(req.data.decode("utf-8")))
        return _FakeResponse(json.dumps({"results": []}).encode("utf-8"))

    monkeypatch.setattr(web_search.urllib.request, "urlopen", fake)
    web_search.query_tavily("q", "tvly-key")
    web_search.query_tavily("q", "tvly-key", include_domains=["birbes.com"])
    assert "include_domains" not in bodies[0]
    assert bodies[1]["include_domains"] == ["birbes.com"]
    assert bodies[1]["max_results"] == web_search._RESULTS_PER_QUERY
