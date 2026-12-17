""" paths.py — Where PlagCheck writes its data. """
import os

_DEFAULT_OUTPUT_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "output")
)


def output_dir() -> str:
    """Root folder for scan records, the web-search cache and the audit fallback log.

    Defaults to `<repo>/output`; set `PLAGCHECK_OUTPUT_DIR` to point it at a
    mounted volume (the Docker image uses `/app/backend/output`). Read on every
    call so a `.env` loaded after import still takes effect.
    """
    configured = os.environ.get("PLAGCHECK_OUTPUT_DIR", "").strip()
    return os.path.abspath(configured) if configured else _DEFAULT_OUTPUT_DIR


def scans_dir() -> str:
    """Folder holding JSON scan records and raw-text sidecars."""
    return os.path.join(output_dir(), "scans")
