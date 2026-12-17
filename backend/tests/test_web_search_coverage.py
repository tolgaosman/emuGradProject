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
    monkeypatch.setattr(web_search, "MAX_WEB_SOURCES", 2)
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


def test_merge_adjacent_passages_joins_neighbours_split_only_by_punctuation():
    text = "alpha beta. gamma delta, then a completely unrelated stretch of words epsilon zeta"
    passages = [
        {"id": 0, "start": 0, "end": 10, "source_numbers": [1]},
        {"id": 1, "start": 12, "end": 24, "source_numbers": [2, 1]},
        {"id": 2, "start": 70, "end": 82, "source_numbers": [3]},
    ]
    merged = web_search.merge_adjacent_passages(text, passages)
    assert [(m["start"], m["end"], m["source_numbers"]) for m in merged] == [
        (0, 24, [1, 2]),
        (70, 82, [3]),
    ]
    assert merged[0]["id"] == 0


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
