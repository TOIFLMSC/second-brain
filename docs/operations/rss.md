# Public RSS sources

Open **Источники → Добавить источник → RSS-лента**. Verify the public address, review the final domain and example title, and confirm the processing mode. **Только ссылки** stores entry titles and links. **Анализ текста** also makes the RSS text available to the configured analysis worker. Entries can link to the original publication. Collection reads the approved XML endpoint and ignores attachments.

The reader supports RSS 2.0 at public HTTPS addresses on port 443. Provide the destination address directly when a publisher moves a feed. Each scan accepts up to 512 KiB and 100 entries. It uses validators from a previous successful scan at the same address when available.

## Reading the feed

The source card can run a check immediately. Start a separate RSS reader for automatic checks every 30 minutes. Use the same local database and revocation journal as the API.

```bash
uv run --frozen python -m second_brain.worker --poll-rss
```

Use `--once` to process at most one due subscription. The regular preparation or [analysis worker](analysis.md) processes new entries separately. The source card shows the latest attempt and the latest successful scan. Pausing stops new checks. Resuming schedules a fresh scan. A redirected subscription needs a manual check of its approved address.

## Coverage and recovery

The first successful scan establishes a baseline. Subsequent successful snapshots with shared entries, two empty snapshots, or a confirmed `304` can extend coverage if the time between scans is within 45 minutes. A failure, an interruption, a pause, or a snapshot with no overlap leaves a gap. The daily brief reports the observed intervals of the subscribed feed. Entries that disappear from the feed's visible window keep their existing evidence permissions.

Use **Отозвать допуск** to stop collection and remove source evidence. Recovery applies the local revocation journal before the runtime can read restored data. An active RSS subscription in an older backup restarts paused. Resume it from its source card after verifying the restored state. [Restore and revocation](restore.md)
