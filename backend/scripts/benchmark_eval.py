"""benchmark_eval.py — Offline precision/recall/F1, confusion matrix, and runtime benchmark.

Run from inside `backend/`:
    venv/Scripts/python.exe scripts/benchmark_eval.py
    venv/Scripts/python.exe scripts/benchmark_eval.py --manifest pan_subset.csv --threshold 0.5
    venv/Scripts/python.exe scripts/benchmark_eval.py --profile

When `--manifest` is omitted, runs against a built-in curated mini-corpus
covering identical copies, partial copies, renamed Python code, and unrelated
controls so metrics and timing are always reproducible offline.
"""
from __future__ import annotations

import argparse
import cProfile
import csv
import io
import os
import pstats
import sys
import time
from dataclasses import dataclass

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from src.engine import ScanEngine  # noqa: E402
from src.language import language_for_extension  # noqa: E402
from src.loader import FileLoader  # noqa: E402
from src.preprocessor import Preprocessor  # noqa: E402


@dataclass(frozen=True)
class BenchmarkPair:
    """One labeled document pair for evaluation."""

    label: str
    text_a: str
    text_b: str
    language: str
    expected_plagiarized: bool


def _builtin_pairs() -> list[BenchmarkPair]:
    base_prose = (
        "Modern plagiarism detection systems analyze candidate submissions using "
        "lexical fingerprinting, token overlap, and structural parsing so academic "
        "reviewers can inspect highlighted evidence without uploading files externally."
    )
    partial_prose = (
        "Academic integrity workflows benefit from transparent scoring. "
        "Modern plagiarism detection systems analyze candidate submissions using "
        "lexical fingerprinting, token overlap, and structural parsing. "
        "Finally, instructors verify each flagged passage manually."
    )
    unrelated_a = (
        "Observational astronomy measures electromagnetic radiation from distant galaxies "
        "using ground telescopes, infrared interferometers, and orbital spectroscopy."
    )
    unrelated_b = (
        "Sourdough bread fermentation relies on wild lactobacilli and natural yeast "
        "cultures hydrating flour slowly at cool kitchen temperatures."
    )
    code_a = (
        "def compute_total(values):\n"
        "    acc = 0\n"
        "    for item in values:\n"
        "        if item > 0:\n"
        "            acc += item\n"
        "    return acc\n"
    )
    code_b = (
        "def sum_positive(numbers):\n"
        "    total = 0\n"
        "    for elem in numbers:\n"
        "        if elem > 0:\n"
        "            total += elem\n"
        "    return total\n"
    )
    code_unrelated = (
        "def format_greeting(user_name):\n"
        "    return f'Hello, {user_name.strip()}!'\n"
    )
    return [
        BenchmarkPair(
            "exact_short", "Cats chase small mice.", "Cats chase small mice.", "text", True
        ),
        BenchmarkPair("exact_prose", base_prose, base_prose, "text", True),
        BenchmarkPair("partial_prose", base_prose, partial_prose, "text", True),
        BenchmarkPair("renamed_python", code_a, code_b, "python", True),
        BenchmarkPair("unrelated_prose", unrelated_a, unrelated_b, "text", False),
        BenchmarkPair("unrelated_code", code_a, code_unrelated, "python", False),
    ]


def _load_manifest(manifest_path: str) -> list[BenchmarkPair]:
    """Load `file_a,file_b,label` CSV (label: 1/true/plagiarized vs 0/false/clean)."""
    loader = FileLoader()
    base_dir = os.path.dirname(os.path.abspath(manifest_path))
    pairs: list[BenchmarkPair] = []
    with open(manifest_path, encoding="utf-8", newline="") as f:
        for idx, row in enumerate(csv.DictReader(f), start=1):
            path_a = os.path.abspath(os.path.join(base_dir, row["file_a"]))
            path_b = os.path.abspath(os.path.join(base_dir, row["file_b"]))
            ext = os.path.splitext(path_a)[1].lower()
            lang = language_for_extension(ext) or "text"
            mode = "code_similarity" if lang != "text" else "text_similarity"
            text_a = loader.load(path_a, mode=mode)
            text_b = loader.load(path_b, mode=mode)
            truth = str(row.get("label", "")).strip().lower() in {"1", "true", "yes", "plagiarized"}
            pairs.append(BenchmarkPair(f"pair_{idx}", text_a, text_b, lang, truth))
    return pairs


def evaluate(pairs: list[BenchmarkPair], threshold: float, algorithm: str) -> dict:
    """Run all pairs, returning confusion matrix, precision/recall/F1, and timings."""
    pre = Preprocessor()
    tp = fp = tn = fn = 0
    timings_ms: list[float] = []
    details: list[dict] = []

    for p in pairs:
        mode = "code_similarity" if p.language != "text" else "text_similarity"
        t0 = time.perf_counter()
        tok_a, kg_a = pre.process(p.text_a, language=p.language)
        tok_b, kg_b = pre.process(p.text_b, language=p.language)
        file_data = {
            "a": {"raw": p.text_a, "tokens": tok_a, "kgrams": kg_a, "language": p.language},
            "b": {"raw": p.text_b, "tokens": tok_b, "kgrams": kg_b, "language": p.language},
        }
        res = ScanEngine(mode=mode, algorithm=algorithm).compute(file_data, preprocessor=pre)
        score = res.pairs(threshold)[0]["score"]
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        timings_ms.append(elapsed_ms)

        predicted = score >= threshold
        if predicted and p.expected_plagiarized:
            tp += 1
        elif predicted and not p.expected_plagiarized:
            fp += 1
        elif not predicted and not p.expected_plagiarized:
            tn += 1
        else:
            fn += 1

        details.append(
            {
                "label": p.label,
                "expected": p.expected_plagiarized,
                "predicted": predicted,
                "score": round(score, 4),
                "ms": round(elapsed_ms, 2),
            }
        )

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    accuracy = (tp + tn) / len(pairs) if pairs else 0.0
    return {
        "total": len(pairs),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "accuracy": accuracy,
        "mean_ms": sum(timings_ms) / len(timings_ms) if timings_ms else 0.0,
        "total_ms": sum(timings_ms),
        "details": details,
    }


def main() -> int:
    """CLI entry point for PlagCheck benchmark evaluation."""
    parser = argparse.ArgumentParser(description="PlagCheck precision/recall & runtime benchmark")
    parser.add_argument("--manifest", type=str, default=None, help="CSV with file_a,file_b,label")
    parser.add_argument("--threshold", type=float, default=0.45, help="Flagging threshold")
    parser.add_argument(
        "--algorithm", type=str, default="auto", help="auto|cosine|winnowing|jaccard|ast"
    )
    parser.add_argument("--profile", action="store_true", help="Print top cProfile hotspots")
    args = parser.parse_args()

    pairs = _load_manifest(args.manifest) if args.manifest else _builtin_pairs()
    dataset_name = (
        f"external manifest: {os.path.basename(args.manifest)}"
        if args.manifest
        else "built-in synthetic sanity set (NOT the PAN corpus)"
    )

    profiler = cProfile.Profile() if args.profile else None
    if profiler:
        profiler.enable()
    summary = evaluate(pairs, args.threshold, args.algorithm)
    if profiler:
        profiler.disable()

    print(
        f"Benchmark [{dataset_name}] "
        f"({summary['total']} pairs, threshold={args.threshold:.2f}, algo={args.algorithm})"
    )
    print("-" * 72)
    for row in summary["details"]:
        status = "OK" if row["expected"] == row["predicted"] else "MISS"
        print(
            f"  {row['label']:<18} score={row['score']:.4f} "
            f"expected={str(row['expected']):<5} pred={str(row['predicted']):<5} "
            f"[{status}] ({row['ms']:.1f} ms)"
        )
    print("-" * 72)
    print(
        f"Confusion Matrix: TP={summary['tp']}  FP={summary['fp']}  "
        f"TN={summary['tn']}  FN={summary['fn']}"
    )
    print(
        f"Precision: {summary['precision'] * 100:.1f}%  |  "
        f"Recall: {summary['recall'] * 100:.1f}%  |  "
        f"F1: {summary['f1'] * 100:.1f}%  |  "
        f"Accuracy: {summary['accuracy'] * 100:.1f}%"
    )
    print(f"Runtime: {summary['total_ms']:.1f} ms total ({summary['mean_ms']:.1f} ms/pair)")

    if profiler:
        buf = io.StringIO()
        pstats.Stats(profiler, stream=buf).sort_stats("cumulative").print_stats(12)
        print("\nTop cProfile hotspots:\n" + buf.getvalue())
    return 0


if __name__ == "__main__":
    sys.exit(main())
