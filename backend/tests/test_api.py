""" test_api.py — Flask REST API (multipart upload, report retrieval). """
import io

import pytest

import app as app_module


def _upload(name: str, content: str):
    return (io.BytesIO(content.encode("utf-8")), name)


def test_status_ok(client):
    resp = client.get("/api/status")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"


def test_modes_lists_both(client):
    resp = client.get("/api/modes")
    assert resp.status_code == 200
    assert resp.get_json()["modes"] == ["code_similarity", "text_similarity"]


def test_check_happy_path(client):
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "files": [
            _upload("a.txt", "the quick brown fox jumps over the lazy dog " * 20),
            _upload("b.txt", "the quick brown fox jumps over the lazy dog " * 20),
        ],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    body = resp.get_json()

    assert resp.status_code == 200
    assert body["mode"] == "text_similarity"
    assert len(body["pairs"]) == 1
    # Scores are matched-span coverage, so identical documents land just
    # under 1.0: characters before the first surviving token and after the
    # last (here the leading stopword "the ") fall outside every span.
    assert body["pairs"][0]["score"] == pytest.approx(1.0, abs=0.01)
    assert body["matrix"]["names"] == ["a.txt", "b.txt"]
    assert body["errors"] == []


def test_check_no_files_rejected(client):
    resp = client.post("/api/check", data={}, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "no_files"


def test_check_invalid_mode_rejected(client):
    data = {
        "mode": "bogus",
        "files": [_upload("a.txt", "hello"), _upload("b.txt", "world")],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "invalid_mode"


def test_check_non_numeric_threshold_rejected(client):
    data = {
        "threshold": "not-a-number",
        "files": [_upload("a.txt", "hello"), _upload("b.txt", "world")],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "invalid_threshold"


def test_check_out_of_range_threshold_rejected(client):
    data = {
        "threshold": "1.5",
        "files": [_upload("a.txt", "hello"), _upload("b.txt", "world")],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "invalid_threshold"


def test_check_too_many_files_rejected(client, monkeypatch):
    monkeypatch.setattr(app_module, "MAX_FILES", 2)
    data = {"files": [_upload(f"f{i}.txt", "content") for i in range(3)]}
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "too_many_files"


def test_check_insufficient_valid_files_rejected(client):
    data = {"files": [_upload("a.exe", "not supported")]}
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    body = resp.get_json()
    assert resp.status_code == 400
    assert body["code"] == "insufficient_files"
    assert body["file_errors"]


def test_check_single_file_accepted(client):
    """A single valid file is a valid scan — it just has no pairs."""
    data = {"mode": "text_similarity", "files": [_upload("a.txt", "a lone document")]}
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["matrix"]["names"] == ["a.txt"]
    assert body["pairs"] == []


def test_check_duplicate_filenames_do_not_collapse(client):
    """Two uploads sharing an original filename (e.g. the same file placed
    in both the reference and candidate slots) must not overwrite each
    other on disk or in file_data — both must survive as distinct entries."""
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "files": [
            _upload("dup.txt", "the quick brown fox jumps over the lazy dog " * 20),
            _upload("dup.txt", "the quick brown fox jumps over the lazy dog " * 20),
        ],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    body = resp.get_json()
    assert resp.status_code == 200
    assert len(body["matrix"]["names"]) == 2
    assert body["matrix"]["names"][0] == "dup.txt"
    assert body["matrix"]["names"][1] == "dup (2).txt"
    assert len(body["pairs"]) == 1
    assert body["pairs"][0]["score"] == pytest.approx(1.0, abs=0.01)


def test_check_preserves_non_ascii_filename(client):
    """The display name (used for matrix names/matching) must match the
    original filename exactly, including non-ASCII characters — the
    frontend matches a reference file by comparing this name against the
    browser's untouched File.name, so any transliteration (e.g. werkzeug's
    secure_filename turning Turkish 'İ' into 'I') would desync the two."""
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "files": [
            _upload("İzin Talebi.txt", "the quick brown fox jumps over the lazy dog " * 20),
            _upload("b.txt", "the quick brown fox jumps over the lazy dog " * 20),
        ],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    body = resp.get_json()
    assert resp.status_code == 200
    assert "İzin Talebi.txt" in body["matrix"]["names"]


def test_report_roundtrip(client):
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "files": [
            _upload("a.txt", "alpha beta gamma " * 20),
            _upload("b.txt", "alpha beta gamma " * 20),
        ],
    }
    check_resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    scan_id = check_resp.get_json()["scan_id"]

    resp = client.get(f"/api/report/{scan_id}")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["scan_uuid"] == scan_id
    assert len(body["files"]) == 2


def test_report_not_found(client):
    resp = client.get("/api/report/00000000-0000-0000-0000-000000000000")
    assert resp.status_code == 404
    assert resp.get_json()["code"] == "not_found"


def test_report_pair_returns_matched_spans(client):
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "files": [
            _upload("a.txt", "the quick brown fox jumps over the lazy dog " * 20),
            _upload("b.txt", "the quick brown fox jumps over the lazy dog " * 20),
        ],
    }
    check_resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    scan_id = check_resp.get_json()["scan_id"]

    resp = client.get(f"/api/report/{scan_id}/pair/a.txt/b.txt")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["file_a"]["matched_spans"]
    assert body["file_b"]["matched_spans"]


def test_report_pair_not_found(client):
    resp = client.get("/api/report/00000000-0000-0000-0000-000000000000/pair/a.txt/b.txt")
    assert resp.status_code == 404


def test_report_heatmap_streams_png(client):
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "files": [
            _upload("a.txt", "alpha beta gamma " * 20),
            _upload("b.txt", "alpha beta gamma " * 20),
        ],
    }
    check_resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    scan_id = check_resp.get_json()["scan_id"]

    resp = client.get(f"/api/report/{scan_id}/heatmap.png")
    assert resp.status_code == 200
    assert resp.content_type == "image/png"
    assert len(resp.data) > 0


def test_report_heatmap_not_found(client):
    resp = client.get("/api/report/00000000-0000-0000-0000-000000000000/heatmap.png")
    assert resp.status_code == 404


def test_check_rejects_wrong_extension_for_mode(client):
    """A .py file is rejected by text_similarity even though .py is a
    generally supported extension — it's not on that mode's allow-list. The
    other file is still valid, so the scan succeeds with just that one."""
    data = {
        "mode": "text_similarity",
        "files": [_upload("a.py", "print(1)"), _upload("b.txt", "hello world")],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    body = resp.get_json()
    assert resp.status_code == 200
    assert any(".py" in e["error"] for e in body["errors"])
    assert body["matrix"]["names"] == ["b.txt"]


def test_check_rejects_wrong_extension_for_code_mode(client):
    data = {
        "mode": "code_similarity",
        "files": [_upload("a.docx", "hello"), _upload("b.py", "print(1)")],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    body = resp.get_json()
    assert resp.status_code == 200
    assert any(".docx" in e["error"] for e in body["errors"])
    assert body["matrix"]["names"] == ["b.py"]


def test_check_rejects_wrong_extension_for_all_files(client):
    """When every uploaded file fails the mode's extension check, that's the
    genuine insufficient_files case — 0 valid files, not 1."""
    data = {
        "mode": "text_similarity",
        "files": [_upload("a.py", "print(1)"), _upload("b.py", "print(2)")],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    body = resp.get_json()
    assert resp.status_code == 400
    assert body["code"] == "insufficient_files"


def test_detect_language_java(client):
    java = "public class Main { public static void main(String[] a) { System.out.println(1); } }"
    resp = client.post("/api/detect-language", json={"text": java})
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["language"] == "java"
    assert 0.0 <= body["confidence"] <= 1.0


def test_detect_language_rejects_empty(client):
    resp = client.post("/api/detect-language", json={"text": "   "})
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "empty_text"


def test_detect_language_rejects_too_long(client):
    resp = client.post("/api/detect-language", json={"text": "x" * 15_001})
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "text_too_long"


def test_check_similarity_index_in_response(client):
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "files": [
            _upload("a.txt", "the quick brown fox jumps over the lazy dog near the water " * 3),
            _upload("b.txt", "the quick brown fox jumps over the lazy dog near the water " * 3),
        ],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["similarity_indices"]["a.txt"] > 0.0
    assert body["source_breakdowns"]["a.txt"][0]["source"] == "b.txt"


def test_algorithms_lists_choices_per_mode(client):
    resp = client.get("/api/algorithms")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["by_mode"]["text_similarity"] == ["auto", "cosine", "winnowing", "jaccard"]
    assert body["by_mode"]["code_similarity"] == ["auto", "ast", "winnowing", "jaccard"]
    assert "cosine" in body["algorithms"]


def test_check_defaults_to_auto_algorithm_and_echoes_it(client):
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "files": [_upload("a.txt", "hello world " * 10), _upload("b.txt", "hello world " * 10)],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    assert resp.get_json()["algorithm"] == "auto"


def test_check_accepts_forced_algorithm(client):
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "algorithm": "cosine",
        "files": [_upload("a.txt", "hello world " * 10), _upload("b.txt", "hello world " * 10)],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["algorithm"] == "cosine"


def test_check_rejects_algorithm_not_valid_for_mode(client):
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "algorithm": "ast",
        "files": [_upload("a.txt", "hello world"), _upload("b.txt", "hello world")],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "invalid_algorithm"


def test_report_pair_honors_min_match_words(client):
    """The inspector must not highlight spans the score excluded: the pair
    endpoint defaults to the min_match_words the scan was run with, and
    accepts an override for exploring."""
    body_text = "the quick brown fox jumps over the lazy dog near the water " * 3
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "min_match_words": "1000",  # nothing is this long -> no spans survive
        "files": [
            _upload("a.txt", body_text),
            _upload("b.txt", body_text + " Unique trailing remark only in file b."),
        ],
    }
    scan_id = client.post(
        "/api/check", data=data, content_type="multipart/form-data"
    ).get_json()["scan_id"]

    strict = client.get(f"/api/report/{scan_id}/pair/a.txt/b.txt").get_json()
    assert strict["file_a"]["matched_spans"] == []

    lenient = client.get(
        f"/api/report/{scan_id}/pair/a.txt/b.txt?min_match_words=0"
    ).get_json()
    assert lenient["file_a"]["matched_spans"]


def test_report_pair_rejects_non_numeric_min_match_words(client):
    data = {
        "mode": "text_similarity",
        "files": [_upload("a.txt", "alpha beta gamma " * 20),
                  _upload("b.txt", "alpha beta gamma " * 20)],
    }
    scan_id = client.post(
        "/api/check", data=data, content_type="multipart/form-data"
    ).get_json()["scan_id"]

    resp = client.get(f"/api/report/{scan_id}/pair/a.txt/b.txt?min_match_words=abc")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "invalid_min_match_words"


def _scan_id(client, **files):
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "files": [_upload(name, text) for name, text in files.items()],
    }
    resp = client.post("/api/check", data=data, content_type="multipart/form-data")
    assert resp.status_code == 200
    return resp.get_json()["scan_id"]


def test_report_pair_pdf_downloads_as_attachment(client):
    """The per-row download in the Similarity Report returns a real PDF,
    served as an attachment so the browser saves rather than renders it."""
    body_text = "the quick brown fox jumps over the lazy dog near the water " * 3
    scan_id = _scan_id(client, **{"a.txt": body_text, "b.txt": body_text})

    resp = client.get(f"/api/report/{scan_id}/pair-pdf/a.txt/b.txt")
    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf"
    assert resp.data[:5] == b"%PDF-"
    assert resp.headers["Content-Disposition"].startswith("attachment;")


def test_report_pair_pdf_states_the_scans_own_score(client):
    """Score/threshold in the PDF header come from the persisted record, not
    from query parameters — the export can't be made to claim a score the
    scan never produced."""
    import pymupdf

    body_text = "the quick brown fox jumps over the lazy dog near the water " * 3
    scan_id = _scan_id(client, **{"a.txt": body_text, "b.txt": body_text})

    resp = client.get(f"/api/report/{scan_id}/pair-pdf/a.txt/b.txt?score=0.01")
    with pymupdf.open("pdf", resp.data) as doc:
        text = "".join(page.get_text() for page in doc)
    assert "Flagged" in text
    assert "threshold 0.10" in text


def test_report_pair_pdf_handles_non_ascii_filenames(client):
    """A Turkish display name must not break the download header: the
    ASCII-only `filename=` is a fallback, and `filename*=UTF-8''` carries
    the real name."""
    body_text = "the quick brown fox jumps over the lazy dog near the water " * 3
    scan_id = _scan_id(client, **{"İzin.txt": body_text, "b.txt": body_text})

    resp = client.get(f"/api/report/{scan_id}/pair-pdf/İzin.txt/b.txt")
    assert resp.status_code == 200
    disposition = resp.headers["Content-Disposition"]
    assert "filename*=UTF-8''" in disposition
    assert disposition.isascii()


def test_report_pair_pdf_honors_min_match_words(client):
    """Highlighting in the PDF is filtered exactly like the inspector's, so
    it can never show matches the score excluded."""
    import pymupdf

    def fills(data: bytes) -> int:
        with pymupdf.open("pdf", data) as doc:
            return sum(len([d for d in p.get_drawings() if d["fill"]]) for p in doc)

    body_text = "the quick brown fox jumps over the lazy dog near the water " * 3
    data = {
        "mode": "text_similarity",
        "threshold": "0.1",
        "min_match_words": "1000",  # nothing is this long -> no spans survive
        "files": [
            _upload("a.txt", body_text),
            _upload("b.txt", body_text + " Unique trailing remark only in file b."),
        ],
    }
    scan_id = client.post(
        "/api/check", data=data, content_type="multipart/form-data"
    ).get_json()["scan_id"]

    strict = client.get(f"/api/report/{scan_id}/pair-pdf/a.txt/b.txt")
    lenient = client.get(f"/api/report/{scan_id}/pair-pdf/a.txt/b.txt?min_match_words=0")
    assert fills(lenient.data) > fills(strict.data)


def test_report_pair_pdf_not_found(client):
    resp = client.get("/api/report/00000000-0000-0000-0000-000000000000/pair-pdf/a.txt/b.txt")
    assert resp.status_code == 404
    assert resp.get_json()["code"] == "not_found"


def test_report_pair_pdf_unknown_file_is_not_found(client):
    body_text = "the quick brown fox jumps over the lazy dog near the water " * 3
    scan_id = _scan_id(client, **{"a.txt": body_text, "b.txt": body_text})

    resp = client.get(f"/api/report/{scan_id}/pair-pdf/a.txt/missing.txt")
    assert resp.status_code == 404


def test_report_pair_pdf_rejects_non_numeric_min_match_words(client):
    body_text = "the quick brown fox jumps over the lazy dog near the water " * 3
    scan_id = _scan_id(client, **{"a.txt": body_text, "b.txt": body_text})

    resp = client.get(f"/api/report/{scan_id}/pair-pdf/a.txt/b.txt?min_match_words=abc")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "invalid_min_match_words"


def test_exclusions_endpoint_lists_default_terms(client):
    resp = client.get("/api/exclusions")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["count"] >= 40
    assert "methodology" in body["terms"]


def test_check_sample_presets_text_and_code(client):
    text_resp = client.post("/api/check-sample", json={"preset": "text", "threshold": 0.5})
    assert text_resp.status_code == 200
    text_body = text_resp.get_json()
    assert text_body["mode"] == "text_similarity"
    assert len(text_body["files"]) == 4

    code_resp = client.post("/api/check-sample", json={"preset": "code", "threshold": 0.5})
    assert code_resp.status_code == 200
    code_body = code_resp.get_json()
    assert code_body["mode"] == "code_similarity"
    assert len(code_body["pairs"]) == 1
    assert code_body["pairs"][0]["score"] > 0.7

    bad_resp = client.post("/api/check-sample", json={"preset": "unknown"})
    assert bad_resp.status_code == 400
    assert bad_resp.get_json()["code"] == "invalid_preset"


def test_check_custom_exclusions_and_pair_breakdown(client):
    shared = "cmse405 eastern mediterranean project template header " * 6
    with_excl = client.post(
        "/api/check",
        data={
            "mode": "text_similarity",
            "threshold": "0.5",
            "excluded_terms": "cmse405, eastern, mediterranean, project, template, header",
            "files": [
                _upload("a.txt", shared + "unique alpha beta"),
                _upload("b.txt", shared + "distinct delta omega"),
            ],
        },
        content_type="multipart/form-data",
    ).get_json()
    assert with_excl["pairs"][0]["score"] == 0.0

    scan_id = _scan_id(
        client,
        **{
            "a.txt": "machine learning pipelines validate datasets carefully before release " * 4,
            "b.txt": "machine learning pipelines validate datasets carefully before release " * 4,
        },
    )
    pair = client.get(f"/api/report/{scan_id}/pair/a.txt/b.txt").get_json()
    assert pair["paired_spans"]
    assert "coverage" in pair["algorithm_scores"]
    assert "cosine" in pair["algorithm_scores"]
    assert pair["algorithm_scores"]["ast"] is None


def test_check_expands_zip_archive(client):
    import zipfile

    sample_prose = "quantum computing algorithms optimize linear algebra operations " * 6
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("sub1.txt", sample_prose)
        zf.writestr("sub2.txt", sample_prose)
        zf.writestr("__MACOSX/._sub1.txt", "junk")
    buf.seek(0)

    resp = client.post(
        "/api/check",
        data={"mode": "text_similarity", "threshold": "0.5", "files": [(buf, "submissions.zip")]},
        content_type="multipart/form-data",
    )
    body = resp.get_json()
    assert resp.status_code == 200
    assert sorted(body["matrix"]["names"]) == ["sub1.txt", "sub2.txt"]
    assert body["pairs"][0]["score"] > 0.9


def test_report_xlsx_and_full_pdf_exports(client):
    """Both `/matrix.xlsx` and `/report.pdf` stream valid binary attachments
    with proper MIME types and Content-Disposition headers."""
    import zipfile

    import pymupdf

    prose = "machine learning models require careful validation before production release " * 5
    scan_id = _scan_id(
        client,
        **{
            "CMSE 473, Midterm (1).txt": prose,
            "CMSE 473, Midterm (2).txt": prose,
            "other.txt": "completely unrelated short note on compilers and parsers",
        },
    )

    xlsx_resp = client.get(f"/api/report/{scan_id}/matrix.xlsx")
    assert xlsx_resp.status_code == 200
    assert (
        xlsx_resp.mimetype
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert xlsx_resp.headers["Content-Disposition"].startswith("attachment;")
    assert ".xlsx" in xlsx_resp.headers["Content-Disposition"]
    with zipfile.ZipFile(io.BytesIO(xlsx_resp.data)) as zf:
        assert "xl/worksheets/sheet1.xml" in zf.namelist()
        assert "CMSE 473, Midterm (1).txt" in zf.read("xl/sharedStrings.xml").decode("utf-8")

    pdf_resp = client.get(f"/api/report/{scan_id}/report.pdf")
    assert pdf_resp.status_code == 200
    assert pdf_resp.mimetype == "application/pdf"
    assert pdf_resp.headers["Content-Disposition"].startswith("attachment;")
    assert ".pdf" in pdf_resp.headers["Content-Disposition"]
    assert pdf_resp.data[:5] == b"%PDF-"
    with pymupdf.open("pdf", pdf_resp.data) as doc:
        full_text = "".join(page.get_text() for page in doc)
    assert "CMSE 473, Midterm (1).txt" in full_text
    assert "Similarity Report" in full_text

    assert (
        client.get("/api/report/00000000-0000-0000-0000-000000000000/matrix.xlsx").status_code
        == 404
    )
    assert (
        client.get("/api/report/00000000-0000-0000-0000-000000000000/report.pdf").status_code
        == 404
    )

    # 1-vs-1 pair PDF includes dedicated pages for every model
    pair_pdf = client.get(
        f"/api/report/{scan_id}/pair-pdf/CMSE 473, Midterm (1).txt/CMSE 473, Midterm (2).txt"
    )
    assert pair_pdf.status_code == 200
    with pymupdf.open("pdf", pair_pdf.data) as pdoc:
        assert len(pdoc) >= 4
        pages_txt = [page.get_text() for page in pdoc]
    joined = "\n".join(pages_txt)
    for model_heading in ("Coverage", "TF-IDF Cosine", "Winnowing", "Jaccard"):
        assert model_heading in joined
