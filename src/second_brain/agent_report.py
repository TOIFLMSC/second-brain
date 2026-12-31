"""Deterministic daily and weekly summaries of authorized numeric memory telemetry."""

import argparse
import asyncio
import json
import os
import sqlite3
import statistics
import subprocess
import time as clock
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from second_brain.agent_memory import connection, digest
from second_brain.agent_metrics import collect, ensure, exclude, now_ms


def bounds(kind: str, zone: ZoneInfo, anchor: date | None = None) -> tuple[int, int, date, date]:
    today = anchor or datetime.now(zone).date()
    if kind == "daily":
        end, start = today, today - timedelta(days=3 if today.weekday() == 0 else 1)
    elif kind == "weekly":
        end = today - timedelta(days=today.weekday())
        start = end - timedelta(days=7)
    elif kind == "today":
        start, end = today, today + timedelta(days=1)
    else:
        raise ValueError("Unknown period")
    begin_ms = int(datetime.combine(start, time.min, zone).timestamp() * 1000)
    end_ms = int(datetime.combine(end, time.min, zone).timestamp() * 1000)
    if kind == "today" and anchor is None:
        end_ms = min(end_ms, now_ms())
    return begin_ms, end_ms, start, end


def sum_known(values: list[int | None]) -> int | None:
    return (
        sum(v for v in values if v is not None)
        if values and all(v is not None for v in values)
        else None
    )


def median(values: list[int | float | None]) -> float | None:
    valid = [v for v in values if v is not None]
    return round(float(statistics.median(valid)), 2) if valid else None


def aggregates(db: Path, begin: int, end: int) -> dict:
    with connection(db) as conn:
        ensure(conn)
        settings = dict(conn.execute("SELECT * FROM metric_settings").fetchone())
        projects = {
            r["id"]: Path(r["root"]).name for r in conn.execute("SELECT id,root FROM scope")
        }
        excluded = {r[0] for r in conn.execute("SELECT session FROM metric_excluded")}
        # Native root completion determines day membership. Child turns may have
        # separate start/end boundaries, but all contribute to their root task.
        all_turns = [
            dict(r)
            for r in conn.execute(
                """SELECT t.* FROM metric_turn t JOIN metric_turn p
               ON t.project=p.project AND t.root_session=p.session AND t.root_turn=p.turn
               WHERE p.session=p.root_session AND p.turn=p.root_turn
               AND p.ended_ms>=? AND p.ended_ms<?""",
                (begin, end),
            )
            if r["root_session"] not in excluded and r["session"] not in excluded
        ]
        members = {
            (r["project"], r["session"]): dict(r)
            for r in conn.execute("SELECT * FROM metric_member")
        }

        # Forked sessions can contain replayed history with the same turn UUID.
        # Use the earliest known owner of that native turn.
        def owner(row):
            member = members.get((row["project"], row["session"]), {})
            return member.get("created_ms") or 0, row["session"]

        roots: dict[tuple, tuple] = {}
        candidates = [
            dict(r)
            for r in conn.execute(
                """SELECT p.project,p.session,p.root_session,p.turn,p.root_turn
                FROM metric_turn p WHERE p.session=p.root_session AND p.turn=p.root_turn
                AND EXISTS (SELECT 1 FROM metric_turn q WHERE q.project=p.project
                  AND q.turn=p.turn AND q.session=q.root_session AND q.turn=q.root_turn
                  AND q.ended_ms>=? AND q.ended_ms<?)""",
                (begin, end),
            )
            if r["session"] not in excluded
        ]
        for r in sorted(candidates, key=owner):
            roots.setdefault(
                (r["project"], r["turn"]), (r["project"], r["root_session"], r["root_turn"])
            )
        parent_keys = set(roots.values())
        turns: dict[tuple, list[dict]] = defaultdict(list)
        for r in all_turns:
            key = (r["project"], r["root_session"], r["root_turn"])
            if key in parent_keys:
                turns[key].append(r)
        for key, group in turns.items():
            distinct: dict[str, dict] = {}
            for r in sorted(group, key=lambda x: (x["session"] != key[1], owner(x))):
                distinct.setdefault(r["turn"], r)
            turns[key] = list(distinct.values())
        earliest = min((r["started_ms"] or begin for r in all_turns), default=begin)
        latest = max((r["ended_ms"] for r in all_turns), default=end)
        hooks = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM metric_hook WHERE occurred_ms>=? AND occurred_ms<?",
                (min(begin, earliest) - 60_000, max(end, latest) + 60_000),
            )
            if r["session"] not in excluded
        ]
        collection = {
            r["project"]: dict(r) for r in conn.execute("SELECT * FROM metric_collection")
        }
    hook_groups: dict[tuple, list[dict]] = defaultdict(list)
    by_turn = {
        (r["project"], r["root_session"], r["turn"]): key
        for key, group in turns.items()
        for r in group
    }
    unmatched: Counter[str] = Counter()
    for h in hooks:
        hook_key = by_turn.get((h["project"], h["session"], h["turn"]))
        if hook_key:
            hook_groups[hook_key].append(h)
        elif begin <= h["occurred_ms"] < end:
            unmatched[h["project"]] += 1
    rows_by_project: dict[str, list[dict]] = defaultdict(list)
    for key, group in turns.items():
        parent = next(
            (r for r in group if r["session"] == r["root_session"] and r["turn"] == r["root_turn"]),
            None,
        )
        if not parent:
            continue
        receipts = hook_groups[key]
        primary = [
            h for h in receipts if h["event"] == "UserPromptSubmit" and h["audience"] == "main"
        ]
        mode = primary[-1]["mode"] if primary else "unknown"
        sources = [ref for h in receipts for ref in json.loads(h["refs_json"])]
        totals = {
            name: sum_known([r[name] for r in group])
            for name in ("input_tokens", "cached_tokens", "output_tokens", "total_tokens")
        }
        present = {r["session"] for r in group}
        missing_child = False
        for member in members.values():
            if (
                member["project"] != key[0]
                or member["root_session"] != key[1]
                or member["session"] == key[1]
            ):
                continue
            if member["active_root"] == key[2]:
                missing_child = True
            if member["session"] not in present:
                overlaps = (
                    member["created_ms"] is None
                    or member["created_ms"] <= parent["ended_ms"] + 1000
                ) and (
                    member["updated_ms"] is None
                    or parent["started_ms"] is None
                    or member["updated_ms"] + 1000 >= parent["started_ms"]
                )
                if overlaps and (
                    not member["available"] or member["truncated"] or member["active_root"]
                ):
                    missing_child = True
        partial_tokens = sum(r["total_tokens"] or 0 for r in group)
        if missing_child:
            totals = dict.fromkeys(totals)
        fresh = (
            totals["input_tokens"] - totals["cached_tokens"]
            if totals["input_tokens"] is not None and totals["cached_tokens"] is not None
            else None
        )
        stops = [h for h in receipts if h["event"] in ("Stop", "SubagentStop")]
        rows_by_project[key[0]].append(
            dict(
                mode=mode,
                ended_ms=parent["ended_ms"],
                status=parent["status"],
                model=parent["model"] or "unknown",
                effort=parent["effort"] or "unknown",
                duration_ms=parent["duration_ms"],
                first_token_ms=parent["first_token_ms"],
                **totals,
                partial_tokens=partial_tokens if totals["total_tokens"] is None else 0,
                incomplete_child=missing_child,
                fresh_tokens=fresh,
                tool_calls=sum(r["tools"] for r in group),
                child_turns=len(group) - 1,
                hook_events=len(receipts),
                context_events=sum(h["context_chars"] > 0 for h in receipts),
                context_chars=sum(h["context_chars"] for h in receipts),
                hook_ms=sum(h["hook_ms"] for h in receipts),
                delivered=len(sources),
                shared=sum(ref["kind"] == "shared" for ref in sources),
                refs=sorted({ref["id"] for ref in sources}),
                stop_events=len(stops),
                stored=sum(h["stored"] == 1 for h in stops),
            )
        )
    result = {
        "started_ms": settings["started_ms"],
        "backfill_ms": settings["backfill_ms"],
        "start_ms": begin,
        "end_ms": end,
        "projects": [],
        "summary": {},
    }

    def summarize(rows: list[dict]) -> dict:
        complete = [r for r in rows if r["status"] == "completed"]
        c = [r for r in rows if r["mode"] == "C"]
        token_rows = [r for r in rows if r["total_tokens"] is not None]
        source_counts = Counter(ref for r in c for ref in r["refs"])
        return {
            "turns": len(rows),
            "completed": len(complete),
            "aborted": len(rows) - len(complete),
            "c_turns": len(c),
            "unknown_turns": sum(r["mode"] == "unknown" for r in rows),
            "token_coverage": len(token_rows),
            "partial_tokens": sum(r["partial_tokens"] for r in rows),
            "incomplete_children": sum(r["incomplete_child"] for r in rows),
            "duration_coverage": sum(r["duration_ms"] is not None for r in rows),
            "total_tokens": sum(r["total_tokens"] for r in token_rows),
            "input_tokens": sum(
                r["input_tokens"] for r in token_rows if r["input_tokens"] is not None
            ),
            "cached_tokens": sum(
                r["cached_tokens"] for r in token_rows if r["cached_tokens"] is not None
            ),
            "fresh_tokens": sum(
                r["fresh_tokens"] for r in token_rows if r["fresh_tokens"] is not None
            ),
            "output_tokens": sum(
                r["output_tokens"] for r in token_rows if r["output_tokens"] is not None
            ),
            "wall_ms": sum(r["duration_ms"] for r in rows if r["duration_ms"] is not None),
            "median_ms": median([r["duration_ms"] for r in complete]),
            "median_first_ms": median([r["first_token_ms"] for r in complete]),
            "tool_calls": sum(r["tool_calls"] for r in rows),
            "child_turns": sum(r["child_turns"] for r in rows),
            "c_token_coverage": sum(r["total_tokens"] is not None for r in c),
            "c_total_tokens": sum(r["total_tokens"] or 0 for r in c),
            "c_fresh_tokens": sum(r["fresh_tokens"] or 0 for r in c),
            "c_median_fresh": median([r["fresh_tokens"] for r in c]),
            "c_median_ms": median([r["duration_ms"] for r in c]),
            "c_models": dict(Counter(r["model"] + "/" + r["effort"] for r in c)),
            "c_hits": sum(r["delivered"] > 0 for r in c),
            "c_deliveries": sum(r["delivered"] for r in c),
            "c_shared": sum(r["shared"] for r in c),
            "c_repeated_refs": sum(n > 1 for n in source_counts.values()),
            "c_hook_events": sum(r["hook_events"] for r in c),
            "c_hook_ms": sum(r["hook_ms"] for r in c),
            "c_context_chars": sum(r["context_chars"] for r in c),
            "c_stop_events": sum(r["stop_events"] for r in c),
            "c_stored": sum(r["stored"] for r in c),
        }

    all_rows = []
    for pid, name in sorted(projects.items(), key=lambda x: x[1]):
        rows = rows_by_project[pid]
        all_rows.extend(rows)
        audit = collection.get(pid, {})
        result["projects"].append(
            {
                "name": name,
                **summarize(rows),
                "unmatched_hooks": unmatched[pid],
                "collection": {
                    k: audit.get(k)
                    for k in (
                        "sampled_ms",
                        "eligible",
                        "processed",
                        "missing",
                        "truncated",
                        "skipped",
                    )
                },
            }
        )
    result["summary"] = summarize(all_rows)
    result["summary"]["unmatched_hooks"] = sum(unmatched.values())
    return result


def fmt(value: Any) -> str:
    return "—" if value is None else f"{value:,.0f}".replace(",", " ")


def sec(value: Any) -> str:
    return "—" if value is None else f"{value / 1000:.1f}".replace(".", ",")


def markdown(
    data: dict, prior: dict, kind: str, start: date, end: date, zone: ZoneInfo, incomplete: bool
) -> str:
    summary = data["summary"]
    title = {"daily": "Дневная", "weekly": "Недельная", "today": "Текущая"}[kind]
    last = end - timedelta(days=1)
    began = datetime.fromtimestamp(data["started_ms"] / 1000, zone)
    lines = [
        f"# {title} сводка памяти Second Brain · {start} — {last}",
        "",
        f"Период по {zone.key}. Непрерывный учёт хуков с {began:%d.%m.%Y %H:%M}.",
        "",
        "Сбор не завершён, цифры по последним доступным записям."
        if incomplete
        else "Агрегаты рассчитаны локально из журналов Codex и событий памяти.",
        "",
    ]
    if data["start_ms"] < data["started_ms"]:
        lines += [
            (
                "Период частично или полностью предшествует запуску мониторинга. "
                "Для старых ходов наличие режима C неизвестно."
            ),
            "",
        ]
    if data["start_ms"] < data["backfill_ms"]:
        backfill = datetime.fromtimestamp(data["backfill_ms"] / 1000, zone)
        lines += [
            f"До {backfill:%d.%m.%Y %H:%M} журнал не импортировался. Охват периода частичный.",
            "",
        ]
    lines += [
        (
            f"**Ходы** — {summary['turns']}, завершены {summary['completed']}, "
            f"прерваны {summary['aborted']}. Режим C подтверждён для {summary['c_turns']}."
        ),
        (
            f"**Расход** — {fmt(summary['total_tokens'])} токенов "
            f"(полное измерение {summary['token_coverage']}/{summary['turns']} ходов), "
            f"некэшированный вход {fmt(summary['fresh_tokens'])}, "
            f"кэшированный вход {fmt(summary['cached_tokens'])}."
        ),
        (
            f"**Время** — {sec(summary['wall_ms'])} с суммарно по "
            f"{summary['duration_coverage']}/{summary['turns']} ходам, "
            f"медиана завершённого хода {sec(summary['median_ms'])} с."
        ),
        (
            f"**Режим C** — память доставлена в {summary['c_hits']}/{summary['c_turns']} ходах, "
            f"{summary['c_deliveries']} записей, включая {summary['c_shared']} общих практик. "
            f"Повторно доставлено {summary['c_repeated_refs']} разных записей."
        ),
        (
            f"**Фиксация результатов** — {summary['c_stored']}/{summary['c_stop_events']} событий остановки "
            "дали допустимый короткий отчёт. Формирование отчёта не является оценкой правильности решения."
        ),
        f"**Вызовы инструментов** — {summary['tool_calls']}; дочерних ходов {summary['child_turns']}.",
        (
            f"**Неполное покрытие** — известно как минимум {fmt(summary['partial_tokens'])} токенов "
            f"из неполных задач; {summary['incomplete_children']} задач с неопределённым "
            "покрытием дочерних агентов. Эти значения отдельно от полной суммы."
        ),
        "",
        "| Проект | Ходы (C) | Токены¹ | Вход без кэша¹ | Медиана, с | Память C² | Доставок |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for p in data["projects"]:
        lines.append(
            f"| {p['name']} | {p['turns']} ({p['c_turns']}) | "
            f"{fmt(p['total_tokens'])} ({p['token_coverage']}/{p['turns']}) | "
            f"{fmt(p['fresh_tokens'])} | {sec(p['median_ms'])} | "
            f"{p['c_hits']}/{p['c_turns']} | {p['c_deliveries']} |"
        )
    lines += [
        "",
        (
            "¹ Сумма только полностью измеренных родительских задач вместе с дочерними ходами. "
            "Неизвестные токены исключены из суммы, охват показан рядом. "
            "Время корневого хода включает дочерние задачи и внутренние ожидания."
        ),
        "",
        (
            "² Получение дополнительного контекста в подтверждённом режиме C. Пустая выдача "
            "допустима. Доставленная запись может оказаться нерелевантной или остаться неиспользованной."
        ),
        "",
        "## Только подтверждённый режим C",
        "",
        "| Проект | Измеренные ходы | Все токены | Вход без кэша | Медиана, с | События / время хуков, с | Повторные записи |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for p in data["projects"]:
        lines.append(
            f"| {p['name']} | {p['c_token_coverage']}/{p['c_turns']} | "
            f"{fmt(p['c_total_tokens'])} | {fmt(p['c_fresh_tokens'])} | "
            f"{sec(p['c_median_ms'])} | {p['c_hook_events']} / {sec(p['c_hook_ms'])} | "
            f"{p['c_repeated_refs']} |"
        )
    lines += [
        "",
        (
            "Время хуков измеряется отдельно, может перекрываться между агентами и не прибавляется "
            "к длительности корневого хода. Размер текстовой выдачи памяти хранится в символах; "
            "фактический расход модели учитывает её вход в общей телеметрии."
        ),
        "",
        "## Изменение относительно предыдущего периода",
        "",
    ]
    previous = prior["summary"]
    # Observational comparisons use only explicitly instrumented C tasks.
    if (
        summary["c_token_coverage"] >= 3
        and previous["c_token_coverage"] >= 3
        and set(summary["c_models"]) == set(previous["c_models"])
    ):

        def change(current: float | None, baseline: float | None) -> str:
            if current is None or baseline is None or baseline <= 0:
                return ""
            return f" ({100 * (current / baseline - 1):+.1f}%)"

        lines += [
            (
                f"Медиана некэшированного входа C: {fmt(previous['c_median_fresh'])} → "
                f"{fmt(summary['c_median_fresh'])}"
                + change(summary["c_median_fresh"], previous["c_median_fresh"])
                + "."
            ),
            f"Медиана времени C: {sec(previous['c_median_ms'])} → {sec(summary['c_median_ms'])} с"
            + change(summary["c_median_ms"], previous["c_median_ms"])
            + ".",
            "Наблюдательное сравнение разных задач, причинный выигрыш неизвестен.",
        ]
    else:
        lines.append("Пока недостаточно сопоставимых измеренных ходов C для сравнения периодов.")
    lines += [
        "",
        (
            "Контрольная точка прежнего парного эксперимента на 24 задачах: "
            "C снизил все токены на 17,8%, некэшированный вход на 39,2%, обращения к коду на 27,4%; "
            "суммарное время увеличилось на 20,8%. Это ориентир из отдельного бенчмарка, "
            "а экономию текущей недели можно вывести только из нового сопоставимого A/C эксперимента."
        ),
        "",
        "## Покрытие сбора",
        "",
        (
            f"Не привязанных к завершённым ходам событий памяти за период: {summary['unmatched_hooks']}. "
            "Они могут относиться к активным задачам, сжатию контекста или ещё не записанным журналам."
        ),
        "",
        "| Проект | Проверено сессий | Недоступно | Ограниченных хвостов | Пропущено строк |",
        "|---|---:|---:|---:|---:|",
    ]
    for p in data["projects"]:
        c = p["collection"]
        lines.append(
            f"| {p['name']} | {fmt(c['eligible'])} | {fmt(c['missing'])} | "
            f"{fmt(c['truncated'])} | {fmt(c['skipped'])} |"
        )
    lines += [
        "",
        (
            "Сбор читает числовые и служебные события, не сохраняет текст переписки и команд. "
            "При первом чтении больших журналов используется ограниченный хвост; старые "
            "неполные данные не считаются нулевым расходом."
        ),
        "",
    ]
    return "\n".join(lines)


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{os.getpid()}.tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def report_binding(db: Path, owner: str) -> str:
    with connection(db) as conn:
        grants = [
            tuple(r) for r in conn.execute("SELECT id,root,account,grant_id FROM scope ORDER BY id")
        ]
    if not owner or not grants or any(not row[3] for row in grants):
        raise PermissionError("Missing report binding")
    return digest(json.dumps([owner, grants]))


def delivery_binding(db: Path, state: Path, session: str) -> str:
    with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as conn:
        row = conn.execute(
            "SELECT creator_account_id FROM threads WHERE id=? AND memory_mode='enabled'",
            (session,),
        ).fetchone()
    if not row or not row[0]:
        raise PermissionError("Missing report thread owner")
    return report_binding(db, row[0])


def make_report(
    db: Path, output: Path, kind: str, timezone: str, incomplete: bool, binding: str | None = None
) -> Path:
    zone = ZoneInfo(timezone)
    begin, end, start, last = bounds(kind, zone)
    current = aggregates(db, begin, end)
    width = end - begin
    prior = aggregates(db, begin - width, begin)
    name = f"{start.isoformat()}-{kind}"
    payload = {
        "binding": binding,
        "period": kind,
        "timezone": timezone,
        "start": str(start),
        "end_exclusive": str(last),
        "incomplete_collection": incomplete,
        "current": current,
        "previous": prior,
    }
    path = output / (name + ".md")
    body = markdown(current, prior, kind, start, last, zone, incomplete)
    payload["markdown_digest"] = digest(body)
    atomic_write(path, body)
    atomic_write(
        output / (name + ".json"), json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    )
    return path


def prepared_report(
    output: Path, kind: str, timezone: str, binding: str, wait_seconds: int = 300
) -> tuple[Path, str]:
    """Wait for the account-checked local collector, without starting a second app-server."""
    zone = ZoneInfo(timezone)
    today = datetime.now(zone).date()
    _, _, start, end = bounds(kind, zone, today)
    path = output / f"{start.isoformat()}-{kind}.md"
    receipt = path.with_suffix(".json")
    deadline = clock.monotonic() + wait_seconds
    while True:
        # The collector writes the JSON last, after atomically publishing the Markdown.
        if receipt.is_file() and path.is_file():
            published = datetime.fromtimestamp(receipt.stat().st_mtime, zone)
            if published.date() == today and path.stat().st_mtime_ns <= receipt.stat().st_mtime_ns:
                data = json.loads(receipt.read_text(encoding="utf8"))
                if (
                    data["period"] == kind
                    and data["timezone"] == timezone
                    and data["start"] == str(start)
                    and data["end_exclusive"] == str(end)
                    and data["incomplete_collection"] is False
                    and data.get("binding") == binding
                ):
                    body = path.read_text(encoding="utf8")
                    if data.get("markdown_digest") == digest(body):
                        return path, body
        if clock.monotonic() >= deadline:
            raise TimeoutError("No fresh report for this period")
        clock.sleep(2)


def desktop_executable() -> Path:
    """A scheduled Windows process has no Desktop CLI alias in PATH."""
    command = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    location = subprocess.check_output(
        [
            str(command),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "(Get-AppxPackage -Name OpenAI.Codex).InstallLocation",
        ],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=15,
        text=True,
    ).strip()
    if not location or not Path(location).is_absolute():
        raise ValueError("Missing Codex Desktop package")
    return (Path(location) / "app/resources/codex.exe").resolve(strict=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    for name in ("db", "state", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--period", choices=["daily", "weekly", "today"], default="today")
    parser.add_argument("--timezone", default="Europe/Moscow")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--collect-only", action="store_true")
    mode.add_argument("--read-prepared", action="store_true")
    parser.add_argument("--exclude-current", action="store_true")
    args = parser.parse_args()
    if not args.read_prepared and args.codex is None and os.name != "nt":
        parser.error("Collection requires --codex")
    if args.exclude_current and os.environ.get("CODEX_THREAD_ID"):
        exclude(args.db, [os.environ["CODEX_THREAD_ID"]], "report delivery")
    if args.read_prepared:
        try:
            reader = delivery_binding(args.db, args.state, os.environ["CODEX_THREAD_ID"])
            path, body = prepared_report(args.output, args.period, args.timezone, reader)
            print(body)
            print(f"Saved report: {path}")
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            print("Нет свежей подтверждённой сводки за этот период.")
            raise SystemExit(2) from None
        return
    incomplete = False
    try:
        executable = args.codex or desktop_executable()
        owners: set[str] | None = set() if args.collect_only else None
        rows = asyncio.run(collect(args.db, args.state, executable, owners))
        binding = report_binding(args.db, next(iter(owners))) if owners else None
        print(json.dumps(rows, ensure_ascii=True))
    except (
        OSError,
        ValueError,
        TimeoutError,
        RuntimeError,
        KeyError,
        TypeError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ):
        # Do not display previous-account data when identity/binding verification
        # or the required collection cannot be completed.
        print("Collection unavailable. No report generated; retry when local Codex is available.")
        raise SystemExit(2) from None
    path = make_report(args.db, args.output, args.period, args.timezone, incomplete, binding)
    if not args.collect_only:
        print(path.read_text(encoding="utf8"))
        print(f"Saved report: {path}")
    if incomplete:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
