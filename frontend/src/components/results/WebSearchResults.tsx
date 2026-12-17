import { useEffect, useMemo, useRef, useState } from 'react'
import { downloadFile, exportUrls } from '../../api/client'
import type { CheckResponse, WebDocument } from '../../api/types'
import { useToast } from '../../hooks/useToast'
import { formatDuration, formatPercent, pluralize, stem } from '../../lib/format'
import { mergeAdjacentPassages } from '../../lib/passages'
import { isFlagged, riskBand } from '../../lib/risk'
import { RefreshIcon } from '../icons'
import { DocumentPane } from '../inspector/DocumentPane'
import type { TaggedSpan } from '../inspector/DocumentPane'
import { ExportMenu } from './ExportMenu'
import type { CustomExportItem, ExportKind } from './ExportMenu'
import { ReviewFlag, RiskPill } from './RiskPill'

interface WebSearchResultsProps {
  result: CheckResponse
  threshold: number
  settingsChanged: boolean
  exportBusy: ExportKind | null
  onExport: (kind: ExportKind) => void
  onRerun: () => void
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

function documentsOf(result: CheckResponse): WebDocument[] {
  if (result.web_documents && result.web_documents.length > 0) return result.web_documents
  if (!result.web_search) return []
  return [
    {
      name: result.files?.[0]?.name ?? result.matrix?.names?.[0] ?? 'document.txt',
      document_text: result.document_text ?? '',
      web_search: result.web_search,
    },
  ]
}

export function WebSearchResults({
  result,
  threshold,
  settingsChanged,
  exportBusy,
  onExport,
  onRerun,
  onNewScan,
}: WebSearchResultsProps) {
  const documents = useMemo(() => documentsOf(result), [result])
  const [activeName, setActiveName] = useState<string | null>(null)
  const multi = documents.length > 1
  const active = multi ? documents.find((d) => d.name === activeName) : documents[0]
  // With a document open, the header describes that document; otherwise the highest one.
  const overall = multi && active
    ? active.web_search.overall_similarity
    : Math.max(0, ...documents.map((d) => d.web_search.overall_similarity))
  const sourceTotal = multi && active
    ? active.web_search.sources.length
    : documents.reduce((sum, d) => sum + d.web_search.sources.length, 0)
  const flagged = isFlagged(overall, threshold)
  const toast = useToast()
  const [documentBusy, setDocumentBusy] = useState(false)

  const exportSingleDocPdf = () => {
    if (!active) return
    setDocumentBusy(true)
    downloadFile(exportUrls.pdf(result.scan_id, active.name), `Web Similarity Report - ${stem(active.name)}.pdf`)
      .catch((err: unknown) => toast.show(err instanceof Error ? err.message : 'PDF export failed.', 'error'))
      .finally(() => setDocumentBusy(false))
  }

  const customPdfItems: readonly CustomExportItem[] | undefined =
    multi && active
      ? [
          {
            id: 'pdf-doc',
            label: 'This document',
            detail: `PDF · ${active.name}`,
            busy: documentBusy,
            onSelect: exportSingleDocPdf,
          },
          {
            id: 'pdf-all',
            label: 'All documents',
            detail: `PDF · ${pluralize(documents.length, 'document')} combined`,
            busy: exportBusy === 'pdf',
            onSelect: () => onExport('pdf'),
          },
        ]
      : undefined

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
            Web Search
            {multi && !active && ` · ${pluralize(documents.length, 'document')} (highest shown)`} ·{' '}
            {pluralize(sourceTotal, 'matched source')}
            {result.duration_s !== undefined && ` · ${formatDuration(result.duration_s)}`}
          </span>
        </div>

        <div className="results-actions">
          {settingsChanged && (
            <button type="button" className="btn btn-secondary btn-sm" onClick={onRerun}>
              <RefreshIcon size={14} />
              Re-run
            </button>
          )}
          <ExportMenu
            onExport={onExport}
            busy={documentBusy ? 'pdf' : exportBusy}
            kinds={['pdf']}
            customItems={customPdfItems}
          />
          <button type="button" className="btn btn-ghost btn-sm" onClick={onNewScan}>
            Clear scan
          </button>
        </div>
      </header>

      {result.errors && result.errors.length > 0 && (
        <div className="notice notice-danger" role="alert">
          <span>
            <strong>Not searched:</strong> {result.errors.map((e) => e.file).join(', ')} — the search stopped early
            ({result.errors[0].error}).
          </span>
        </div>
      )}

      {multi && !active && <WebOverview documents={documents} threshold={threshold} onOpen={setActiveName} />}

      {multi && active && (
        <div className="web-doc-back">
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => setActiveName(null)}>
            ← All documents
          </button>
          <span className="web-doc-back-name truncate" title={active.name}>
            {active.name}
          </span>
        </div>
      )}

      {active && (
        <WebDocumentResult
          key={active.name}
          doc={active}
          minMatchWords={result.min_match_words}
        />
      )}
    </div>
  )
}

function WebOverview({
  documents,
  threshold,
  onOpen,
}: {
  documents: WebDocument[]
  threshold: number
  onOpen: (name: string) => void
}) {
  return (
    <section className="card" aria-labelledby="web-overview-title">
      <header className="card-head">
        <h2 id="web-overview-title" className="card-title">
          Searched documents ({documents.length})
        </h2>
        <span className="web-overview-hint">Select a document to inspect its matched sources.</span>
      </header>
      <ul className="web-overview-list">
        {documents.map((doc) => {
          const score = doc.web_search.overall_similarity
          const count = doc.web_search.sources.length
          return (
            <li key={doc.name}>
              <button type="button" className="web-overview-row" onClick={() => onOpen(doc.name)}>
                <span className="web-overview-name truncate" title={doc.name}>
                  {doc.name}
                </span>
                <span className="web-overview-meta">{pluralize(count, 'matched source')}</span>
                <span className="web-overview-score num" data-band={riskBand(score)}>
                  {formatPercent(score)}
                </span>
                <RiskPill score={score} identical={false} />
                <span className="web-overview-flag">{isFlagged(score, threshold) && <ReviewFlag compact />}</span>
              </button>
            </li>
          )
        })}
      </ul>
    </section>
  )
}

function WebDocumentResult({ doc, minMatchWords }: { doc: WebDocument; minMatchWords?: number }) {
  const web = doc.web_search
  const fileName = doc.name
  const docText = doc.document_text
  const [activeSource, setActiveSource] = useState<number | null>(null)
  const [activePassageId, setActivePassageId] = useState<number | null>(null)
  const [syncNonce, setSyncNonce] = useState(0)
  const [foldUnchanged, setFoldUnchanged] = useState(false)
  const sourceRefs = useRef<Record<number, HTMLLIElement | null>>({})

  const sources = useMemo(() => web.sources ?? [], [web.sources])
  const passages = useMemo(() => mergeAdjacentPassages(docText, web.passages ?? []), [docText, web.passages])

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

  const clearSelection = () => {
    setActiveSource(null)
    setActivePassageId(null)
  }

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') clearSelection()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const handleSelectSource = (sourceNumber: number) => {
    const matching = passages.filter((p) => p.source_numbers.includes(sourceNumber))
    if (activeSource === sourceNumber) {
      if (matching.length <= 1) {
        clearSelection()
        return
      }
      const currentIdx = matching.findIndex((p) => p.id === activePassageId)
      if (currentIdx === -1 || currentIdx === matching.length - 1) {
        clearSelection()
        return
      }
      setActivePassageId(matching[currentIdx + 1].id)
      setSyncNonce((n) => n + 1)
      return
    }
    setActiveSource(sourceNumber)
    setActivePassageId(matching[0] ? matching[0].id : null)
    setSyncNonce((n) => n + 1)
  }

  const handleSelectPassage = (passageId: number) => {
    if (activePassageId === passageId) {
      clearSelection()
      return
    }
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

  const followupUsed = web.followup_queries_used ?? 0
  const followupCompleted = web.followup_queries_completed ?? 0

  const activePassageSources = useMemo(() => {
    if (activePassageId === null) return new Set<number>()
    const p = passages.find((item) => item.id === activePassageId)
    return new Set<number>(p?.source_numbers ?? [])
  }, [activePassageId, passages])

  return (
    <>
    <div className="notice web-sample-notice" role="status">
      <span>
        Searched{' '}
        <strong className="num">
          {web.queries_completed ?? web.queries_used}
          {web.partial ? `/${web.queries_used}` : ''}
        </strong>{' '}
        of <strong className="num">{web.candidate_sentences_total}</strong> distinctive sentences
        {followupCompleted > 0 && (
          <>
            {' '}plus <strong className="num">{followupCompleted}</strong> follow-up{' '}
            {followupCompleted === 1 ? 'search' : 'searches'} for passages with no match yet
          </>
        )}
        . This percentage reflects only sources found via the sampled queries — actual web similarity may be
        higher.
      </span>
    </div>

    {web.partial && (
      <div className="notice notice-danger" role="alert">
        <span>
          <strong>Partial results:</strong> Search stopped early after{' '}
          <span className="num">
            {(web.queries_completed ?? 0) + followupCompleted}/{web.queries_used + followupUsed}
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
          minimum match length ({minMatchWords} words).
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
                    onClick={() => {
                      // Selecting a source also opens it; further clicks only step through its passages.
                      if (safeHref && activeSource !== src.number) {
                        window.open(safeHref, '_blank', 'noopener,noreferrer')
                      }
                      handleSelectSource(src.number)
                    }}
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
    </>
  )
}
