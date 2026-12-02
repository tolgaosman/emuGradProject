import { useMemo, useRef, useState } from 'react'
import type { CheckResponse } from '../../api/types'
import { formatDuration, formatPercent, pluralize } from '../../lib/format'
import { isFlagged, riskBand } from '../../lib/risk'
import { DocumentPane } from '../inspector/DocumentPane'
import type { TaggedSpan } from '../inspector/DocumentPane'
import { ExportMenu } from './ExportMenu'
import type { ExportKind } from './ExportMenu'
import { ReviewFlag, RiskPill } from './RiskPill'

interface WebSearchResultsProps {
  result: CheckResponse
  threshold: number
  exportBusy: ExportKind | null
  onExport: (kind: ExportKind) => void
  onNewScan: () => void
}

function isSafeHttpUrl(raw: string): boolean {
  try {
    const u = new URL(raw)
    return u.protocol === 'http:' || u.protocol === 'https:'
  } catch {
    return false
  }
}

export function WebSearchResults({
  result,
  threshold,
  exportBusy,
  onExport,
  onNewScan,
}: WebSearchResultsProps) {
  const web = result.web_search
  const fileName = result.files?.[0]?.name ?? result.matrix?.names?.[0] ?? 'document.txt'
  const docText = result.document_text ?? ''
  const [activeSource, setActiveSource] = useState<number | null>(null)
  const [activePassageId, setActivePassageId] = useState<number | null>(null)
  const [syncNonce, setSyncNonce] = useState(0)
  const [foldUnchanged, setFoldUnchanged] = useState(false)
  const sourceRefs = useRef<Record<number, HTMLLIElement | null>>({})

  const sources = useMemo(() => web?.sources ?? [], [web?.sources])
  const passages = useMemo(() => web?.passages ?? [], [web?.passages])
  const overall = web?.overall_similarity ?? 0
  const flagged = isFlagged(overall, threshold)

  const taggedSpans: TaggedSpan[] = useMemo(
    () =>
      passages.map((p) => ({
        id: p.id,
        start: p.start,
        end: p.end,
        label: `[${p.source_numbers.join(', ')}]`,
        sourceNumbers: p.source_numbers,
      })),
    [passages],
  )

  const handleSelectSource = (sourceNumber: number) => {
    setActiveSource(sourceNumber)
    const first = passages.find((p) => p.source_numbers.includes(sourceNumber))
    setActivePassageId(first ? first.id : null)
    setSyncNonce((n) => n + 1)
  }

  const handleSelectPassage = (passageId: number) => {
    setActivePassageId(passageId)
    const passage = passages.find((p) => p.id === passageId)
    if (!passage || passage.source_numbers.length === 0) return
    const primary = passage.source_numbers[0]
    setActiveSource(primary)
    const el = sourceRefs.current[primary]
    if (el) {
      const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches
      el.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'nearest' })
    }
  }

  const activePassageSources = useMemo(() => {
    if (activePassageId === null) return new Set<number>()
    const p = passages.find((item) => item.id === activePassageId)
    return new Set<number>(p?.source_numbers ?? [])
  }, [activePassageId, passages])

  return (
    <div className="results web-results">
      <header className="results-topbar">
        <div className="web-summary-inline">
          <span className="web-score num" data-band={riskBand(overall)}>
            {formatPercent(overall)}
          </span>
          <RiskPill score={overall} identical={false} />
          {flagged && <ReviewFlag />}
          <span className="web-summary-meta">
            Web Search · {pluralize(sources.length, 'matched source')}
            {result.duration_s !== undefined && ` · ${formatDuration(result.duration_s)}`}
          </span>
        </div>

        <div className="results-actions">
          <ExportMenu onExport={onExport} busy={exportBusy} kinds={['pdf']} />
          <button type="button" className="btn btn-ghost btn-sm" onClick={onNewScan}>
            Clear scan
          </button>
        </div>
      </header>

      {web && (
        <div className="notice web-sample-notice" role="status">
          <span>
            Searched{' '}
            <strong className="num">
              {web.queries_completed ?? web.queries_used}
              {web.partial ? `/${web.queries_used}` : ''}
            </strong>{' '}
            of <strong className="num">{web.candidate_sentences_total}</strong> distinctive sentences. This percentage
            reflects only sources found via the sampled queries — actual web similarity may be higher.
          </span>
        </div>
      )}

      {web?.partial && (
        <div className="notice notice-danger" role="alert">
          <span>
            <strong>Partial results:</strong> Search stopped early after{' '}
            <span className="num">
              {web.queries_completed ?? 0}/{web.queries_used}
            </span>{' '}
            queries{web.partial_message ? ` (${web.partial_message})` : ''}. Showing matches collected before
            interruption.
          </span>
        </div>
      )}

      {sources.length === 0 ? (
        <section className="card empty-result">
          <h3>No matching web sources found</h3>
          <p>
            None of the queried passages from <strong>{fileName}</strong> matched indexed web content at the current
            minimum match length ({result.min_match_words} words).
          </p>
        </section>
      ) : (
        <div className="web-split">
          <section className="card web-sources-card" aria-labelledby="web-sources-title">
            <header className="card-head">
              <h2 id="web-sources-title" className="card-title">
                Matched sources ({sources.length})
              </h2>
            </header>
            <ol className="web-sources-list">
              {sources.map((src) => {
                const isSelected = activeSource === src.number || activePassageSources.has(src.number)
                const safeHref = isSafeHttpUrl(src.url) ? src.url : null
                return (
                  <li
                    key={src.number}
                    ref={(el) => {
                      sourceRefs.current[src.number] = el
                    }}
                    className="web-source-item"
                    data-active={isSelected || undefined}
                  >
                    <button
                      type="button"
                      className="web-source-btn"
                      onClick={() => handleSelectSource(src.number)}
                      aria-pressed={isSelected}
                    >
                      <span className="web-source-num num" aria-label={`Source ${src.number}`}>
                        [{src.number}]
                      </span>
                      <span className="web-source-body">
                        <span className="web-source-title">{src.title}</span>
                        <span className="web-source-url truncate" title={src.url}>
                          {src.url}
                        </span>
                      </span>
                      <span className="web-source-pct num" data-band={riskBand(src.coverage)}>
                        {formatPercent(src.coverage)}
                      </span>
                    </button>
                    {safeHref && (
                      <a
                        href={safeHref}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="web-source-ext"
                        aria-label={`Open source ${src.number} in new tab`}
                        title="Open source URL"
                      >
                        ↗
                      </a>
                    )}
                  </li>
                )
              })}
            </ol>
          </section>

          <div className="web-doc-wrap">
            <div className="web-doc-toolbar">
              <span className="web-doc-hint">
                Click any <code>[1]</code> / <code>[1, 2]</code> passage to highlight its source(s).
              </span>
              <button
                type="button"
                className="btn btn-ghost btn-xs"
                aria-pressed={foldUnchanged}
                onClick={() => setFoldUnchanged((v) => !v)}
              >
                {foldUnchanged ? 'Unfold all' : 'Fold unchanged'}
              </button>
            </div>
            <DocumentPane
              label="Uploaded document"
              name={fileName}
              text={docText}
              spans={taggedSpans}
              activeMatchId={activePassageId}
              activeSourceNumber={activeSource}
              syncNonce={syncNonce}
              foldUnchanged={foldUnchanged}
              wrap
              onSelectMatch={handleSelectPassage}
            />
          </div>
        </div>
      )}
    </div>
  )
}

