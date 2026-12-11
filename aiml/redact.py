from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import List, Pattern, Sequence, Tuple

from aiml.config import RedactPattern

TRUNCATION_MARKER = "…[truncated]"
SCRUB_WINDOW_FACTOR = 4
SCRUB_GUARD_CHARS = 8192

_AUTH_WORDS = (
    "authentication|authorization|credentials?|password|passwd|apikey|accountkey|authtoken"
    "|(?:api|auth|access|secret|security|private|session|refresh|client|consumer|subscription|app|bearer)-?"
    "(?:key|token|secret)"
)
_QUOTED_VALUE = r"\"[^\"\n]{%d,512}(?=\")|'[^'\n]{%d,512}(?=')"
_ENV_VALUE = r"(?:" + _QUOTED_VALUE % (1, 1) + r"|\S+)"
_AUTH_VALUE = (
    r"(?:" + _QUOTED_VALUE % (8, 8) + r"|(?:(?:basic|bearer|digest|token|apikey)\s+)?[\"']?[A-Za-z0-9._~+/=-]{8,})"
)
_NOT_AFTER_WORD = r"(?<![A-Za-z0-9_])"
_PRIVATE_KEY_LINE = r"[A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
_KEY_BASE64_LINE = r"\n[ \t]*[A-Za-z0-9+/=]+[ \t]*\r?(?![^\n])"
_KEY_HEADER_LINE = r"\n[A-Za-z][A-Za-z0-9-]*:[ \t][^\n]*"
_KEY_UNTERMINATED_BODY = (
    r"[ \t]*\r?(?:(?:" + _KEY_HEADER_LINE + r")+(?:\n[ \t]*\r?(?=" + _KEY_BASE64_LINE + r"))?"
    r"(?:" + _KEY_BASE64_LINE + r")*|(?:" + _KEY_BASE64_LINE + r")+)"
)

BUILTIN_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("bearer_token", r"(?i)bearer\s+[A-Za-z0-9._\-+/=]{16,}"),
    ("api_key", r"sk-[A-Za-z0-9_\-]{16,}"),
    ("stripe_key", r"(?:sk|rk)_live_[A-Za-z0-9_\-]{16,}"),
    ("github_token", r"gh[pousr]_[A-Za-z0-9]{20,}"),
    ("github_token", r"github_pat_[A-Za-z0-9_]{20,}"),
    ("grafana_token", r"\bgl(?:sa|c)_[A-Za-z0-9_\-+/=]{16,}"),
    ("aws_key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("google_api_key", r"AIza[A-Za-z0-9_\-]{30,}"),
    ("google_api_key", r"AQ\.Ab[A-Za-z0-9_\-]{30,}"),
    ("google_oauth", r"1//[0-9A-Za-z_\-]{20,}"),
    ("meta_token", r"EAA[A-Za-z0-9]{20,}"),
    ("telegram_token", r"\b\d{6,10}:(?:AA[A-Za-z0-9_\-]{30,}|[A-Za-z0-9_\-]{34,35})\b"),
    ("ghl_token", r"pit-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"),
    ("gitlab_token", _NOT_AFTER_WORD + r"glpat-[A-Za-z0-9_\-]{20,}"),
    ("huggingface_token", _NOT_AFTER_WORD + r"hf_[A-Za-z0-9]{30,}"),
    ("npm_token", _NOT_AFTER_WORD + r"npm_[A-Za-z0-9]{36,}"),
    ("pypi_token", _NOT_AFTER_WORD + r"pypi-AgEI[A-Za-z0-9_\-]{50,}"),
    ("atlassian_token", _NOT_AFTER_WORD + r"ATATT[A-Za-z0-9_=\-]{20,}"),
    ("slack_token", r"xox[abprs]-[A-Za-z0-9\-]{10,}"),
    ("slack_token", r"xapp-[A-Za-z0-9\-]{10,}"),
    ("jwt", r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}"),
    ("base64_json_token", r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-+/]{40,}={0,2}"),
    (
        "private_key",
        r"-----BEGIN " + _PRIVATE_KEY_LINE + r"(?:[^-]*(?:-(?!----(?:BEGIN|END) )[^-]*)*-----END " + _PRIVATE_KEY_LINE
        + r"|" + _KEY_UNTERMINATED_BODY + r")",
    ),
    (
        "url_credentials",
        r"[A-Za-z][A-Za-z0-9+.\-]{0,31}://[^:/\s]{0,256}:[^@\s]{1,512}@\S+",
    ),
    ("url_credentials", r"[A-Za-z][A-Za-z0-9+.\-]{0,31}://[^/\s:@]{20,256}@\S+"),
    ("azure_sas", r"(?P<keep>[?&]sig=)[^&\s\"'<>]{16,}"),
    ("docker_auth", r"(?P<keep>\"auth\"\s*:\s*\")[A-Za-z0-9+/=]{16,}(?=\")"),
    (
        "cookie",
        r"(?i)(?<![A-Za-z0-9_-])(?P<keep>(?:set-)?cookie[\"']?[ \t]*:[ \t]*[\"']?)[^\s=;:\"']{1,256}=[^\n\"']{8,}",
    ),
    (
        "auth_header",
        r"(?i)(?<![A-Za-z0-9_-])[A-Za-z0-9_-]*?(?:" + _AUTH_WORDS + r")[\"']?\s*[=:]\s*" + _AUTH_VALUE,
    ),
    ("auth_header", r"(?i)(?<![A-Za-z0-9_-])(?:secret|token)[\"']?\s*[=:]\s*" + _AUTH_VALUE),
    (
        "env_secret",
        r"(?i)(?<![A-Za-z0-9_])(?:ANTHROPIC_API_KEY|OPENAI_API_KEY|OPENROUTER_API_KEY|VOYAGE_API_KEY|MISTRAL_API_KEY"
        r"|GROQ_API_KEY|HF_TOKEN|HUGGINGFACE_TOKEN|AWS_(?:SECRET_)?ACCESS_KEY[A-Z_]*|GITHUB_TOKEN|GH_TOKEN|GITLAB_TOKEN"
        r"|GOOGLE_API_KEY|GEMINI_API_KEY|OLLAMA_API_KEY)[\"']?\s*[=:]\s*" + _ENV_VALUE,
    ),
    (
        "env_secret",
        r"(?i)\b[A-Z][A-Z0-9_]*_(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|CREDENTIALS|PRIVATE_KEY)"
        r"[\"']?\s*[=:]\s*" + _ENV_VALUE,
    ),
    ("env_secret", r"\b[A-Z][A-Z0-9_]*_(?:KEY_ID|PASSPHRASE|SIGNING_KEY|PEPPER|SALT)[\"']?\s*[=:]\s*" + _ENV_VALUE),
    (
        "credential_path",
        r"(?i)(?<!\S)(?P<keep>[^\\/\s]*?)(?:[A-Za-z]:)?(?=[\\/])\S*?[\\/]\.(?:ssh|aws|kube|gnupg|config[\\/]gcloud)"
        r"(?:[\\/]\S+)?",
    ),
)

_ESCAPES = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[ -/]+[0-~]|\x1b[@-Z\\-_]"
)
_ESCAPE_PASSES = 8
_CONTROLS = re.compile(
    "[\x00-\x06\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f-\x9f\u00ad\u061c\u200b-\u200f\u202a-\u202e"
    "\u2060-\u2064\u2066-\u2069\ufeff\ud800-\udfff]"
)
_BEARER_JOIN = re.compile(r"((?i:bearer))((?:" + _ESCAPES.pattern + r"|[^A-Za-z0-9._\-+/=]){1,64}?)"
                          r"(?=[A-Za-z0-9._\-+/=])")
_HIDDEN_CATEGORIES = frozenset(("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp", "Mn", "Me"))
_FILLER_CODE_POINTS = frozenset((0x115F, 0x1160, 0x2800, 0x3164, 0xFFA0))
_KEPT_SPACES = frozenset("\t\n\r")
_LONE_BELLS = re.compile("(\x1b\\][^\x07\x1b]*\x07)|\x07")
_ESCAPE_BYTES = re.compile("[\x07\x1b]")
_MARKER = re.compile(r"\[REDACTED:[a-z0-9_]+\]")


@dataclass(frozen=True)
class Finding:
    pattern: str
    start: int
    end: int


class Redactor:
    def __init__(self, extra_patterns: Sequence[RedactPattern] = (), allowlist: Sequence[str] = ()) -> None:
        compiled: List[Tuple[str, Pattern[str]]] = [(name, re.compile(regex)) for name, regex in BUILTIN_PATTERNS]
        compiled.extend((pattern.name, re.compile(pattern.regex)) for pattern in extra_patterns)
        self._patterns: Tuple[Tuple[str, Pattern[str]], ...] = tuple(compiled)
        self._allowlist: Tuple[str, ...] = tuple(allowlist)

    def scrub(self, text: str) -> str:
        cleaned = _strip_terminal_codes(text)
        for name, pattern in self._patterns:
            cleaned = pattern.sub(lambda match: self._replace(name, match), cleaned)
        return cleaned

    def find(self, text: str) -> List[Finding]:
        """Report secrets in text as scrub sees it, with terminal codes stripped; spans refer to that stripped text."""
        stripped = _strip_terminal_codes(text)
        findings: List[Finding] = []
        piece_start = 0
        for marker in _MARKER.finditer(stripped):
            findings.extend(self._find_in(stripped, piece_start, marker.start()))
            piece_start = marker.end()
        findings.extend(self._find_in(stripped, piece_start, len(stripped)))
        return sorted(findings, key=lambda finding: (finding.start, finding.end, finding.pattern))

    def _find_in(self, text: str, start: int, end: int) -> List[Finding]:
        piece = text[start:end]
        findings: List[Finding] = []
        for name, pattern in self._patterns:
            for match in pattern.finditer(piece):
                if self._is_allowed(match):
                    continue
                findings.append(Finding(pattern=name, start=start + _secret_start(match), end=start + match.end()))
        return findings

    def _replace(self, name: str, match: re.Match[str]) -> str:
        if self._is_allowed(match):
            return match.group(0)
        keep = match.group("keep") if "keep" in match.re.groupindex else ""
        return (keep or "") + "[REDACTED:" + name + "]"

    def _is_allowed(self, match: re.Match[str]) -> bool:
        secret = match.string[_secret_start(match) : match.end()]
        return any(entry in secret for entry in self._allowlist)


def _secret_start(match: re.Match[str]) -> int:
    if "keep" not in match.re.groupindex or match.group("keep") is None:
        return match.start()
    return match.end("keep")


def _is_hidden(character: str) -> bool:
    if character in _KEPT_SPACES:
        return False
    return ord(character) in _FILLER_CODE_POINTS or unicodedata.category(character) in _HIDDEN_CATEGORIES


def _space_joined_bearer(match: re.Match[str]) -> str:
    joiner = match.group(2)
    rest = _ESCAPES.sub("", joiner)
    hides = rest != joiner or any(_is_hidden(character) for character in rest)
    if not hides or not all(character.isspace() or _is_hidden(character) for character in rest):
        return match.group(0)
    return match.group(1) + " "


def _strip_terminal_codes(text: str) -> str:
    text = _BEARER_JOIN.sub(_space_joined_bearer, text)
    cleaned = _LONE_BELLS.sub(lambda match: match.group(1) or "", _CONTROLS.sub("", text))
    for _ in range(_ESCAPE_PASSES):
        stripped = _ESCAPES.sub("", cleaned)
        if stripped == cleaned:
            break
        cleaned = stripped
    return _ESCAPE_BYTES.sub("", cleaned)


def truncate_utf8(text: str, max_bytes: int) -> str:
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    return _cut_with_marker(text, max_bytes)


def redact_and_cap(redactor: Redactor, text: str, max_bytes: int) -> str:
    window = max_bytes * SCRUB_WINDOW_FACTOR + SCRUB_GUARD_CHARS
    if len(text) <= window:
        return truncate_utf8(redactor.scrub(text), max_bytes)
    scrubbed = redactor.scrub(text[:window])
    return _cut_with_marker(scrubbed[:-SCRUB_GUARD_CHARS], max_bytes)


def _cut_with_marker(text: str, max_bytes: int) -> str:
    marker_size = len(TRUNCATION_MARKER.encode("utf-8"))
    if max_bytes < marker_size:
        return ""
    encoded = text.encode("utf-8")
    cut = min(max_bytes - marker_size, len(encoded))
    while 0 < cut < len(encoded) and encoded[cut] & 0xC0 == 0x80:
        cut -= 1
    return encoded[:cut].decode("utf-8") + TRUNCATION_MARKER
