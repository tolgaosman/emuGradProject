/** Similarity bands from the project report (Table 57). They describe how
 * much of a document is matched; whether a pair is *flagged for review* is
 * a separate question, answered by the user's threshold. */
export type RiskBand = 'veryhigh' | 'high' | 'moderate' | 'low'

const BANDS: readonly { band: RiskBand; min: number; label: string }[] = [
  { band: 'veryhigh', min: 0.9, label: 'Very high' },
  { band: 'high', min: 0.7, label: 'High' },
  { band: 'moderate', min: 0.5, label: 'Moderate' },
  { band: 'low', min: 0, label: 'Low' },
]

/** Legacy fallback cutoff used ONLY for older persisted records that predate
 * the backend's explicit `identical` boolean flag. */
export const IDENTICAL_SCORE = 0.995

/** Trust the backend's explicit `identical` flag whenever present (so a 99.6%
 * non-identical match with `identical: false` is never mislabeled Identical);
 * fall back to `IDENTICAL_SCORE` only for legacy records lacking the flag. */
export function isIdentical(score: number, identical?: boolean): boolean {
  if (identical !== undefined) return identical
  return score >= IDENTICAL_SCORE
}

export function riskBand(score: number): RiskBand {
  return (BANDS.find((b) => score >= b.min) ?? BANDS[BANDS.length - 1]).band
}

export function riskLabel(band: RiskBand): string {
  return BANDS.find((b) => b.band === band)?.label ?? ''
}

export const isFlagged = (score: number, threshold: number) => score >= threshold
