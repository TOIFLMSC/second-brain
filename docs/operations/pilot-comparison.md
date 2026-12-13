# Review pilot

Open **Today** and choose **Compare reviews**. A current-day visit opens the previous closed day. Preparing a comparison freezes one project-ranked variant and one general variant from the same authorized events. Both have the same number of cards. The owner sees A and B until both variants are rated and the vote is saved. An explicit skip and an incomparable day keep the order concealed.

Each rating belongs to the exact editions shown. Repeating the same save after a lost response returns the existing receipt. A change to source access removes the affected comparison material from Web and the scoring evidence. Ratings never change the normal brief's future ranking.

## Private daily link

Set `SECOND_BRAIN_COMPARISON_WEB_ORIGIN` for the regular personal bot poller only when the authenticated Web app is reachable at that HTTPS origin. Use the origin without a path. The existing private schedule then sends one comparison link for each released window. It reserves the same window that would otherwise deliver the ordinary brief. The message carries the review date and no card content. Acknowledged delivery time is saved after Telegram confirms the private message. Source and bot permissions are configured separately.

The comparison excludes local-only captures and uses public sources already registered in the owner's workspace. A local fixture can exercise the entire Web path without an authorized Telegram session. Production comparisons have no sample data or simulated ratings.

## Observation record

The Web journal records whether a scheduled review is important before its due time. It shows the delivery state and the actual time when that time was captured. A missing time from older runs remains unknown.

Owner tools can read and write structured observations through `GET` and `POST /brief/comparisons/{day}/observations`. Supply the current `expected_version` and a `facts` object. Use `cost` and `cost_unit` together. Use a single unit across the measured period. Each `follow_ups` record connects `decision_id`, `ballot_id` and `card_id` with the `useful` outcome. Each `holdout` record takes an `id`, `found_in_top_five` result and a `frozen_settings` digest. Use `known_delay` and `observed_pc_offline` for an observed outage and `last_source_sync` and `queue_recovered_at` for measured milestones. Use `unknown` when the evidence is insufficient. Report findings without source text, account details, or Telegram session data.

The report covers the first recorded day or a minimum 14-day window. An owner client can supply an explicit `start` to `/brief/comparisons/report/{end}` when extending the same pilot. The report shows assessment coverage, wins and ties, review time, documented outcomes, expense per useful decision, and the number of important windows delayed by confirmed PC downtime. Expired operational records are hidden and cleared by the local retention sweep. Keep personal ratings, expenses, and source records outside public Git.
