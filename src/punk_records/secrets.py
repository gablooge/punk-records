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
# Also JSON (`"KEY": "value"`, `{"key": ...}`) and docker-compose list items (`- KEY=value`).
_ENV_LINE = re.compile(r"(?m)^[ \t]*(?:(?P<pre>[-{,])[ \t]*)?(?:export[ \t]+)?"
                       r"[\"']?(?P<key>[A-Za-z_][A-Za-z0-9_.-]*)[\"']?"
                       r"(?P<sp1>[ \t]*)(?P<sep>[:=])(?P<sp2>[ \t]*)(?P<q>[\"']?)(?P<value>[^\s\"']{8,})")
# A key is judged by its words (snake_case, kebab, dotted and camelCase split): DB_PASS and authToken
# name a secret; tokenizer, OLDPWD and token_count do not.
_SECRET_WORDS = {"pass", "passwd", "password", "pwd", "secret", "secrets", "token", "credential",
                 "credentials", "apikey"}
_SECRET_PAIRS = {("api", "key"), ("private", "key"), ("access", "key"), ("secret", "key"), ("auth", "key")}
# A last word that names where a secret is, or something about it, rather than the secret itself.
_NOT_A_SECRET = re.compile(r"url|uri|path|file|dir|name|host|port|endpoint|id|type|expiry|expires|ttl|header"
                           r"|count|length|len|min|max|hash|sha\d*|md5|lifetime|helper|size|limit|ref")


def _words(name: str) -> list[str]:
    return [w for w in re.split(r"[_.\-]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()) if w]


def _secret_key(key: str) -> bool:
    words = _words(key)
    if not words or _NOT_A_SECRET.fullmatch(words[-1]):
        return False
    return any(w in _SECRET_WORDS for w in words) or any(p in _SECRET_PAIRS for p in zip(words, words[1:]))
_LITERALS = {"true", "false", "null", "none", "undefined"}
# redis://:pw@host, mysql://user:pw@host. Like urlsplit, the password runs to the last @ before the
# host, so p@ssw0rd99 in postgres://app:p@ssw0rd99@db/app is read whole.
# The user part stops at its first `:`, so a long run of colons cannot backtrack (once 42 s for 100k
# characters), and a `:` in the password is kept, as urlsplit keeps it. `?` and `#` end the password.
_URL_CREDENTIALS = re.compile(r"://[^/\s@:]*:(?P<pw>[^/\s?#]+)@[^/\s@?#]*(?=[/?#\s]|$)")
_TEMPLATE = re.compile(r"%\(\w+\)s|%\w+%")  # %(pw)s, %PASSWORD%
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
        if not _secret_key(key):
            continue
        identifier = not m.group("q") and re.fullmatch(r"[A-Za-z_]\w*", value)
        if identifier and m.group("pre") in ("{", ","):
            continue  # `{ token: authToken2 }`: an object literal in code (JSON quotes its values)
        if (identifier and m.group("sep") == "=" and m.group("sp1") and m.group("sp2")
                and {w.rstrip("0123456789") for w in _words(value)} & set(_words(key))):
            continue  # `token = token_v2`: code naming a variable after the key (INI values are caught)
        if "://" in value:  # a URL is judged by the password in it, if any (DSNs carry ?a=b, [::1], h1,h2)
            cred = _URL_CREDENTIALS.search(value)
            if not cred:
                continue  # a URL or a vault reference (op://, vault://)
            pw = cred.group("pw")
            if pw[0] in "$<{" or _TEMPLATE.fullmatch(pw) or _placeholder(pw) or not _looks_real(pw):
                continue  # postgres://app:${DB_PASS}@db, postgres://user:password@localhost
        else:
            rest = text[m.end("value"): (text.find("\n", m.end("value")) + 1 or len(text) + 1) - 1].strip()
            if m.group("q") and rest.startswith(m.group("q")):
                rest = rest[1:].strip()  # the closing quote of `- password: "S3cret123"` is not prose
            if m.group("pre") == "-" and m.group("sep") == ":" and rest and not rest.startswith("#"):
                continue  # `- secret: rotated2x per year`: a Markdown list item, prose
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
