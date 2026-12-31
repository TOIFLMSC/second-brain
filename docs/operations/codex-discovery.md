# Codex project discovery

The local API checks the configured directory through the Codex catalog on startup and every five minutes. A new, unambiguous project receives an active first revision based on its name and available manifest description. Existing unconfirmed drafts stay pending. Open **Проекты → Добавить проект** to select multiple drafts, new projects or excluded entries, or **Создать вручную** to enter a passport. A saved edit stays a draft until confirmed. **Убрать** excludes a project from analysis and preserves its ID, history and link. Polling never restores it. Choose **Убраны → Вернуть** to restore the previous state, or select it in the catalog to activate it.

## Enable

1. Apply the current database migrations and rerun `python tools/grant_db_runtime.py` using the migration account.
2. Set `SECOND_BRAIN_CODEX_EXECUTABLE` to an absolute path to the installed Codex executable and `SECOND_BRAIN_CODEX_PROJECT_ROOT` to the absolute parent directory of the projects you want to discover. Both must exist on the machine that runs the API. Run the API as the same user as Codex.
3. If you already have passports, optionally set `SECOND_BRAIN_CODEX_BINDINGS_FILE` to a local UTF-8 JSON object mapping Codex project IDs to Second Brain project UUIDs. Use an explicit binding to associate an existing passport, even when it has a different name. A same-name passport without a binding is deferred until the next check or until a binding is configured. Keep the mapping out of Git.
4. Restart the API. Open **Проекты** after the first check. To disable discovery, remove the three settings and restart the API.

Existing links and the owner's edits survive repeat checks, renames and project removal from the Codex catalog. The integration uses the experimental `project/list` endpoint on a short-lived local Codex App Server process. Unsupported endpoints and temporary errors defer the pass. Catalog discovery itself does not read chats or start a model.

## Investigate one Telegram archive

Apply migration `048_research_progress` and refresh the runtime grants. Set the
normal database and journal settings and configure Codex discovery on the
worker. Pin `SECOND_BRAIN_TELEGRAM_WATCH_SOURCE` to the registered archive UUID.
Run `python -m second_brain.telegram.topic_analysis`.

| SECOND_BRAIN_TOPIC_RESEARCH | Additional configuration | What leaves the machine |
|---|---|---|
| `local` | Absolute paths in `SECOND_BRAIN_LOCAL_LLAMA` and `SECOND_BRAIN_LOCAL_GGUF`, runtime libraries on PATH | No model inputs. A temporary authenticated llama-server runs on loopback in offline mode. |
| `codex` | Pin both hosted and project research source IDs as for openai. Set `SECOND_BRAIN_CODEX_DAILY_TURNS` from 3 to 300. Sign in to Codex with ChatGPT. | Routing sends confirmed passports, selected conversation excerpts and source data to Codex. Project turns save the request, evidence and answer in local Codex history. Optional photo recognition still uses the API. |
| `openai` | Set both `SECOND_BRAIN_TOPIC_HOSTED_SOURCE` and `SECOND_BRAIN_PROJECT_RESEARCH_SOURCE` to the exact watch UUID. Set `OPENAI_API_KEY` and `SECOND_BRAIN_TOPIC_ANALYSIS_MODEL`. | The selected text, parent, eligible earlier notes, latest feedback and confirmed passports go to OpenAI. Each project comparison also includes its own filtered workspace excerpts, global rules and relevant user requests. |
| `off` (legacy) | Hosted source UUID plus key and model as above | Hosted post and passport analysis only. |

Only enable hosted research for projects and conversations you may share.
The openai mode uses the Responses endpoint with storage disabled and no tools.
Content filters are best effort. The project root must be trusted. The worker
never switches providers automatically. No project files are modified or executed.

### Research boards

Open **Исследования** to see each confirmed project on its own board. The number
on a project is the total number of recommendations awaiting a decision,
including disputed recommendations that still have a proposed check. It stays
the same when a filter changes or a card opens. Other findings remain available
under **Закрытые без внедрения**. The board refreshes every 25 seconds while
visible and on return to the tab.

Open a recommendation to read its check, follow its sources or continue in
Codex. Dragging to a decision column opens a confirmation. The same actions
are available by keyboard from the card. Deferral and rejection require a
reason. Undo records a new version and cannot supersede an intervening decision.

The shared stream counts grouped Telegram entries after the cursor, excluding
entries already analyzed manually. Project checks appear only when the queue
worker has published a selection for the active lease. Workers started before
migration 048 can keep running, but need a later restart for live project
selection. Completed manual comparisons appear upon publication. The board
never starts a comparison, changes the provider or advances the topic cursor.

### Manual comparisons without advancing the archive

A separate operator run can publish a verified comparison for an existing
message in `manual_research_findings`. Keep the queue worker on its existing
provider. Never insert a pending topic review or move a cursor for this run.
Before publishing, check that the anchor has no existing queue result.
Use edition `-1` for the manual run's Codex receipts and checkpoints. Each
model request still counts toward its normal budget.

In **Исследования**, search for the exact post number with the prefix `№`.
A manual comparison occupies the first edition in that timeline. A later
queue review can add an edition to the same history. A decision in the
research library does not rate the pending queue item. Archiving an
investigation in Codex leaves the findings in the library.

### Grouped topic review

In research mode the unit of review is an album or an uninterrupted sequence
of forwarded messages with at most two seconds between neighbours. A reply
starts a separate review unless it belongs to the same Telegram album. The
progress counter counts individual messages. One rating advances the whole
entry. The first ID remains the review key and the last ID is the cursor.
Old single-message editions remain readable. Rechecking the pending entry
can extend it to its adjacent forwards. No schema migration is needed.

For the hosted pilot set `SECOND_BRAIN_TOPIC_ANALYSIS_MODEL=gpt-6.2-sol`.
Selection uses GPT-6.1 Terra at medium effort. Each selected project receives
one independent comparison at high effort on the configured analysis model.
Code proposals need implementation evidence when available. A separate
proposal type covers specifications, skills, architecture, workflows and
tools. Global instructions and chat requests cannot be the sole basis.
The comparison includes up to 24 recent reviewed recommendations from the
same archive and project. A local check also compares the suggestion with
older eligible entries. Similarity is approximate. A semantic paraphrase
can slip through and closely related ideas can be suppressed.

To include photos, pin `SECOND_BRAIN_TOPIC_OCR_SOURCE` on both the Telegram
reader and the hosted worker to the same archive UUID as the watch. Configure
the existing loopback bridge port and key file on both. Restart both after a
configuration change. The reader checks the leased entry, Telegram account,
topic and message metadata, then fetches native non-spoiler photos into memory.
GPT-5.4 mini at low effort receives the photos and message numbers in one
request. The local finding stores the recognized text per message. A quote
from OCR proves a match to the transcript, which can contain errors.
Earlier archives lack photo IDs. An edited photo in those entries cannot be
verified. Changed or oversized media (10 MB total) yields a review notice.
Documents and video do not go through this path.

### Evidence

In local and openai modes the worker selects up to two active confirmed projects and resolves their current
Codex root by ID. Ambiguous roots are skipped. It samples up to six recent turns
from four non-archived threads of the current account per exact root. User
requests indicate intent. Project rules, workflow templates and README provide
context. The worker ranks current working-tree excerpts by query, shared
identifiers between code and tests, and recency. It includes documentation,
specifications, tests, schemas, implementation and engineering practices. For
JSON, JSONL, CSV and TSV in data and sample directories, it collects field names,
types and missing counts from at most the first hundred records. Raw data rows
are excluded from those summaries. Code and documents can contain literal data.

The scan excludes hidden entries, other registered roots, dependency folders,
common credential files, symlinks, junctions and hard links. Limits are 1,200
candidate files, 192 KB per file and 12 MB per project. A passage has up to
24 lines. The total evidence budget is 50,000 characters per hosted comparison
and 16,000 for a local comparison. Retrieval is partial. A reference proves
that the model received the excerpt. It cannot certify that an interpretation
is correct or that a test passed. The source is a local Telegram snapshot.
Local revocations are enforced. Later edits and deletions in Telegram are
not automatically reconciled.

### Queue and cost

A hosted investigation reserves capacity for optional OCR, project selection and up to two
independent comparisons within the limit of 300 requests per UTC day per topic. It releases
unused capacity on completion or handled failure. Local mode does not count
against the hosted budget. Up to three matching reviewed posts from the same archive and the
latest correction provide context. Source and project permissions are checked
again before each hosted submission and when saving. Every completed result
waits for owner review. The next entry never starts on a recheck.

Set `SECOND_BRAIN_RECHECK_ANCHOR` to the pending message number for one
invocation to append an edition and exit. Optionally add
`SECOND_BRAIN_RECHECK_SAME_PROJECTS=1` for a local or hosted recheck of just the previous
edition's one or two projects. Their confirmed revisions must still match.
The worker re-reads the files and chats. It does not recycle previous answers.
If no proposal passes this focused recheck, the current edition stays in place.
Unset both variables before normal polling. Stale editions cannot be approved.

### Codex research and the Web library

Use this mode only for a trusted workspace and an archive suitable for persistent
Codex history. Local revocation can hide a Web result but cannot erase an
existing Codex conversation. The worker uses the local App Server with ChatGPT
sign-in. It never falls back to API text analysis. Only enable OCR if its
separate hosted configuration is present. Other capture workers keep their
existing providers.

#### Optional multimodal source review

For an authorized forum topic, use the same archive UUID for
`SECOND_BRAIN_TOPIC_MEDIA_SOURCE` and `SECOND_BRAIN_TELEGRAM_WATCH_SOURCE`
on the reader and the worker. The worker still needs
`SECOND_BRAIN_TOPIC_RESEARCH=codex`, the matching hosted and project research scopes,
and an explicit `SECOND_BRAIN_CODEX_DAILY_TURNS`. This path replaces the separate
photo OCR call. It needs local FFmpeg and ffprobe on PATH for clips, voice notes
and animation. Use an App Server supporting localImage and localAudio and a
ChatGPT account with access to gpt-6.3-astra. Enabling preview in the Web reader
alone does not enable analysis.

The lease authorizes only the current entry. A single temporary Astra High
turn receives redacted message text, selected images and audio via ChatGPT.
Images and audio can contain unredacted personal information. Enable this
only where the material may be shared with the model. The worker removes
temporary files after the turn. The local finding contains the source review,
coverage, and observations tied to message numbers and sample labels.
The portfolio and project turns receive text and observations, without raw files.
Use the publication field on the current review or research event detail
to inspect coverage. A media_observation citation refers to a model finding,
not a verbatim Telegram quote. Interpretation and speech recognition may be wrong.

The reader retrieves at most 64 MiB per entry. The worker selects up to 12
frames per video or GIF and up to 20 images in total, plus 180 seconds of
audio across the entry in message order. Frame times are approximate.
The document path reads UTF-8 plain text and a PDF text layer, within the
existing PDF parser limits and 12,000 characters per entry. Unsupported and
partial inputs are listed in coverage. Replaced, missing or protected messages
stop submission. A matching retry can reuse the verified source checkpoint.
The temporary source turn counts towards the configured Codex daily budget.
This mode processes claimed entries and does not change how new events are ingested.

**Исследования** in Web lists results from visible watched topics, including
older findings. Use the search, project, owner decision and application filters
to narrow the list. Open a card to see the conclusion, proposed test, uncertainty,
citations, previous editions and thread links. Decisions are versioned per
research question. Deferral and rejection require a reason. An optional return
condition helps the next investigation recognize a change. Saving a decision
does not advance the review cursor. A conflicting write requires a refresh.
Revoked evidence and archived projects are excluded from the reader and memory.

**Настройки** in this section selects the routing and investigation profiles.
The default routes with GPT-6.3 Astra Medium and investigates with GPT-6.2 Sol
High. Both stages support either model with medium or high effort. An optional
ephemeral Astra High turn checks indirect hypotheses and uncertain conclusions.
It can flag disagreement and prevent automatic archiving. Settings alone never
activate Codex, switch providers or process messages.

Every linked, unambiguous confirmed project participates in routing. The default
batch size is ten (configurable from one to twenty). Each batch can yield several
unexpected uses, without a global shortlist limit. A project gets one hypothesis
per edition. The reader examines up to ten eligible conversations from the
forty most recently updated threads per linked workspace. It reads up to
24 turn summaries per conversation. It omits archived chats, other projects
and Second Brain research threads. A deep comparison has a separate read-only
thread and up to three additional evidence searches.

### Project work memory

At each analysis the reader refreshes recent requests, final answers and
bounded progress excerpts from ongoing turns or turns that delivered files.
For up to three such turns per conversation it requests a page of up to 18
items, retaining only assistant commentary. For the latest unfinished turn
the reader also checks activity. An explicit in-progress signal with a final
answer, error, completion time or an update older than five minutes is ignored.
Some Desktop sessions report another process's active turn as interrupted.
For recently updated, unfinished turns with a recent event (under 90 seconds),
the reader compares completion timestamps at least ten seconds apart. The
portfolio shares one waiting window. It requires forward motion and checks
that the latest turn still has the original identity and remains unfinished.
Only metadata is used from tools. Silence, including long computations,
can leave activity unconfirmed. The app does not poll chats in the background.

An output link in a final answer counts only when it points to a nonempty
regular file in the bound checkout or that conversation's dated Codex
visualization directory. Other projects, junctions, symbolic links, multiple
hard links and private paths are excluded. The reader passes a checked link
caption, format and turn label. It does not load the file through the link.
A prototype establishes delivery, while evidence of implementation requires
code or a schema. Neither establishes a production deployment.

For each validated comparison the finding stores the scenario, observed stage,
time, supporting labels, relationship to the proposed action and any difference.
These observations travel with the versioned finding and its retry checkpoint.
There is no separate copy of the conversation. The next selection and deep
comparison recall observations with the visible decision history. Recently
reviewed entries keep priority, with matching older work promoted for the
remaining slots. Past observations are leads to recheck. They cannot set an
owner decision. Account for both project and source permissions when restoring
a backup. Legacy findings have no observed stage.

Live requests have reserved space in the context. When present, the model
identifies the closest active step, its relationship to the specific action
and the request reference. Continuing a task after a delivered plan counts
as ongoing work. A report, a historic user request or commentary alone cannot
establish that work is still happening. The observation describes a snapshot
at assessment time and is refreshed on a new investigation.

### Scenario checks

Each visible proposal contributes a distinct action and acceptance check.
Exact title, action and check determine which owner choices apply. A later
comparison of the whole feature cannot settle a narrower check. Even if a
visible recheck omits a project, unresolved checks remain eligible on the
next review of that post. A revoked edition cannot supply a check. Owner
choices are separate from model observations, including a finding of coverage.
Only implementation or test evidence can support coverage. The current board
continues to show the latest edition of each investigation.

Up to three open checks are included in each deep turn, matching the search
budget. Checks from the same post take precedence. Other checks need a
project-local match. Each selected check must receive exactly one review.
Review results are recorded with the event and retry checkpoint and recalled
only for the same project and source. A single project assessment can still
return one actionable proposal. Retry bindings include the memory projection,
active evidence and the temporary or persistent thread mode.

The agent must identify what would change beyond any ongoing or delivered
work. An identical action cannot create a new proposal. Every Codex proposal
declares its kind. Implementation references must be grounded in implementation
evidence when available, while workflow and specification changes can use
documentary evidence. A completed but invalid answer gets a terminal uncertain
checkpoint with no proposal. Later projects remain eligible. An invalid second
opinion flags uncertainty. Interrupted submissions, scope violations and budget
failures retain their existing recovery rules.

Memory is scoped to the same watched topic and project. It includes previous
decisions, return conditions and negative results. The router may point to a
specific earlier investigation for a repeat with no new basis. This appends the
new source without a second deep thread. Exact normalized matches of the title,
benefit and test are also grouped. Keep in mind that model-assigned repeats can
be mistaken. Review the source history when a return condition is important.
Older project revisions remain labelled. Explicit topic rechecks append editions.

Use `CodexResearch(transient=True, ...)` for comparisons that require no
continuation. Project search still uses the registered project. These turns
do not publish a continuation link. Routing and second opinions are always
temporary. Regular project reviews keep actionable proposals and disputed
assessments. A finished assessment without a proposal or dissent, including
an inconclusive one, and a completed invalid answer can trigger archiving.
The worker reads the new thread, checks its identity, root,
project, origin and single completed turn, and skips a conversation that has
continued or is marked pinned or renamed outside the research naming convention.
Archiving leaves history in Codex. An unconfirmed archive operation
does not invalidate the analysis. No periodic deletion or archival sweep runs.

On the computer with Codex Desktop installed, use **Продолжить в Codex** in
the matching project recommendation. The local protocol handler opens that
conversation. Sidebar membership can appear only after the first open.
Opening it does not rate the entry or start an implementation.

The per-workspace daily cap counts submitted turns across watched topics
in UTC. One turn may involve multiple model/tool interactions. The worker saves validated
steps and waits at the daily cap. Another lease can continue matching steps.
Changes to the input, source permissions, decisions, project snapshots or
profiles can require a fresh comparison. Updates in the collected conversation
history invalidate selection. A comparison also matches its project's history,
binding, hypothesis, kind and search terms before reusing a saved answer.
API photo requests
retain their separate daily accounting. A receipt is recorded before submission,
so an interrupted submission can consume a slot.

For an interrupted comparison inspect the latest receipt for the affected
source, generation, anchor and edition in the local operator console.

```sql
SELECT project_id, thread_id, attempt
FROM codex_research_turns AS t
WHERE NOT EXISTS (SELECT 1 FROM research_steps AS s WHERE s.thread_id = t.thread_id)
  AND workspace_id = :workspace AND source_id = :source
  AND generation = :generation AND anchor_id = :anchor
  AND edition = :edition AND project_id IS NOT NULL
ORDER BY attempt DESC, thread_id DESC;
```

The initial edition is zero. For a failed recheck use the pending edition plus
one. Inspect the existing conversations before authorizing a replacement.
After the lease expires, set `SECOND_BRAIN_RECOVER_CODEX_THREAD` to the first
returned thread UUID for one run. Keep the original scope and recheck settings.
The failed step can now be retried. Matching successful steps are reused. Remove the override afterwards. A subsequent interruption
requires the newer receipt. The worker never posts again into an owner's
existing conversation automatically.


## Отбор предложений для ревью

Режим включается отдельно для конкретной темы, когда уже настроены исследование через Codex, доступ к теме и дневной бюджет. `SECOND_BRAIN_RELEVANCE_SOURCE` должен совпадать с UUID разрешённого источника. По умолчанию прежний обработчик сохраняет ручную проверку публикаций. Дополнительное совпадение `SECOND_BRAIN_AUTO_ADVANCE_SOURCE` с тем же UUID позволяет завершать новые публикации независимо от решений на доске. Текущая ручная остановка и явный повторный разбор не снимаются. Чтобы выключить режим, уберите эти переменные в конфигурации процесса обработки и перезапустите только этот процесс.

Пакеты ограничивают размер контекста модели. Число карточек не ограничено. После первичного поиска для всех кандидатов собираются локальные выдержки из проектов, свежие запросы и решения по сценариям. Перед глубоким разбором Astra High сопоставляет гипотезы и основания. Контекст каждого глубокого исследования изолирован. На финальной оценке модель получает ограниченные выдержки и результаты по всему набору, при большом объёме вход делится. Код требует подтверждения источника, свидетельства в проекте, конкретного отличия и отсутствия противоречия с текущей работой. Данные активных тредов для новых карточек сверяются перед сохранением. Первая версия политики использует временные треды, перехода к постоянному треду в карточке может не быть.

- `review` попадает на доску. Заголовок отделён от основания и способа проверки. Старые карточки сохраняют исходный заголовок.
- `investigate` сохраняет недостающую проверку. `memory` хранит условие возврата. Условия сопоставляются со свежими запросами в привязанном проекте примерно раз в пять минут между обработками. Новое сообщение проверяется один раз для каждой версии идеи при успешном сохранении результата. Запросы поступают партиями. Возврат расходует общий бюджет Codex. Нет подходящего запроса — нет нового вызова модели.
- При совпадении готовой отложенной задачи можно открыть существующее предложение повторно. Непроверенная или спорная гипотеза требует повторной проверки проекта и независимого решения. Изменённая редакция проекта, решения владельца или отзыв доступа делают старую проверку непригодной. Проверка триггеров ограничена видимой историей Codex. Одних изменений файлов без нового запроса недостаточно.
- `dismiss` остаётся внутренним выводом. Настройки предпочтений дополняют только явные решения владельца по конкретному действию. Система использует их как примеры при отборе, без обучения весов модели.

Пробы ограничены безопасными адаптерами. Для поиска, проверки принадлежности и устранения повторов исполняется встроенный синтетический эксперимент с проверкой эквивалентности выходов. Сравнение повторяется. Если прирост не воспроизводится, отправлять карточку нельзя. Сравнение экранов и иллюстрации по требованиям помечаются отдельно. Когда подходящей пробы нет, сохраняются основания и план проверки. Команды из публикаций или сгенерированный код не исполняются.

### Учёт архива

`telegram.research_archive.history` читает видимые записи в пределах синхронизированной истории, учитывает версии основной очереди, ручные результаты и сравнительные прогоны. Для запуска вне очереди отметка `benchmark-complete` привязана к реальному временному ходу с отрицательной редакцией, поколению источника, эпохе отзыва, отпечатку целой публикации и версии политики. Отдельная метка `memory-seed` хранит отложенное действие и не закрывает публикацию в очереди. Ни одно начало попытки само по себе не доказывает завершения.

Функция `with_legacy` сверяет локальный журнал старых сравнений с источником, поколением, эпохой, составом и содержимым групп. Затем `plan` выбирает следующие две необработанные записи по хронологии и при необходимости ближайшую отдельную группу с вложениями. Добавленная группа не сдвигает начало выборки. Для ручного повтора явно выбрать нужную запись и записать новую попытку. Старые сравнения учитываются при планировании экспериментов. Автопропуск в основной очереди возможен только при наличии полноценного сохранённого разбора точной группы. Проверки на одной публикации не оценивают полноту отбора во всём архиве.

### Обратимая очистка доски

Закрытый снимок `research-archive-{workspace}.json` рядом с журналом отзывов задаёт архив представления владельца. Формат содержит `version` равную 1, строковый UUID `workspace` и массив `events` со значениями `card_key` для всех видимых событий без повторов. Создавать атомарно из проверенного представления под блокировкой источника. При обновлении сохранять прежние ключи. Архив применяется после формирования устойчивых идентификаторов и до выбора названия, версии предложения и решения. Повторы следуют за исходным событием.

Для восстановления скрытых карточек вернуть предыдущий снимок или, если его не было, переместить текущий файл в закрытую резервную папку. Обновить страницу и сверить счётчики. Память проектов, оценки, исходные сообщения, экран разбора очереди и позиция чтения независимы от архива доски. При развёртывании обновлять API и считыватель вместе, поскольку оба проверяют принадлежность медиа карточке.

### Гибридный разбор в режиме отбора

Сначала Codex сопоставляет публикацию с независимыми описаниями подтверждённых проектов, их решениями и незакрытыми вопросами. Второй проход берёт пропущенные проекты и ищет применение от конкретных приёмов из публикации. Пустой результат допустим. Дальше идут проверка по контексту, исследование проекта и итоговое решение. Пакеты делят длинные запросы, число карточек определяется доказательствами. Исключённые проекты не входят в новый отбор. Смена состава во время исследования отменяет устаревшую выдачу.

Для разбора вложений включить ранее описанный режим медиа на обоих концах. Для чтения внешних материалов использовать список разрешённых доменов `SECOND_BRAIN_DOCUMENT_HOSTS` или задать `SECOND_BRAIN_PUBLIC_LINKS_SOURCE` для конкретного UUID, если допустимы публичные HTTPS-запросы к сайтам из постов. Заданный список доменов приоритетен. Это отдельное разрешение от автоматического продвижения очереди. Читаются размеченные ссылки и явные HTTPS-адреса из выбранного блока, без ссылок из родительского сообщения. В режиме OCR выводы по ссылкам и распознанный текст передаются вместе.

На публикацию рассматриваются первые 12 уникальных адресов. Остальные получают статус limit. Адреса с параметрами, закрытые ссылки Telegram и недопустимые адреса не загружаются. Для корня репозитория GitHub сначала запрашивается README. Текст внешнего материала ограничен, в модель уходит до 3600 символов на адрес. Проверяйте references и coverage при разборе пропуска. Ошибка чтения, блокировка и недоступные медиа не дают оснований цитировать их содержимое. Изменение материала меняет привязку сохранённых этапов.

Для экранов и концептов независимый критик получает исходные и предлагаемые строки в виде двух пар макетов шириной 375 и 720 пикселей. Нужен доступный шрифт из списка в trial_images.py. Без него доступна только оценка текста. После возражения разрешена одна правка с неизменной исходной стороной и повторная слепая оценка. Нерешённое возражение исключает автоматический вывод на ревью. Иллюстрация не подтверждает работу приложения.

Для повторного сохранённого эксперимента использовать отдельный положительный benchmark_revision, уникальный в пределах исходной записи. Скрытие предыдущих карточек не стирает историю и решения. Запись опыта не изменяет позицию текущей очереди.

### Практики и перспективные идеи

В адаптивном режиме разбор публикации проходит пять этапов.

1. Codex выделяет из текста, наблюдений по медиа и доступных документов отдельные приёмы. Для каждого нужна проверяемая цитата в конкретном фрагменте. Необработанные ссылки и обрезанные документы остаются помеченными в разборе источника. Обычный обработчик ссылок GitHub читает доступный фрагмент README. Изучение полного снимка репозитория выполняется отдельно, по зафиксированной версии и без запуска его кода.
2. Два прохода сопоставляют практики с актуальными проектами с привязкой Codex. Второй может дать дополнительные механизмы для уже отобранного проекта. Повтор с ограничением на прежние проекты использует только их. Размер партии задаёт размер страницы, не лимит результатов.
3. Для каждой гипотезы отбор учитывает новую возможность, качество, время или риск. Гипотезы одного проекта рассматриваются вместе с кодом, тестами, документацией, активной работой и решениями владельца. Разные действия по одной практике могут выжить независимо. Несовпавшие основания не дают карточки.
4. Для подходящих сценариев запускается изолированный пример. Пробу интерфейса оценивает отдельный критик. Для алгоритмов доступны ограниченные локальные замеры. Для правил два независимых запроса получают одинаковые вымышленные примеры, каждый видит только свою версию правила. Ожидаемые ответы скрыты и сравниваются локально. Модель, которая предложила правило, задаёт и примеры, поэтому даже успешная проба не измеряет выигрыш в рабочей системе. Произвольный код из источников или ответов модели не запускается.
5. Независимый отбор сравнивает результаты и предыдущие решения. При отсутствии пробы или неоднозначном результате проверяемая идея остаётся в «Перспективных идеях». Ошибки оснований, повторы, отклонённые макеты и варианты на будущее без текущего сценария не требуют внимания. Для автоматического перевода перспективной идеи на ревью нужна свежая проверка при наступлении условия. Вручную владелец может перенести её сразу, отложить или отклонить. Счётчик на вкладке проекта включает только ревью.

Запись с массивом `ideas` хранит результат и основания отдельно для каждой пары «проект и действие». Исторические записи читаются по прежней схеме. Редакция сравнительного прогона отделена от рабочей очереди. Остановка на дневном лимите сохраняет завершённые этапы, срок действия и состав входных данных проверяются повторно. Обновление Web и API само по себе не включает фоновый разбор.

### Учёт расхода исследований Codex

В разделе «Исследования → Расход» показываются вызовы в рамках исходного сообщения и технической редакции запуска, в том числе без рекомендаций. Ссылка из карточки фильтрует все запуски исходного сообщения. Последние накопительные значения от `thread/tokenUsage/updated` сохраняются по идентификатору треда и хода, когда обработчик получает ответ или прерывается. Кеш учитывается в составе входных токенов, reasoning — в составе выходных. Суммы с отсутствующими или незавершёнными измерениями помечаются неполными. Снимки лимитов от `account/rateLimits/read` показывают общий аккаунт в соответствующих окнах, учитывают активность всех чатов, и не используются для расчёта стоимости токена. Если идентичность аккаунта или окно сброса не совпадают, сравнение не рассчитывается. Результаты ранних исследований имеют только квитанции вызовов, без восстановленных токенов.

В настройках исследований можно задать `call_budget` и `token_budget`. Значение 0 отключает соответствующий бюджет. Токены считаются по телеметрии, отсутствующие величины не оцениваются. Проверка выполняется перед каждым новым вызовом. Один уже оплачиваемый вызов способен превысить потолок. Действует также прежний дневной лимит. Бюджет не входит в подпись кеша основного исследования и изменение значения позволяет переиспользовать завершённые этапы. В проверке возврата отложенной идеи бюджет привязан к стабильной партии запросов, завершённые этапы сохраняются отдельно от итогового решения. При изменении содержимого партии или проекта требуется новая проверка. Для локальных сравнительных сценариев необходимо использовать тот же recorder и проверку бюджета в permit; текущий лаунчер сравнительного №93 обновлён. Лимит аккаунта и бюджет исследования — независимые показатели.
