"""Mask links and detected credentials without shifting quotation offsets."""

import re

LINKS = re.compile(
    r"(?i)\b(?:[a-z][a-z0-9+.-]*://|www\.|mailto:)[^\s<>\"']+"
    r"|\b(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[/?:#][^\s<>\"']*)?"
    r"|\b(?:localhost|(?:\d{1,3}\.){3}\d{1,3})[/?:#][^\s<>\"']*"
)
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
