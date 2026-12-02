import { expect, test } from '@playwright/test'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const demoDir = path.resolve(__dirname, '../../backend/samples/demo')

test.describe('PlagCheck E2E', () => {
  test('identical text files score 100% with Identical badge and open inspector', async ({ page }) => {
    await page.goto('/')
    await expect(page.getByRole('radiogroup', { name: 'Comparison mode' })).toBeVisible()

    // Switch to Batch and upload two identical demo files
    await page.getByRole('radio', { name: 'Batch' }).click()
    const fileInput = page.locator('input[type="file"]').first()
    await fileInput.setInputFiles([
      path.join(demoDir, '01_identical_original.txt'),
      path.join(demoDir, '01_identical_copy.txt'),
    ])

    await page.getByRole('button', { name: /Run/i }).click()

    await expect(page.getByText('100%').first()).toBeVisible()
    await expect(page.getByText('Identical').first()).toBeVisible()

    // Open comparison inspector and verify highlighted mark
    await page.getByRole('button', { name: /Compare 01_identical/i }).click()
    await expect(page.getByRole('dialog')).toBeVisible()
    await expect(page.locator('mark').first()).toBeVisible()
    await page.getByRole('button', { name: /Close/i }).first().click()
  })

  test('Web Search is disabled in Code mode with clear reason', async ({ page }) => {
    await page.goto('/')
    await page.getByRole('radio', { name: 'Code' }).click()

    const webOption = page.getByRole('radio', { name: 'Web Search' })
    await expect(webOption).toBeDisabled()
    await expect(page.getByText(/only available in Text mode/i)).toBeVisible()
  })

  test('Web Search 100% result renders Very high pill and never Identical', async ({ page }) => {
    // Mock /api/status (key available) and /api/check-web (100% web similarity)
    await page.route('**/api/status', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          status: 'ok',
          service: 'plagcheck',
          version: '4.0.0',
          offline: true,
          storage: 'json',
          web_search_available: true,
          web_search_disabled_reason: null,
          web_max_queries: 20,
        }),
      })
    })
    await page.route('**/api/check-web', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          scan_id: '11111111-1111-4111-8111-111111111111',
          mode: 'web_search',
          algorithm: 'auto',
          threshold: 0.7,
          min_match_words: 8,
          matrix: { names: ['01_identical_original.txt'], scores: [[1.0]] },
          pairs: [],
          similarity_indices: { '01_identical_original.txt': 1.0 },
          source_breakdowns: { '01_identical_original.txt': [] },
          files: [
            {
              name: '01_identical_original.txt',
              index: 0,
              language: 'text',
              size_bytes: 240,
              word_count: 34,
            },
          ],
          document_text: 'Academic plagiarism detection systems evaluate text similarity.',
          web_search: {
            overall_similarity: 1.0,
            queries_used: 1,
            queries_completed: 1,
            candidate_sentences_total: 1,
            sampled_char_ratio: 1.0,
            max_queries: 20,
            partial: false,
            sources: [
              {
                number: 1,
                title: 'Example Reference Paper',
                url: 'https://example.org/paper',
                snippet: 'Academic plagiarism detection systems evaluate text similarity.',
                coverage: 1.0,
                spans: [[0, 63]],
              },
            ],
            passages: [{ id: 0, start: 0, end: 63, source_numbers: [1] }],
          },
          errors: [],
        }),
      })
    })

    await page.goto('/')
    await page.getByRole('radio', { name: 'Web Search' }).click()
    await page.locator('input[type="file"]').first().setInputFiles(path.join(demoDir, '01_identical_original.txt'))
    await page.getByRole('button', { name: /Run/i }).click()

    // Per-scan consent dialog must appear first
    await expect(page.getByText(/Belgenizden parçalar üçüncü taraf bir arama servisine gönderilecek/i)).toBeVisible()
    await page.getByRole('button', { name: /Confirm & Search Web/i }).click()

    // 100% Web Search result must show "Very high", NOT "Identical"
    await expect(page.getByText('100%').first()).toBeVisible()
    await expect(page.locator('.web-summary-inline .risk-pill')).toHaveText('Very high')
    await expect(page.getByText('Example Reference Paper')).toBeVisible()
  })
})
