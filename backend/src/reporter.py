""" reporter.py — Output artifact generation. """
import ast
import copy
import html
import io
import os
import re
import tokenize as py_tokenize
from tokenize import TokenError

import matplotlib
import pandas as pd
import seaborn as sns
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from .language import CODE_LANGUAGES, blank_comments_and_strings
from .matrix import ComparisonMatrix
from .models.ast_model import _NormalizerNodeVisitor, extract_c_family_functions
from .models.winnowing import WinnowingModel

_C_STRUCT_LANGUAGES = frozenset({"java", "c", "cpp"})
_PAIR_WORD_RE = re.compile(r"\w+")

_PY_KEEP_TYPES = {py_tokenize.NAME, py_tokenize.NUMBER, py_tokenize.STRING}
#: Identifiers/keywords and numeric literals for the non-Python code
#: languages, matched directly against the original source (not
#: comment/string-stripped) so highlighted spans keep exact character
#: offsets — a token matched inside a comment is a rare cosmetic
#: imprecision here, not a scoring error (model scoring uses the
#: comment-aware tokenizer in preprocessor.py instead).
_CODE_WORD_RE = re.compile(r"[A-Za-z_]\w*|\d+\.\d+|\d+")
_KGRAM_K = 5
#: Column at which the PDF renderer hard-wraps source lines. MuPDF's story
#: engine clips (rather than wraps) an unbroken run wider than the line box,
#: so minified input would lose text without this. Sized to the A4 content
#: width at the 7.5pt monospace face used in `_PDF_CSS`.
_PDF_WRAP_COLS = 100
#: Heatmaps are rendered at 300 DPI (FR-07) but never wider than this many
#: inches: a 50-file batch at one inch per cell would be a ~225-megapixel PNG,
#: which is both unreadable and an easy way to exhaust server memory.
_HEATMAP_MAX_INCHES = 16.0
_HEATMAP_DPI = 300
#: Beyond this many files per axis the per-cell score labels overlap into
#: noise; the colour scale alone carries the information.
_HEATMAP_ANNOTATE_MAX = 20
#: `text.parse_math` off: upload names are user-controlled, and matplotlib
#: would otherwise parse `$...$` in a tick label as mathtext (and can raise).
_PLOT_RC = {"text.parse_math": False, "font.sans-serif": ["Segoe UI", "DejaVu Sans"]}
_HEATMAP_CMAP = LinearSegmentedColormap.from_list(
    "plagcheck_editorial",
    ["#fafaf9", "#f4f4f5", "#fef3c7", "#fca5a5", "#b91c1c", "#7f1d1d"],
)


def _png_bytes(fig: Figure) -> bytes:
    """Serialize a rendered figure to PNG bytes at the report DPI."""
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=_HEATMAP_DPI, bbox_inches="tight")
    return buf.getvalue()


class ReportGenerator:
    """Generates the CSV matrix, heatmap PNG, and HTML comparison report."""

    def generate(
        self,
        matrix: ComparisonMatrix,
        output_dir: str,
        threshold: float = 0.70,
        file_data: dict | None = None,
        preprocessor=None,
        min_match_words: int = 0,
        formats: str = "both",
        pairs: list[dict] | None = None,
        algorithm: str | None = None,
    ) -> dict[str, str]:
        """Write similarity_matrix.csv, similarity_heatmap.png, and the HTML report.

        `file_data` (the same `{name: {"raw", "language", ...}}` mapping the
        engine consumed) and `preprocessor` are optional; when both are
        supplied, the HTML report renders side-by-side panes with matched
        spans highlighted for each flagged pair. Without them it falls back to
        a plain flagged-pairs summary table.

        `min_match_words` must match what the scan scored with, so the
        highlighting shows exactly the spans that produced the scores.
        `formats` is `csv` | `html` | `both`; the heatmap PNG is always
        written since both report formats reference it. Only the requested
        artifacts are generated, and only those appear in the returned dict.

        `pairs` (`ScanResult.pairs(threshold)`) and `algorithm` are optional
        extras for the HTML pair headers: matched k-gram counts (FR-10) and
        the algorithm that produced the score.
        """
        os.makedirs(output_dir, exist_ok=True)
        artifacts = {"heatmap": self._heatmap(matrix, output_dir, threshold)}
        if formats in ("csv", "both"):
            artifacts["csv"] = self._csv(matrix, output_dir)
        if formats in ("html", "both"):
            path = os.path.join(output_dir, "comparison_report.html")
            report = self.html_report(
                matrix, threshold, file_data, preprocessor, min_match_words, pairs, algorithm
            )
            with open(path, "w", encoding="utf-8") as f:
                f.write(report)
            artifacts["html"] = path
        return artifacts

    def _csv(self, m: ComparisonMatrix, out: str) -> str:
        path = os.path.join(out, "similarity_matrix.csv")
        with open(path, "w", encoding="utf-8") as f:
            f.write(m.to_csv())
        return path

    def _heatmap(self, m: ComparisonMatrix, out: str, thr: float) -> str:
        path = os.path.join(out, "similarity_heatmap.png")
        with open(path, "wb") as f:
            f.write(self.heatmap_png_bytes(m, thr))
        return path

    def heatmap_png_bytes(self, m: ComparisonMatrix, threshold: float = 0.70) -> bytes:
        """Render the 300 DPI heatmap as PNG bytes, without touching disk.

        Built on a standalone `Figure` rather than pyplot's global state, which
        is not thread-safe under a threaded WSGI server.
        """
        n = len(m.names)
        side = min(_HEATMAP_MAX_INCHES, max(6.0, n * 0.6 + 2))
        df = pd.DataFrame(m.as_numpy(), index=m.names, columns=m.names)
        with matplotlib.rc_context(_PLOT_RC):
            fig = Figure(figsize=(side, side * 0.82), layout="tight", facecolor="white")
            ax = fig.subplots()
            sns.heatmap(
                df,
                annot=n <= _HEATMAP_ANNOTATE_MAX,
                fmt=".2f",
                cmap=_HEATMAP_CMAP,
                vmin=0,
                vmax=1,
                ax=ax,
                linewidths=1.0,
                linecolor="#ffffff",
                cbar_kws={"shrink": 0.78, "aspect": 24},
                annot_kws={"size": 8.5},
            )
            ax.tick_params(axis="y", labelrotation=0, length=0, labelsize=8.5, colors="#27272a")
            ax.tick_params(axis="x", length=0, labelsize=8.5, colors="#27272a")
            for i in range(n):
                for j in range(n):
                    if i != j and m.get(i, j) >= threshold:
                        ax.add_patch(
                            Rectangle((j, i), 1, 1, fill=False, edgecolor="#991b1b", lw=1.4)
                        )
            return _png_bytes(fig)

    def single_row_heatmap_png_bytes(
        self,
        ref_name: str,
        candidate_names: list[str],
        scores: list[float],
        threshold: float = 0.70,
    ) -> bytes:
        """Render a 1xK similarity heatmap (reference file vs candidates) as PNG bytes."""
        k = len(candidate_names)
        df = pd.DataFrame([scores], index=[ref_name], columns=candidate_names)
        width = min(_HEATMAP_MAX_INCHES, max(6.0, k * 1.1 + 3))

        with matplotlib.rc_context(_PLOT_RC):
            fig = Figure(figsize=(width, 2.6), layout="tight", facecolor="white")
            ax = fig.subplots()
            sns.heatmap(
                df,
                annot=k <= _HEATMAP_ANNOTATE_MAX,
                fmt=".2f",
                cmap=_HEATMAP_CMAP,
                vmin=0,
                vmax=1,
                ax=ax,
                linewidths=1.2,
                linecolor="#ffffff",
                cbar=True,
                annot_kws={"size": 10},
            )
            for j, score in enumerate(scores):
                if score >= threshold:
                    ax.add_patch(
                        Rectangle((j, 0), 1, 1, fill=False, edgecolor="#991b1b", lw=1.8)
                    )

            ax.tick_params(axis="y", labelrotation=0, labelsize=9.5, length=0, colors="#27272a")
            ax.tick_params(axis="x", labelrotation=35, labelsize=9.5, length=0, colors="#27272a")
            for label in ax.get_xticklabels():
                label.set_horizontalalignment("right")
            return _png_bytes(fig)

    def pair_pdf_bytes(
        self,
        name_a: str,
        text_a: str,
        spans_a: list[tuple[int, int]],
        name_b: str,
        text_b: str,
        spans_b: list[tuple[int, int]],
        score: float | None = None,
        threshold: float | None = None,
        mode: str | None = None,
        algorithm: str | None = None,
        algorithm_scores: dict[str, float | None] | None = None,
        per_model_spans: dict[str, dict[str, list[tuple[int, int]]]] | None = None,
        scan_uuid: str | None = None,
    ) -> bytes:
        """Render one comparison as a printable PDF, without touching disk.

        When `algorithm_scores` and `per_model_spans` are provided, Page 1 shows
        the model summary table + Coverage highlights, followed by one dedicated
        page section per raw model (`[AST Structure]`, `TF-IDF Cosine`,
        `Winnowing`, `Jaccard`).
        """
        from .pdf_report import build_pair_pdf_bytes

        return build_pair_pdf_bytes(
            name_a=name_a,
            text_a=text_a,
            spans_a=spans_a,
            name_b=name_b,
            text_b=text_b,
            spans_b=spans_b,
            score=score,
            threshold=threshold,
            mode=mode,
            algorithm=algorithm,
            algorithm_scores=algorithm_scores,
            per_model_spans=per_model_spans,
            scan_uuid=scan_uuid,
        )

    def html_report(
        self,
        m: ComparisonMatrix,
        threshold: float,
        file_data: dict | None = None,
        preprocessor=None,
        min_match_words: int = 0,
        pairs: list[dict] | None = None,
        algorithm: str | None = None,
    ) -> str:
        """Render the self-contained HTML comparison report as a string.

        With `file_data` and `preprocessor`, each flagged pair gets
        side-by-side panes with its matched spans highlighted; without them
        the report degrades to a flat flagged-pairs table.
        """
        flagged = (
            [p for p in pairs if p["flagged"]] if pairs is not None else m.get_flagged(threshold)
        )
        body = _render_summary(flagged, threshold)
        if file_data is not None and preprocessor is not None:
            body += _render_pairs(flagged, file_data, preprocessor, min_match_words, algorithm)
        else:
            body += _render_flat_table(flagged)
        return _PAGE_TEMPLATE.format(body=body, flagged_count=len(flagged), threshold=threshold)

    def excel_bytes(
        self,
        m: ComparisonMatrix,
        threshold: float = 0.70,
        pairs: list[dict] | None = None,
        mode: str = "text_similarity",
        algorithm: str | None = None,
        min_match_words: int = 8,
        similarity_indices: dict[str, float] | None = None,
        source_breakdowns: dict[str, list[dict]] | None = None,
        scan_uuid: str | None = None,
        created_at: str | None = None,
    ) -> bytes:
        """Render the styled 3-sheet `.xlsx` similarity workbook in memory."""
        from .excel_export import build_workbook_bytes

        return build_workbook_bytes(
            matrix=m,
            threshold=threshold,
            pairs=pairs,
            mode=mode,
            algorithm=algorithm,
            min_match_words=min_match_words,
            similarity_indices=similarity_indices,
            source_breakdowns=source_breakdowns,
            scan_uuid=scan_uuid,
            created_at=created_at,
        )

    def full_pdf_bytes(
        self,
        m: ComparisonMatrix,
        threshold: float = 0.70,
        file_data: dict | None = None,
        preprocessor=None,
        min_match_words: int = 0,
        pairs: list[dict] | None = None,
        algorithm: str | None = None,
        mode: str | None = None,
        similarity_indices: dict[str, float] | None = None,
        source_breakdowns: dict[str, list[dict]] | None = None,
        scan_uuid: str | None = None,
        created_at: str | None = None,
    ) -> bytes:
        """Render the complete multi-page PDF similarity report in memory."""
        from .pdf_report import build_full_pdf_bytes

        heatmap_png = self.heatmap_png_bytes(m, threshold) if len(m.names) >= 2 else None
        return build_full_pdf_bytes(
            matrix=m,
            threshold=threshold,
            file_data=file_data,
            preprocessor=preprocessor,
            min_match_words=min_match_words,
            pairs=pairs,
            algorithm=algorithm,
            mode=mode,
            similarity_indices=similarity_indices,
            source_breakdowns=source_breakdowns,
            heatmap_png=heatmap_png,
            scan_uuid=scan_uuid,
            created_at=created_at,
        )

    def web_pdf_bytes(
        self,
        file_name: str,
        doc_text: str,
        web_search: dict,
        threshold: float = 0.70,
        created_at: str | None = None,
    ) -> bytes:
        """Render a Web Search similarity report as PDF bytes."""
        from .pdf_report import build_web_pdf_bytes

        return build_web_pdf_bytes(
            file_name=file_name,
            doc_text=doc_text,
            web_search=web_search,
            threshold=threshold,
            created_at=created_at,
        )


# --------------------------------------------------------------------------
# Matched-span detection: reuses the preprocessor's stemmer/stopword set so
# highlighted spans mirror what the winnowing/jaccard/cosine models actually
# compared, but tracks each surviving token's original character offsets
# (which the NLP pipeline discards) so we can highlight the raw source text.
# --------------------------------------------------------------------------


def _line_start_offsets(text: str) -> list[int]:
    """Return the absolute character offset of the start of each line."""
    offsets = [0]
    for line in text.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    return offsets


def _python_word_spans(text: str) -> list[tuple[str, int, int]] | None:
    """Return (word, start, end) for each NAME/NUMBER/STRING token.

    Returns None if `text` fails to tokenize.
    """
    try:
        tokens = list(py_tokenize.generate_tokens(io.StringIO(text).readline))
    except (TokenError, IndentationError, SyntaxError):
        return None
    line_starts = _line_start_offsets(text)
    spans = []
    for tok in tokens:
        if tok.type not in _PY_KEEP_TYPES:
            continue
        start = line_starts[tok.start[0] - 1] + tok.start[1]
        end = line_starts[tok.end[0] - 1] + tok.end[1]
        spans.append((tok.string, start, end))
    return spans


def _code_word_spans(text: str, language: str) -> list[tuple[str, int, int]]:
    """Return (word, start, end) for identifier/number tokens in non-Python code.

    Comments and string literals are blanked out first so this yields the
    same token stream `preprocessor._tokenize_code` scores on — otherwise a
    highlighted span could cover comment text that never contributed to the
    score. `blank_comments_and_strings` pads instead of deleting, so the
    offsets still index into the original `text`.
    """
    masked = blank_comments_and_strings(text, language)
    return [(m.group(), m.start(), m.end()) for m in _CODE_WORD_RE.finditer(masked)]


def _spanned_tokens(text: str, language: str, preprocessor) -> list[tuple[str, int, int]]:
    """Return (stemmed_token, start, end) for every surviving token.

    Only tokens that would pass the NLP pipeline's stopword filter are
    kept; each retains its original character span in `text`.
    """
    if language == "python":
        word_spans = _python_word_spans(text)
    elif language in CODE_LANGUAGES:
        word_spans = _code_word_spans(text, language)
    else:
        word_spans = None

    if word_spans is None:
        word_spans = [(m.group(), m.start(), m.end()) for m in re.finditer(r"\w+", text)]

    out = []
    for word, start, end in word_spans:
        stemmed = preprocessor.stemmer.stem(word.lower())
        if preprocessor.is_filtered(stemmed, language):
            continue
        out.append((stemmed, start, end))
    return out


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Collapse overlapping/adjacent (start, end) ranges into contiguous ones."""
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [list(ordered[0])]
    for start, end in ordered[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def _normalized_def_spans(text: str) -> list[tuple[str, int, int]] | None:
    """Return (normalized_ast_dump, start, end) for each function/class in `text`.

    Each definition is normalized in isolation (on a deep copy, since the
    visitor mutates in place) so its dump depends only on its own structure,
    not on how many identifiers happened to precede it in the file. Two
    definitions that differ *only* by identifier names therefore produce the
    same dump.

    Returns None if `text` isn't parseable Python.
    """
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None

    line_starts = _line_start_offsets(text)
    out: list[tuple[str, int, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if node.end_lineno is None:
            continue
        isolated = copy.deepcopy(node)
        _NormalizerNodeVisitor().visit(isolated)
        start = line_starts[node.lineno - 1] + node.col_offset
        end = line_starts[node.end_lineno - 1] + (node.end_col_offset or 0)
        out.append((ast.dump(isolated), start, end))
    return out


def _structural_defs(text: str, language: str) -> list[tuple[str, int, int]] | None:
    """Return `(canonical_dump, start, end)` for definitions in `text`."""
    if language == "python":
        return _normalized_def_spans(text)
    if language in _C_STRUCT_LANGUAGES:
        return extract_c_family_functions(text, language)
    return None


def _structural_spans(
    text_a: str, text_b: str, language_a: str = "python", language_b: str = "python"
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """Char ranges of defs/classes/functions that are structurally identical.

    Renaming every variable defeats literal k-gram matching entirely — which
    is the most common way copied code is disguised, and exactly what
    structural normalization exists to catch. Reporting those matches as spans
    keeps that evidence *showable*: the score rises only for source the
    comparison view can actually highlight, and a renamed copy is highlighted
    function by function rather than scoring near zero.
    """
    defs_a = _structural_defs(text_a, language_a)
    defs_b = _structural_defs(text_b, language_b)
    if defs_a is None or defs_b is None:
        return [], []

    dumps_a = {dump for dump, _, _ in defs_a}
    dumps_b = {dump for dump, _, _ in defs_b}
    return (
        _merge_spans([(s, e) for dump, s, e in defs_a if dump in dumps_b]),
        _merge_spans([(s, e) for dump, s, e in defs_b if dump in dumps_a]),
    )


def is_identical_text(text_a: str, text_b: str) -> bool:
    """Return True when two non-empty texts match after whitespace normalization."""
    norm_a = " ".join(text_a.split())
    return bool(norm_a) and norm_a == " ".join(text_b.split())


def matched_spans(
    text_a: str,
    text_b: str,
    language_a: str,
    language_b: str,
    preprocessor,
    k: int = _KGRAM_K,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """Find character ranges in `text_a`/`text_b` covered by shared content.

    Literal shared k-grams always count. For code pairs in Python or
    C/C++/Java, structurally identical functions/classes count too (see
    `_structural_spans`) — otherwise a rename-only copy would show no
    evidence at all. Whitespace-identical non-empty documents match in full.
    """
    if is_identical_text(text_a, text_b):
        return [(0, len(text_a))], [(0, len(text_b))]

    tokens_a = _spanned_tokens(text_a, language_a, preprocessor)
    tokens_b = _spanned_tokens(text_b, language_b, preprocessor)

    def kgram_spans(tokens):
        return [
            (" ".join(t[0] for t in tokens[i : i + k]), tokens[i][1], tokens[i + k - 1][2])
            for i in range(len(tokens) - k + 1)
        ]

    kgrams_a = kgram_spans(tokens_a)
    kgrams_b = kgram_spans(tokens_b)
    set_a = {kg for kg, _, _ in kgrams_a}
    set_b = {kg for kg, _, _ in kgrams_b}

    raw_a = [(s, e) for kg, s, e in kgrams_a if kg in set_b]
    raw_b = [(s, e) for kg, s, e in kgrams_b if kg in set_a]

    if (language_a == "python" and language_b == "python") or (
        language_a in _C_STRUCT_LANGUAGES and language_b in _C_STRUCT_LANGUAGES
    ):
        struct_a, struct_b = _structural_spans(text_a, text_b, language_a, language_b)
        raw_a += struct_a
        raw_b += struct_b

    return _merge_spans(raw_a), _merge_spans(raw_b)


def paired_spans(
    text_a: str,
    text_b: str,
    language_a: str,
    language_b: str,
    preprocessor,
    min_match_words: int = 0,
    k: int = _KGRAM_K,
) -> list[dict]:
    """Return bi-directional linked match blocks between `text_a` and `text_b`.

    Each returned item is `{"id": int, "span_a": [sa, ea], "span_b": [sb, eb],
    "kind": "literal" | "structural"}` ordered by `span_a` start offset and
    filtered by `min_match_words`. Used by the side-by-side inspector so
    clicking a match in Document A scrolls Document B to the corresponding
    passage.
    """
    if is_identical_text(text_a, text_b):
        return [
            {
                "id": 0,
                "span_a": [0, len(text_a)],
                "span_b": [0, len(text_b)],
                "kind": "literal",
            }
        ]

    tokens_a = _spanned_tokens(text_a, language_a, preprocessor)
    tokens_b = _spanned_tokens(text_b, language_b, preprocessor)

    def indexed_kgrams(tokens):
        return [
            (i, " ".join(t[0] for t in tokens[i : i + k]), tokens[i][1], tokens[i + k - 1][2])
            for i in range(len(tokens) - k + 1)
        ]

    kg_a = indexed_kgrams(tokens_a)
    kg_b = indexed_kgrams(tokens_b)
    by_kg_b: dict[str, list[tuple[int, int, int]]] = {}
    for idx_b, kg, sb, eb in kg_b:
        by_kg_b.setdefault(kg, []).append((idx_b, sb, eb))

    blocks: list[list] = []  # [sa, ea, sb, eb, last_idx_a, last_idx_b, kind]
    for idx_a, kg, sa, ea in kg_a:
        candidates = by_kg_b.get(kg)
        if not candidates:
            continue
        chosen = candidates[0]
        if blocks:
            prev = blocks[-1]
            for cand in candidates:
                if 0 < cand[0] - prev[5] <= k:
                    chosen = cand
                    break
        idx_b, sb, eb = chosen
        if (
            blocks
            and 0 < idx_a - blocks[-1][4] <= k
            and 0 < idx_b - blocks[-1][5] <= k
            and sa <= blocks[-1][1] + 32
            and sb <= blocks[-1][3] + 32
        ):
            blocks[-1][1] = max(blocks[-1][1], ea)
            blocks[-1][3] = max(blocks[-1][3], eb)
            blocks[-1][4] = idx_a
            blocks[-1][5] = idx_b
        else:
            blocks.append([sa, ea, sb, eb, idx_a, idx_b, "literal"])

    raw_pairs: list[tuple[int, int, int, int, str]] = [
        (b[0], b[1], b[2], b[3], b[6]) for b in blocks
    ]

    if (language_a == "python" and language_b == "python") or (
        language_a in _C_STRUCT_LANGUAGES and language_b in _C_STRUCT_LANGUAGES
    ):
        defs_a = _structural_defs(text_a, language_a) or []
        defs_b = _structural_defs(text_b, language_b) or []
        by_dump_b: dict[str, list[tuple[int, int]]] = {}
        for dump, sb, eb in defs_b:
            by_dump_b.setdefault(dump, []).append((sb, eb))
        struct_pairs: list[tuple[int, int, int, int, str]] = []
        for dump, sa, ea in defs_a:
            matches_b = by_dump_b.get(dump)
            if matches_b:
                sb, eb = matches_b[0]
                struct_pairs.append((sa, ea, sb, eb, "structural"))
        if struct_pairs:
            # Drop literal sub-blocks already wholly covered on both sides by a structural match.
            raw_pairs = [
                lp
                for lp in raw_pairs
                if not any(
                    sp[0] <= lp[0] and lp[1] <= sp[1] and sp[2] <= lp[2] and lp[3] <= sp[3]
                    for sp in struct_pairs
                )
            ] + struct_pairs

    def passes_words(sa: int, ea: int, sb: int, eb: int) -> bool:
        if min_match_words <= 0:
            return True
        return (
            len(_PAIR_WORD_RE.findall(text_a[sa:ea])) >= min_match_words
            and len(_PAIR_WORD_RE.findall(text_b[sb:eb])) >= min_match_words
        )

    filtered = [p for p in raw_pairs if passes_words(p[0], p[1], p[2], p[3])]
    filtered.sort(key=lambda p: (p[0], p[2]))
    return [
        {"id": i, "span_a": [sa, ea], "span_b": [sb, eb], "kind": kind}
        for i, (sa, ea, sb, eb, kind) in enumerate(filtered)
    ]


#: Share of the cosine dot product the highlighted terms must account for.
#: Rare shared words contribute almost nothing to the score, so marking every
#: one would paint most of a document for a few percent of the similarity.
_COSINE_MASS = 0.8


def _shared_term_spans(
    tokens_a: list[tuple[str, int, int]],
    tokens_b: list[tuple[str, int, int]],
    terms: set[str],
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    return (
        _merge_spans([(s, e) for t, s, e in tokens_a if t in terms]),
        _merge_spans([(s, e) for t, s, e in tokens_b if t in terms]),
    )


def model_spans(
    text_a: str,
    text_b: str,
    language_a: str,
    language_b: str,
    preprocessor,
) -> dict[str, dict[str, list[tuple[int, int]]]]:
    """Per-model highlight ranges: what each raw model counted as shared.

    - `jaccard`: every token whose stem occurs in both documents.
    - `cosine`: the shared stems that carry `_COSINE_MASS` of the TF-IDF dot
      product (shared terms all have the same IDF in a two-document corpus, so
      a term's weight is its count in A times its count in B).
    - `winnowing`: the k-grams winnowing selected as fingerprints in both.
    - `ast`: structurally identical functions/classes (Python pairs only,
      matching where the AST model scores at all).

    Unlike coverage spans these are not filtered by `min_match_words`: the
    word-level models have no multi-word runs to filter.
    """
    tokens_a = _spanned_tokens(text_a, language_a, preprocessor)
    tokens_b = _spanned_tokens(text_b, language_b, preprocessor)
    stems_a = [t for t, _, _ in tokens_a]
    stems_b = [t for t, _, _ in tokens_b]
    shared = set(stems_a) & set(stems_b)

    jaccard = _shared_term_spans(tokens_a, tokens_b, shared)

    weights = {t: stems_a.count(t) * stems_b.count(t) for t in shared}
    budget, kept, running = sum(weights.values()) * _COSINE_MASS, set(), 0
    for term, weight in sorted(weights.items(), key=lambda kv: (-kv[1], kv[0])):
        if running >= budget:
            break
        kept.add(term)
        running += weight
    cosine = _shared_term_spans(tokens_a, tokens_b, kept)

    winnow = WinnowingModel()
    picked_a = winnow.selected(stems_a)
    picked_b = winnow.selected(stems_b)
    common = {h for _, h in picked_a} & {h for _, h in picked_b}
    k = winnow.k

    def winnow_spans(tokens, picked):
        return _merge_spans(
            [(tokens[i][1], tokens[i + k - 1][2]) for i, h in picked if h in common]
        )

    if language_a == "python" and language_b == "python":
        ast_spans = _structural_spans(text_a, text_b, language_a, language_b)
    else:
        ast_spans = ([], [])

    results = {
        "cosine": cosine,
        "winnowing": (winnow_spans(tokens_a, picked_a), winnow_spans(tokens_b, picked_b)),
        "jaccard": jaccard,
        "ast": ast_spans,
    }
    return {name: {"a": a, "b": b} for name, (a, b) in results.items()}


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


# --------------------------------------------------------------------------
# HTML rendering
# --------------------------------------------------------------------------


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
    # Imported here rather than at module scope: similarity_index imports
    # from this module, so a top-level import would be circular.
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
