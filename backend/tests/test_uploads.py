"""test_uploads.py — Upload staging, ZIP expansion and parameter validation."""
import io
import zipfile

import pytest

from src import uploads
from src.audit import AuditLogger
from src.preprocessor import Preprocessor

_TEXT = b"The quick brown fox jumps over the lazy dog near the quiet river bank today."


class _Upload:
    def __init__(self, filename, data=b"", fail=False):
        self.filename = filename
        self._data = data
        self._fail = fail

    def save(self, path):
        if self._fail:
            raise OSError("disk full")
        with open(path, "wb") as f:
            f.write(self._data)


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.fixture
def stage(tmp_path, monkeypatch):
    pre = Preprocessor(exclusions_path="__no_such_file__")
    audit = AuditLogger(log_path=str(tmp_path / "audit.log"))
    monkeypatch.setattr(audit, "_get_connection", lambda: None)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    def run(items, mode="text_similarity", max_files=50):
        return uploads.stage_uploads(
            items,
            mode,
            "scan-1",
            str(sandbox),
            pre,
            max_files=max_files,
            audit_logger=audit,
        )

    return run


def _reject(message, code, **extra):
    return ValueError(f"{code}: {message}")


def _validate(*args, **kwargs):
    return uploads.validate_params(
        *args, default_mode="text_similarity", default_threshold=0.7, reject=_reject, **kwargs
    )


# -- Helpers -----------------------------------------------------------------


def test_display_name_strips_directories_controls_and_truncates():
    assert uploads.display_name("../../etc/passwd") == "passwd"
    assert uploads.display_name("a\x00b‮.txt") == "ab.txt"
    assert uploads.display_name(None) == ""
    long = uploads.display_name("x" * 400 + ".txt")
    assert len(long) == uploads.MAX_NAME_LENGTH
    assert long.endswith(".txt")


def test_unique_name_numbers_repeats():
    seen: dict[str, int] = {}
    assert [uploads.unique_name("a.txt", seen) for _ in range(3)] == [
        "a.txt",
        "a (2).txt",
        "a (3).txt",
    ]


def test_parse_excluded_terms_accepts_lists_and_delimited_strings():
    assert uploads.parse_excluded_terms(None) == ()
    assert uploads.parse_excluded_terms(" Foo,bar;\nFOO , ") == ("foo", "bar")
    assert uploads.parse_excluded_terms(["A", " ", "a", "b"]) == ("a", "b")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, True), (False, False), ("off", False), ("0", False), ("yes", True)],
)
def test_parse_bool(raw, expected):
    assert uploads.parse_bool(raw) is expected


def test_export_name_describes_the_scan():
    record = {"mode": "code_similarity", "files": [{}, {}], "created_at": "2026-11-18T10:00"}
    name = uploads.export_name(record, "Report", "pdf")
    assert name == "Report - Code - 2 files - 2026-11-18.pdf"
    assert " - 1 file - " in uploads.export_name({"files": [{}]}, "Report", "pdf")


def test_content_disposition_keeps_non_ascii_names():
    header = uploads.content_disposition('İlk "rapor".pdf')
    assert "filename*=UTF-8''" in header
    assert '"' not in header.split("filename=")[1].split(";")[0].strip('"')


# -- Parameter validation ----------------------------------------------------


def test_validate_params_defaults_and_normalization():
    params = _validate(None, None, None, None, "Foo, bar", "false")
    assert params.mode == "text_similarity"
    assert params.threshold == 0.7
    assert params.excluded_terms == ("foo", "bar")
    assert params.use_default_exclusions is False


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (("bogus", None, None, None, None, None), "invalid_mode"),
        (("text_similarity", "ast", None, None, None, None), "invalid_algorithm"),
        (("text_similarity", None, "abc", None, None, None), "invalid_threshold"),
        (("text_similarity", None, "1.5", None, None, None), "invalid_threshold"),
        (("text_similarity", None, None, "x", None, None), "invalid_min_match_words"),
        (("text_similarity", None, None, "-1", None, None), "invalid_min_match_words"),
    ],
)
def test_validate_params_rejects_bad_input(args, code):
    with pytest.raises(ValueError, match=code):
        _validate(*args)


# -- Staging -----------------------------------------------------------------


def test_stage_uploads_loads_files_and_renames_duplicates(stage):
    batch = stage([_Upload("a.txt", _TEXT), _Upload("a.txt", _TEXT)])
    assert list(batch.file_data) == ["a.txt", "a (2).txt"]
    assert [i["index"] for i in batch.file_infos] == [0, 1]
    assert batch.errors == []


def test_stage_uploads_reports_per_file_problems(stage):
    batch = stage(
        [
            _Upload("", _TEXT),
            _Upload("notes.xyz", _TEXT),
            _Upload("broken.txt", fail=True),
            _Upload("empty.txt", b""),
        ]
    )
    errors = {e["file"]: e["error"] for e in batch.errors}
    assert errors["(unnamed)"].startswith("Missing")
    assert "not accepted" in errors["notes.xyz"]
    assert errors["broken.txt"] == "Could not read upload."
    assert "empty.txt" in errors
    assert batch.file_data == {}


def test_stage_uploads_enforces_the_batch_limit(stage):
    batch = stage([_Upload(f"f{i}.txt", _TEXT) for i in range(3)], max_files=2)
    assert len(batch.file_data) == 2
    assert "limit of 2" in batch.errors[0]["error"]


def test_stage_uploads_expands_zip_archives(stage):
    data = _zip_bytes(
        {
            "docs/one.txt": _TEXT,
            "docs/two.txt": _TEXT + b" Extra words appended here.",
            "__MACOSX/ignored.txt": _TEXT,
            ".hidden.txt": _TEXT,
            "image.png": b"\x89PNG",
            "empty.txt": b"",
        }
    )
    batch = stage([_Upload("bundle.zip", data)])
    assert sorted(batch.file_data) == ["one.txt", "two.txt"]
    assert any(e["file"] == "empty.txt" for e in batch.errors)


def test_stage_uploads_zip_respects_batch_limit(stage):
    data = _zip_bytes({f"f{i}.txt": _TEXT for i in range(4)})
    batch = stage([_Upload("bundle.zip", data)], max_files=2)
    assert len(batch.file_data) == 2
    assert sum("limit of 2" in e["error"] for e in batch.errors) == 2


def test_stage_uploads_flags_unusable_archives(stage):
    corrupt = stage([_Upload("bad.zip", b"definitely not a zip")])
    assert corrupt.errors[0]["error"] == "Corrupt or unreadable .zip archive."

    no_match = stage([_Upload("pics.zip", _zip_bytes({"a.png": b"x"}))])
    assert "No valid files" in no_match.errors[0]["error"]

    unreadable = stage([_Upload("locked.zip", fail=True)])
    assert unreadable.errors[0]["error"] == "Could not read upload."


def test_code_mode_rejects_text_files(stage):
    batch = stage([_Upload("essay.txt", _TEXT)], mode="code_similarity")
    assert "not accepted" in batch.errors[0]["error"]


def test_unique_name_never_reuses_a_name_it_already_handed_out():
    seen: dict[str, int] = {}
    names = [uploads.unique_name(n, seen) for n in ["a.txt", "a.txt", "a (2).txt", "a.txt"]]
    assert len(set(names)) == 4
    assert names[0] == "a.txt"


def test_unique_name_survives_a_pre_existing_numbered_name():
    seen: dict[str, int] = {}
    names = [uploads.unique_name(n, seen) for n in ["a (2).txt", "a.txt", "a.txt"]]
    assert len(set(names)) == 3


def test_export_name_uses_the_saved_timestamp_and_labels_web_scans():
    record = {"mode": "web_search", "files": [{}], "timestamp": "2026-03-05T09:00:00+03:00"}
    assert uploads.export_name(record, "Report", "pdf") == "Report - Web - 1 file - 2026-03-05.pdf"
    assert uploads.record_created_at({"created_at": "x"}) == "x"
