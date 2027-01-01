"""Check staged files or outgoing Git commits without printing their contents."""

import argparse
import posixpath
import re
import subprocess
from contextlib import contextmanager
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
        ["git", "--no-replace-objects", *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


@contextmanager
def batch():
    with subprocess.Popen(
        ["git", "--no-replace-objects", "cat-file", "--batch"], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        yield process
        process.stdin.close()
        if process.stdout.read(1) or process.wait():
            raise ValueError("invalid Git batch completion")


def read_object(process, oid, kind):
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
        raise ValueError("invalid Git object ID")
    request = oid.encode("ascii")
    process.stdin.write(request + b"\n")
    process.stdin.flush()
    header = process.stdout.readline(128)
    prefix = request + b" " + kind + b" "
    size = header.removeprefix(prefix)
    if not header.startswith(prefix) or not re.fullmatch(rb"[0-9]+\n", size):
        raise ValueError("invalid Git batch header")
    length = int(size)
    data = process.stdout.read(length)
    if len(data) != length or process.stdout.read(1) != b"\n":
        raise ValueError("invalid Git batch body")
    return data


def possible_secret(data):
    return any(pattern.search(data) for pattern in SECRET_PATTERNS)


def entries(raw, *, index):
    for row in raw.split(b"\0"):
        if not row:
            continue
        meta, name = row.split(b"\t", 1)
        parts = meta.decode("ascii").split()
        mode = parts[0]
        oid = parts[1] if index else parts[-1]
        if index and parts[2] != "0":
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


def check_tree(process, secrets, links, raw, *, index, check_links=True):
    files = list(entries(raw, index=index))
    names = {path for path, _, _ in files}
    for path, mode, oid in files:
        # A suspicious filename can itself contain a secret.
        if possible_secret(path.encode("utf-8")):
            yield "possible secret in Git path"
            continue
        if forbidden(path, mode):
            yield f"forbidden path {path!r}"
            continue
        markdown = check_links and path.lower().endswith(".md")
        # Cache only the verdict and link targets. Their meaning depends on the tree.
        if oid not in secrets or (markdown and oid not in links):
            data = read_object(process, oid, b"blob")
            if oid not in secrets:
                secrets[oid] = possible_secret(data)
            if markdown:
                links[oid] = [
                    match.group(1) or match.group(2)
                    for match in MARKDOWN_LINKS.finditer(data.decode("utf-8"))
                ]
            del data
        if secrets[oid]:
            yield f"possible secret in {path!r}"
        if markdown:
            for link in links[oid]:
                if bad_link(path, link, names):
                    yield f"invalid relative link in {path!r}"


def outgoing_commits(tip, since):
    if since:
        base = git("rev-parse", "--verify", "--end-of-options", since + "^{commit}")
        git("merge-base", "--is-ancestor", base.decode().strip(), tip)
        return git("rev-list", tip, "^" + base.decode().strip()).decode().split()
    return git("rev-list", tip).decode().split()


def scan(tip: str | None, commits: list[str], index: bytes | None, *, verify=False) -> int:
    """Check the supplied snapshot. Callers managing their own snapshot verify it separately."""
    try:
        problems = []
        secrets, links = {}, {}
        with batch() as process:
            if index is not None:
                problems.extend(check_tree(process, secrets, links, index, index=True))
            for commit in commits:
                if possible_secret(read_object(process, commit, b"commit")):
                    problems.append(f"{commit[:12]} possible secret in commit metadata")
                tree = git("ls-tree", "-rz", commit)
                problems.extend(
                    f"{commit[:12]} {problem}"
                    for problem in check_tree(
                        process, secrets, links, tree, index=False, check_links=commit == tip
                    )
                )
        if verify:
            if index is not None and git("ls-files", "--stage", "-z") != index:
                raise ValueError("Git index changed during check")
            if tip is not None and git("rev-parse", "--verify", "HEAD").decode().strip() != tip:
                raise ValueError("HEAD changed during check")
    except (subprocess.CalledProcessError, OSError, OverflowError, ValueError):
        print("Public check could not read the Git index or requested history.")
        return 2
    if problems:
        print("\n".join(problems))
        return 1
    print("Public check passed.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--history", action="store_true", help="check commits on HEAD")
    modes.add_argument("--release", action="store_true", help="check index and full history")
    modes.add_argument("--daily", metavar="PUBLISHED_ANCESTOR",
                       help="check index and history since a published ancestor")
    parser.add_argument("--since", help="exclude a published ancestor from history")
    args = parser.parse_args(argv)
    if args.since is not None and not args.history:
        parser.error("--since requires --history")
    if args.daily == "":
        parser.error("--daily requires a published ancestor")
    try:
        tip = None
        commits = []
        if args.history or args.release or args.daily:
            tip = git("rev-parse", "--verify", "HEAD").decode().strip()
            if args.release and git("rev-parse", "--is-shallow-repository").strip() != b"false":
                raise ValueError("incomplete Git history")
            commits = outgoing_commits(tip, args.daily or args.since)
        index = None if args.history else git("ls-files", "--stage", "-z")
    except (subprocess.CalledProcessError, OSError, ValueError):
        print("Public check could not read the Git index or requested history.")
        return 2
    return scan(tip, commits, index, verify=True)


if __name__ == "__main__":
    raise SystemExit(main())
