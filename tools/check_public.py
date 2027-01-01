"""Check staged files or outgoing Git commits without printing their contents."""

import argparse
import posixpath
import re
import subprocess
from functools import lru_cache
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

LOCAL_DIRS = {".codex", ".agents", ".aws", ".local", ".superpowers", "backups",
              "logs", "exports", "__pycache__", "node_modules"}
LOCAL_FILES = re.compile(
    r"(?i)(?:\.env(?:\..*)?|.*\.(?:session|sqlite|db).*|"
    r".*\.(?:pem|pfx|key|log|sbk|sbp)|id_(?:rsa|ed25519)|credentials\.json)$"
)
SECRET_PATTERNS = (
    re.compile(rb"SECOND_BRAIN_" + rb"FAKE_SECRET"),
    re.compile(rb"second-brain/telegram-session/v1\x00"),
    re.compile(rb"second-brain/restore-proof/v1\x00"),
    re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(rb'(?i)"token"\s*:\s*"[a-f0-9]{64}"'),
    re.compile(rb"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(rb"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16})\b"),
    re.compile(rb"(?<!\d)\d{7,15}:[A-Za-z0-9_-]{32,}(?![\w-])"),
    re.compile(
        rb"(?im)^[ \t]*(?:[A-Z0-9_]*_(?:TOKEN|SECRET|API_KEY|PASSWORD)|"
        rb"TOKEN|SECRET|API_KEY|PASSWORD)[ \t]*=[ \t]*['\"]?[^\s'\"#]+"
    ),
)
MARKDOWN_LINKS = re.compile(
    r"\[[^\]\n]*\]\(\s*(<[^>\n]+>|[^\s)]+)|"
    r"^ {0,3}\[[^\]\n]+\]:\s*(<[^>\n]+>|[^\s]+)",
    re.MULTILINE,
)


def git(*args):
    return subprocess.run(
        ["git", *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


@lru_cache(maxsize=512)
def read_blob(oid):
    # The same immutable blob occurs in many trees. Check each path and link separately.
    return git("cat-file", "blob", oid)


def possible_secret(data):
    return any(pattern.search(data) for pattern in SECRET_PATTERNS)


def entries(commit=None):
    if commit:
        raw = git("ls-tree", "-rz", commit)
    else:
        raw = git("ls-files", "--stage", "-z")
    for row in raw.split(b"\0"):
        if not row:
            continue
        meta, name = row.split(b"\t", 1)
        parts = meta.decode("ascii").split()
        mode = parts[0]
        oid = parts[-1] if commit else parts[1]
        if not commit and parts[2] != "0":
            raise ValueError("unmerged Git index")
        yield name.decode("utf-8"), mode, oid


def forbidden(path, mode):
    parts = PurePosixPath(path.lower()).parts
    if mode not in {"100644", "100755"} or set(parts[:-1]) & LOCAL_DIRS:
        return True
    name = parts[-1]
    return name != ".env.example" and bool(LOCAL_FILES.fullmatch(name))


def bad_link(path, link, names):
    link = link.strip("<>")
    try:
        url = urlsplit(link)
    except ValueError:
        return True
    if url.scheme in {"http", "https", "mailto"}:
        return False
    target = unquote(url.path)
    if url.scheme or url.netloc or target.startswith("/") or "\\" in target:
        return True
    if not target:
        return False
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
    return resolved not in names and not any(
        name.startswith(resolved + "/") for name in names
    )


def check_tree(commit=None, *, check_links=True):
    files = list(entries(commit))
    names = {path for path, _, _ in files}
    for path, mode, oid in files:
        # A suspicious filename can itself contain a secret.
        if possible_secret(path.encode("utf-8")):
            yield "possible secret in Git path"
            continue
        if forbidden(path, mode):
            yield f"forbidden path {path!r}"
            continue
        data = read_blob(oid)
        if possible_secret(data):
            yield f"possible secret in {path!r}"
        if check_links and path.lower().endswith(".md"):
            for match in MARKDOWN_LINKS.finditer(data.decode("utf-8")):
                if bad_link(path, match.group(1) or match.group(2), names):
                    yield f"invalid relative link in {path!r}"


def outgoing_commits(since):
    if since:
        base = git("rev-parse", "--verify", "--end-of-options", since + "^{commit}")
        git("merge-base", "--is-ancestor", base.decode().strip(), "HEAD")
        return git("rev-list", "HEAD", "^" + base.decode().strip()).decode().split()
    return git("rev-list", "HEAD").decode().split()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", action="store_true", help="check commits on HEAD")
    parser.add_argument("--since", help="exclude a published ancestor from history")
    args = parser.parse_args()
    if args.since and not args.history:
        parser.error("--since requires --history")
    try:
        if args.history:
            tip = git("rev-parse", "HEAD").decode().strip()
            problems = []
            for commit in outgoing_commits(args.since):
                if possible_secret(git("cat-file", "commit", commit)):
                    problems.append(f"{commit[:12]} possible secret in commit metadata")
                problems.extend(
                    f"{commit[:12]} {problem}"
                    for problem in check_tree(commit, check_links=commit == tip)
                )
        else:
            problems = list(check_tree())
    except (subprocess.CalledProcessError, ValueError):
        print("Public check could not read the Git index or requested history.")
        return 2
    if problems:
        print("\n".join(problems))
        return 1
    print("Public check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
