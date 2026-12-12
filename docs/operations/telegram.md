# Local Telegram reader

The optional reader handles manual coverage checks for registered public channels and supergroups. Run it on the same host as the owner API and PostgreSQL. The Telegram account must already belong to each source. The reader does not join sources or import history before the registration position.

1. Apply the latest migration and rerun `python tools/grant_db_runtime.py`. Initialize the [independent revocation journal](restore.md).
2. Create two keys in an owner-only directory outside the checkout. Run `uv run --frozen python -m second_brain.restore create-key <absolute-file-path>` separately for the bridge key and the session key. Restrict access to this directory using the operating system.
3. Configure both processes with the same restricted runtime database and journal settings. Set `SECOND_BRAIN_TELEGRAM_BRIDGE_PORT` to an available loopback port and `SECOND_BRAIN_TELEGRAM_BRIDGE_KEY_FILE` to the absolute path of the bridge key. The owner API only requires these two Telegram settings.
4. In the reader's environment, set `SECOND_BRAIN_TELEGRAM_API_ID` and `SECOND_BRAIN_TELEGRAM_API_HASH` from [Telegram's application setup](https://core.telegram.org/api/obtaining_api_id). Set `SECOND_BRAIN_TELEGRAM_SESSION_FILE` to a new absolute file path outside the checkout and `SECOND_BRAIN_TELEGRAM_SESSION_KEY_FILE` to the session key path.
5. Run `uv run --frozen python -m second_brain.telegram.session_file login` from an interactive terminal. Enter the phone, login code and two-step verification password locally when prompted. Keep the sealed session and its encryption key private.
6. Run `uv run --frozen python -m second_brain.telegram.service` in the reader's environment. Restart the owner API with its bridge settings. Register the source in Web and try a coverage check after a current processing grant has been recorded.

Reference grants store links without post text. New sources and changed scopes start denied. Use an analysis grant only where the relevant users' permission and the [Telegram API terms](https://core.telegram.org/api/terms) permit the proposed use. Telegram returns top-message objects alongside forum topic metadata. The reader extracts topic IDs and titles and discards those message objects.

This pilot uses bounded, owner-triggered coverage checks. It does not collect passive updates, download media, or discover additional collection authors. Topic discovery is limited to the first response. An old binding without a registration position needs an explicit access recheck to start from a current position. If Telegram truncates a difference or an album has no independently confirmed member list, the coverage panel keeps the gap visible. The reader can keep checking subsequent updates after an open album where the underlying Telegram interval was confirmed.

To turn off the pilot, stop the reader and restart the owner API without the two bridge settings. The Telegram account holder can terminate the dedicated session in Telegram's Devices settings.
