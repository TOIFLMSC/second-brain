"""Mask links and detected credentials without shifting quotation offsets."""

import re

from second_brain.analysis.extract import LINKS

PRIVATE_TEXT = re.compile(
    r"(?i)\b(?:bearer|authorization[\"']?\s*[:=]\s*[\"']?basic)\s+[^\s,\"'}]+"
    r"|\b[\w-]*(?:password|secret|token|api[-_ ]?key)[\"']?\s*[:=]\s*"
    r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)"
    r"|\b(?:sk-[a-z0-9_-]{20,}|gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}|AKIA[a-z0-9]{16})\b"
    r"|(?<!\d)\d{7,15}:[a-z0-9_-]{32,}(?![\w-])"
)


def _mask(match: re.Match[str]) -> str:
    return "".join("\n" if char == "\n" else "~" for char in match.group())


def redacted(value: str) -> str:
    return PRIVATE_TEXT.sub(_mask, LINKS.sub(_mask, value))
