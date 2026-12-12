# Evaluation dataset

[Synthetic cases](../../fixtures/demo.jsonl) cover two active questions and one control project. Each evidence reference resolves to the [synthetic evidence catalogue](../../fixtures/evidence.jsonl), which records its event, observation time and allowed actions. Keep private datasets separately under `.local/`.

| Synthetic project | Question | Example of a weak match |
|---|---|---|
| Reminders | Can exported reminders be restored with the schedule and exceptions intact? | An export includes titles but drops exceptions |
| Release notes | Can a changelog preserve the source and meaningful revisions? | A third repost repeats the same release |
| Inventory, control | Can a stock audit distinguish missing samples from zero stock? | A model release about image rendering |

Use the tune split while changing retrieval and decision rules. Freeze those changes before opening holdout inputs. Keep revisions and reposts of one event in the same split. A denied case has no evidence reference and never becomes model input. A reference-only case remains available for testing link handling outside the model. The input export also excludes observations after its timezone-aware cutoff. Give the model the same list of candidate project questions for each case. The export omits the expected action, target project and case-specific question.

The expected actions are `verify` for a testable project match, `revisit` for a material change to an earlier decision, `clarify` for missing context, `link` for a permitted reference, `ignore` for a poor match and `blocked` for denied processing. Score source support, target project and expected action separately. Each correct recommendation must have a concrete test and a reason it could fail.

Synthetic cases verify the pipeline and failure handling. The real pilot measures usefulness on separately approved observations against a plain digest. Record aggregate counts without publishing personal cases.
