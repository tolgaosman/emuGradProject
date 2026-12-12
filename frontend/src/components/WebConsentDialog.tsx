import { motion } from 'motion/react'
import { useRef } from 'react'
import { useFocusTrap } from '../hooks/useFocusTrap'
import { EASE_OUT, spring } from '../lib/motion'
import { AlertIcon, CloseIcon } from './icons'

interface WebConsentDialogProps {
  fileNames: readonly string[]
  maxQueries: number
  onConfirm: () => void
  onCancel: () => void
}

/** Explicit per-scan confirmation before sending document excerpts to Tavily. */
export function WebConsentDialog({ fileNames, maxQueries, onConfirm, onCancel }: WebConsentDialogProps) {
  const dialogRef = useRef<HTMLDivElement>(null)
  useFocusTrap(dialogRef, true, onCancel)

  return (
    <div className="dialog-layer">
      <motion.div
        className="overlay"
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        transition={{ duration: 0.18, ease: EASE_OUT }}
        onClick={onCancel}
      />
      <motion.div
        ref={dialogRef}
        className="consent-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="web-consent-title"
        tabIndex={-1}
        initial={{ opacity: 0, y: 10, scale: 0.98 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        exit={{ opacity: 0, y: 6, scale: 0.98, transition: { duration: 0.14 } }}
        transition={spring.snappy}
      >
        <header className="consent-head">
          <div className="consent-title-row">
            <span className="consent-icon" aria-hidden="true">
              <AlertIcon size={18} />
            </span>
            <h2 id="web-consent-title" className="consent-title">
              Web Search Confirmation
            </h2>
          </div>
          <button type="button" className="icon-btn" aria-label="Cancel web search" onClick={onCancel}>
            <CloseIcon />
          </button>
        </header>

        <div className="consent-body">
          <p className="consent-warning">
            Belgenizden parçalar üçüncü taraf bir arama servisine gönderilecek.
          </p>
          <p className="consent-detail">
            Up to <strong className="num">{maxQueries}</strong> distinctive sentences extracted from{' '}
            {fileNames.length === 1 ? (
              <strong className="truncate">{fileNames[0]}</strong>
            ) : (
              <>
                each of <strong className="num">{fileNames.length}</strong> documents
              </>
            )}{' '}
            will be queried via Tavily Search API. Your full file is
            never uploaded to external servers, and offline modes (One vs many, Batch) remain completely local.
          </p>
        </div>

        <footer className="consent-actions">
          <button type="button" className="btn btn-secondary" onClick={onCancel}>
            Cancel
          </button>
          <button type="button" className="btn btn-primary" onClick={onConfirm}>
            Confirm &amp; Search Web
          </button>
        </footer>
      </motion.div>
    </div>
  )
}

