# Second Brain

Second Brain turns selected findings into decisions you can revisit. A review links a source, an open question in one project and a proposed check. The decision log records the reason and the evidence available at the time.

The repository includes a synthetic evaluation dataset. The application and integrations are in development.

```mermaid
flowchart LR
    Source[Selected source] --> Capture[Capture and check permissions]
    Capture --> Evidence[Evidence and project question]
    Evidence --> Review[Owner review]
    Review --> Log[Decision log]
    Log --> Revisit[Revisit on new evidence]
```

In a synthetic example, a reminder tool gets a new export option. A project lacks a way to restore its reminders. Second Brain can propose testing the export with sample reminders and record why the owner postponed it. A later source revision can reopen that decision if it addresses the original reason.

Source adapters are planned for selected public sources where processing is permitted. Personal data, session files and actual integration credentials belong in the operator's local environment.

## Check a clone

Use Git and Python 3.12. Run from the repository root.

```shell
python -m unittest discover -s tests
python tools/check_public.py
python tools/check_public.py --history
python tools/check_cases.py fixtures/demo.jsonl
```

Read [CONTRIBUTING.md](CONTRIBUTING.md) for the UI workflow and [SECURITY.md](SECURITY.md) for reporting a security issue.
The [evaluation rubric](docs/evaluation/rubric.md) describes the cases and how they are scored.
