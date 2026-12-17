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

/** Fuse passages separated only by punctuation or whitespace into one block.
 *
 * Sources rarely cover exactly the same range, so a single paragraph splits
 * into dozens of passages that each carry their own `[1, 2, 5]` tag. Joining
 * neighbours with no word between them keeps the document readable; the
 * merged block lists every source of the pieces it absorbed. Mirrors
 * `merge_adjacent_passages` in `backend/src/web_search.py`. */
export function mergeAdjacentPassages(text: string, passages: readonly WebPassage[]): WebPassage[] {
  const codePoints = ASTRAL.test(text) ? Array.from(text) : null
  const between = (from: number, to: number) =>
    codePoints ? codePoints.slice(from, to).join('') : text.slice(from, to)

  const merged: WebPassage[] = []
  const ordered = [...passages].sort((a, b) => a.start - b.start || a.end - b.end)
  for (const passage of ordered) {
    const last = merged[merged.length - 1]
    if (last && !WORD_CHAR.test(between(last.end, passage.start))) {
      last.end = Math.max(last.end, passage.end)
      last.source_numbers = [...new Set([...last.source_numbers, ...passage.source_numbers])].sort(
        (a, b) => a - b,
      )
    } else {
      merged.push({ ...passage, source_numbers: [...passage.source_numbers].sort((a, b) => a - b) })
    }
  }
  return merged
}
