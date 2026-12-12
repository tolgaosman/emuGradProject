"""uploads.py — Upload filename sanitization, parameter validation, and staging."""

import os
import re
import unicodedata
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote

from .engine import ALGORITHMS_BY_MODE
from .language import MODES, is_allowed_for_mode, language_for_extension
from .loader import MAX_BYTES, FileLoader, FileLoadError
from .preprocessor import Preprocessor
from .similarity_index import DEFAULT_MIN_MATCH_WORDS

#: Report UC-03: the threshold is a fraction strictly inside (0, 1).
MIN_THRESHOLD, MAX_THRESHOLD = 0.01, 0.99
#: `scan_file.file_name` is VARCHAR(255); longer names would silently push
#: the whole scan into the JSON fallback.
MAX_NAME_LENGTH = 255
MAX_CUSTOM_EXCLUSIONS = 200
_WORD_RE = re.compile(r"\w+")


@dataclass(frozen=True)
class CheckParams:
    """Validated scan settings from the multipart form or sample preset."""

    mode: str
    algorithm: str
    threshold: float
    min_match_words: int
    excluded_terms: tuple[str, ...] = ()
    use_default_exclusions: bool = True


@dataclass
class StagedBatch:
    """Uploads that were extracted and preprocessed, plus per-file rejections."""

    file_data: dict = field(default_factory=dict)
    files_meta: list[dict] = field(default_factory=list)
    file_infos: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)


def content_disposition(filename: str) -> str:
    """Build an attachment header that survives non-ASCII filenames.

    Emits an ASCII-only `filename=` for older clients plus the RFC 5987
    `filename*=UTF-8''…` form every current browser prefers — a Turkish
    display name would otherwise be mangled or rejected outright.
    """
    ascii_name = filename.encode("ascii", "replace").decode("ascii").replace('"', "_")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def export_name(record: dict, title: str, ext: str) -> str:
    """Descriptive download name, e.g. `Similarity Report - Text - 4 files - 2026-11-18.pdf`."""
    kind = "Code" if (record.get("mode") or "").startswith("code") else "Text"
    count = len(record.get("files") or [])
    date = str(record.get("created_at") or "")[:10] or datetime.now().strftime("%Y-%m-%d")
    parts = [title, kind]
    if count:
        parts.append(f"{count} file{'s' if count != 1 else ''}")
    parts.append(date)
    return f"{' - '.join(parts)}.{ext}"


def display_name(filename: str | None) -> str:
    """Reduce a client-supplied filename to a safe display name.

    Directory components are stripped and control/format characters (NUL,
    newlines, bidi overrides) removed. Deliberately NOT `secure_filename()`:
    that ASCII-transliterates (Turkish "İ" becomes "I"), which would desync
    this name from the `File.name` the browser holds and matches on. The name
    never touches the filesystem — uploads are staged under synthetic paths.
    """
    name = os.path.basename((filename or "").replace("\\", "/"))
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C").strip()
    if len(name) > MAX_NAME_LENGTH:
        stem, ext = os.path.splitext(name)
        name = stem[: MAX_NAME_LENGTH - len(ext)] + ext
    return name


def parse_excluded_terms(raw: str | list | None) -> tuple[str, ...]:
    """Normalize custom exclusion terms from either a list or delimited string."""
    if not raw:
        return ()
    if isinstance(raw, list):
        items = [str(x).strip().lower() for x in raw]
    else:
        items = [part.strip().lower() for part in re.split(r"[,\n;]+", str(raw))]
    cleaned = [t for t in items if t][:MAX_CUSTOM_EXCLUSIONS]
    return tuple(dict.fromkeys(cleaned))


def parse_bool(raw, default: bool = True) -> bool:
    """Parse a form/JSON boolean field, tolerating stringified flags."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def validate_params(
    raw_mode,
    raw_algo,
    raw_threshold,
    raw_min_words,
    raw_excluded,
    raw_use_default,
    *,
    default_mode: str,
    default_threshold: float,
    reject: Callable[..., Exception],
) -> CheckParams:
    """Validate scan parameters, raising via `reject(...)` on client errors."""
    mode = str(raw_mode if raw_mode is not None else default_mode).lower()
    if mode not in MODES:
        raise reject(f"Invalid mode '{mode}'.", "invalid_mode", choices=sorted(MODES))

    algorithm = str(raw_algo if raw_algo is not None else "auto").lower()
    choices = ALGORITHMS_BY_MODE.get(mode, [])
    if algorithm not in choices:
        raise reject(
            f"Algorithm '{algorithm}' is not available for mode '{mode}'.",
            "invalid_algorithm",
            choices=choices,
        )

    try:
        threshold = float(raw_threshold if raw_threshold is not None else default_threshold)
    except (ValueError, TypeError):
        raise reject("threshold must be a number.", "invalid_threshold") from None
    if not MIN_THRESHOLD <= threshold <= MAX_THRESHOLD:
        raise reject(
            f"threshold must be between {MIN_THRESHOLD} and {MAX_THRESHOLD}.",
            "invalid_threshold",
        )

    try:
        min_match_words = int(
            raw_min_words if raw_min_words is not None else DEFAULT_MIN_MATCH_WORDS
        )
    except (ValueError, TypeError):
        raise reject("min_match_words must be an integer.", "invalid_min_match_words") from None
    if min_match_words < 0:
        raise reject("min_match_words cannot be negative.", "invalid_min_match_words")

    return CheckParams(
        mode=mode,
        algorithm=algorithm,
        threshold=threshold,
        min_match_words=min_match_words,
        excluded_terms=parse_excluded_terms(raw_excluded),
        use_default_exclusions=parse_bool(raw_use_default, True),
    )


def unique_name(name: str, seen: dict[str, int]) -> str:
    """Disambiguate a repeated display name as `stem (2).ext`, `stem (3).ext`, ..."""
    occurrence = seen.get(name, 0)
    seen[name] = occurrence + 1
    if not occurrence:
        return name
    stem, ext = os.path.splitext(name)
    return f"{stem} ({occurrence + 1}){ext}"


def ingest_saved_file(
    path: str,
    label: str,
    ext: str,
    index: int,
    mode: str,
    scan_uuid: str,
    loader: FileLoader,
    preprocessor: Preprocessor,
    batch: StagedBatch,
    *,
    audit_logger,
) -> None:
    """Load, preprocess, and record a single staged file into `batch`."""
    try:
        raw_text = loader.load(path, mode=mode, display_name=label)
    except (OSError, FileLoadError) as e:
        message = str(e) if isinstance(e, FileLoadError) else "Could not read upload."
        batch.errors.append({"file": label, "error": message})
        audit_logger.log(
            "FILE_REJECTED",
            scan_uuid=scan_uuid,
            payload={"file": label, "error": message},
        )
        return

    language = language_for_extension(ext) or "text"
    tokens, kgrams = preprocessor.process(raw_text, language=language)
    size = os.path.getsize(path)
    batch.file_data[label] = {
        "raw": raw_text,
        "tokens": tokens,
        "kgrams": kgrams,
        "language": language,
    }
    batch.files_meta.append({
        "file_name": label,
        "file_size_bytes": size,
        "file_format": ext.lstrip("."),
    })
    batch.file_infos.append({
        "name": label,
        "index": index,
        "language": language,
        "size_bytes": size,
        "word_count": len(_WORD_RE.findall(raw_text)),
    })


def expand_zip_upload(
    zip_path: str,
    archive_label: str,
    base_index: int,
    mode: str,
    scan_uuid: str,
    sandbox: str,
    seen: dict[str, int],
    loader: FileLoader,
    preprocessor: Preprocessor,
    batch: StagedBatch,
    *,
    max_files: int,
    audit_logger,
) -> None:
    """Safely unpack allowed files from an uploaded `.zip` into `sandbox`."""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            members = [m for m in zf.infolist() if not m.is_dir()]
            extracted_any = False
            for m_idx, info in enumerate(members):
                parts = info.filename.replace("\\", "/").split("/")
                if any(part.startswith(".") or part == "__MACOSX" for part in parts):
                    continue
                member_name = display_name(info.filename)
                if not member_name:
                    continue
                m_ext = os.path.splitext(member_name)[1].lower()
                if not is_allowed_for_mode(m_ext, mode):
                    continue
                if len(batch.file_data) >= max_files:
                    batch.errors.append({
                        "file": member_name,
                        "error": f"Skipped: batch limit of {max_files} files reached.",
                    })
                    continue
                if info.file_size == 0 or info.file_size > MAX_BYTES:
                    batch.errors.append({
                        "file": member_name,
                        "error": "Empty or exceeds 10 MB limit inside archive.",
                    })
                    continue
                extracted_any = True
                label = unique_name(member_name, seen)
                dest = os.path.join(sandbox, f"upload_{base_index}_{m_idx}{m_ext}")
                with zf.open(info) as src_f, open(dest, "wb") as dst_f:
                    dst_f.write(src_f.read(MAX_BYTES + 1))
                ingest_saved_file(
                    dest,
                    label,
                    m_ext,
                    base_index + m_idx,
                    mode,
                    scan_uuid,
                    loader,
                    preprocessor,
                    batch,
                    audit_logger=audit_logger,
                )
            if not extracted_any:
                batch.errors.append({
                    "file": archive_label,
                    "error": f"No valid files for mode '{mode}' found inside archive.",
                })
    except (zipfile.BadZipFile, OSError):
        batch.errors.append({"file": archive_label, "error": "Corrupt or unreadable .zip archive."})


def stage_uploads(
    uploads,
    mode: str,
    scan_uuid: str,
    sandbox: str,
    preprocessor: Preprocessor,
    *,
    max_files: int,
    audit_logger,
) -> StagedBatch:
    """Save, validate, extract and preprocess every upload inside `sandbox`."""
    loader = FileLoader()
    batch = StagedBatch()
    seen: dict[str, int] = {}

    for index, upload in enumerate(uploads):
        original = display_name(upload.filename)
        if not original:
            batch.errors.append({"file": "(unnamed)", "error": "Missing or unsafe filename"})
            continue

        ext = os.path.splitext(original)[1].lower()
        if ext == ".zip":
            zip_path = os.path.join(sandbox, f"archive_{index}.zip")
            try:
                upload.save(zip_path)
            except OSError:
                batch.errors.append({"file": original, "error": "Could not read upload."})
                continue
            expand_zip_upload(
                zip_path,
                original,
                index,
                mode,
                scan_uuid,
                sandbox,
                seen,
                loader,
                preprocessor,
                batch,
                max_files=max_files,
                audit_logger=audit_logger,
            )
            continue

        if not is_allowed_for_mode(ext, mode):
            batch.errors.append({
                "file": original,
                "error": f"Format {ext or '(none)'} is not accepted by mode '{mode}'",
            })
            continue

        if len(batch.file_data) >= max_files:
            batch.errors.append({
                "file": original,
                "error": f"Batch limit of {max_files} files reached.",
            })
            continue

        label = unique_name(original, seen)
        path = os.path.join(sandbox, f"upload_{index}{ext}")
        try:
            upload.save(path)
        except OSError:
            batch.errors.append({"file": label, "error": "Could not read upload."})
            continue
        ingest_saved_file(
            path,
            label,
            ext,
            index,
            mode,
            scan_uuid,
            loader,
            preprocessor,
            batch,
            audit_logger=audit_logger,
        )
    return batch

