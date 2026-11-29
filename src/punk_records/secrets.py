"""Catch credentials before they end up in your memory store."""

from __future__ import annotations

import re
from dataclasses import dataclass

ALLOW_MARKER = "punk:allow"

PATTERNS = [
    ("private-key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"),
    ("anthropic-key", r"\bsk-ant-[A-Za-z0-9_\-]{20,}"),
    ("openai-key", r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}"),
    ("aws-access-key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("github-token", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}"),
    ("github-pat", r"\bgithub_pat_[A-Za-z0-9_]{40,}"),
    ("slack-token", r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    ("google-api-key", r"\bAIza[0-9A-Za-z_\-]{35}"),
    ("stripe-key", r"\b(?:sk|rk)_live_[0-9A-Za-z]{20,}"),
    ("generic-secret", r"(?i)\b(?:api[_-]?key|secret|passw(?:or)?d|access[_-]?token)\b"
                       r"[\"']?\s*[:=]\s*[\"']?(?P<value>[A-Za-z0-9/+_\-]{16,})"),
]
# Values of a generic `password=...` match that are documentation, not secrets.
_PLACEHOLDER = re.compile(r"(?i)example|placeholder|your|change-?_?me|dummy|sample|redacted|fake|todo")
_COMPILED = [(name, re.compile(rx)) for name, rx in PATTERNS]

# `KEY=value` / `KEY: value` lines (.env files, YAML, shell exports) whose key names a secret (#62).
# The generic pattern above needs a word boundary before the key, so it misses DATABASE_PASSWORD or
# GITHUB_TOKEN, and a 16-character value, so it misses most passwords.
_ENV_LINE = re.compile(r"(?m)^[ \t]*(?:export[ \t]+)?(?P<key>[A-Za-z_][A-Za-z0-9_.-]*)[ \t]*[:=][ \t]*"
                       r"[\"']?(?P<value>[^\s\"']{8,})")
_SECRET_KEY = re.compile(r"(?i)api[_.-]?key|secret|token|passw(?:or)?d|pwd|private[_.-]?key|credential"
                         r"|access[_.-]?key")
# Keys that name where a secret is, or something about it, rather than the secret itself.
_NOT_A_SECRET = re.compile(r"(?i)[_.-](?:url|uri|path|file|dir|name|host|port|endpoint|id|type|expiry|"
                           r"expires|ttl|header)$")
_LITERALS = {"true", "false", "null", "none", "undefined"}
# Code rather than a value: a call, an index, a statement end, or a dotted name (os.environ, page.token).
_CODE = re.compile(r"[()\[\]{};,`=]|^[A-Za-z_]\w*(?:\.\w+)+$")


def _looks_real(value: str) -> bool:
    """A secret has a digit, or mixed case and a symbol; test fixtures like `fixture-key` do not."""
    if re.search(r"\d", value):
        return True
    return bool(re.search(r"[a-z]", value) and re.search(r"[A-Z]", value) and re.search(r"[^A-Za-z0-9]", value))


@dataclass
class Hit:
    kind: str
    line: int
    start: int
    end: int


def _placeholder(value: str) -> bool:
    """True for values like YOUR_API_KEY, EXAMPLE_TOKEN, changeme-..., xxxxxxxx or an ENV_VAR_NAME."""
    if _PLACEHOLDER.search(value):
        return True
    if "_" in value and re.fullmatch(r"[A-Z0-9_]+", value):
        return True  # the name of an environment variable or vault entry, not its value
    return len(set(value.lower())) <= 4  # xxxxxxxx, 00000000, abababab


def scan(text: str) -> list[Hit]:
    """Find likely secrets. Lines containing `punk:allow` are ignored."""
    hits: list[Hit] = []
    taken: list[tuple[int, int]] = []
    for name, rx in _COMPILED:
        for m in rx.finditer(text):
            s, e = m.span()
            if any(s < te and ts < e for ts, te in taken):
                continue
            if name == "generic-secret" and _placeholder(m.group("value")):
                continue
            line_start = text.rfind("\n", 0, s) + 1
            line_end = text.find("\n", s)
            line = text[line_start: line_end if line_end != -1 else len(text)]
            if ALLOW_MARKER in line:
                continue
            taken.append((s, e))
            hits.append(Hit(name, text.count("\n", 0, s) + 1, s, e))
    for m in _ENV_LINE.finditer(text):
        key, value = m.group("key"), m.group("value")
        if not _SECRET_KEY.search(key) or _NOT_A_SECRET.search(key):
            continue
        if value[0] in "$<{" or value.lower() in _LITERALS or _placeholder(value):
            continue  # a reference (${VAR}, $VAR), a <placeholder>, or documentation
        if _CODE.search(value) or not _looks_real(value):
            continue  # code that reads a secret from somewhere, or a test fixture
        s, e = m.span("value")
        if any(s < te and ts < e for ts, te in taken):
            continue
        line_start = text.rfind("\n", 0, s) + 1
        line_end = text.find("\n", s)
        if ALLOW_MARKER in text[line_start: line_end if line_end != -1 else len(text)]:
            continue
        taken.append((s, e))
        hits.append(Hit("env-secret", text.count("\n", 0, s) + 1, s, e))
    return sorted(hits, key=lambda h: h.start)


def redact(text: str, hits: list[Hit] | None = None) -> str:
    hits = scan(text) if hits is None else hits
    for h in sorted(hits, key=lambda h: h.start, reverse=True):
        text = text[: h.start] + f"[REDACTED:{h.kind}]" + text[h.end:]
    return text
