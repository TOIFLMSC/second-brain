# Review pilot

Open **Today** and choose **Compare reviews**. A current-day visit opens the previous closed day. Preparing a comparison freezes one project-ranked variant and one general variant from the same authorized events. Both have the same number of cards. The owner sees A and B until both variants are rated and the vote is saved. An explicit skip and an incomparable day keep the order concealed.

Each rating belongs to the exact editions shown. Repeating the same save after a lost response returns the existing receipt. A change to source access removes the affected comparison material from Web and the scoring evidence. Ratings never change the normal brief's future ranking.

## Move from the exact-post pilot to daily reviews

Finish the refusal and the seven-day revisit in the [one-source pilot](pilot.md) before enabling other Telegram grants in the same workspace. The exact-post grant keeps the registered source in deny mode and prevents passive reading from the same peer through another registration. Daily comparisons exclude that source. Keep its exact-post grant in place through the revisit.

For daily reviews, register separately authorized public sources. Use different Telegram peers from the exact-post source and obtain permission for the intended reading and processing scope. See [Telegram reader setup](telegram.md) and [RSS setup](rss.md). Configure the [ordinary analysis worker](analysis.md) for the approved analysis sources and confirmed projects. Reference-only coverage alone will leave the project-ranked review empty. If the two stages use the same dedicated bot, stop the exact-post poller before starting the regular personal bot poller. Verify the private pairing used by the [daily schedule](brief.md).

Before starting the measured schedule, inspect a closed day under **Сегодня**. Every selected Telegram or RSS source must cover the whole review day. Inspect each intended source through `GET /brief` with `day`, `timezone` and its `source_id`.

Record the measured source list using `POST /brief/comparisons/scope` with the owner session and CSRF header. The request has an inclusive `start` and `end` in `YYYY-MM-DD` format and `source_ids` with the registered UUIDs. Use an open or future Moscow day and a period of 14 to 90 days. Allow room after the first 14 days if you expect to extend the measurement. Run a report at day 14 even when the recorded period is longer. Repeating the same selection returns the saved period. A configured period cannot be overwritten or overlap another period or already prepared days.

The saved list applies to the scheduled and manual comparisons throughout the period. Each source is pinned to its current binding policy. Missing coverage makes the day incomplete. A revoked, disabled or replaced binding stops preparation and delivery for the affected day. A newly registered source outside the list has no effect on the measured period. The source list does not grant reading or processing rights. Days outside a saved period continue to use the ordinary comparison selection rules.

After recovery, confirm the saved period exists in the restored database before resuming the review schedule. A backup from before the period was recorded cannot restore its source list.

A fully covered day with no eligible cards is quiet. To rehearse the rating flow, use a synthetic workspace with a closed day, eligible findings and a confirmed project passport. Confirm that both variants have cards, that the saved rating remains available after reload and that the report includes it. `POST /brief/comparisons/{day}` can select an explicit set through `source_ids`. The first preparation freezes that day's comparison. If a rehearsal pair was created in the live workspace, use an explicit `start` in the report API for the measured period.

## Rehearse the full period locally

From a clone configured for the disposable PostgreSQL test suite, run `uv run --frozen pytest -q tests/test_b7_rehearsal.py`. The rehearsal uses three fictional public channels and advances an application clock over 14 review days. It passes verified reader batches to the normal ingest path and uses the ordinary schedule and comparison endpoints. It exercises private reminder delivery with a fake sender, one missed window attributed to confirmed PC downtime, ten rated comparisons, both weekly omission samples, two linked decision outcomes and a report. A seeded decision search exercises collection of the ten holdout results. The rehearsal is a check of the procedure and bookkeeping. Source access, content quality and search quality on real materials are measured during the owner's pilot.

Before enabling the measured schedule, write down the first and last review dates and the two weekly audit dates. Check the approved Telegram text, derived data and operational retention periods against the final review date and report time. Early evidence and ballot records must still be readable when they are counted. The owner's retention choice applies during the pilot. If records expire before the end, record the missing evidence and interpret the report with that coverage. An expired record cannot be recovered by approving a longer period.

Keep ten held-out questions and their expected result IDs in a private note. Record the version and configuration of the search and review setup before opening those questions. Search the questions as written and record whether each expected item appears in the first five results with the same settings digest. Use actual daily cost observations, including covered days when no cards appeared. After at least a week, record the usefulness of concrete decisions against their saved ballot and card IDs.

## Private daily reminder

Choose one setting for the regular personal bot poller:

- `SECOND_BRAIN_COMPARISON_WEB_ORIGIN` enables one private comparison link per released window. Use the HTTPS origin, without a path, of the authenticated Web app.
- `SECOND_BRAIN_COMPARISON_LOCAL=1` enables one private reminder with the review date for a loopback-only Web app. On the host computer, open **Сегодня → Сравнить обзоры**, enter the reminder date in **День сравнения**, and select **Открыть день**. Choose the date inside the comparison to keep the ordinary review for that day out of the rating path.

Both modes save the blinded pair before sending, use the existing schedule and send only one message without card content. The recorded delivery time comes from the acknowledged private send. On measured days the poller requires comparison delivery mode and suppresses the ordinary roundup if it is missing. On other days with both settings empty it uses the usual daily brief. The poller rejects a configuration that enables both modes. Source and bot permissions are configured separately.

The comparison excludes local-only captures and uses public sources already registered in the owner's workspace. A local fixture can exercise the entire Web path without an authorized Telegram session. Production comparisons have no sample data or simulated ratings.

## Review omissions each week

Apply the current database migrations before preparing the measured days. Choose the closing dates of the two seven-day windows when planning the pilot. At the end of each week, finish or explicitly skip the saved comparisons and request `GET /brief/comparisons/omissions/{end}` with an owner session. For example, `GET /brief/comparisons/omissions/2026-03-08` covers March 2–8.

The sample contains at most ten distinct events from the frozen daily inputs. An event qualifies when it was omitted from both variants across the available weekly comparisons. The week end date seeds the ordering, which prioritizes distinct frozen sources and Telegram topics. The server checks current access and retention before returning each exact reference.

Read the day states before interpreting the sample. `auditable` means the frozen input is available. `missing`, `incomplete_coverage`, `awaiting_review` and `unavailable` identify incomplete evidence for different reasons. The sample opens after the available reviews are rated or skipped. Covered days prepared before omission references were recorded appear as `unavailable` once the review is settled. Use the sample to diagnose the available inputs and use coverage to investigate what the reader may have missed.

Open each sampled edition through `GET /evidence/{source_id}/{revision_id}`. In a private note, record the audit week, event ID, topic, whether the event was relevant, and the stage at which it was missed. `no_eligible_proposal` means the event reached the comparison input without a proposal that met its eligibility rules. `eligible_proposal_not_selected` means it reached the pool of eligible project proposals before selection. For a relevant miss, inspect coverage, preparation and feedback to distinguish the cause. Keep weekly omission notes with the private pilot record. The holdout field below records a separate search test.

## Observation record

In **Сегодня**, open **Расписание обзора** to mark the upcoming review important or unimportant before its due time. Read the review date and release time together before choosing. This works while the review day is still open. After a schedule change, mark the new window separately. The comparison journal shows the selected day's delivery state and actual time when captured. A missing time from older runs remains unknown.

Owner tools can read and write structured observations through `GET` and `POST /brief/comparisons/{day}/observations`. Supply the current `expected_version` and a `facts` object. Use `cost` and `cost_unit` together. Use a single unit across the measured period. Each `follow_ups` record connects `decision_id`, `ballot_id` and `card_id` with the `useful` outcome. Each `holdout` record takes an `id`, `found_in_top_five` result and a `frozen_settings` digest. Use `known_delay` and `observed_pc_offline` for an observed outage and `last_source_sync` and `queue_recovered_at` for measured milestones. Use `unknown` when the evidence is insufficient. Report findings without source text, account details, or Telegram session data.

Within a measured period the report starts at its saved start date by default. It counts only pairs prepared under that period's saved source list. The weekly audit uses the saved scope for the chosen end date as well. Outside a measured period, the default start uses the earliest eligible comparison, retained observation, or exact pre-deadline mark within up to 90 days and after any prior measured period. An owner client can set an explicit `start` in `/brief/comparisons/report/{end}` within the same period. The report shows assessment coverage, wins and ties, review time, documented outcomes, expense per useful decision, and the number of important windows delayed by confirmed PC downtime. Expired operational records are hidden and cleared by the local retention sweep. Keep personal ratings, expenses, and source records outside public Git.
