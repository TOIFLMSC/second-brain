# Local Telegram reader

The optional reader handles coverage for registered public channels and supergroups. Run one reader on the same host as the owner API and PostgreSQL. The Telegram account must already belong to each source. The reader does not join sources or import history before the registration position.

1. Apply the latest migration and rerun `python tools/grant_db_runtime.py`. Initialize the [independent revocation journal](restore.md).
2. Create two keys in an owner-only directory outside the checkout. Run `uv run --frozen python -m second_brain.restore create-key <absolute-file-path>` separately for the bridge key and the session key. Restrict access to this directory using the operating system.
3. Configure both processes with the same restricted runtime database and journal settings. Set `SECOND_BRAIN_TELEGRAM_BRIDGE_PORT` to an available loopback port and `SECOND_BRAIN_TELEGRAM_BRIDGE_KEY_FILE` to the absolute path of the bridge key. The owner API only requires these two Telegram settings.
4. In the reader's environment, set `SECOND_BRAIN_TELEGRAM_API_ID` and `SECOND_BRAIN_TELEGRAM_API_HASH` from [Telegram's application setup](https://core.telegram.org/api/obtaining_api_id). Set `SECOND_BRAIN_TELEGRAM_SESSION_FILE` to a new absolute file path outside the checkout and `SECOND_BRAIN_TELEGRAM_SESSION_KEY_FILE` to the session key path.
5. Run `uv run --frozen python -m second_brain.telegram.service` in the reader's environment. Start the owner API with its bridge settings, then open the Telegram catalog in Web. Select **Подключить Telegram по QR**, scan from **Настройки → Устройства → Подключить устройство**, and enter the two-step verification password in the local Web page if prompted. Wait for **Открыть каталог**. The reader opens the sealed file automatically after closing the temporary login connection.
6. To connect from an interactive terminal, run `uv run --frozen python -m second_brain.telegram.session_file login`. Enter the phone, login code and any two-step verification password locally. Keep the sealed session and its encryption key private. Both login methods publish the encrypted file without replacing an existing session. If the reader reports a saved session that requires restart, restart the reader and retry the catalog.

In Web, open **Источники → Добавить источник → Telegram**. Choose channels or open a forum to choose its topics, then review and save the complete selection. Use **Ввести адрес** to enter a public username manually. If an add operation loses its response, **Проверить результат** reads its receipt. A retry in the same browser tab and owner session uses the saved selection and request ID, including after a page reload.

The owner API can register a catalog selection as one operation. Use `POST /sources/catalog/registrations` with the owner session and CSRF header. Supply a `request_id` and the selected peer IDs, peer kinds, usernames and topic IDs under `sources`. Use a null username and an exact topic ID for a private forum. Each new registration starts in `deny`. Existing registrations keep their settings. A whole-forum registration conflicts with individual registrations of its topics. A recorded revocation of the whole scope also bars registration of its topics.

If the response is lost, check `GET /sources/catalog/registrations/{request_id}`. When the result is still uncertain, retry the same selection with the same request ID. The receipt returns the original IDs and the source views still available to the owner. A private topic remains outside intake and daily reviews until its separate processing grant is supported.

Reference grants store links without post text. New sources and changed scopes start denied. Use an analysis grant only where the relevant users' permission and the [Telegram API terms](https://core.telegram.org/api/terms) permit the proposed use. Telegram returns top-message objects alongside forum topic metadata. The reader extracts topic IDs and titles and discards those message objects.

Set `SECOND_BRAIN_TELEGRAM_PASSIVE=1` in the reader's environment to receive background updates through the dedicated session. The reader accepts updates for registered public sources with a current grant. It checks the current channel position when starting, reconnecting or admitting a new binding, and requests a bounded difference for a detected gap. A periodic active check every 15 minutes can also confirm quiet periods for the daily brief. The account may receive other update envelopes over its Telegram connection. The reader excludes their message bodies from application processing and does not request their history. PostgreSQL holds the reader's saved position. If PostgreSQL is unavailable during an authenticated deletion, the revocation journal can retain the deletion until database cleanup resumes. During a journal outage pending deletions are retried while the process runs.

Topic discovery is limited to the first response. Registration and access rechecks verify a selected topic by its exact ID, including a topic that has moved out of that response. Additional collection author discovery remains open. An old binding without a registration position needs an explicit access recheck to start from a current position. If Telegram truncates a difference or an album has no independently confirmed member list, the coverage panel keeps the gap visible. The reader can keep checking subsequent updates after an open album where the underlying Telegram interval was confirmed.

The reader can confirm an album once it knows ten distinct member message IDs, the [documented Telegram limit](https://core.telegram.org/api/files#albums-grouped-media). It re-reads those IDs at the saved channel position and checks that every member belongs to the selected scope. The snapshot does not advance transport coverage. Albums below the limit still need independent membership evidence. A manual coverage check can retry earlier album checks, while the background reader gives albums that have not yet been checked priority.

## Local OCR for Telegram photos

Set `SECOND_BRAIN_TELEGRAM_PHOTO_SOURCES` to the comma-separated source IDs approved for photo OCR and set `SECOND_BRAIN_OCR_EXECUTABLE` in the dedicated reader's environment. The photo worker runs alongside manual reconciliation or passive coverage. Photos captured under an active analysis grant create revision-bound jobs. With an empty source list the reader leaves those jobs queued. Approved sources must also meet the content and context requirements in [Telegram's content terms](https://telegram.org/tos/content-licensing#large-language-models-and-ai).

The reader supports native photos in individual posts and verified albums, including photos without captions. It checks the current public peer and source scope, then re-reads the exact message and photo before streaming. It uses a declared image size of at most 5 MiB and the local OCR dimension limits. After OCR it re-reads the message again before saving the result under the current grant and job lease. Photo bytes and temporary Telegram file references stay in reader memory. Expired file references receive one retry against the same publication. Forwarded or copy-protected media, expiring media and spoilers stay outside the photo path. Evidence from a separately authorized original can still be captured from its own source. [Telegram file API](https://core.telegram.org/api/files#downloading-files) · [File references](https://core.telegram.org/api/file-references)

The reader preserves legacy capture receipts on replay. A confirmed edit with a different photo creates a new revision even when the caption is unchanged. Pausing a source leaves queued photo work eligible after resuming. Revocation and confirmed publication deletion remove photo jobs and OCR snapshots. The photo worker uses local Tesseract. Hosted analysis of the resulting text has a separate [source allowlist](analysis.md#local-screenshot-ocr). The tested download path uses synthetic Telegram responses. CDN redirects and a live session smoke test remain open.

## Text PDFs attached to Telegram posts

Apply the current migrations and rerun `python tools/grant_db_runtime.py`. Set `SECOND_BRAIN_TELEGRAM_PDF_SOURCES` in the reader to the comma-separated source IDs approved for local PDF extraction. Eligible posts can contain a PDF without a caption. For a confirmed album, each PDF is tied to its own message and the shared album revision. Receipt replays preserve the stored edition. Replacing a file creates a new edition even when the caption stays the same.

The reader rechecks the publication and access before download and before saving. It retrieves each file only from its verified Telegram message. File bytes and temporary download parameters stay in memory. Forwarded copies, protected messages, expiring media and spoilers stay outside this path. The reader retries an expired file reference once and uses the same [local parser and limits as linked PDFs](analysis.md#linked-pdfs). Revocation and confirmed publication deletion remove the stored text and its dependent proposals. [Telegram file API](https://core.telegram.org/api/files#downloading-files) · [File references](https://core.telegram.org/api/file-references)

For hosted analysis, also approve the source in the separate [native PDF analysis list](analysis.md#native-telegram-pdfs). The reader works with no model configuration. The native download path has been tested with synthetic Telegram responses.

For scanned pages, add the approved source IDs to `SECOND_BRAIN_TELEGRAM_PDF_OCR_SOURCES` and configure `SECOND_BRAIN_OCR_EXECUTABLE` in the reader. These source IDs must also be on the local PDF list. On opting in, the reader can retry text-only jobs that previously returned no usable text. Stored text editions remain intact. Sending OCR text to a model requires the [separate hosted OCR approval](analysis.md#scanned-pdf-pages).

To turn off the pilot, stop the reader and restart the owner API without the two bridge settings. The Telegram account holder can terminate the dedicated session in Telegram's Devices settings.

## Personal bot pairing

Personal pairing, proposal delivery, decisions and capture use a dedicated Bot API account and the local owner session. The source reader can continue independently. The tested path uses synthetic Bot API traffic.

1. Apply the latest migration and rerun `python tools/grant_db_runtime.py`.
2. Give the Web API and poller the same restricted `SECOND_BRAIN_DATABASE_URL`. Set `SECOND_BRAIN_PERSONAL_BOT_ID`, `SECOND_BRAIN_PERSONAL_BOT_USERNAME` and `SECOND_BRAIN_PERSONAL_BOT_OWNER_ID` for both processes. Use the bot's numeric ID, its username without `@`, and the numeric Telegram user ID of the intended owner. The poller verifies the bot ID and username against the supplied credential. [Telegram getMe](https://core.telegram.org/bots/api#getme)
3. Keep `SECOND_BRAIN_PERSONAL_BOT_TOKEN` in the poller environment. The API requires only the three identity settings. Use a dedicated bot without a webhook or another consumer of its updates. When authorized to make a live connection, launch one `uv run --frozen python -m second_brain.telegram.bot_poll`. [Telegram getUpdates](https://core.telegram.org/bots/api#getupdates)
4. Open **Telegram** in Web. Select **Открыть личного бота**, then **Запустить** in the private chat. Return to the same Web session, select **Проверить привязку**, then **Подтвердить привязку**. The link can be used once within ten minutes or until the issuing Web session ends. [Telegram deep links](https://core.telegram.org/bots/features#deep-linking)
5. To stop pairing, cancel the pending request or use **Отвязать** for a confirmed connection. Recovered databases require a fresh Web sign-in and pairing.

The poller acknowledges a batch up to the last committed update. It deduplicates recent update IDs after a restart. Receiving the start command consumes the URL token and records the update ID in the same transaction. The token is stored as a digest. The database retains the configured bot and owner IDs, the private chat ID once observed, and recent update IDs and receipt times. If the short acknowledgement in Telegram is uncertain, check the pairing state in Web. The poller does not resend that acknowledgement on redelivery.

Run the local smoke test with `uv run --frozen pytest tests/test_personal_bot.py` and `pnpm --dir web exec playwright test personal-bot.spec.ts` after preparing the disposable PostgreSQL test database, installing Chromium for Playwright and building Web. The browser test uses a local Bot API emulator and intercepts the external Telegram URL.

## Personal proposal delivery

After the owner confirms the chat, explicitly enqueue an edition with `POST /owner/telegram/deliveries`. Use the owner cookie and CSRF header. The request names `recipient_id` (the configured numeric owner user ID), `proposal_id` (the exact proposal UUID from the idea view) and `version`. The poller resolves the destination from the confirmed pairing and verifies the current proposal, project and source grant again before sending. Telegram displays the proposal summary, project question, source and edition. The owner can enter the card code in **Решения** to open that edition or its saved decision.

The system commits one attempt before calling `sendMessage`. A crash or uncertain reply leaves its status unknown. The worker does not resend that edition for the same pairing. A verified Bot API reply from the exact recipient turns the existing attempt into a confirmed delivery. The Web status panel gives unknown attempts priority and shows the latest delivery state when there are none. [Telegram sendMessage](https://core.telegram.org/bots/api#sendmessage)

The same panel shows possible Bot API gaps longer than 24 hours independently of the registered sources' last verified reader check. The outage can remain visible after polling recovers. [Telegram update retention](https://core.telegram.org/bots/api#getting-updates)

Exercise the lost acknowledgement and keyboard search locally with `uv run --frozen pytest tests/test_personal_delivery.py` and `pnpm --dir web exec playwright test personal-delivery.spec.ts` using the same disposable database and browser setup as pairing.

## Review a card in Telegram

Use **Посмотреть основание** for the exact edition and **Ещё** for its Web journal code. When the evidence supports a decision, **Отклонить** opens the reason prompt. Reply to that message or select a constraint from the confirmed project. Reply to the next prompt with the return condition. Review both values, then select **Сохранить отказ**. A new edition requires a comparison and a new confirmation. [Telegram ForceReply](https://core.telegram.org/bots/api#forcereply)

The bot and Web use one decision per edition. Concurrent confirmed actions return the receipt that was saved first. Replayed updates do not repeat the write. A new press of a confirmed button reads the same receipt while its evidence is available. The card code and the receipt code after a rebase resolve only through the issuing pairing and an active owner Web session.

Card buttons have a seven-day lifetime. Draft steps use a 30-minute rolling lifetime and require a reply to the current bot message. If the bot cannot confirm delivery of a reply prompt, open **Отклонить** again to replace that prompt. Unlinking or restoring clears the draft. Revoked evidence blocks future reads and actions.

Run `uv run --frozen pytest tests/test_personal_actions.py` and `pnpm --dir web exec playwright test cross-channel.spec.ts` for the synthetic Telegram and real Web acceptance path.

## Capture a personal note or question

For an existing installation, stop the API, bot and workers before applying migration `020_personal_input`. Resume these processes together on the updated version after refreshing the runtime grants. The migration preserves the local processing marker by blocking downgrades while local-only captures exist.

Open **Ещё** on a delivered card and select **Ответить боту**. Reply with your own text to the invitation from the linked bot. The invitation expires after 30 minutes at most. A new confirmed invitation replaces the previous one for that card. If the prompt expires or its delivery could not be confirmed, open **Ещё** again and use a fresh invitation. [Telegram ForceReply](https://core.telegram.org/bots/api#forcereply)

The workspace needs exactly one active manual source with an analyze grant, as it does for the Web capture form. The bot saves the text under the card's project. Its receipt includes the state of preparation and the same capture ID shown by Web. A repeated delivery within the two-day update window skips duplicate capture. Telegram can return the original ID while the grants, pairing and retained invitation are available. Forwarded messages and replies outside the linked chat are ignored. Personal replies use a local preparation job even when the manual source is enabled for hosted analysis.

Run `uv run --frozen pytest tests/test_personal_input.py` and `pnpm --dir web exec playwright test cross-channel.spec.ts` to verify text capture, replay, and the matching entry in Web.

## Capture a personal screenshot

Set `SECOND_BRAIN_OCR_EXECUTABLE` for the bot worker to the absolute path of the local Tesseract executable with the English and Russian models installed. From **Ответить боту**, reply to the current invitation with one Telegram photo and an optional caption. The bot selects a rendition of at most 5 MiB. It posts the receipt after local recognition and the database commit. [Telegram getFile](https://core.telegram.org/bots/api#getfile)

Open **Снимок из Telegram** under the same project in **Входящие**. Web shows the caption separately, marks lines that need review, and reports when the recognizer found no text. The database retains the image digest, dimensions and OCR result. The image bytes only pass through memory. The photo and its text use local preparation under the active manual grant. A replay within the update window skips another download. It can return the same capture while the original invitation and grants remain available.

Run `uv run --frozen pytest tests/test_personal_photo.py` and `pnpm --dir web exec playwright test cross-channel.spec.ts` for the emulated transport and local OCR contract. These use a synthetic recognizer. Use the existing native OCR smoke tests with `SECOND_BRAIN_TEST_TESSERACT` set to the local executable to verify the installed engine.

## Find an earlier decision in Telegram

Open **Ещё**, then **Найти прошлую причину**. Select **Найти по этому проекту** for the project on the card. To look up another project, reply to the bot with its full confirmed name. The search ignores case and surrounding spaces. A name shared by multiple projects produces the empty state.

The bot shows the latest decision in that project whose evidence is still available. It includes the saved edition, a short reason and return condition, and a code. Enter that code in the **Решения** search in Web to open the full receipt. Codes are scoped to the issuing pairing, even when the decision belongs to another idea.

Stop the API and bot before applying `021_personal_history`. Resume them together on the updated version. The migration preserves previous receipt codes and blocks downgrade while codes for other ideas exist.

Run `uv run --frozen pytest tests/test_personal_history.py` and `pnpm --dir web exec playwright test cross-channel.spec.ts` to verify the lookup and open the exact edition in Web.
