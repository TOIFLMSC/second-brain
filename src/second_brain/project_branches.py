"""Read committed evidence from local Git branches without changing the checkout."""

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from second_brain.analysis.redaction import LOCAL_PATH, PRIVATE_TEXT
from second_brain.project_materials import (
    DENY,
    MAX_BYTES,
    SENSITIVE,
    SKIP,
    STORE,
    Observation,
    category,
    clean,
    shareable,
    terms,
    visible,
)

SHA = re.compile(r"[0-9a-f]{40,64}\Z")


@dataclass(frozen=True)
class Branch:
    name: str
    commit: str
    tracking: bool = False
    integration: bool = False


@dataclass(frozen=True)
class GitSnapshot:
    head: str = ""
    branches: tuple[Branch, ...] = ()
    worktrees: tuple[tuple[str, str], ...] = ()
    available: bool = False
    worktree_paths: tuple[Path, ...] = ()


def git(root: Path, *args: str, input_data: bytes | None = None) -> bytes | None:
    allowed = {"PATH", "PATHEXT", "WINDIR", "SYSTEMROOT", "COMSPEC", "HOME", "USERPROFILE", "HOMEDRIVE",
               "HOMEPATH", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "LANG", "LC_ALL"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1",
               GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false",
             "-c", f"safe.directory={root.as_posix()}", "-C", str(root), *args],
            env=env, input=input_data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False,
        )
        return result.stdout if result.returncode == 0 and len(result.stdout) <= 4_000_000 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def snapshot(root: Path) -> GitSnapshot:
    top = git(root, "rev-parse", "--show-toplevel")
    if top is None or Path(os.fsdecode(top.rstrip())).resolve() != root.resolve():
        return GitSnapshot()
    head_raw = git(root, "rev-parse", "--verify", "HEAD")
    refs = git(root, "for-each-ref", "--sort=-committerdate",
               "--format=%(objectname)%09%(refname)%09%(upstream)%09%(symref)",
               "refs/heads/", "refs/remotes/")
    if head_raw is None or refs is None:
        return GitSnapshot()
    head = head_raw.decode("ascii", errors="ignore").strip()
    if not SHA.fullmatch(head):
        return GitSnapshot()
    records = [line.split("\t") for line in refs.decode("utf-8", errors="replace").splitlines()]
    # Use locally recorded upstream/default refs. Their contents do not confirm deployment.
    defaults = {sym for _, ref, _, sym in records if ref.startswith("refs/remotes/") and sym}
    defaults.update(upstream or ref for _, ref, upstream, _ in records
                    if ref in {"refs/heads/main", "refs/heads/master", "refs/heads/trunk"})
    branches = []
    for commit, ref, _, sym in records:
        if sym:
            continue
        tracking = ref.startswith("refs/remotes/")
        name = ref.removeprefix("refs/remotes/" if tracking else "refs/heads/")
        if SHA.fullmatch(commit) and name:
            safe = (len(name) <= 160 and name.isprintable() and shareable(name) and not SENSITIVE.search(name)
                    and not PRIVATE_TEXT.search(name) and not LOCAL_PATH.search(name))
            label = name if safe else "[…]"
            branches.append(Branch(label, commit, tracking, ref in defaults))
    worktrees = []
    worktree_paths = []
    raw = git(root, "worktree", "list", "--porcelain", "-z")
    if raw is not None:
        commit = ""
        for part in raw.decode("utf-8", errors="replace").split("\0"):
            if part.startswith("worktree "):
                candidate = Path(part[9:])
                if candidate.is_absolute():
                    worktree_paths.append(candidate)
            elif part.startswith("HEAD "):
                commit = part[5:]
            elif part.startswith("branch refs/heads/") and SHA.fullmatch(commit):
                name = part.removeprefix("branch refs/heads/")
                if any(b.name == name for b in branches):
                    worktrees.append((name, commit))
    return GitSnapshot(head, tuple(branches), tuple(sorted(worktrees)), True, tuple(worktree_paths))


def scoped_worktrees(root: Path, state: GitSnapshot, workspace_root: Path,
                     excluded: set[Path]) -> tuple[Path, ...]:
    """Only registered local Git worktrees with the same common directory."""
    if not state.worktree_paths or not state.available:
        return ()
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None:
        return ()
    expected = Path(os.fsdecode(common.rstrip())).resolve()
    trusted = (workspace_root, Path.home() / ".codex" / "worktrees")
    rows = []
    for path in state.worktree_paths:
        base = next((folder for folder in trusted if path.is_relative_to(folder) and path != folder), None)
        if path == root or base is None or any(path.is_relative_to(p) or p.is_relative_to(path) for p in excluded):
            continue
        try:
            if path.resolve(strict=True) != path or not visible(base, path):
                continue
            actual = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if actual is not None and Path(os.fsdecode(actual.rstrip())).resolve() == expected:
                rows.append(path)
        except (OSError, RuntimeError):
            continue
    return tuple(dict.fromkeys(rows))


def relevant_branches(state: GitSnapshot, query: str = "", limit: int = 12) -> tuple[Branch, ...]:
    active = {commit for _, commit in state.worktrees}
    wanted = terms(query)
    return tuple(sorted(state.branches, key=lambda b: (
        not b.integration, -len(wanted & terms(b.name)), b.commit not in active, b.commit != state.head,
    ))[:limit])


def allowed_path(root: Path, name: str, excluded: set[Path]) -> bool:
    path = Path(name)
    if path.is_absolute() or path.drive or len(path.parts) > 9 or not path.parts:
        return False
    if any(part in {"..", "."} or part.startswith(".") or part.lower() in SKIP
           or DENY.search(part) or STORE.search(part) or SENSITIVE.search(part)
           or PRIVATE_TEXT.search(part) or not shareable(part)
           or not part.isprintable() or len(part) > 100 for part in path.parts):
        return False
    return not any((root / path).is_relative_to(folder) for folder in excluded)


def changed_blobs(root: Path, branch: Branch, paths: list[str]) -> dict[str, bytes]:
    if not paths:
        return {}
    tree = git(root, "ls-tree", "-l", "-z", branch.commit, "--", *paths)
    if tree is None:
        return {}
    eligible = {}
    path_set = set(paths)
    for record in tree.split(b"\0"):
        metadata, _, actual = record.partition(b"\t")
        parts = metadata.decode("ascii", errors="ignore").split()
        name = actual.decode("utf-8", errors="replace")
        if (name in path_set and len(parts) == 4 and parts[0] in {"100644", "100755"} and parts[1] == "blob"
                and SHA.fullmatch(parts[2]) and parts[3].isdigit() and int(parts[3]) <= MAX_BYTES):
            eligible[name] = (parts[2], int(parts[3]))
    requested: list[tuple[str, str, int]] = []
    total = 0
    for name in paths:
        if name in eligible:
            oid, size = eligible[name]
            if total + size <= 3_000_000:
                requested.append((name, oid, size))
                total += size
    if not requested:
        return {}
    raw = git(root, "cat-file", "--batch", input_data="".join(f"{oid}\n" for _, oid, _ in requested).encode("ascii"))
    if raw is None:
        return {}
    rows = {}
    offset = 0
    for name, oid, size in requested:
        line_end = raw.find(b"\n", offset)
        if line_end < 0 or raw[offset:line_end] != f"{oid} blob {size}".encode("ascii"):
            return {}
        start, end = line_end + 1, line_end + 1 + size
        if raw[end:end + 1] != b"\n":
            return {}
        rows[name] = raw[start:end]
        offset = end + 1
    return rows


def evidence(root: Path, project: UUID, query: str, *, state: GitSnapshot,
             excluded: set[Path], budget: int = 10000) -> list[Observation]:
    """Return relevant changed-file excerpts, identifying the exact committed branch."""
    if not state.available or not SHA.fullmatch(state.head):
        return []
    wanted = terms(query)
    if not wanted:
        return []
    candidates: list[tuple[int, Observation]] = []
    inspected = 0
    ordered = relevant_branches(state, query, limit=len(state.branches))
    seen: set[str] = {state.head}
    for branch in ordered:
        if branch.commit in seen or not SHA.fullmatch(branch.commit):
            continue
        if len(seen) > 40:
            break
        seen.add(branch.commit)
        changed = git(root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
                      "--diff-filter=AMRT", state.head, branch.commit, "--")
        if changed is None:
            continue
        paths = [name for name in changed.decode("utf-8", errors="replace").split("\0")
                 if allowed_path(root, name, excluded) and category(Path(name)) in
                 {"code", "test", "schema", "docs", "spec", "practice"}]
        paths.sort(key=lambda name: -len(wanted & terms(name)))
        reports = [name for name in paths if category(Path(name)) in {"docs", "spec", "practice"}][:8]
        selected = list(dict.fromkeys([*reports, *paths]))[:min(60, 180 - inspected)]
        inspected += len(selected)
        for name, raw in changed_blobs(root, branch, selected).items():
            if b"\0" in raw or len(raw) > MAX_BYTES:
                continue
            try:
                source = raw.decode("utf-8-sig")
            except UnicodeError:
                continue
            if not shareable(source):
                continue
            lines = [clean(line) for line in source.splitlines()][:5000]
            kind = category(Path(name))
            for start in range(0, len(lines), 18):
                excerpt = "\n".join(lines[start:start + 24])
                match = len(wanted & terms(excerpt))
                if not match or len(excerpt) > 3000 or kind is None:
                    continue
                score = match * 3 + 5 * len(wanted & terms(name))
                scope = "Основная ветка (локальный снимок)" if branch.integration else "Отслеживаемая ветка" if branch.tracking else "Ветка"
                label = f"{scope} {branch.name} @ {branch.commit} · {name}:{start + 1}–{min(len(lines), start + 24)}"
                candidates.append((score, Observation(project, kind, label, excerpt)))
        if inspected >= 180:
            break
    result = []
    used: set[str] = set()
    ranked_rows = sorted(candidates, key=lambda item: -item[0])
    # Preserve relevant reports alongside code, including conclusions from the integration ref.
    report_rows: list[Observation] = []
    report_paths = set()
    for _, row in ranked_rows:
        if row.kind not in {"docs", "spec", "practice"}:
            continue
        path = row.label.rsplit(":", 1)[0]
        if path not in report_paths:
            report_paths.add(path)
            opening = next((candidate for _, candidate in ranked_rows
                            if candidate.label.startswith(path + ":1–")), None)
            report_rows.append(opening or row)
        if len(report_rows) == 3:
            break
    for row in [*report_rows, *(row for _, row in ranked_rows)]:
        if len(row.text) <= budget and row.text not in used:
            result.append(row)
            used.add(row.text)
            budget -= len(row.text)
    return result
