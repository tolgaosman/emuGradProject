""" reporter.py — Output artifact generation facade and heatmap rendering.

Span matching lives in `src/spans.py` and HTML rendering in `src/html_report.py`;
their public helpers are re-exported here so existing callers and tests keep
working unchanged.
"""

import io
import os

import matplotlib
import pandas as pd
import seaborn as sns
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from .html_report import (
    _highlight,
    _highlight_segments,
    _segments_to_html,
    _wrap_segments,
    render_html_report,
)
from .matrix import ComparisonMatrix
from .spans import (
    _merge_spans,
    _spanned_tokens,
    is_identical_text,
    matched_spans,
    model_spans,
    paired_spans,
)

__all__ = [
    "ReportGenerator",
    "_highlight",
    "_highlight_segments",
    "_merge_spans",
    "_segments_to_html",
    "_spanned_tokens",
    "_wrap_segments",
    "is_identical_text",
    "matched_spans",
    "model_spans",
    "paired_spans",
]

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
        """Render one comparison as a printable PDF, without touching disk."""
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
        """Render the self-contained HTML comparison report as a string."""
        return render_html_report(
            matrix=m,
            threshold=threshold,
            file_data=file_data,
            preprocessor=preprocessor,
            min_match_words=min_match_words,
            pairs=pairs,
            algorithm=algorithm,
        )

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
