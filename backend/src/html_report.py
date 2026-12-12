"""html_report.py — Self-contained HTML comparison report & highlight helpers."""

import html

from .matrix import ComparisonMatrix
from .spans import is_identical_text, matched_spans

#: Column at which the PDF renderer hard-wraps source lines. MuPDF's story
#: engine clips (rather than wraps) an unbroken run wider than the line box,
#: so minified input would lose text without this. Sized to the A4 content
#: width at the 7.5pt monospace face used in `_PDF_CSS`.
_PDF_WRAP_COLS = 100


def _highlight_segments(text: str, spans: list[tuple[int, int]]) -> list[tuple[str, bool]]:
    """Split `text` into `(chunk, is_matched)` pairs along `spans`.

    Empty chunks are dropped, so a span starting at offset 0 or ending at the
    last character doesn't introduce blank segments.
    """
    if not spans:
        return [(text, False)] if text else []
    segments: list[tuple[str, bool]] = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            segments.append((text[cursor:start], False))
        if end > start:
            segments.append((text[start:end], True))
        cursor = end
    if cursor < len(text):
        segments.append((text[cursor:], False))
    return segments


def _wrap_segments(
    segments: list[tuple[str, bool]], cols: int = _PDF_WRAP_COLS
) -> list[tuple[str, bool]]:
    """Hard-wrap `segments` at `cols` columns, preserving match boundaries.

    The PDF renderer lays text out with MuPDF's story engine, which *clips* a
    single unbroken run wider than the line box instead of wrapping it — a
    minified file would silently lose most of its content. Breaking the
    segments rather than the raw text keeps every `<mark>` boundary exactly
    where `matched_spans` put it.
    """
    out: list[tuple[str, bool]] = []
    column = 0
    for chunk, marked in segments:
        buffer: list[str] = []
        for char in chunk:
            if char == "\n":
                buffer.append(char)
                column = 0
                continue
            if column >= cols:
                buffer.append("\n")
                column = 0
            buffer.append(char)
            column += 1
        if buffer:
            out.append(("".join(buffer), marked))
    return out


def _segments_to_html(segments: list[tuple[str, bool]]) -> str:
    """Escape `segments` and wrap the matched ones in <mark> tags."""
    return "".join(
        f"<mark>{html.escape(chunk)}</mark>" if marked else html.escape(chunk)
        for chunk, marked in segments
    )


def _highlight(text: str, spans: list[tuple[int, int]]) -> str:
    """Render `text` as escaped HTML with `spans` wrapped in <mark> tags."""
    return _segments_to_html(_highlight_segments(text, spans))


def _score_class(score: float) -> str:
    return "score-high" if score >= 0.90 else "score-mid"


def _render_summary(flagged: list[dict], thr: float) -> str:
    if not flagged:
        return (
            f'<p class="empty">No pairs met the {thr:.2f} threshold — nothing to review.</p>'
        )
    rows = "".join(
        f'<tr><td>{html.escape(p["file_a"])}</td><td>{html.escape(p["file_b"])}</td>'
        f'<td class="score {_score_class(p["score"])}">{p["score"]:.4f}</td>'
        f'<td class="num">{p.get("matched_kgrams", "—")}</td>'
        "<td>Flagged for review</td></tr>"
        for p in flagged
    )
    return (
        '<table class="summary"><thead><tr><th>Reference File</th><th>File to be Checked</th>'
        "<th>Score</th><th>Matched 5-grams</th><th>Status</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def _render_flat_table(flagged: list[dict]) -> str:
    if not flagged:
        return ""
    rows = "".join(
        f'<tr><td>{html.escape(p["file_a"])}</td><td>{html.escape(p["file_b"])}</td>'
        f'<td>{p["score"]:.4f}</td><td>Flagged for review</td></tr>'
        for p in flagged
    )
    return (
        '<table class="summary"><thead><tr><th>Reference File</th><th>File to be Checked</th>'
        f"<th>Score</th><th>Status</th></tr></thead><tbody>{rows}</tbody></table>"
    )


def _pair_meta(pair: dict, algorithm: str | None) -> str:
    parts = ["Flagged for review"]
    if algorithm:
        parts.append(html.escape(algorithm))
    if "matched_kgrams" in pair:
        parts.append(f'{pair["matched_kgrams"]} matched 5-grams')
    return " &middot; ".join(parts)


def _render_pairs(
    flagged: list[dict],
    file_data: dict,
    preprocessor,
    min_match_words: int = 0,
    algorithm: str | None = None,
) -> str:
    # Imported here rather than at module scope to keep similarity_index's
    # import graph acyclic.
    from .similarity_index import filter_by_word_count

    cards = []
    for pair in flagged:
        name_a, name_b, score = pair["file_a"], pair["file_b"], pair["score"]
        data_a, data_b = file_data.get(name_a), file_data.get(name_b)
        if data_a is None or data_b is None:
            continue
        spans_a, spans_b = matched_spans(
            data_a["raw"], data_b["raw"], data_a["language"], data_b["language"], preprocessor
        )
        # Same filter the scan scored with, so the highlighting can't show
        # matches the score deliberately excluded (identical files always match in full).
        if not is_identical_text(data_a["raw"], data_b["raw"]):
            spans_a = filter_by_word_count(data_a["raw"], spans_a, min_match_words)
            spans_b = filter_by_word_count(data_b["raw"], spans_b, min_match_words)
        cards.append(
            _PAIR_TEMPLATE.format(
                name_a=html.escape(name_a),
                name_b=html.escape(name_b),
                score=f"{score:.4f}",
                badge_class=_score_class(score),
                meta=_pair_meta(pair, algorithm),
                text_a=_highlight(data_a["raw"], spans_a),
                text_b=_highlight(data_b["raw"], spans_b),
            )
        )
    return "".join(cards)


def render_html_report(
    matrix: ComparisonMatrix,
    threshold: float,
    file_data: dict | None = None,
    preprocessor=None,
    min_match_words: int = 0,
    pairs: list[dict] | None = None,
    algorithm: str | None = None,
) -> str:
    """Render the self-contained HTML comparison report as a string."""
    flagged = (
        [p for p in pairs if p["flagged"]] if pairs is not None else matrix.get_flagged(threshold)
    )
    body = _render_summary(flagged, threshold)
    if file_data is not None and preprocessor is not None:
        body += _render_pairs(flagged, file_data, preprocessor, min_match_words, algorithm)
    else:
        body += _render_flat_table(flagged)
    return _PAGE_TEMPLATE.format(body=body, flagged_count=len(flagged), threshold=threshold)


_PAIR_TEMPLATE = """
<details class="pair" open>
  <summary>
    <span class="pair-names">{name_a} &harr; {name_b}<small>{meta}</small></span>
    <span class="badge {badge_class}">{score}</span>
  </summary>
  <div class="side-by-side">
    <pre class="pane"><code>{text_a}</code></pre>
    <pre class="pane"><code>{text_b}</code></pre>
  </div>
</details>
"""

_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PlagCheck Similarity Report</title>
<style>
  :root {{
    --bg: #fafafa; --surface: #ffffff; --border: #e5e5e5;
    --text: #171717; --text-muted: #737373;
    --amber: #b45309; --amber-bg: #fef3c7;
    --red: #b91c1c; --red-bg: #fee2e2;
    --mark-bg: #fde68a;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #0a0a0a; --surface: #171717; --border: #262626;
      --text: #fafafa; --text-muted: #a3a3a3;
      --amber: #fbbf24; --amber-bg: #451a03;
      --red: #f87171; --red-bg: #450a0a;
      --mark-bg: #78350f;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 2.5rem 1.5rem;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, "Segoe UI", Inter, sans-serif;
    line-height: 1.5;
  }}
  .wrap {{ max-width: 960px; margin: 0 auto; }}
  h1 {{ font-size: 1.5rem; font-weight: 600; margin: 0 0 0.25rem; letter-spacing: -0.01em; }}
  .subtitle {{ color: var(--text-muted); font-size: 0.9rem; margin: 0 0 2rem; }}
  table.summary {{
    width: 100%; border-collapse: collapse; margin-bottom: 2rem;
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
    overflow: hidden;
  }}
  table.summary th, table.summary td {{
    padding: 0.6rem 1rem; text-align: left; border-bottom: 1px solid var(--border);
    font-size: 0.875rem;
  }}
  table.summary th {{ color: var(--text-muted); font-weight: 500; }}
  table.summary tr:last-child td {{ border-bottom: none; }}
  td.score, td.num {{ font-variant-numeric: tabular-nums; font-weight: 600; }}
  td.num {{ font-weight: 400; color: var(--text-muted); }}
  .pair-names small {{
    display: block; margin-top: 0.15rem; font-size: 0.75rem; font-weight: 400;
    color: var(--text-muted);
  }}
  .score-mid {{ color: var(--amber); }}
  .score-high {{ color: var(--red); }}
  .empty {{ color: var(--text-muted); font-size: 0.9rem; }}
  details.pair {{
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
    margin-bottom: 1rem; overflow: hidden;
    transition: box-shadow 200ms cubic-bezier(0.16, 1, 0.3, 1);
  }}
  details.pair[open] {{ box-shadow: 0 1px 3px rgba(0,0,0,0.06); }}
  summary {{
    cursor: pointer; padding: 0.85rem 1.1rem; display: flex;
    align-items: center; justify-content: space-between; list-style: none;
    font-size: 0.9rem; font-weight: 500;
  }}
  summary::-webkit-details-marker {{ display: none; }}
  .badge {{
    font-variant-numeric: tabular-nums; font-weight: 600; font-size: 0.8rem;
    padding: 0.15rem 0.55rem; border-radius: 999px;
  }}
  .badge.score-mid {{ background: var(--amber-bg); color: var(--amber); }}
  .badge.score-high {{ background: var(--red-bg); color: var(--red); }}
  .side-by-side {{
    display: grid; grid-template-columns: 1fr 1fr; gap: 1px;
    background: var(--border); border-top: 1px solid var(--border);
  }}
  @media (max-width: 720px) {{ .side-by-side {{ grid-template-columns: 1fr; }} }}
  pre.pane {{
    margin: 0; padding: 1rem; background: var(--surface); overflow-x: auto;
    max-height: 420px; overflow-y: auto;
    font-family: ui-monospace, "SF Mono", Consolas, monospace; font-size: 0.8rem;
    white-space: pre-wrap; word-break: break-word;
  }}
  mark {{ background: var(--mark-bg); color: inherit; border-radius: 3px; padding: 0 1px; }}
</style>
</head>
<body>
  <div class="wrap">
    <h1>Similarity Report</h1>
    <p class="subtitle">Threshold: {threshold:.2f} &middot; Flagged pairs: {flagged_count}</p>
    {body}
  </div>
</body>
</html>
"""

