# Daily brief

Use **Сегодня** in Web to choose a calendar day and a confirmed project. Open a finding to see the proposed check, the reason it is timely and its evidence. An evidence link identifies the edition in the brief, and the original publication opens separately. The proposal link opens the exact version from the card.

With an owner session, `GET /brief?day=2026-03-08&timezone=Europe%2FMoscow` returns the cards, source coverage and the observation cutoff. `timezone` accepts an IANA zone. The calendar day runs between the two local midnights. Use `project_id` or repeat `source_id` to narrow the view. If a smaller `limit` yields `next_cursor`, pass it back with the same filters and session. The reading cutoff is pinned across pages and access is checked again. The brief presents up to three events and up to two per project.

Forwarded copies from feeds count as republications when the exact original is available. Copies selected in a collection and their independent comments have separate counts. Sources with a reference grant can contribute a link without a quote. Revoking or expiring an edition changes the evidence and can remove a card.

The owner can classify two analyzed editions through `POST /brief/links`, with the session CSRF header. Supply an action UUID in `id`, the `member_source_id`, `member_revision_id`, `anchor_source_id`, `anchor_revision_id` and a `relation` of `republish`, `supports`, `challenges` or `detached`. Link original publications directly to primary evidence. Imported comments and forwards carry their own provenance. Retrying the same action returns its receipt. A new `detached` action separates a member. When the latest anchor is no longer available, a superseded action cannot restore the relationship.

Coverage describes allowed Telegram sources. A full day requires a recent, uninterrupted, actively verified interval that spans both midnights under the current source generation. Reconciliation can confirm a period with zero new publications. An open gap, unsettled album, pause, expired proof or unavailable source prevents full coverage. The operations retention window limits how long coverage remains visible. A brief may still have cards from retained evidence when coverage is incomplete.

## Schedule a private brief

In **Сегодня**, open **Расписание обзора**. Confirm the [personal Telegram pairing](telegram.md#personal-bot-pairing) before enabling the schedule. The suggested time is 09:00 in Moscow. The ordinary personal bot poller checks the previous calendar day across active projects and sends up to three findings to the confirmed private chat. A day without findings has a quiet or incomplete outcome in Web. A message with incomplete coverage identifies the gap before listing findings.

The schedule starts off. Enable and resume explicitly confirm the current pairing. Pausing keeps the chosen time. The owner can read the settings and last retained outcome at `GET /brief/schedule`. Add `preview_time` to calculate the first planned window before confirming a new time. Confirm settings through `POST /brief/schedule/actions` with owner CSRF, an action ID and `expected_version`. Enable and resume include `expected_link_id` from the configuration view. Web also supplies `expected_due_at` from the preview, so a change of window requires a fresh confirmation. Read `GET /brief/schedule/actions/{id}` to reconcile a lost response. Retrying the same action returns the original receipt.

The poller records an elapsed window as missed when successful polling did not cover its due time. It keeps one sending attempt per report day, and an uncertain acknowledgement ends automatic delivery for that day. Unlinking stops the schedule. Restore pauses it and closes the current day's delivery slot before any fresh pairing can resume it.

Check the worker with `uv run --frozen pytest tests/test_brief_delivery.py tests/test_brief_schedule.py -q` and the Web route with `pnpm --dir web exec playwright test brief-schedule.spec.ts` on the isolated test database. Both checks use synthetic bot traffic.
