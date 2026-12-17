"""spans.py — Character-offset span matching for prose and source code.

Reuses the preprocessor's stemmer/stopword set so highlighted spans mirror what
the winnowing/jaccard/cosine models actually compared, while tracking each
surviving token's original character offsets (which the NLP pipeline discards)
so reports and the UI can highlight the raw source text.
"""

import ast
import copy
import io
import re
import tokenize as py_tokenize
from collections import Counter
from tokenize import TokenError

from .language import CODE_LANGUAGES, blank_comments_and_strings
from .models.ast_model import _NormalizerNodeVisitor, extract_c_family_functions
from .models.winnowing import WinnowingModel
from .preprocessor import fold_text

_C_STRUCT_LANGUAGES = frozenset({"java", "c", "cpp"})
_PAIR_WORD_RE = re.compile(r"\w+")
_PROSE_WORD_SPAN_RE = re.compile(
    r"[^\W\d_]+(?:-\r?\n[ \t]*[^\W\d_]+)+|\w+(?:\u00ad\w+)*"
)
_LINEBREAK_JOIN_RE = re.compile(r"-\r?\n[ \t]*")
_PY_KEEP_TYPES = {py_tokenize.NAME, py_tokenize.NUMBER, py_tokenize.STRING}
#: Identifiers/keywords and numeric literals for the non-Python code
#: languages, matched directly against comment/string-blanked source so
#: highlighted spans keep exact character offsets.
_CODE_WORD_RE = re.compile(r"[A-Za-z_]\w*|\d+\.\d+|\d+")
_KGRAM_K = 5
#: Share of the cosine dot product the highlighted terms must account for.
#: Rare shared words contribute almost nothing to the score, so marking every
#: one would paint most of a document for a few percent of the similarity.
_COSINE_MASS = 0.8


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
        word_spans = [(m.group(), m.start(), m.end()) for m in _PROSE_WORD_SPAN_RE.finditer(text)]

    out = []
    for word, start, end in word_spans:
        cleaned = _LINEBREAK_JOIN_RE.sub("", word) if language == "text" else word
        normalized = fold_text(cleaned)
        if not normalized:
            continue
        stemmed = preprocessor.stemmer.stem(normalized)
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

    count_a, count_b = Counter(stems_a), Counter(stems_b)
    weights = {t: count_a[t] * count_b[t] for t in shared}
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

