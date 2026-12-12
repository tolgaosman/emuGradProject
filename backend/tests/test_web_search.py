"""test_web_search.py — Mocked unit & API tests for Web Search and identical scoring.

Never performs live network requests: `urllib.request.urlopen` is explicitly
mocked or blocked so offline guarantees for local modes and consent checks
are verified deterministically.
"""
import io
import json
import urllib.error
import urllib.request
from email.message import Message

import pymupdf
import pytest

from src import web_search
from src.engine import ScanEngine
from src.preprocessor import Preprocessor


@pytest.fixture
def pre():
    return Preprocessor(exclusions_path="__no_such_file__")


# -- Identical file scoring ----------------------------------------------------


def test_short_identical_documents_score_100_percent(client):
    """Short identical files (< min_match_words) must score 1.0 and be marked identical."""
    content = b"Cats chase small mice."
    resp = client.post(
        "/api/check",
        data={
            "mode": "text_similarity",
            "threshold": "0.70",
            "files": [
                (io.BytesIO(content), "a.txt"),
                (io.BytesIO(content), "b.txt"),
            ],
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert len(body["pairs"]) == 1
    assert body["pairs"][0]["score"] == 1.0
    assert body["pairs"][0]["identical"] is True
    assert body["similarity_indices"]["a.txt"] == 1.0
    assert body["similarity_indices"]["b.txt"] == 1.0


def test_single_sentence_identical_documents_score_100_percent(pre):
    """Leading/trailing stopwords or punctuation must not drop identical docs to 96%."""
    sentence = (
        "The quick brown fox jumps gracefully over the sleepy dog near the river."
    )
    tokens, kgrams = pre.process(sentence, language="text")
    file_data = {
        "a.txt": {"raw": sentence, "tokens": tokens, "kgrams": kgrams, "language": "text"},
        "b.txt": {"raw": sentence + "\n", "tokens": tokens, "kgrams": kgrams, "language": "text"},
    }
    res = ScanEngine(mode="text_similarity", algorithm="auto").compute(file_data, preprocessor=pre)
    pairs = res.pairs(0.70)
    assert pairs[0]["score"] == 1.0
    assert pairs[0]["identical"] is True


# -- Offline invariants & consent ----------------------------------------------


def test_local_modes_never_call_network(client, monkeypatch):
    """One vs many / Batch scans must never invoke urllib.request.urlopen."""

    def forbid_network(*_args, **_kwargs):
        raise AssertionError("Outbound network call is forbidden in local modes!")

    monkeypatch.setattr(urllib.request, "urlopen", forbid_network)
    resp = client.post(
        "/api/check",
        data={
            "mode": "text_similarity",
            "threshold": "0.50",
            "files": [
                (io.BytesIO(b"Alpha beta gamma delta epsilon zeta eta theta."), "x.txt"),
                (io.BytesIO(b"Alpha beta gamma delta epsilon zeta eta theta."), "y.txt"),
            ],
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200


def test_web_search_rejects_without_consent_and_makes_no_request(client, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-secret")

    def forbid_network(*_args, **_kwargs):
        raise AssertionError("Network must not be called without explicit consent!")

    monkeypatch.setattr(urllib.request, "urlopen", forbid_network)
    resp = client.post(
        "/api/check-web",
        data={"files": (io.BytesIO(b"Some text to check on the web."), "doc.txt")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "consent_required"


def test_web_search_disabled_when_api_key_missing(client, monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    status = client.get("/api/status").get_json()
    assert status["web_search_available"] is False

    resp = client.post(
        "/api/check-web",
        data={
            "consent": "true",
            "files": (io.BytesIO(b"Some text to check on the web."), "doc.txt"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 503
    assert resp.get_json()["code"] == "web_search_unconfigured"


# -- Core web_search.py logic (overlap, multi-source, security, errors) --------


def test_sanitize_http_url_allows_only_http_https():
    assert web_search.sanitize_http_url("https://example.org/paper") == "https://example.org/paper"
    assert web_search.sanitize_http_url("http://example.org/a?b=1") == "http://example.org/a?b=1"
    assert web_search.sanitize_http_url("javascript:alert(1)") is None
    assert web_search.sanitize_http_url("data:text/html,hi") is None
    assert web_search.sanitize_http_url("file:///etc/passwd") is None
    assert web_search.sanitize_http_url("") is None


def test_overlapping_web_sources_are_not_double_counted_and_emit_multi_source_tags(pre):
    shared = (
        "Distributed consensus algorithms tolerate node failures across asynchronous "
        "computer networks through replicated state machines and quorum voting."
    )
    unique_tail = " Completely original closing remark about local graduation testing."
    doc_text = shared + unique_tail

    def fake_tavily(_query, _key):
        return [
            {
                "title": "Consensus Paper A",
                "url": "https://example.com/a",
                "snippet": shared[:80],
                "text": shared,
            },
            {
                "title": "Consensus Paper B",
                "url": "https://example.org/b",
                "snippet": shared[:80],
                "text": shared,
            },
            {
                "title": "Malicious Link",
                "url": "javascript:alert(1)",
                "snippet": shared,
                "text": shared,
            },
        ]

    report = web_search.run_web_search(
        doc_text, pre, min_match_words=6, max_queries=5, query_fn=fake_tavily
    )
    assert len(report["sources"]) == 2
    assert [s["number"] for s in report["sources"]] == [1, 2]
    # Overlapping match by two sources must never double-count overall similarity.
    cov_1 = report["sources"][0]["coverage"]
    assert report["overall_similarity"] == pytest.approx(cov_1, abs=1e-4)
    assert report["overall_similarity"] < 1.0
    # Passage overlapping both sources carries both source numbers [1, 2].
    assert any(p["source_numbers"] == [1, 2] for p in report["passages"])


def test_query_tavily_maps_quota_timeout_and_offline_errors(monkeypatch):
    def raise_429(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            web_search.TAVILY_SEARCH_URL, 429, "Too Many Requests", Message(), None
        )

    monkeypatch.setattr(urllib.request, "urlopen", raise_429)
    with pytest.raises(web_search.WebSearchError) as exc_info:
        web_search.query_tavily("test query", "tvly-key")
    assert exc_info.value.code == "web_search_quota_exceeded"
    assert exc_info.value.status == 429

    def raise_timeout(*_args, **_kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", raise_timeout)
    with pytest.raises(web_search.WebSearchError) as exc_info:
        web_search.query_tavily("test query", "tvly-key")
    assert exc_info.value.code == "web_search_timeout"
    assert exc_info.value.status == 504

    def raise_offline(*_args, **_kwargs):
        raise urllib.error.URLError("DNS lookup failed")

    monkeypatch.setattr(urllib.request, "urlopen", raise_offline)
    with pytest.raises(web_search.WebSearchError) as exc_info:
        web_search.query_tavily("test query", "tvly-key")
    assert exc_info.value.code == "web_search_offline"
    assert exc_info.value.status == 503


def test_query_tavily_uses_raw_content_and_bearer_header(monkeypatch):
    captured = {}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return json.dumps({
                "results": [
                    {
                        "title": "Test Page",
                        "url": "https://docs.example.com/page",
                        "content": "short snippet",
                        "raw_content": "full cleaned page text returned by Tavily",
                    }
                ]
            }).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        assert isinstance(req.data, bytes)
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    hits = web_search.query_tavily("sample query", "tvly-secret-123")
    assert captured["url"] == "https://api.tavily.com/search"
    assert captured["auth"] == "Bearer tvly-secret-123"
    assert captured["body"]["include_raw_content"] is True
    assert len(hits) == 1
    assert hits[0]["text"] == "full cleaned page text returned by Tavily"


# -- End-to-end API flow (history, reopen, PDF export, delete) -----------------


def test_web_search_api_persist_reopen_pdf_and_delete(client, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-secret-never-leaked")
    passage = (
        "Plagiarism detection systems compare candidate documents against reference "
        "corpora using lexical fingerprinting and structural syntax analysis."
    )

    def fake_query(_q, _key):
        return [
            {
                "title": "Academic <script>alert(1)</script> Source",
                "url": "https://journal.example.edu/plagiarism",
                "snippet": passage[:60],
                "text": passage,
            }
        ]

    monkeypatch.setattr(web_search, "query_tavily", fake_query)

    resp = client.post(
        "/api/check-web",
        data={
            "consent": "true",
            "threshold": "0.50",
            "max_queries": "5",
            "files": (io.BytesIO(passage.encode("utf-8")), "essay.txt"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    body = resp.get_json()
    scan_id = body["scan_id"]
    assert body["mode"] == "web_search"
    assert body["web_search"]["overall_similarity"] == 1.0
    assert len(body["web_search"]["sources"]) == 1
    assert "tvly-secret-never-leaked" not in json.dumps(body)

    # Appears in history as web_search
    scans = client.get("/api/scans").get_json()["scans"]
    entry = next(s for s in scans if s["scan_uuid"] == scan_id)
    assert entry["mode"] == "web_search"
    assert entry["max_score"] == 1.0

    # Reopens cleanly with sources & document text
    reopened = client.get(f"/api/report/{scan_id}").get_json()
    assert reopened["mode"] == "web_search"
    assert reopened["document_text"] == passage
    assert len(reopened["web_search"]["sources"]) == 1

    # PDF export renders numbered source table & escaped title without crashing
    pdf_resp = client.get(f"/api/report/{scan_id}/report.pdf")
    assert pdf_resp.status_code == 200
    assert pdf_resp.mimetype == "application/pdf"
    with pymupdf.open("pdf", pdf_resp.data) as doc:
        pdf_text = "\n".join(str(page.get_text()) for page in doc)
    assert "[1]" in pdf_text
    assert "journal.example.edu/plagiarism" in pdf_text

    # Delete removes record and sidecar
    del_resp = client.delete(f"/api/report/{scan_id}")
    assert del_resp.status_code == 204
    assert client.get(f"/api/report/{scan_id}").status_code == 404


def test_check_web_accepts_multiple_documents(client, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")
    copied = (
        "Plagiarism detection systems compare candidate documents against reference "
        "corpora using lexical fingerprinting and structural syntax analysis."
    )
    original = (
        "Gardening enthusiasts often rotate crops each season because depleted soil "
        "yields weaker harvests and attracts persistent garden pests every summer."
    )

    def fake_query(q, _key):
        if "plagiarism" not in q.lower():
            return []
        return [
            {
                "title": "Source",
                "url": "https://journal.example.edu/p",
                "snippet": copied[:60],
                "text": copied,
            }
        ]

    monkeypatch.setattr(web_search, "query_tavily", fake_query)

    resp = client.post(
        "/api/check-web",
        data={
            "consent": "true",
            "threshold": "0.50",
            "max_queries": "5",
            "files": [
                (io.BytesIO(copied.encode("utf-8")), "copied.txt"),
                (io.BytesIO(original.encode("utf-8")), "original.txt"),
            ],
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    body = resp.get_json()
    docs = {d["name"]: d for d in body["web_documents"]}
    assert set(docs) == {"copied.txt", "original.txt"}
    assert docs["copied.txt"]["web_search"]["overall_similarity"] == 1.0
    assert docs["original.txt"]["web_search"]["overall_similarity"] == 0.0
    assert body["document_text"] == copied
    assert body["summary"]["flagged_count"] == 1

    reopened = client.get(f"/api/report/{body['scan_id']}").get_json()
    assert [d["name"] for d in reopened["web_documents"]] == ["copied.txt", "original.txt"]

    pdf_resp = client.get(f"/api/report/{body['scan_id']}/report.pdf")
    assert pdf_resp.status_code == 200
    with pymupdf.open("pdf", pdf_resp.data) as doc:
        pdf_text = "\n".join(str(page.get_text()) for page in doc)
    assert "copied.txt" in pdf_text
    assert "original.txt" in pdf_text

    single = client.get(f"/api/report/{body['scan_id']}/report.pdf?document=copied.txt")
    assert single.status_code == 200
    assert "copied" in single.headers["Content-Disposition"]
    with pymupdf.open("pdf", single.data) as doc:
        single_text = "\n".join(str(page.get_text()) for page in doc)
    assert "copied.txt" in single_text
    assert "original.txt" not in single_text

    missing = client.get(f"/api/report/{body['scan_id']}/report.pdf?document=nope.txt")
    assert missing.status_code == 404


def test_check_web_rejects_too_many_documents(client, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")
    files = [
        (io.BytesIO(b"some words here"), f"d{i}.txt") for i in range(web_search.WEB_MAX_FILES + 1)
    ]
    resp = client.post(
        "/api/check-web",
        data={"consent": "true", "files": files},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "invalid_file_count"


def test_optional_basic_auth_protects_api_when_configured(client, monkeypatch):
    monkeypatch.setenv("APP_USERNAME", "jury")
    monkeypatch.setenv("APP_PASSWORD", "demo-pass-123")
    # Healthcheck stays open for Coolify
    assert client.get("/api/status").status_code == 200
    # Scans require auth
    assert client.get("/api/scans").status_code == 401
    import base64

    token = base64.b64encode(b"jury:demo-pass-123").decode("ascii")
    assert (
        client.get("/api/scans", headers={"Authorization": f"Basic {token}"}).status_code == 200
    )



def test_partial_results_returned_when_error_occurs_mid_scan(pre):
    """If a quota/timeout error hits after >= 1 query succeeded, return partial results."""
    s1 = (
        "Distributed consensus algorithms tolerate node failures across asynchronous "
        "computer networks through replicated state machines and quorum voting."
    )
    s2 = (
        "Relational database normalization eliminates update anomalies by decomposing "
        "functional dependencies into third normal form schemas cleanly."
    )
    doc_text = f"{s1} {s2}"
    calls = {"n": 0}

    def flaky_tavily(query, _key):
        calls["n"] += 1
        if calls["n"] == 1:
            return [
                {
                    "title": "Consensus Guide",
                    "url": "https://Example.COM/consensus/#section1",
                    "snippet": s1[:60],
                    "text": s1,
                },
                {
                    # Canonical duplicate of the URL above (different case / trailing slash)
                    "title": "Consensus Guide Duplicate",
                    "url": "https://example.com/consensus",
                    "snippet": s1[:60],
                    "text": s1,
                },
            ]
        raise web_search.WebSearchError("Quota exceeded", "web_search_quota_exceeded", 429)

    report = web_search.run_web_search(
        doc_text, pre, min_match_words=6, max_queries=2, max_workers=1, query_fn=flaky_tavily
    )
    assert report["partial"] is True
    assert report["partial_reason"] == "web_search_quota_exceeded"
    assert report["queries_completed"] == 1
    assert report["queries_used"] == 2
    assert len(report["sources"]) == 1  # canonical URLs deduplicated


def test_public_deploy_blocks_web_search_without_app_password(client, monkeypatch):
    monkeypatch.setenv("PLAGCHECK_PUBLIC_DEPLOY", "1")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-public-key")
    monkeypatch.delenv("APP_PASSWORD", raising=False)

    status = client.get("/api/status").get_json()
    assert status["web_search_available"] is False
    assert status["web_search_disabled_reason"] == "auth_required"

    resp = client.post(
        "/api/check-web",
        data={
            "consent": "true",
            "files": (io.BytesIO(b"A sentence to search on the web."), "doc.txt"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 503
    assert resp.get_json()["code"] == "web_search_auth_required"


def test_audit_log_never_records_api_key_or_query_sentences(client, monkeypatch):
    import app as app_module

    recorded: list[tuple] = []
    real_log = app_module.audit.log

    def spy_log(*args, **kwargs):
        recorded.append((args, kwargs))
        return real_log(*args, **kwargs)

    monkeypatch.setattr(app_module.audit, "log", spy_log)
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-ultra-secret-token")
    unique_sentence = (
        "Xylophone quantum penguins migrate silently across antarctic glaciers every winter."
    )

    monkeypatch.setattr(web_search, "query_tavily", lambda _q, _k: [])
    resp = client.post(
        "/api/check-web",
        data={
            "consent": "true",
            "files": (io.BytesIO(unique_sentence.encode("utf-8")), "secret_essay.txt"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert recorded
    serialized = json.dumps(recorded, default=str)
    assert "tvly-ultra-secret-token" not in serialized
    assert "Xylophone quantum penguins" not in serialized


def test_near_identical_documents_are_not_marked_identical(pre):
    """A 99.6% match that differs by one word must have identical=False."""
    base = "word " * 250
    doc_a = base + "alpha"
    doc_b = base + "beta"
    tok_a, kg_a = pre.process(doc_a, language="text")
    tok_b, kg_b = pre.process(doc_b, language="text")
    res = ScanEngine(mode="text_similarity", algorithm="auto").compute(
        {
            "a.txt": {"raw": doc_a, "tokens": tok_a, "kgrams": kg_a, "language": "text"},
            "b.txt": {"raw": doc_b, "tokens": tok_b, "kgrams": kg_b, "language": "text"},
        },
        preprocessor=pre,
    )
    pair = res.pairs(0.70)[0]
    assert pair["identical"] is False


# -- Review regression tests (test-first) --------------------------------------


def test_public_deploy_without_app_password_refuses_to_start():
    """PLAGCHECK_PUBLIC_DEPLOY=1 with empty APP_PASSWORD must refuse to boot."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    backend_dir = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PLAGCHECK_PUBLIC_DEPLOY": "1", "APP_PASSWORD": ""}
    proc = subprocess.run(
        [sys.executable, "-c", "import app"],
        cwd=str(backend_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "APP_PASSWORD" in proc.stderr


def test_basic_auth_accepts_turkish_non_ascii_credentials(client, monkeypatch):
    """hmac.compare_digest on str fails for non-ASCII Turkish passwords; bytes must succeed."""
    import base64

    monkeypatch.setenv("APP_USERNAME", "öğretmen")
    monkeypatch.setenv("APP_PASSWORD", "Şifre-ğüşıöçİ123")
    token = base64.b64encode("öğretmen:Şifre-ğüşıöçİ123".encode()).decode("ascii")
    resp = client.get("/api/scans", headers={"Authorization": f"Basic {token}"})
    assert resp.status_code == 200


def test_remote_disconnected_and_connection_reset_return_partial_results(pre, monkeypatch):
    """Transport drops (RemoteDisconnected, ConnectionResetError) must not crash web scans."""
    import http.client

    def raise_remote(*_args, **_kwargs):
        raise http.client.RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(urllib.request, "urlopen", raise_remote)
    with pytest.raises(web_search.WebSearchError) as exc_info:
        web_search.query_tavily("test query", "tvly-key")
    assert exc_info.value.code == "web_search_offline"

    s1 = (
        "Distributed consensus algorithms tolerate node failures across asynchronous "
        "computer networks through replicated state machines and quorum voting."
    )
    s2 = (
        "Relational database normalization eliminates update anomalies by decomposing "
        "functional dependencies into third normal form schemas cleanly."
    )
    doc_text = f"{s1} {s2}"
    calls = {"n": 0}

    def dropping_query(_query, _key):
        calls["n"] += 1
        if calls["n"] == 1:
            return [
                {
                    "title": "Consensus Guide",
                    "url": "https://example.com/consensus",
                    "snippet": s1[:60],
                    "text": s1,
                }
            ]
        raise http.client.RemoteDisconnected("Remote end closed connection")

    report = web_search.run_web_search(
        doc_text, pre, min_match_words=6, max_queries=2, max_workers=1, query_fn=dropping_query
    )
    assert report["partial"] is True
    assert report["queries_completed"] == 1
    assert len(report["sources"]) == 1


def test_total_time_budget_does_not_wait_for_hung_queries(pre):
    """Exceeding total_budget_s must return promptly without blocking on slow threads."""
    import time

    s1 = (
        "Distributed consensus algorithms tolerate node failures across asynchronous "
        "computer networks through replicated state machines and quorum voting."
    )
    s2 = (
        "Relational database normalization eliminates update anomalies by decomposing "
        "functional dependencies into third normal form schemas cleanly."
    )
    doc_text = f"{s1} {s2}"
    calls = {"n": 0}

    def slow_second_query(_query, _key):
        calls["n"] += 1
        if calls["n"] == 1:
            return [
                {
                    "title": "Fast Source",
                    "url": "https://example.com/fast",
                    "snippet": s1[:60],
                    "text": s1,
                }
            ]
        time.sleep(3.5)
        return []

    t0 = time.monotonic()
    report = web_search.run_web_search(
        doc_text,
        pre,
        min_match_words=6,
        max_queries=2,
        total_budget_s=0.35,
        max_workers=2,
        query_fn=slow_second_query,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 1.5, f"Expected prompt timeout near 0.35s, took {elapsed:.2f}s"
    assert report["partial"] is True
    assert report["queries_completed"] == 1
    assert len(report["sources"]) == 1


def test_identical_files_score_100_and_highlight_at_high_min_match_words(client):
    """Identical files must score 1.0 and highlight in full even when min_match_words=20."""
    content = b"Cats chase small mice across the warm sunny garden."
    resp = client.post(
        "/api/check",
        data={
            "mode": "text_similarity",
            "threshold": "0.70",
            "min_match_words": "20",
            "files": [
                (io.BytesIO(content), "a.txt"),
                (io.BytesIO(content), "b.txt"),
            ],
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["pairs"][0]["score"] == 1.0
    assert body["pairs"][0]["identical"] is True

    pair = client.get(f"/api/report/{body['scan_id']}/pair/a.txt/b.txt").get_json()
    assert pair["file_a"]["matched_spans"] == [[0, len(content)]]
    assert pair["file_b"]["matched_spans"] == [[0, len(content)]]
