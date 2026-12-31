"""Mask links and detected credentials without shifting quotation offsets."""

import re

LINKS = re.compile(
    r"(?i)\b(?:[a-z][a-z0-9+.-]*://|www\.|mailto:)[^\s<>\"']+"
    r"|\b(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[/?:#][^\s<>\"']*)?"
    r"|\b(?:localhost|(?:\d{1,3}\.){3}\d{1,3})[/?:#][^\s<>\"']*"
)
# The label alone describes a subject. Require a disclosure or a credential shape.
LABEL = (
    r"(?<![\w-])[\w-]*(?:password|passwd|passphrase|pwd|credentials?|secret(?:[_-]?key)?|token|api[-_ ]?(?:key|hash|id)|"
    r"authorization|session(?:[_-]?(?:id|string|key))?|cookie|private[-_ ]?key|connection[-_ ]?string|"
    r"пароль|ключ(?: доступа| api)?|секрет|токен|сессия)"
)
QUALIFIED = LABEL + r"""\b["']?(?:[ \t]+(?:(?:от|для|for|of)[ \t]+)?[\w-]+)?"""
DISCLOSURE = (
    QUALIFIED + r"\s*(?::|=(?!=))\s*"
    r"|\b(?:passphrase|password|passwd|pwd|credentials?|secret|api[-_ ]?key)\s+is\s+"
    r"|" + QUALIFIED + r"[ \t]+(?:is|[-—–])[ \t]+(?=[^\s]{8,})(?=[^\s]*[\d_+/=!?@#$%])"
)
LOCAL_PATH = re.compile(r"""(?i)(?:\b[a-z]:[\\/]|(?<!\w)(?:\\\\|~/|/(?:home|users|srv|root|var|etc|opt|mnt)/))[^\r\n]+""")
PRIVATE_TEXT = re.compile(
    r"(?i)-----BEGIN [^\r\n]+?-----[\s\S]*?(?:-----END [^\r\n]+?-----|\Z)"
    r"|\b(?:cookie|authorization)[\"']?\s*[:=]\s*[^\r\n]+"
    r"|\bbearer\s+[^\s,\"'}]+"
    r"|(?:" + DISCLOSURE + r")"
    r"(?:[\w.]+[ \t]*=[ \t]*)?"
    r"(?:[\[({][\s\S]*?(?:[\])}]|\Z)|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)"
    r"|\b(?:api[-_ ]?key|password|token|secret|session|пароль|токен|секрет|ключ доступа)"
    r"[ \t]+(?=[^\s]+[0-9_+/=-])[a-z0-9_+/=-]{8,}"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|\b(?:sk-[a-z0-9_-]{20,}|gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}|AKIA[a-z0-9]{16})\b"
    r"|(?<!\d)\d{7,15}:[a-z0-9_-]{32,}(?![\w-])"
)


def redacted(value: str, *, links: bool = True) -> str:
    masked = list(value)
    for pattern in ((LINKS, PRIVATE_TEXT, LOCAL_PATH) if links else (PRIVATE_TEXT, LOCAL_PATH)):
        for match in pattern.finditer(value):
            masked[match.start():match.end()] = ["\n" if char == "\n" else "~" for char in match.group()]
    return "".join(masked)
