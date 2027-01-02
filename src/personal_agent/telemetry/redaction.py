"""Secret redaction for telemetry records (FRE-1068).

Every document written to ``agent-logs-*`` passes through :func:`redact_mapping`
at :meth:`ElasticsearchLogger._index_agent_log`, the single write chokepoint for
that index family.

**Why this lives at the emit seam and not in the index template.** The
``free_text`` dynamic template in ``docker/elasticsearch/index-template.json``
governs *searchability*, not *storage*: Elasticsearch retains the submitted
value in ``_source`` whatever the mapping says. The FRE-1068 audit measured
``arguments.command`` returning zero from an ``exists`` query while 262
documents carried full shell command lines in ``_source`` — and 43 fields in
that state overall. Narrowing the pattern would therefore have closed
nothing. Redaction before the write is the only point that governs what is
actually stored.

**Two callers, one pattern list.** The logs run every detector. The stored records of the turns
and the helpers (``captains_log.capture.stored_capture_doc``, FRE-1799) pass ``keep_email=True``:
the memory reads them, and an address is not a credential.

**Fail-closed.** A value whose redaction raises becomes ``[REDACTED:error]``
rather than being forwarded intact. "Secrets are always redacted" and "degrade
to the original record on failure" cannot both hold; content loses.

**Precision over recall, deliberately.** Detectors are high-precision and
guarded against environment-lookup and placeholder forms, because live
telemetry contains ``password=os.environ.get(...)`` — redacting that would
destroy diagnostic value while protecting nothing. The cost of that choice is
that a novel secret shape can pass; the inventory script re-runs the same
detectors over the corpus so drift is measurable rather than assumed.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Final

#: Signature of a :func:`re.sub` replacement callback.
Replacer = Callable[[re.Match[str]], str]

__all__ = ["detect_secrets", "redact_mapping", "redact_text", "round_coordinates"]

#: Strings shorter than this cannot match any detector, so they skip the scan.
_MIN_SCAN_LENGTH: Final = 6

_MARKER: Final = "[REDACTED:{name}]"
_ERROR_MARKER: Final = "[REDACTED:error]"

#: The last words of a key that mark a value that is not a secret (FRE-1855). The word before the
#: suffix is a credential word, but a key that ends in one of these holds a count, a name, a place,
#: a time, a switch or a derived value, not the secret: `token_count=1234`, `api_key_name=prod`,
#: `PASSWORD_FILE=/run/secrets/x`, `token_prefix=sk-ab`, `TOKEN_URL=https://...`. Only the LAST word
#: counts: `PASSWORD_FOR_MIGRATIONS` and `SECRET_KEY_ID_OLD` are credentials, because `migrations`
#: and `old` are not in the list. The Filebeat filter (`config/filebeat/hermes-redact.js`) holds
#: the same list, and so does the guard of `filebeat-hermes.yml`.
_NOT_A_SECRET_SUFFIX: Final[frozenset[str]] = frozenset(
    {
        "age", "at", "bound", "budget", "bytes", "cap", "ceiling", "chars", "count", "counts",
        "days", "description", "digest", "dir", "enabled", "endpoint", "env", "estimate",
        "expires", "expiry", "file", "fingerprint", "floor", "format", "hash", "header", "host",
        "hours", "id", "ids", "idx", "index", "interval", "kid", "kind", "label", "length",
        "limit", "limits", "location", "max", "min", "minutes", "mode", "ms", "name", "names",
        "num", "number", "path", "policy", "prefix", "rate", "ratio", "ref", "rotation", "scope",
        "scopes", "score", "sec", "seconds", "secs", "sha", "size", "source", "state", "status",
        "timeout", "total", "ttl", "type", "uri", "url", "usage", "version",
    }
)  # fmt: skip

#: Up to 16 suffix words after a credential word. Each word starts with `_` or `-`. The loop is
#: bounded and possessive, so each position is read once (FRE-1419). One definition for the three
#: rules that read a key: `_CREDENTIAL_KEY` (the name of a mapping field), `credential_assignment`
#: and `credential_pair`. The rules capture the run and ask `_ends_in_a_skip_word` about it,
#: because a look-behind cannot be of variable width.
_SUFFIX_RUN: Final = r"(?:[_-][a-z0-9]++){0,16}"

_SUFFIX_SEPARATOR: Final = re.compile(r"[_-]")


def _ends_in_a_skip_word(suffix: str) -> bool:
    """Return True when the last word of a suffix run marks a value that is not a secret.

    Args:
        suffix: The suffix run that follows a credential word, such as ``_for_prod``. May be empty.

    Returns:
        True when the run is not empty and its last word is in ``_NOT_A_SECRET_SUFFIX``.
    """
    if not suffix:
        return False
    return _SUFFIX_SEPARATOR.split(suffix)[-1].lower() in _NOT_A_SECRET_SUFFIX


#: Credential-bearing key names. Matched on the whole key, optionally with a leading
#: ``<word>_`` qualifier and a trailing suffix run (`_SUFFIX_RUN`, group 1), so ``db_password`` and
#: ``api_key_for_prod`` match. A key whose last word is a skip word (``api_key_name``,
#: ``token_count``, ``token_prefix``) does not: :func:`_is_credential_key` checks the run. The key
#: is first put in snake_case (see :func:`_is_credential_key`), so ``X-API-Key`` and
#: ``accessToken`` match too.
_CREDENTIAL_KEY: Final = re.compile(
    r"(?i)^(?:[a-z0-9]+_)*"
    r"(?:password|passwd|pwd|secret|secret_?key|api_?key|apikey|token|access_key|private_key"
    r"|credential|credentials)(" + _SUFFIX_RUN + r")$"
)

#: The breaks of a camelCase name: a lower-case letter or digit before a capital
#: (`accessToken`), and the end of an acronym before a word (`APIToken`).
_CAMEL_BREAK: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _is_credential_key(key: str) -> bool:
    """Return True when a field name says its value is a credential.

    The name matches when it does as written (``PassWord``, ``Pwd``: the match ignores case) or
    when its snake_case form does: a hyphen becomes ``_`` and a camelCase break gets a ``_``.
    So ``X-API-Key``, ``accessToken``, ``clientSecret``, ``APIToken`` and ``api-key`` match,
    while ``tokenCount``, ``max_tokens`` and ``api_key_name`` do not (the keyword must end the
    name, or suffix words may follow it, and the last of them must not be one of
    ``_NOT_A_SECRET_SUFFIX``: ``api_key_for_prod`` matches, ``token_prefix`` does not). The
    written form is tried first, because a break can split a word (``PassWord`` gets
    ``Pass_Word``).

    Args:
        key: The field name.

    Returns:
        True when the value under this name must be replaced.
    """
    return _is_credential_name(key) or _is_credential_name(
        _CAMEL_BREAK.sub("_", key.replace("-", "_"))
    )


def _is_credential_name(name: str) -> bool:
    """Return True when one spelling of a field name ends in a credential word and a kept suffix.

    Args:
        name: The field name in one spelling.

    Returns:
        True when the name matches ``_CREDENTIAL_KEY`` and its suffix run does not end in a skip
        word.
    """
    match = _CREDENTIAL_KEY.match(name)
    return match is not None and not _ends_in_a_skip_word(match.group(1))


#: Value prefixes that denote an indirection or a placeholder rather than a
#: literal secret. Measured against live telemetry (FRE-1068 audit).
_SAFE_VALUE_PREFIXES: Final = (
    "os.environ",
    "os.getenv",
    "environ[",
    "getenv(",
    "process.env",
    "$",
    "{",
    "<",
    "[REDACTED:",
    "%(",
)

#: Whole values that are conventional placeholders.
_SAFE_VALUE_WORDS: Final = frozenset(
    {
        "changeme",
        "redacted",
        "none",
        "null",
        "true",
        "false",
        "password",
        "secret",
        "token",
        "your_password",
        "your-password",
        # An authorization scheme is not a secret; the token after it is, and `bearer_token`
        # and `basic_auth` take it. Before FRE-1799 the word was replaced and the token stayed
        # (`X-Api-Token: Bearer <value>`).
        "bearer",
        "basic",
    }
)

#: Value prefixes conventionally used in documentation examples.
_SAFE_VALUE_EXAMPLE_PREFIXES: Final = ("example", "your", "placeholder", "dummy", "sample", "xxx")


def _is_safe_value(value: str) -> bool:
    """Return True when a captured value is an indirection or a placeholder.

    Args:
        value: The candidate secret text captured by an assignment detector.

    Returns:
        True when the value must be left intact.
    """
    stripped = value.strip()
    if not stripped:
        return True
    lowered = stripped.lower()
    if lowered in _SAFE_VALUE_WORDS:
        return True
    if stripped.startswith(_SAFE_VALUE_PREFIXES):
        return True
    return lowered.startswith(_SAFE_VALUE_EXAMPLE_PREFIXES)


def _replace_group(
    name: str,
    group: int,
    accept: Callable[[str], bool] | None = None,
    suffix_group: int | None = None,
) -> Replacer:
    """Build a substitution callback that redacts one capture group.

    Args:
        name: Detector name, embedded in the emitted marker.
        group: Index of the capture group holding the secret.
        accept: Optional extra test on the captured value; the value stays when it is False.
        suffix_group: Index of the group that holds the suffix run after the key word, or None.
            The match stays as it is when the last word of the run is a skip word (FRE-1855).

    Returns:
        A callable suitable for :func:`re.sub`.
    """

    def _sub(match: re.Match[str]) -> str:
        secret = match.group(group)
        if suffix_group is not None and _ends_in_a_skip_word(match.group(suffix_group)):
            return match.group(0)
        if _is_safe_value(secret) or (accept is not None and not accept(secret)):
            return match.group(0)
        start, end = match.span(group)
        offset = match.start()
        whole = match.group(0)
        return whole[: start - offset] + _MARKER.format(name=name) + whole[end - offset :]

    return _sub


def _replace_all(name: str) -> Replacer:
    """Build a substitution callback that redacts the entire match.

    Args:
        name: Detector name, embedded in the emitted marker.

    Returns:
        A callable suitable for :func:`re.sub`.
    """

    def _sub(_match: re.Match[str]) -> str:
        return _MARKER.format(name=name)

    return _sub


#: A run of the characters that a JWT is made of (parts and dots). Only a run that holds
#: `eyJ` is matched, and only from its first character, so each run is read once.
_JWT_RUN: Final = re.compile(r"(?<![A-Za-z0-9_.-])(?=[A-Za-z0-9_.-]*?eyJ)[A-Za-z0-9_.-]++")
_WORD_CHAR: Final = re.compile(r"\w")


def _jwt_start(part: str, after_word_char: bool) -> int:
    """Return the offset of the first token start in one part of a run, or -1.

    A token starts at ``eyJ`` when no word character is before it (the word boundary of the earlier pattern
    that this replaces) and at least 8 characters follow in the same part.

    Args:
        part: One dot-free piece of a run.
        after_word_char: True when a word character stands before the first character.

    Returns:
        The offset, or -1 when the part holds no start.
    """
    position = part.find("eyJ")
    while position != -1:
        if len(part) - position - 3 < 8:
            return -1
        if (position == 0 and not after_word_char) or (position > 0 and part[position - 1] == "-"):
            return position
        position = part.find("eyJ", position + 1)
    return -1


def _redact_jwt_run(match: re.Match[str]) -> str:
    """Redact each JWT in one run of token characters.

    The run is read once and cut at its dots, so the time is linear in the length of the
    run whatever its shape. The earlier pattern had a bound on each part, and a bound drops
    the tail of a token with a long header (an ``x5c`` chain) or a long signature. This has
    no bound. A token is three parts of 8 or more characters, the first one starting at
    ``eyJ``; the match ends at the end of the third part.

    Args:
        match: A run that holds ``eyJ``.

    Returns:
        The run with each token replaced by a marker.
    """
    run = match.group(0)
    before = match.string[match.start() - 1] if match.start() else ""
    parts = run.split(".")
    out: list[str] = []
    index = 0
    changed = False
    while index < len(parts):
        if index + 2 < len(parts) and len(parts[index + 1]) >= 8 and len(parts[index + 2]) >= 8:
            after_word = index == 0 and bool(before) and _WORD_CHAR.match(before) is not None
            start = _jwt_start(parts[index], after_word)
            if start >= 0:
                out.append(parts[index][:start] + _MARKER.format(name="jwt"))
                index += 3
                changed = True
                continue
        out.append(parts[index])
        index += 1
    return ".".join(out) if changed else run


#: Values under a password word that are the name of a type or a schema, not a password.
_SCHEMA_WORDS: Final = frozenset(
    {
        "string",
        "text",
        "str",
        "int",
        "integer",
        "float",
        "number",
        "boolean",
        "bool",
        "object",
        "array",
        "any",
        "type",
        "value",
        "input",
        "hidden",
        "required",
        "optional",
    }
)


def _pair_value_is_secret(keyword: str, value: str) -> bool:
    """Decide by the key word whether a quoted value is a secret.

    A rule by key word, because a value in quotes under ``"token"`` is often a normal word
    (``"hello"``, a count, a type name). A token needs 16 characters and a digit, a secret or
    a key 8 characters, a password 4 characters that are not a schema word.

    Args:
        keyword: The key word that stands before the value, any case.
        value: The text between the quotes.

    Returns:
        True when the value is replaced.
    """
    word = keyword.lower().replace("-", "_")
    if word == "token":
        return len(value) >= 16 and any(char.isdigit() for char in value)
    if word.startswith(("secret", "api", "access")):
        return len(value) >= 8
    return len(value) >= 4 and value.strip().lower() not in _SCHEMA_WORDS


def _replace_pair(match: re.Match[str]) -> str:
    """Redact the quoted value of a ``credential_pair`` match when the key word allows it.

    Args:
        match: A match of the ``credential_pair`` pattern (plain or escaped form).

    Returns:
        The match with its value replaced, or the match as it is.
    """
    group = 4 if match.group(4) is not None else 6
    value = match.group(group)
    if _ends_in_a_skip_word(match.group(2)):
        return match.group(0)
    if _is_safe_value(value) or not _pair_value_is_secret(match.group(1), value):
        return match.group(0)
    start, end = match.span(group)
    offset = match.start()
    whole = match.group(0)
    return whole[: start - offset] + _MARKER.format(name="credential_pair") + whole[end - offset :]


def _looks_like_base64_credential(value: str) -> bool:
    """Return True when a run of base64 characters has a digit, ``+``, ``/`` or ``=``.

    A long English word after ``basic`` has none of them.

    Args:
        value: The captured run.

    Returns:
        True when the run can be an encoded credential.
    """
    return any(char.isdigit() or char in "+/=" for char in value)


#: Shape of a detector list: (name, pattern, replacement callback).
Detectors = tuple[tuple[str, re.Pattern[str], Replacer], ...]

#: Ordered detectors. Specific token shapes run before the generic assignment
#: forms so the emitted marker names the most informative rule; the broad email
#: detector runs last.
_DETECTORS: Final[Detectors] = (
    (
        "private_key",
        # Three forms, tried in this order (FRE-1799). The marker of the next key is
        # `-----BEGIN ... PRIVATE KEY-----`: another kind of block does not end a key.
        # (1) BEGIN, a body without another key marker (at most 64 KiB; a 4096-bit RSA key is
        # about 3.3 KiB), END. A lazy `[\s\S]*?` ran to the end of the text from each marker, so
        # 1,900 markers in 50 KiB took 0.74 s. (2) A key cut before a second one
        # (`BEGIN ... BODY [cut] BEGIN ... END`): up to the next key marker, as the filter before
        # FRE-1799 removed it with the second key. (3) A key without END and without a later
        # marker (a text cut by a preview limit, or only a header and a body in a text about
        # keys): the body only. It is 24 base64 characters at least, then lines of base64
        # characters (16 or more; an escaped `\n` or `\r` or white space between them), and
        # a short last line that ends with `=`. The PEM header lines
        # (`Proc-Type`, `DEK-Info`) may stand before the body. Text after the body stays. All
        # the loops are possessive, so each position is read once.
        re.compile(
            r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----"
            r"(?:"
            r"(?:(?!-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----)[\s\S]){0,65536}?"
            r"-----END [A-Z ]{0,30}PRIVATE KEY-----"
            r"|(?:(?!-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----)[\s\S]){0,65536}+"
            r"(?=-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----)"
            r"|(?:\s|\\[nr]|(?:Proc-Type|DEK-Info):[^\r\n\\]{0,200}+)*+"
            r"[A-Za-z0-9+/]{24,}+={0,2}+"
            r"(?:(?:\s|\\[nr])++[A-Za-z0-9+/]{16,}+={0,2}+)*+"
            r"(?:(?:\s|\\[nr])++[A-Za-z0-9+/]{0,62}+={1,2}+(?=\s|\\[nr]|\Z))?"
            r")",
        ),
        _replace_all("private_key"),
    ),
    (
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        _replace_all("aws_access_key"),
    ),
    (
        "jwt",
        # One read of each run of token characters, cut at its dots (see `_redact_jwt_run`).
        # Bounded parts took 1.2 s for 50 KiB of `eyJ-` with `{8,}` and dropped the tail of a
        # token with a long header or signature with a bound. FRE-1799.
        _JWT_RUN,
        _redact_jwt_run,
    ),
    (
        "github_pat",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
        _replace_all("github_pat"),
    ),
    (
        "slack_token",
        re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"),
        _replace_all("slack_token"),
    ),
    (
        "api_key",
        # `pk_` with an underscore is the form of a Nextbit key (FRE-2047). It needs a tail of 24
        # or more characters, so `pk_id` and `pk_users` are not hit. The dash forms keep their 16.
        re.compile(r"\b(?:(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}|pk_[A-Za-z0-9_-]{24,})\b"),
        _replace_all("api_key"),
    ),
    (
        "connection_string",
        # `{0,31}`, not `*`: an unbounded run was rescanned from every position, which took
        # seconds on a 50 KiB run of name characters (FRE-1419). A scheme is shorter.
        re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]{0,31}://[^\s:/@]+:([^\s@/]+)@"),
        _replace_group("connection_string", 1),
    ),
    (
        "credential_flag",
        re.compile(
            # `{0,40}`, not `*`: see the note on `connection_string`.
            r"(?i)--[a-z-]{0,40}(?:password|passwd|secret|api-?key|token|access-?key)[=\s]+"
            r"(['\"]?)([^\s'\"]{4,})\1"
        ),
        _replace_group("credential_flag", 2),
    ),
    (
        "credential_assignment",
        re.compile(
            # No name prefix: only group 3 is replaced, so the match can start at the key
            # word, and `db_password=x` still keeps `db_`. A `[a-z_]*` prefix rescanned a run
            # of letters from every position (8,000 letters took 3.8 s; a bound of 40 still
            # cost 0.27 s for 50 KiB). FRE-1419.
            r"(?i)(?:password|passwd|pwd|secret|api[_-]?key|apikey|token|access[_-]?key)"
            # FRE-1855: up to 16 suffix words (`PASSWORD_FOR_MIGRATIONS`, `api_key_for_prod`) in
            # group 1. The match stays when the last word is a skip word (`token_count`,
            # `PASSWORD_FILE`, `token_prefix`): see `_SUFFIX_RUN`. `file` stands for the path
            # rule: a path is not in `_SAFE_VALUE_PREFIXES`.
            r"(" + _SUFFIX_RUN + r")"
            r"\s*[:=]\s*(['\"]?)([^\s'\",;)}\]]{4,})\2"
        ),
        _replace_group("credential_assignment", 3, suffix_group=1),
    ),
    (
        "bearer_token",
        # `Authorization: Bearer <token>`. At least 16 characters and a digit, so prose
        # (`bearer authentication`) and a placeholder (`Bearer <token>`) stay readable. A JWT
        # has gone to `jwt` before this runs. It runs after the detectors of the filter before
        # FRE-1799, so none of those loses a match to a new one. FRE-1799.
        re.compile(r"(?i)\bbearer\s+(?=[^\s'\",;)}\[\]]*\d)([^\s'\",;)}\[\]]{16,})"),
        _replace_group("bearer_token", 1),
    ),
    (
        "basic_auth",
        # `Authorization: Basic <base64 of user:password>`. 16 to 4096 base64 characters with a
        # digit, `+`, `/` or `=` (a long English word has none). Not before an `@`: that is an email,
        # and the email detector takes the whole address. FRE-1799.
        re.compile(r"(?i)\bbasic\s+([A-Za-z0-9+/]{16,4096}+={0,2}+)(?!@)"),
        _replace_group("basic_auth", 1, _looks_like_base64_credential),
    ),
    (
        "credential_pair",
        # A key and its quoted value in Python or JSON form: `"password": "x"`, `'token': 'x'`,
        # `os.environ["API_KEY"] = "x"`, and the escaped form inside a JSON string. A quote or a
        # bracket may stand between the key word and the `:` or `=`, so `credential_assignment`
        # cannot see it; the bare form (`password = "correct horse 42"`) has a value with a
        # space, which it cannot see either. The value must be quoted, so a number
        # (`"max_token": 4096`), a variable (`'password': password_var`) and an environment
        # lookup stay readable. It runs to the same closing quote and may hold spaces, escaped
        # characters and the other quote. There is no length bound: a value of 8,000
        # characters goes whole. The loop is possessive and stops at a line end, so each
        # position is read once. Whether the value is a secret depends on the key word (see
        # `_pair_value_is_secret`). FRE-1799.
        re.compile(
            r"(?i)(password|passwd|pwd|secret_?key|secret|api[_-]?key|apikey|access[_-]?key|token)"
            # FRE-1855: the same suffix run as `credential_assignment`, in group 2. The groups of
            # the plain form are then 3 (quote) and 4 (value), those of the escaped form 5 and 6.
            r"(" + _SUFFIX_RUN + r")"
            r"(?:(?:['\"]\]?)?\s*[:=]\s*(['\"])((?:\\.|(?!\3)[^\\\n]){4,}+)\3"
            r"|\\['\"]\]?\s*[:=]\s*\\(['\"])((?:(?!\\\5)[^\n]){4,}+)\\\5)"
        ),
        _replace_pair,
    ),
    (
        "email",
        # A local part is at most 64 characters (RFC 5321), so the scan from any position is
        # bounded: an unbounded run was rescanned from every position (FRE-1419). There is
        # no `\b` or lookbehind at the start, so a run before `@` that is longer than 64
        # characters still matches its last 64, and an address that follows another one
        # after `%2C`, `+` or `-` is found.
        re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        _replace_all("email"),
    ),
)


#: The detectors that a stored record of a turn or a helper runs (FRE-1799). Derived from
#: `_DETECTORS`, so the two cannot drift: it is the same list without `email`. These records
#: are the source of Seshat's memory (the consolidation reads them), and a fact such as "the
#: address of X is ..." is lost to the memory when the address is replaced. An address is not
#: a credential, and only the owner reads the records. The logs of `agent-logs-*` are not a
#: source of memory, and they keep the email pattern.
_DETECTORS_KEEPING_EMAIL: Final[Detectors] = tuple(d for d in _DETECTORS if d[0] != "email")


def _detectors_for(keep_email: bool) -> Detectors:
    """Pick the detector list.

    Args:
        keep_email: True to leave email addresses in the text.

    Returns:
        `_DETECTORS`, or the same list without the email detector.
    """
    return _DETECTORS_KEEPING_EMAIL if keep_email else _DETECTORS


def _apply_detectors(value: str, detectors: Detectors = _DETECTORS) -> str:
    """Run every detector over a string, redacting what fires.

    Args:
        value: Raw string to scan.
        detectors: The detector list to run.

    Returns:
        The string with each detected secret replaced by an attributable marker.
    """
    for _name, pattern, replacer in detectors:
        value = pattern.sub(replacer, value)
    return value


#: White space of the extra passes: the union of what Python `\s` and ECMAScript `\s` read (Python
#: holds U+001C to U+001F and U+0085, ECMAScript holds U+FEFF), so that this file and
#: `config/filebeat/hermes-redact.js` read the same text (FRE-1800).
_WS: Final = r"\t\n\v\f\r \x1c-\x1f\x85\xa0  -     　﻿"

#: Characters that end the password of an address: white space, `@`, a quote, a comma, `;`, a bracket
#: or a brace (FRE-1800). `[` and `]` also keep a pass away from a marker.
_NOT_PASSWORD: Final = _WS + r"@'\"`,;(){}<>\[\]"

#: `scheme://:PASSWORD@host`: an address with an empty user name (the usual Redis form). The password
#: may hold `/` (at most 256 characters after the first one), and the run is bounded, so a scan from
#: a `://:` stays short. With a user name the password is read by `connection_string` and holds no
#: `/`: `ssh://host:org/repo.git@v1` has the same shape as a password with `/`.
_EMPTY_USER_ADDRESS: Final = re.compile(
    r"\b[a-zA-Z][a-zA-Z0-9+.-]{0,31}://:"
    r"([^" + _NOT_PASSWORD + r"/]{1,512}(?:/[^" + _NOT_PASSWORD + r"]{0,256})?)@",
    re.ASCII,
)

_ASCII_DIGITS: Final = re.compile(r"[0-9]+")

#: Whole value of a port: up to five digits (`:8080`). A longer number can be a password.
_PORT: Final = re.compile(r"[0-9]{1,5}")

#: The cut passes read a value cut before its closing quote at the end of the text: the quote, then
#: a run with no white space and no quote of its own kind (four characters at least), then the end
#: of the text. One run: a cut sentence after a key word stays (`the "password": "is on the note`).
_CUT_ASSIGNMENT: Final = re.compile(
    r"(password|passwd|pwd|secret|api[_-]?key|apikey|token|access[_-]?key)"
    r"(" + _SUFFIX_RUN + r")"
    r"[" + _WS + r"]*[:=][" + _WS + r"]*(['\"])((?:(?!\3)[^" + _WS + r"]){4,}+)[" + _WS + r"]*\Z",
    re.ASCII | re.IGNORECASE,
)

_CUT_FLAG: Final = re.compile(
    r"--[a-z-]{0,40}(?:password|passwd|secret|api-?key|token|access-?key)[=" + _WS + r"]+"
    r"(['\"])((?:(?!\1)[^" + _WS + r"]){4,}+)[" + _WS + r"]*\Z",
    re.ASCII | re.IGNORECASE,
)

#: A quoted pair (`"password": "x`, `os.environ["API_KEY"] = "x`) cut before its closing quote.
#: Plain form: quote in group 3, value in group 4. Escaped form: groups 5 and 6.
_CUT_PAIR: Final = re.compile(
    r"(password|passwd|pwd|secret_?key|secret|api[_-]?key|apikey|access[_-]?key|token)"
    r"(" + _SUFFIX_RUN + r")"
    r"(?:(?:['\"]\]?)?[" + _WS + r"]*[:=][" + _WS + r"]*(['\"])((?:(?!\3)[^" + _WS + r"]){4,}+)"
    r"|\\['\"]\]?[" + _WS + r"]*[:=][" + _WS + r"]*\\(['\"])((?:(?!\\\5)[^" + _WS + r"]){4,}+))"
    r"[" + _WS + r"]*\Z",
    re.ASCII | re.IGNORECASE,
)

#: The head of an assignment value: what stands after the key word and the separator, up to `&`, a
#: quote or a terminator. A value that starts like a safe one (`$A`,
#: `process.env.T`) or a key that holds no secret (`token_count`) hides the assignment after it,
#: because `credential_assignment` reads the whole value up to the next white space and keeps it.
#: This pattern reads only the head, so a kept head never hides the next key.
_VALUE_HEAD: Final = re.compile(
    r"(password|passwd|pwd|secret|api[_-]?key|apikey|token|access[_-]?key)"
    r"(" + _SUFFIX_RUN + r")"
    r"[" + _WS + r"]*[:=][" + _WS + r"]*(['\"]?)([^" + _WS + r"'\",;)}\]&]*)",
    re.ASCII | re.IGNORECASE,
)

#: A decision of an extra pass: the replacement of a span, and where the span ends. None: the match
#: stays as it is.
Decision = tuple[str, int] | None


def _resume_at(*groups: int) -> Callable[[re.Match[str]], int]:
    """Build the resume position of a pass: the start of the first of these groups that matched."""

    def resume(match: re.Match[str]) -> int:
        return next(match.start(group) for group in groups if match.start(group) != -1)

    return resume


def _extra_pass(
    pattern: re.Pattern[str],
    text: str,
    decide: Callable[[re.Match[str]], Decision],
    resume: Callable[[re.Match[str]], int],
) -> str:
    """Run one extra pass over a text.

    The pass reads every match. When ``decide`` keeps a match (a safe value, a skip word, a port),
    the search goes on at ``resume(match)``, inside the match or at the end of a narrow one, so a
    kept match never hides a secret that stands inside it. Every pattern is bounded, or ends at the
    end of the text, so a restart costs a bounded run.

    Args:
        pattern: The pattern of the pass.
        text: The text, already read by the detectors of ``_DETECTORS``.
        decide: Returns the replacement text of the span and the end of the span, or None.
        resume: Gives the position at which the search goes on after a kept match. It is the start
            of the value, or the end of a head that is read up to `&`.

    Returns:
        The text with each decided span replaced.
    """
    parts: list[str] = []
    copied = 0
    position = 0
    while True:
        match = pattern.search(text, position)
        if match is None:
            break
        decision = decide(match)
        if decision is None:
            position = resume(match)
            continue
        replacement, end = decision
        parts.append(text[copied : match.start()])
        parts.append(replacement)
        copied = end
        position = end
    parts.append(text[copied:])
    return "".join(parts)


def _marked(match: re.Match[str], group: int, name: str, tail: str = "") -> str:
    """Return the matched text with one group replaced by a marker.

    Args:
        match: The match.
        group: The group that holds the secret.
        name: The detector name for the marker.
        tail: Text that stays after the marker, at the end of the replaced span.

    Returns:
        The text of the match up to the group, the marker, and ``tail``.
    """
    return match.string[match.start() : match.start(group)] + _MARKER.format(name=name) + tail


def _decide_empty_user_address(match: re.Match[str]) -> Decision:
    """Redact the password of ``scheme://:PASSWORD@host``, or keep the match."""
    password = match.group(1)
    head, slash, _tail = password.partition("/")
    if slash and (_ASCII_DIGITS.fullmatch(head) or any(char in head for char in ":[]")):
        return None  # a port or the end of an IPv6 address before the `/`
    if _PORT.fullmatch(password) or _is_safe_value(password):
        return None
    return _marked(match, 1, "connection_string", "@"), match.end()


def _decide_cut_assignment(match: re.Match[str]) -> Decision:
    """Redact a cut ``key="value`` assignment, or keep the match."""
    if _ends_in_a_skip_word(match.group(2)) or _is_safe_value(match.group(4)):
        return None
    return _marked(match, 4, "credential_assignment"), match.end(4)


def _decide_cut_flag(match: re.Match[str]) -> Decision:
    """Redact a cut ``--password 'value`` flag, or keep the match."""
    if _is_safe_value(match.group(2)):
        return None
    return _marked(match, 2, "credential_flag"), match.end(2)


def _decide_cut_pair(match: re.Match[str]) -> Decision:
    """Redact a cut quoted pair, or keep the match."""
    group = 4 if match.group(4) is not None else 6
    value = match.group(group)
    if _ends_in_a_skip_word(match.group(2)) or _is_safe_value(value):
        return None
    if not _pair_value_is_secret(match.group(1), value):
        return None
    return _marked(match, group, "credential_pair"), match.end(group)


_ASSIGNMENT_DETECTOR: Final = next(row for row in _DETECTORS if row[0] == "credential_assignment")


def _redact_value_heads(text: str) -> str:
    """Redact an assignment that a kept assignment before it hides.

    ``token=$A&password=x`` is one value up to the next white space for ``credential_assignment``,
    and its first character keeps the value. So does a key that holds no secret
    (``token_count=5&password=x``). This pass reads the head of each value (see ``_VALUE_HEAD``).
    A head that is kept lets the search go on inside the value. Any other head is read by
    ``credential_assignment`` itself from the start of the key, as ``main`` reads it.

    Args:
        text: The text, already read by the detectors of ``_DETECTORS``.

    Returns:
        The text with each hidden assignment redacted.
    """
    _name, assignment, replacer = _ASSIGNMENT_DETECTOR

    def decide(match: re.Match[str]) -> Decision:
        if _ends_in_a_skip_word(match.group(2)) or _is_safe_value(match.group(4)):
            return None
        whole = assignment.match(text, match.start())
        if whole is None:
            return None
        replaced = replacer(whole)
        if replaced == whole.group(0):
            return None
        return replaced, whole.end()

    return _extra_pass(_VALUE_HEAD, text, decide, re.Match.end)


def _pass_empty_user_address(value: str) -> str:
    return _extra_pass(_EMPTY_USER_ADDRESS, value, _decide_empty_user_address, _resume_at(1))


def _pass_cut_flag(value: str) -> str:
    return _extra_pass(_CUT_FLAG, value, _decide_cut_flag, _resume_at(2))


def _pass_cut_assignment(value: str) -> str:
    return _extra_pass(_CUT_ASSIGNMENT, value, _decide_cut_assignment, _resume_at(4))


def _pass_cut_pair(value: str) -> str:
    return _extra_pass(_CUT_PAIR, value, _decide_cut_pair, _resume_at(4, 6))


#: The extra passes of FRE-1800: (marker name, pass). They stand after the detectors of
#: `_DETECTORS` and give the same marker names. What those detectors remove is gone before an extra
#: pass reads the text, so an extra pass cannot keep a secret that they remove. The list is not part
#: of the detector table that the Filebeat script mirrors by name (FRE-1854): the script has its own
#: `EXTRA_PASSES`, in the same order.
_EXTRA_PASSES: Final[tuple[tuple[str, Callable[[str], str]], ...]] = (
    ("connection_string", _pass_empty_user_address),
    ("credential_flag", _pass_cut_flag),
    ("credential_assignment", _pass_cut_assignment),
    ("credential_assignment", _redact_value_heads),
    ("credential_pair", _pass_cut_pair),
)


def _apply_extra_passes(value: str) -> str:
    """Run the extra passes of FRE-1800 over a text that the detectors of ``_DETECTORS`` read.

    Args:
        value: The text after ``_apply_detectors``.

    Returns:
        The text with the four forms redacted: an address with an empty user name, a value cut
        before its closing quote, and an assignment that a kept value before it hid.
    """
    for _name, extra_pass in _EXTRA_PASSES:
        value = extra_pass(value)
    return value


def detect_secrets(value: str, *, keep_email: bool = False) -> tuple[str, ...]:
    """Return the names of every detector that fires on a string.

    Reports without redacting, so an audit can measure the detector surface
    over a corpus without ever handling the matched values. Used by
    ``scripts/audit/fre1068_free_text_inventory.py``.

    Reports only detectors that would *actually redact*, not merely those whose
    pattern matches. The two differ: the assignment detectors match
    ``password=os.environ.get(...)`` but decline to redact it, so a
    match-based count would report environment lookups as secrets and inflate
    every audit figure.

    Args:
        value: Raw string to scan.
        keep_email: True to report what ``redact_text(..., keep_email=True)`` would redact.

    Returns:
        Detector names that would redact, in declaration order.
    """
    if len(value) < _MIN_SCAN_LENGTH:
        return ()
    fired: list[str] = []
    detectors = _detectors_for(keep_email)
    for name, pattern, replacer in detectors:
        if pattern.sub(replacer, value) != value:
            fired.append(name)
    # The extra passes read the text that the detectors leave (FRE-1800).
    rest = _apply_detectors(value, detectors)
    for name, extra_pass in _EXTRA_PASSES:
        after = extra_pass(rest)
        if after != rest and name not in fired:
            fired.append(name)
        rest = after
    return tuple(fired)


def redact_text(value: str, *, keep_email: bool = False) -> str:
    """Redact secret-shaped substrings from a single string.

    Idempotent: redacting an already-redacted value is a no-op. Never raises —
    a detector failure yields ``[REDACTED:error]`` rather than the raw value.

    Args:
        value: Raw string, typically one telemetry field value.
        keep_email: True to leave email addresses in the text. Only the stored records of the
            turns and the helpers set it (see ``_DETECTORS_KEEPING_EMAIL``).

    Returns:
        The redacted string.
    """
    if len(value) < _MIN_SCAN_LENGTH:
        return value
    try:
        return _apply_extra_passes(_apply_detectors(value, _detectors_for(keep_email)))
    except Exception:
        return _ERROR_MARKER


def _redact_value(key: str | None, value: object, keep_email: bool) -> object:
    """Redact one value, recursing into nested containers.

    Args:
        key: Owning field name, or None when the value came from a list.
        value: The value to redact.
        keep_email: True to leave email addresses in the text.

    Returns:
        The redacted value; non-string scalars are returned unchanged.
    """
    if isinstance(value, Mapping):
        return {k: _redact_value(k, v, keep_email) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        # FRE-1800: a string item directly under a credential key takes the key (`{"password":
        # ["x"]}`). A nested list or mapping does not: its own keys decide.
        return [
            _redact_value(key if isinstance(item, str) else None, item, keep_email)
            for item in value
        ]
    if not isinstance(value, str):
        return value
    if key is not None and _is_credential_key(key) and not _is_safe_value(value):
        # The field name alone establishes the value is a credential, so the
        # value's own shape does not need to match a detector.
        return _MARKER.format(name="credential_field")
    return redact_text(value, keep_email=keep_email)


def redact_mapping(data: Mapping[str, object], *, keep_email: bool = False) -> dict[str, object]:
    """Redact every string value in a telemetry document, recursively.

    Field names are preserved — a field named ``password`` stays queryable, only
    its value goes. Dicts and lists are traversed at any depth; non-string
    scalars pass through with their types intact. The input is not mutated.

    Args:
        data: The telemetry document about to be indexed.
        keep_email: True to leave email addresses in the text (see ``redact_text``).

    Returns:
        A new dict with secret-shaped content replaced by attributable markers.
    """
    return {key: _redact_value(key, value, keep_email) for key, value in data.items()}


#: A coordinate that follows a key such as ``"latitude":`` or ``'lon':`` (JSON or Python repr).
_KEYED_COORDINATE: Final = re.compile(
    r"""(?P<key>["']?\b(?:latitude|longitude|lat|lon|lng)["']?\s*[:=]\s*)(?P<num>-?\d{1,3}\.\d+)""",
    re.IGNORECASE,
)

#: Two long decimals side by side, such as ``43.12345, 5.12345``.
_COORDINATE_PAIR: Final = re.compile(
    r"(?<![\d.])(?P<lat>-?\d{1,2}\.\d{3,})\s*,\s*(?P<lon>-?\d{1,3}\.\d{3,})(?![\d.])"
)


def _two_decimals(number: str) -> str:
    return f"{float(number):.2f}"


def round_coordinates(text: str) -> str:
    """Round every coordinate in a text to two decimals (about 1 km).

    FRE-1813: the debug event of an LLM call carries the start of each message, and the
    ``get_location`` tool result opens with exact coordinates. The log index keeps them for
    months. Rounding happens at the logging seam, so the model still sees the exact result.
    Call it before any cut to a preview length, so a cut cannot split a number.

    Args:
        text: Message text, possibly JSON or a Python repr.

    Returns:
        The text with keyed coordinates (``latitude``, ``longitude``, ``lat``, ``lon``,
        ``lng``) and bare coordinate pairs rounded.
    """
    text = _KEYED_COORDINATE.sub(lambda m: f"{m.group('key')}{_two_decimals(m.group('num'))}", text)
    return _COORDINATE_PAIR.sub(
        lambda m: f"{_two_decimals(m.group('lat'))}, {_two_decimals(m.group('lon'))}", text
    )


#: A query parameter that carries a signature or a key, in a URL.
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:sig|signature|key|x-amz-signature)=)[^&\s\"'#<>]+",
)
#: ``NAME_URL=...``, ``NAME_B64: ...``, ``NAME_KEY = ...`` with a value that looks like a secret.
_NAMED_SECRET = re.compile(
    r"""(?x)
    (\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*_(?:URL|B64|KEY)["']?\s*[:=]\s*["']?)
    ([^\s"']{16,})
    """,
    re.IGNORECASE,
)


def redact_extra(text: str) -> str:
    """Remove the secret shapes that the log filter does not cover and that a page can hold.

    A signed URL (``?sig=``, ``?key=``, ``X-Amz-Signature=``), and a value after a name that ends
    with ``_URL``, ``_B64`` or ``_KEY`` when the value is 16 characters or longer. This runs on
    the stored form only. The log filter and its tests do not change.

    Args:
        text: Any text.

    Returns:
        The text with each such shape replaced by a marker.
    """
    text = _QUERY_SECRET.sub(r"\1[REDACTED:query]", text)
    return _NAMED_SECRET.sub(r"\1[REDACTED:named]", text)


def redact_stored_text(text: str) -> str:
    """Run the secret filter of the capture records, then the extra shapes, over one string.

    The redaction of a stored tool result (FRE-1990) and of the passages of an original message
    that ``search_memory`` returns (FRE-2001). Email addresses stay.

    Args:
        text: Any text.

    Returns:
        The redacted text.

    Raises:
        ValueError: The filter failed. The log filter then returns its fault marker, and a stored
            result must not hold it.
    """
    redacted = redact_extra(redact_text(text, keep_email=True))
    if _ERROR_MARKER in redacted and _ERROR_MARKER not in text:
        raise ValueError("the secret filter failed")
    return redacted
