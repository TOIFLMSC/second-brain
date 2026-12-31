"""Collect bounded evidence from the working tree. Never execute repository code."""

import csv
import json
import os
import re
import stat
from collections import Counter, deque
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from uuid import UUID

from second_brain.analysis.redaction import DISCLOSURE, LOCAL_PATH, PRIVATE_TEXT

CODE = {
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".cs",
    ".cpp",
    ".c",
    ".swift",
    ".rb",
    ".php",
    ".vue",
    ".sql",
    ".ps1",
    ".sh",
}
DOCS = {".md", ".mdx", ".rst", ".adoc"}
DATA = {".json", ".jsonl", ".csv", ".tsv"}
SKIP = {
    "node_modules",
    "dist",
    "build",
    "vendor",
    "target",
    "out",
    "bin",
    "obj",
    "backup",
    "backups",
    "tmp",
    "temp",
    "cache",
    "venv",
    "env",
    "logs",
    "exports",
    "__pycache__",
    "coverage",
    "playwright-report",
    "test-results",
    "site-packages",
    "private",
    "local",
    "secrets",
    "auth",
    "accounts",
    "sessions",
    "generated",
    "wheels",
    "downloads",
    "dump",
    "dumps",
}
DENY = re.compile(
    r"(?i)password|private|secret|api[_-]?key|credential|cookie|keychain|"
    r"auth\.|id_rsa|\.env|\.min\.|\.lock|backup|парол|секрет|доступы|ключи|(?:^|[._-])config[._-]"
)
STORE = re.compile(r"(?i)session|token|токен|passphrase|passwd|pwd|authorization|api[_-]?(?:hash|id)|bearer")
SENSITIVE = re.compile(
    r"(?i)BEGIN [A-Z ]*KEY|"
    r"(?:[\w.+-]+@[\w.-]+)|(?:[a-z]+://)|(?:[a-z]:[\\/])|(?:/home/|/Users/)|"
    r"(?:[\d][ \-()]*){9}|[A-Za-z0-9+/=_-]{32,}|(?:\d{1,3}\.){3}\d{1,3}"
)
MAX_BYTES = 192_000
MAX_SCAN = 12_000_000
ARTIFACTS = frozenset({"code", "test", "spec", "docs", "practice", "data", "schema"})


@dataclass(frozen=True)
class Observation:
    project: UUID | None
    kind: str
    label: str
    text: str
    started_at: float | None = None


def visible(root: Path, path: Path) -> bool:
    """Check every component below the trusted parent, including Windows attributes."""
    try:
        parts = path.relative_to(root).parts
        for name in parts:
            if name.startswith("."):
                return False
            root /= name
            attributes = getattr(root.lstat(), "st_file_attributes", 0)
            if attributes & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return False
            if root.is_symlink() or root.is_junction():
                return False
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def shareable(text: str) -> bool:
    return not re.search(
        r"(?i)-----BEGIN |" + DISCLOSURE + r"|"
        r"\b(?:insert\s+into|copy\s+\S+[^;\n]*from\s+stdin|replace\s+into|bulk\s+insert)\b",
        text,
    )


def category(path: Path) -> str | None:
    name, suffix = path.name.lower(), path.suffix.lower()
    parts = {p.lower() for p in path.parts[:-1]}
    if suffix in CODE:
        if parts & {"docs", "examples", "mockups", "prototypes", "fixtures", "samples"}:
            return None
        if parts & {"test", "tests", "e2e", "testing", "__tests__"} or re.search(
            r"(^test|[._-](test|spec)[._-]|tests?\.)", name
        ):
            return "test"
        if suffix == ".sql" or "migrations" in parts or "schema" in name:
            return "schema"
        return "code"
    if suffix in DOCS:
        if name in {
            "agents.md",
            "agents.override.md",
            "skill.md",
            "contributing.md",
            "workflow.md",
        }:
            return "practice"
        if parts & {"specs", "spec", "adr", "rfcs", "design"} or re.search(
            r"spec|requirement|design|architecture|тз|спецификац|требования", name
        ):
            return "spec"
        return "docs"
    if suffix in DATA and parts & {
        "data",
        "samples",
        "fixtures",
        "examples",
        "datasets",
        "schemas",
    }:
        return "data"
    if name in {"pyproject.toml", "package.json", "cargo.toml", "makefile", "dockerfile"}:
        return "practice"
    return None


def paths(root: Path, excluded: set[Path]) -> Iterator[tuple[Path, str]]:
    todo = deque([root])
    seen = 0
    while todo and seen < 12_000:
        parent = todo.popleft()
        if parent in excluded or not visible(root.parent, parent):
            continue
        try:
            if parent.resolve(strict=True) != parent or parent.is_junction() or parent.is_symlink():
                continue
            with os.scandir(parent) as entries:
                children = sorted(
                    islice(entries, min(2000, 12_000 - seen)), key=lambda e: e.name.lower()
                )
            seen += len(children)
            for entry in children:
                name = entry.name
                if (
                    name.startswith(".")
                    or name.lower() in SKIP
                    or DENY.search(name)
                    or len(name) > 100
                    or not name.isprintable()
                    or entry.is_symlink()
                ):
                    continue
                child = parent / name
                rel = child.relative_to(root)
                # Limit the exception to named tests, never stores, data or directories.
                if STORE.search(name) and not (
                    child.suffix.lower() in CODE - {".sql"} and entry.is_file(follow_symlinks=False)
                    and re.fullmatch(r"(?i)test[_-](?:sessions?|tokens?)[_-][a-z][\w-]+", child.stem)
                ):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if len(rel.parts) < 9 and not child.is_junction():
                        todo.append(child)
                elif entry.is_file(follow_symlinks=False) and (kind := category(rel)):
                    yield child, kind
        except (RuntimeError, OSError):
            continue


def read_text(root: Path, path: Path) -> str:
    try:
        if not visible(root, path) or path.resolve(strict=True) != path:
            return ""
        if any(p.is_symlink() or p.is_junction() for p in path.parents if p.is_relative_to(root)):
            return ""
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
            return ""
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_nlink != 1:
                return ""
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES or b"\0" in raw:
            return ""
        text = raw.decode("utf-8-sig")
        if path.suffix == ".py":
            # A type annotation in a signature carries no value. Exclude defaults,
            # string literals, comments and multiline declarations from this rule.
            text = re.sub(
                r"(?m)^[ \t]*(?:async )?def \w+\([\w.,: \t]*\)[ \t]*(?:->[ \t]*[\w.]+)?[ \t]*:[ \t]*\r?$",
                lambda m: "[…]" if not shareable(m.group()) else m.group(), text,
            )
            # A single-line header mapping a credential name to a variable can be
            # dropped before checking the remaining file for multi-line values.
            text = re.sub(
                r"""(?im)^.*\{["'](?:\w*api_key|authorization)["']:\s*(?:["']Bearer ["']\s*\+\s*)?[\w.]+\}.*$""",
                "[…]", text,
            )
        if not shareable(text):
            # A complete inline SQL string in a test can be omitted independently.
            # For SQL files or multi-line statements discard the entire file.
            if category(path.relative_to(root)) != "test":
                return ""
            text = re.sub(r"""(?im)^.*["']INSERT INTO [^\r\n]+VALUES\s*\([^\r\n]+\)["'].*$""", "[…]", text)
        return text if shareable(text) else ""
    except (OSError, RuntimeError, UnicodeError):
        return ""


def shape(path: Path, text: str) -> str:
    """Keep field names, types, and completeness only, never raw data records."""
    try:
        suffix = path.suffix.lower()
        if suffix == ".json":
            obj = json.loads(text)
            rows = obj[:100] if isinstance(obj, list) else [obj]
        elif suffix == ".jsonl":
            rows = [json.loads(line) for line in text.splitlines()[:100] if line.strip()]
        else:
            rows = list(
                islice(
                    csv.DictReader(text.splitlines(), delimiter="," if suffix == ".csv" else "\t"),
                    100,
                )
            )
        if not rows or not all(isinstance(row, dict) for row in rows):
            return ""
        fields: dict[str, Counter[str]] = {}
        for row in rows:
            for key in row:
                if (
                    len(fields) < 20
                    and isinstance(key, str)
                    and re.fullmatch(r"[A-Za-z_]\w{0,36}", key)
                    and not SENSITIVE.search(key)
                    and not DENY.search(key)
                    and not STORE.search(key)
                ):
                    fields[key] = Counter(
                        "missing" if r.get(key) in ("", None) else type(r[key]).__name__
                        for r in rows
                    )
        if fields:
            return f"Sample of {len(rows)} rows. Field types and counts " + json.dumps(fields)
    except (RecursionError, ValueError, csv.Error):
        pass
    return ""


STOP = {"the", "this", "that", "and", "you", "for", "our", "from", "with", "into", "any", "are",
        "как", "все", "что", "чтобы", "при", "это", "или", "для", "его", "даже", "если", "чем", "уже",
        "они", "вам", "там", "кто", "того", "надо", "есть", "тут", "так", "мне", "могу", "ваш", "где"}


def terms(value: str) -> set[str]:
    return {word[:6] for word in re.findall(r"[a-zа-яё]{3,}", value.casefold()) if word not in STOP}


def clean(line: str) -> str:
    if len(line) > 400 or SENSITIVE.search(line) or PRIVATE_TEXT.search(line) or LOCAL_PATH.search(line):
        return "[…]"
    return line.expandtabs(2).rstrip()


@dataclass
class Passage:
    path: Path
    kind: str
    label: str
    body: str
    symbols: set[str]
    score: int


def event_pair(ranked: list[Passage], frequency: Counter[str]) -> list[Passage]:
    """Find a test and handler sharing distinctive literal event names."""
    handlers: dict[str, list[Passage]] = {}

    def names(p: Passage) -> set[str]:
        return {
            name for name in re.findall(r"""["']([A-Za-z_][A-Za-z_0-9]{4,})["']""", p.body)
            if 2 <= frequency[name] <= 8 and ("_" in name or not name.islower())
        }

    for p in ranked:
        if p.kind == "code":
            for name in names(p):
                handlers.setdefault(name, []).append(p)
    best = 0
    pair: list[Passage] = []
    for test in ranked:
        if test.kind != "test" or not test.score:
            continue
        events = names(test)
        for name in sorted(events):
            for handler in handlers.get(name, []):
                score = test.score + handler.score + 20 * len(events & names(handler))
                if score > best:
                    best, pair = score, [test, handler]
    return pair


def materials(
    root: Path,
    project: UUID,
    query: str,
    *,
    excluded: set[Path] | None = None,
    budget: int = 38_000,
) -> list[Observation]:
    """Rank direct matches then follow shared identifiers across docs, code and tests."""
    wanted = terms(query)
    pages: list[Passage] = []
    frequency: Counter[str] = Counter()
    size = 0
    timestamps: dict[Path, int] = {}
    for path, kind in islice(paths(root, excluded or set()), 1200):
        relative = path.relative_to(root)
        name = relative.as_posix()
        if name in {"README.md", "AGENTS.md", "AGENTS.override.md", "global/workflow.md"}:
            continue
        if any(SENSITIVE.search(part) for part in relative.parts):
            continue
        text = read_text(root, path)
        try:
            timestamps[relative] = path.stat().st_mtime_ns
        except OSError:
            continue
        size += len(text.encode())
        if size > MAX_SCAN:
            break
        if not text:
            continue
        if kind == "data":
            if not (summary := shape(path, text)):
                continue
            lines = [summary]
        else:
            lines = [clean(line) for line in text.splitlines()]
        if len(lines) > 5000:
            continue
        # Overlap keeps conditions and their surrounding checks in the same excerpt.
        for start in range(0, len(lines), 18):
            group = lines[start : start + 24]
            body = "\n".join(group)
            if len(body.replace("[…]", "").strip()) < 8 or len(body) > 3000:
                continue
            end = start + len(group)
            label = f"{name} (выборка)" if kind == "data" else f"{name}:{start + 1}–{end}"
            words = terms(body)
            symbols = set(re.findall(r"\b[A-Za-z_][A-Za-z_0-9]{4,}\b", body))
            frequency.update(symbols)
            score = 3 * len(wanted & words) + 6 * len(wanted & terms(relative.stem))
            pages.append(Passage(relative, kind, label, body, symbols, score))
            if end == len(lines):
                break
    ranked = sorted(pages, key=lambda p: -p.score)
    symbols = {
        sym for p in ranked[:15] if p.score for sym in p.symbols if 2 <= frequency[sym] <= 12
    }
    for p in ranked:
        p.score += min(10, len(p.symbols & symbols) * 2)
    # Follow distinctive event, method and action names between tests and production.
    # Recently edited modules help surface work in progress in large checkouts.
    recent = set(sorted(timestamps, key=lambda p: -timestamps[p])[:12])
    events = {symbol for p in ranked if p.kind == "test" and p.score for symbol in p.symbols
              if 2 <= frequency[symbol] <= 6 and not symbol.islower()}
    for p in ranked:
        if p.kind == "code":
            p.score += min(15, len(p.symbols & events) * 8)
        if p.score and p.path in recent and p.kind in {"code", "test"}:
            p.score += 14
    # A test with checks and its production handler are stronger evidence than imports.
    for p in ranked:
        if p.score and p.kind == "test":
            p.score += min(8, len(re.findall(r"\b(?:assert|expect|verify|require)\b", p.body)) * 2)
        if p.score and p.kind == "code":
            p.score += min(5, len(re.findall(r"\b(?:if|return|case|except|catch)\b", p.body)))
    ranked.sort(key=lambda p: -p.score)
    fresh: dict[Path, Passage] = {}
    for p in ranked:
        if p.path in recent and p.score and p.kind in {"code", "test"}:
            fresh.setdefault(p.path, p)
    highlighted = sorted(fresh.values(), key=lambda p: -timestamps[p.path])[:4]
    ranked = event_pair(ranked, frequency) + highlighted + ranked
    result: list[Observation] = []
    used: Counter[Path] = Counter()
    counts: Counter[str] = Counter()
    # Preserve different kinds and files before going deeper in one file.
    for pass_number in range(3):
        for p in ranked:
            if not p.score or counts[p.kind] >= (1 if pass_number == 0 else 9):
                continue
            if used[p.path] >= (1 if pass_number < 2 else 3):
                continue
            if len(p.body) > budget or any(row.label == p.label for row in result):
                continue
            result.append(Observation(project, p.kind, p.label, p.body))
            used[p.path] += 1
            counts[p.kind] += 1
            budget -= len(p.body)
    return result
