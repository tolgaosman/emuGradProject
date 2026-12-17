import type { WebPassage } from '../api/types'

const WORD_CHAR = /[\p{L}\p{N}\p{M}_]/u
const ASTRAL = /[\uD800-\uDBFF][\uDC00-\uDFFF]/

/** Offsets from the server count Unicode code points (Python), while JS
 * strings index UTF-16 units. They only differ when the text holds characters
 * outside the BMP (emoji, some CJK), which would otherwise shift every
 * highlight after the first one. */
export function codePointToUtf16(text: string): (offset: number) => number {
  if (!ASTRAL.test(text)) return (offset) => offset
  const starts: number[] = []
  for (let unit = 0; unit < text.length; unit += 1) {
    starts.push(unit)
    const code = text.charCodeAt(unit)
    if (code >= 0xd800 && code <= 0xdbff && unit + 1 < text.length) unit += 1
  }
  starts.push(text.length)
  return (offset) => starts[Math.min(Math.max(offset, 0), starts.length - 1)]
}

function sameSources(a: readonly number[], b: readonly number[]): boolean {
  return a.length === b.length && a.every((val, i) => val === b[i])
}

/** Fuse passages that share the same source attribution and have no words between them.
 *
 * Passages with different `source_numbers` (e.g. `[1]` vs `[1, 2]`) stay separate
 * so per-sentence source attribution is preserved instead of smearing every minor
 * source across an entire paragraph. Mirrors `merge_adjacent_passages` in
 * `backend/src/web_search.py`. */
export function mergeAdjacentPassages(text: string, passages: readonly WebPassage[]): WebPassage[] {
  const codePoints = ASTRAL.test(text) ? Array.from(text) : null
  const between = (from: number, to: number) =>
    codePoints ? codePoints.slice(from, to).join('') : text.slice(from, to)

  const merged: WebPassage[] = []
  const ordered = [...passages].sort((a, b) => a.start - b.start || a.end - b.end)
  for (const passage of ordered) {
    const numbers = [...new Set(passage.source_numbers)].sort((a, b) => a - b)
    const last = merged[merged.length - 1]
    if (last && sameSources(last.source_numbers, numbers) && !WORD_CHAR.test(between(last.end, passage.start))) {
      last.end = Math.max(last.end, passage.end)
    } else {
      merged.push({ ...passage, source_numbers: numbers })
    }
  }
  return merged
}
