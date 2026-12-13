# Grounded analysis of notes and linked text

The capture worker can match a permitted text revision against the confirmed project snapshots in the same workspace. It stores a hypothesis only after checking its quoted fragments against the source text. The result appears in the existing idea and inbox API. A source revocation or publication deletion removes the quotation fragments together with the proposal content.

The worker's ordinary local preparation remains available with no provider configured. To enable the OpenAI Responses provider, apply the current database migrations, rerun `python tools/grant_db_runtime.py`, and set the following only in the worker environment.

| Variable | Value |
|---|---|
| `SECOND_BRAIN_ANALYSIS_PROVIDER` | `openai` |
| `OPENAI_API_KEY` | API key supplied through the worker's local environment |
| `SECOND_BRAIN_OPENAI_MODEL` | Model available to that API project with Structured Outputs |
| `SECOND_BRAIN_HOSTED_ANALYSIS_SOURCES` | Comma-separated Second Brain source UUIDs approved for hosted processing |
| `SECOND_BRAIN_HOSTED_OCR_SOURCES` | Optional subset of hosted source UUIDs approved for sending recognized screenshot text |
| `SECOND_BRAIN_HOSTED_TELEGRAM_PDF_SOURCES` | Optional subset of hosted source UUIDs approved for sending extracted native Telegram PDF text |
| `SECOND_BRAIN_HOSTED_PDF_OCR_SOURCES` | Optional subset of hosted source UUIDs approved for sending recognized PDF scan text |
| `SECOND_BRAIN_ANALYSIS_DAILY_TOKEN_LIMIT` | Positive daily token allocation per workspace in UTC |
| `SECOND_BRAIN_DOCUMENT_HOSTS` | Optional comma-separated exact hostnames of sites approved for anonymous retrieval and hosted analysis |

Enabling the provider authorizes transmission of approved source text and the current confirmed project names, questions, goals and constraints. The worker also requires a current analyze grant. It keeps the origin URL local and masks links and detected credentials in the submitted text. The API request uses `store=false` and supplies no tools. [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create) · [Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs)

The worker checks the lease, grant, retention, and project snapshots again after it builds the exact request. It holds the source and journal guards through response headers and releases them before reading the response body. A request blocked before submission returns its full token reservation.

The local allocation reserves twenty percent for manually selected captures from manual sources. The worker reserves an estimate before each request and reconciles it with reported usage when available. It retains the reservation if the outcome is unknown. This allocation tracks tokens locally. API billing follows the provider's [pricing](https://openai.com/api/pricing/).

Run `uv run --frozen python -m second_brain.worker` to process the queue or add `--once` to process one available job. Previously completed preparation jobs do not replay automatically after enabling analysis.

## Linked text

Leave the document host list empty to analyze captured text alone. Populate it with hosts serving content whose public retrieval and processing you have approved. The worker considers up to two explicit links in a permitted note. Links and redirects use HTTPS on port 443, match an approved hostname exactly, and carry no query, credentials or cookies. It checks all resolved addresses and connects directly to a checked public address with TLS verification for the approved hostname. Every redirect repeats the checks. The worker uses at most two redirects per document and an eight-second total network deadline. [HTTPX connection extensions](https://www.python-httpx.org/advanced/extensions/)

The worker accepts uncompressed UTF-8 HTML, plain text and Markdown, up to 128 KiB per response and 16,000 extracted characters. If the note alone exceeds the available daily budget, the worker skips retrieval. If the full request exceeds capacity after retrieval, it falls back to the note when the note fits. Link URLs remain local and the same model input masking applies to extracted text.

The fetcher checks authorization before each network hop and body read. For a PDF response it also checks the media lifetime after identifying the response type and before reading its body.

During initial analysis, the worker saves the extracted text only when a published proposal cites that document. Each citation's offsets identify positions in the note or, when `document_ordinal` is set, in the snapshot returned by `GET /ideas/{idea_id}/documents/{ordinal}?version={version}`. The owner must have access to the proposal. Each snapshot includes its final URL, retrieval time and SHA-256 digest of the stored UTF-8 text. Revoking or deleting the underlying capture also deletes its snapshots. A schema downgrade is blocked while document evidence exists.

### Linked PDFs

Set `SECOND_BRAIN_LINKED_PDF=1` in the analysis worker to allow text extraction from `application/pdf` responses on the configured public hosts. Apply the current migrations and rerun `python tools/grant_db_runtime.py`. Enable the same flag in the API and scheduled worker if you use those processes to recheck PDFs.

The fetcher accepts up to 4 MiB and 40 pages. The local pypdf process extracts the text layer under a 256 MiB memory limit and a three-second parse deadline. A snapshot holds up to 16,000 normalized characters. Encrypted files and files that exceed a limit are unavailable for linked analysis. Files with no usable text layer require the scanned-page option below. The initial fetch and rechecks use the same policy and URL checks. [pypdf text extraction](https://pypdf.readthedocs.io/en/6.21.4/user/extract-text.html)

The document endpoint returns `pdf_pages` with one-based page numbers and offsets into the normalized snapshot. Quoted fragments stay within their page. Rechecks compare extracted text, page spans and the final address. The stored SHA-256 covers the normalized text. The model can receive masked text with its fragment numbers. PDF bytes, page geometry and annotations stay outside the request.

### Native Telegram PDFs

Configure [local extraction in the Telegram reader](telegram.md#text-pdfs-attached-to-telegram-posts) first. Approve the same source UUID for hosted processing in `SECOND_BRAIN_HOSTED_TELEGRAM_PDF_SOURCES` and `SECOND_BRAIN_HOSTED_ANALYSIS_SOURCES` in the analysis worker. Each job supplies the extracted text of one authorized PDF and the permitted caption. A proposal published by this job needs an exact PDF citation. Its historical document view includes the page spans and `telegram_message_id` for the post that held the file.

The model request carries masked text with fragment numbers. The owner can open the original Telegram message from the document citation. Native attachments are updated by a new Telegram revision. HTTP rechecks apply only to linked documents.

### Scanned PDF pages

Set `SECOND_BRAIN_OCR_EXECUTABLE` to an absolute path to Tesseract 5 with English and Russian models. For linked PDFs, put the approved source IDs in `SECOND_BRAIN_LINKED_PDF_OCR_SOURCES` in each process that fetches them. Hosts and PDF extraction still require their existing settings. For native Telegram files, configure [the reader's own scan allowlist](telegram.md#text-pdfs-attached-to-telegram-posts).

The local pipeline extracts the native text layer first. For up to four pages with an empty text layer, an isolated PDFium process renders each page to a greyscale image of at most 4 million pixels. The render and recognition commands have a joint 25-second budget. The eight-second network budget stays shared across the links in a capture. If OCR cannot finish inside these limits, the PDF is unavailable for that attempt. Scans are recognized in memory. [PDFium renderer](https://pypdfium2.readthedocs.io/en/stable/python_api.html) · [Tesseract TSV](https://tesseract-ocr.github.io/tessdoc/Command-Line-Usage.html#tsv-output)

The owner document endpoint includes `pdf_ocr_pages` for pages with recognized lines. Each entry has the original page number, raster dimensions, engine version and line offsets, confidence and pixel boxes. Boxes are relative to the rendered page, measured from the top left. The saved text SHA-256 covers the normalized text and rechecks also compare OCR metadata. Previous citations keep their original snapshots.

Approve scanned text for hosted processing through `SECOND_BRAIN_HOSTED_PDF_OCR_SOURCES` in addition to the existing hosted source allowlists. The worker masks the whole snapshot and passes only OCR lines at or above 75 confidence. The limit applies to saved snapshots as well. Page images, geometry and confidence stay local. The owner API can show lines whose confidence needs review.

### Recheck linked citations

Set `SECOND_BRAIN_DOCUMENT_HOSTS` in the API process to enable on-demand rechecks. Call `POST /ideas/{idea_id}/recheck-documents?version={version}` with an owner session and CSRF header. Use the latest proposal version, including when its citations have already become stale. The API rechecks up to two URLs from that edition's stored citations. The response reports `unchanged`, `changed` or `unavailable` per citation ordinal.

A confirmed change to the extracted text or final URL saves an updated observation for that source revision and queues another analysis. Inbox and new decisions stop using dependent proposals immediately. A timeout, failed response or denied redirect leaves the last verified state in force. Original citations and prior decision receipts retain their historical text subject to the source grant. Returning to the original page text or URL after a change still requires a new proposal edition.

The worker also needs a provider, its existing source allowlist, and the requested and final hosts of pending changes enabled. It uses the saved observation, which avoids a second fetch after a successful recheck. A replacement from this recheck requires at least one exact quotation from an updated document cited in the previous edition. With no qualifying quotation, the previous proposal stays stale unless it receives independent new evidence, such as a new screenshot citation. Revoking or deleting the underlying capture removes the saved observations and associated jobs.

### Scheduled linked checks

Apply the current migrations and rerun `python tools/grant_db_runtime.py`. In a dedicated worker process, set `SECOND_BRAIN_DOCUMENT_HOSTS` and `SECOND_BRAIN_LINKED_RECHECK_SOURCES` to the approved exact hostnames and source UUIDs. Set `SECOND_BRAIN_LINKED_RECHECK_INTERVAL_MINUTES` to change the default 1,440-minute interval. Supported values range from 15 to 10,080 minutes. Start `uv run --frozen python -m second_brain.worker --recheck-linked`. Add `--once` to claim at most one due URL for a local check.

The worker checks up to one due cited URL per cycle, with 15 seconds between cycles. It discovers citations from the latest proposal editions for active, confirmed projects, including citations saved before scheduling was enabled. Each first check becomes due one interval after the original fetch. PostgreSQL records the next check and the last outcome per URL and source revision. An unavailable page retries at the shorter of the configured interval and 30 minutes. Checks respect the current analysis grant and Telegram pause, and scheduling state is deleted with the source evidence.

This process can perform local checks with no provider key. Confirmed changes queue work for the ordinary analysis worker when that worker is enabled for the source. Automated reanalysis draws from the background token budget even when the owner originally selected the capture.

## Local screenshot OCR

Install Tesseract 5 and its English and Russian models, then set `SECOND_BRAIN_OCR_EXECUTABLE` to the absolute path of the executable for the API process. Apply database migrations and rerun `python tools/grant_db_runtime.py`. An unset path leaves OCR uploads disabled. The API reads saved OCR editions under the current capture grant. [Tesseract installation](https://tesseract-ocr.github.io/tessdoc/Installation.html)

| API operation | Use |
|---|---|
| `POST /captures/{capture_id}/ocr` | Send raw PNG or JPEG with the corresponding `Content-Type`, an owner session and CSRF header. The capture must be a current analysis-enabled edition. |
| `GET /captures/{capture_id}/ocr` | Read the latest text edition of each screenshot on that capture. |
| `GET /captures/{capture_id}/ocr/{image_digest}?version=1` | Read one exact historical edition. Omit the query to read the latest one. |
| `PATCH /captures/{capture_id}/ocr/{image_digest}` | Submit an owner correction with `expected_version` and a `lines` object mapping one-based line numbers to verified text. Retrying the same correction immediately returns its edition. |

OCR uses up to 5 MiB and 12 million pixels per image, with up to ten images per capture edition. Output coordinates are measured from the top left of the orientation-corrected image. The API retains the image hash, dimensions and recognized lines. Image bytes stay in process memory during decoding and recognition. The result uses the lowest word confidence on each line to mark review candidates. The confidence is an engine score. An owner correction preserves the line box and creates a new edition with the line marked as verified. Revocation or deletion of the capture purges all these editions. [TSV word coordinates and confidence](https://tesseract-ocr.github.io/tessdoc/Command-Line-Usage.html#tsv-output)

Creating or correcting an OCR edition queues screenshot analysis. The worker claims it only for sources explicitly enabled in both hosted allowlists. It masks links and detected credentials across each screenshot before removing low-confidence lines. The provider receives eligible text with fragment numbers. Image bytes, hashes, coordinates and confidence scores stay local. The existing note and document paths can provide related context. Screenshot analysis publishes a proposal when at least one exact quotation points to an eligible screenshot line.

A citation identifies the capture, image hash, OCR version, line number and Unicode offsets within the line. The idea API returns the original box and confidence for the cited version. A newer OCR edition hides dependent proposals from Inbox and blocks new decisions on them while the worker rechecks the evidence. Historical views and previously saved decision receipts keep their original citations while the capture grant permits access. If a correction arrives during analysis, its new generation replaces the old job lease. Any completed provider call still counts toward the token budget.

The [dedicated Telegram reader](telegram.md#local-ocr-for-telegram-photos) can also produce OCR editions for approved native photos, including photos in verified albums.

## Reconsidering a refusal

The worker checks the latest refusal for the same source, document and project during local publication. The owner reason and return condition stay outside the provider request. A refusal based on a confirmed project constraint stays in effect while that constraint remains in the current confirmed passport. Changing its position in the list does not remove it.

Automatic reconsideration requires an exact quotation covering a standalone matching assertion observed after the refusal. Earlier editions of the document and earlier retained linked documents and screenshots are checked for the same assertion. A quotation inside a larger passage needs manual review because surrounding text can qualify or contradict it. When evidence falls short, the worker stores a reference edition with its citations and an existing insufficient-evidence status. If the newest history is unavailable under the current grant, the new edition stays a reference without exposing the old reason or using an earlier refusal. Previous decisions and their action keys retain their original meaning. The idea API exposes the revisit state, the authorized prior receipt when available and the one-based ordinal of a matching citation.

Tests use synthetic documents, screenshots and provider fixtures. Set `SECOND_BRAIN_TEST_TESSERACT` to enable the bilingual native smoke tests.
