"""The only acceptable way untrusted bytes become a command argument.

This box is a data processor fed by other people's web pages. A scraped
"username" is attacker-controlled input that we are about to hand to a binary.
Every value that reaches an argv, a URL we build, or an SQL identifier goes
through one of these functions first; anything that has not is refused with
:class:`UnsafeInput`, which is a *result*, not a crash.

Rules are deliberately narrower than "it parses". We do not accept a handle that
*could* be legal elsewhere; we accept the subset our tools can be given safely.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Final, Sequence

# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #


class UnsafeInput(ValueError):
    """Input failed validation. Message must never echo the offending value.

    Echoing is how a scraper's payload ends up in our logs, our error tracker,
    or — if a caller formats it into a shell string — in a command line.
    """

    def __init__(self, field: str, rule: str) -> None:
        self.field = field
        self.rule = rule
        super().__init__(f"refused {field}: {rule}")


# --------------------------------------------------------------------------- #
# identifiers
# --------------------------------------------------------------------------- #

ORG8_RE: Final = re.compile(r"^[a-z0-9]{8}$")
_TENANT_RE: Final = re.compile(r"^[a-z][a-z0-9_]{2,47}$")
_UUID_RE: Final = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def org8(value: Any) -> str:
    """8 lowercase alnum chars derived from the org uuid (CONTRACT §2)."""
    if not isinstance(value, str) or not ORG8_RE.match(value):
        raise UnsafeInput("org8", "must be 8 lowercase alphanumeric characters")
    return value


def tenant_schema(value: Any) -> str:
    """Schema name for interpolation. Never accepts anything not org8-shaped."""
    text = str(value)
    bare = text[9:] if text.startswith("kalki_t_") else text
    org8(bare)
    if not _TENANT_RE.match(text):
        raise UnsafeInput("schema", "not a derived tenant schema")
    return text


def uuid4(value: Any, field: str = "id") -> str:
    text = str(value).strip().lower()
    if not _UUID_RE.match(text):
        raise UnsafeInput(field, "must be a canonical uuid4")
    return text


# --------------------------------------------------------------------------- #
# platform / enum-ish values
# --------------------------------------------------------------------------- #

#: Back ends a fetcher exists for, in this build. This is a *hint list* for the console and the
#: waterfall's default path, not an admission test — see ``platform`` for why refusal is the wrong
#: guard here.
PLATFORMS: Final[frozenset[str]] = frozenset(
    {
        "telegram",
        "reddit",
        "youtube",
        "x",
        "instagram",
        "facebook",
        "linkedin",
        "web",
        "gmb",
        "gstin",
        "mca",
        "phone",
        "email",
        "github",
        "discord",
    }
)

#: The contract of every ``platform`` column in the tenant DDL: ascii, 1..32, and no separator that
#: could collide with the ``:`` in a Redis cap key.
PLATFORM_SHAPE: Final = re.compile(r"^[a-z0-9_]{1,32}$")


def platform(value: Any) -> str:
    """Normalise a platform label and enforce its *shape*, refusing anything that could break a key.

    Not a closed allowlist, deliberately. ``signal_playbooks.platform`` (002) and
    ``osint_identifiers.platform`` (001) are free VARCHAR(32) with only a length CHECK, because the
    blueprint's whole premise is that a D2C client and a healthcare client watch different surfaces —
    ``whatsapp_channel`` and ``app_store`` are already rows in ``db/seed/002-zealer-tenant.sql``. A
    closed set here made those labels raise inside ``redis_keys.cap_day`` and ``db.insert_signal``, so a
    playbook the owner legitimately configured died at the cap key with no failed row anywhere the
    console could show it. Unknown-to-us is a normal state of a multi-industry table, not an attack.

    No tier dispatches on this value today (the waterfall fetches by tier, not by name), so nothing
    downstream trusts it to select code. When a fetcher registry is added, key it on ``PLATFORMS`` and
    fall back to ``web`` — the closed check belongs *there*, where an unknown label means "no way to
    fetch", not here, where it means "this tenant is different from the last one".
    """
    text = str(value or "").strip().lower()
    if not PLATFORM_SHAPE.match(text):
        raise UnsafeInput("platform", "not a 1-32 char [a-z0-9_] label")
    return text


def one_of(value: Any, allowed: Sequence[str], field: str = "value") -> str:
    text = str(value)
    if text not in allowed:
        raise UnsafeInput(field, "not in the allowlist")
    return text


# --------------------------------------------------------------------------- #
# handle / username
# --------------------------------------------------------------------------- #

# No leading '-': a leading dash is how a "username" turns into a CLI flag.
# No '/', ':', whitespace, quotes, backslash, ';', '|', '&', '$', '`'.
HANDLE_RE: Final = re.compile(r"^(?!-)[A-Za-z0-9][A-Za-z0-9_.]{0,62}[A-Za-z0-9]$")
HANDLE_SINGLE_RE: Final = re.compile(r"^[A-Za-z0-9]$")


def handle(value: Any) -> str:
    """A public username/shortcode, safe to place in an argv as a bare value."""
    if not isinstance(value, str):
        raise UnsafeInput("handle", "must be text")
    text = value.strip()
    if len(text) == 1:
        if not HANDLE_SINGLE_RE.match(text):
            raise UnsafeInput("handle", "single character not permitted")
        return text
    if not HANDLE_RE.match(text):
        raise UnsafeInput("handle", "outside the conservative character class")
    return text


def free_text(value: Any, max_len: int = 2000) -> str:
    """Scraped prose: no control chars (a newline can forge a log line), capped."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise UnsafeInput("text", "must be text")
    cleaned = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in value)
    cleaned = re.sub(r" {2,}", " ", cleaned).strip()
    return cleaned[:max_len]


# --------------------------------------------------------------------------- #
# contacts
# --------------------------------------------------------------------------- #

E164_RE: Final = re.compile(r"^\+?[1-9]\d{7,14}$")
#: A national Indian subscriber number: ten digits, mobile range 6-9 (landlines carry a
#: separate STD code and are not what we message).
IND_NSN_RE: Final = re.compile(r"^[6-9]\d{9}$")


def phone_e164(value: Any) -> str:
    """Canonicalise to E.164 and nothing else.

    Scrapers produce `098765 43210`, `+91-98765-43210`, `٩٨٧...`. We strip to
    ASCII digits, refuse anything ambiguous, and never keep the raw form — the
    raw form is what makes a phone column unjoinable and unindexable later.

    A number with no country code is only resolved when it can be resolved unambiguously, which on
    this platform means India (001:86 names `"+91 98765 43210"`, `"09876543210"` and `"919876543210"`
    as *one lead*, and the owner's daily cap is counted per lead). Anything else stays a refusal
    rather than a guess: the shape check alone accepts a bare `9876543210` as `+9876543210`, which is
    a real-looking number in no country, and a wrong country code is a message sent to a stranger.
    """
    if not isinstance(value, str):
        raise UnsafeInput("phone", "must be text")
    digits = re.sub(r"[^\d+]", "", value)
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if digits.startswith("+0"):
        digits = "+" + digits[1:].lstrip("0")
    if not digits.lstrip("+"):
        raise UnsafeInput("phone", "no digits after normalisation")
    if not digits.startswith("+"):
        national = digits.lstrip("0")
        if IND_NSN_RE.match(national):
            digits = "+91" + national
        elif national.startswith("91") and IND_NSN_RE.match(national[2:]):
            digits = "+91" + national[2:]
        else:
            raise UnsafeInput("phone", "national number without a resolvable country code")
    if not E164_RE.match(digits):
        raise UnsafeInput("phone", "not a canonical E.164 subscriber number")
    return digits


EMAIL_RE: Final = re.compile(
    r"^[A-Za-z0-9!#$%*+/=?^_`{|}~.-]{1,64}@[A-Za-z0-9][A-Za-z0-9.-]{1,253}$"
)


def email(value: Any) -> str:
    if not isinstance(value, str):
        raise UnsafeInput("email", "must be text")
    text = value.strip().lower()
    if not EMAIL_RE.match(text) or ".." in text or text.startswith(".") or "@" not in text:
        raise UnsafeInput("email", "not a conservative address form")
    local, _, domain = text.partition("@")
    if domain.startswith("-") or domain.endswith("-") or ".." in domain:
        raise UnsafeInput("email", "malformed domain")
    return text


PIN_RE: Final = re.compile(r"^[1-9]\d{5}$")


def pin_code(value: Any) -> str:
    text = str(value).strip()
    if not PIN_RE.match(text):
        raise UnsafeInput("pin_code", "must be 6 digits, non-zero leading")
    return text


# --------------------------------------------------------------------------- #
# urls
# --------------------------------------------------------------------------- #


def http_url(value: Any, *, max_len: int = 2048) -> str:
    """Absolute http(s) URL with no embedded credentials.

    ``userinfo`` is the hazard: `https://x/?` aside, `https://token@host/` is a
    request we would be signing with a secret we then log. Also refuses
    non-http schemes outright — a scraper that hands us `file://` or
    `gopher://` is either broken or probing us.
    """
    if not isinstance(value, str):
        raise UnsafeInput("url", "must be text")
    text = value.strip()
    if not text or len(text) > max_len:
        raise UnsafeInput("url", "empty or over length")
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in text):
        raise UnsafeInput("url", "contains control characters")
    if "\\" in text:
        raise UnsafeInput("url", "backslash is not a URL character")
    scheme, sep, rest = text.partition("://")
    if not sep or scheme.lower() not in ("http", "https"):
        raise UnsafeInput("url", "scheme must be http or https")
    hostpart, slash, _ = rest.partition("/")
    if "@" in hostpart:
        raise UnsafeInput("url", "userinfo in authority is refused")
    host = hostpart.rsplit(":", 1)[0] if _looks_port(hostpart) else hostpart
    if not host:
        raise UnsafeInput("url", "missing host")
    if ":" in hostpart:
        _, _, port = hostpart.rpartition(":")
        if not port.isdigit() or not (1 <= int(port) <= 65535):
            raise UnsafeInput("url", "invalid port")
    return text


def _looks_port(hostpart: str) -> bool:
    tail = hostpart.rpartition(":")[2]
    return bool(tail) and tail.isdigit()


def private_host(value: Any, *, allow_loopback: bool = True) -> str:
    """Host that we are permitted to reach for the second-node dispatch.

    Tier2 runs on the workstation, reached over a *private* address only. If a
    config value or a DB row ever points us at a public host, the logged-in
    session's cookies would leave the stack unencrypted-by-our-control. So this
    is a resolver-free syntactic gate on purpose: literal IP or a name we
    resolve elsewhere, and IPs must be RFC1918/ULA.
    """
    if not isinstance(value, str) or not value or len(value) > 253:
        raise UnsafeInput("host", "must be a non-empty hostname or address")
    text = value.strip().strip("[]")
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in text):
        raise UnsafeInput("host", "control characters")
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        # A name is fine syntactically; the caller must still pin it to a
        # resolved private address before connecting (tier2 does this).
        if re.match(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9-]{1,63})*$", text):
            return text.lower()
        raise UnsafeInput("host", "neither a literal address nor a legal hostname") from None
    if addr.version == 6:
        if addr.is_private or (allow_loopback and addr.is_loopback):
            return text
        raise UnsafeInput("host", "IPv6 address is not private")
    if addr.is_unspecified or addr.is_multicast or addr.is_link_local:
        raise UnsafeInput("host", "address class is not permitted")
    if addr.is_private or (allow_loopback and addr.is_loopback):
        return text
    raise UnsafeInput("host", "IPv4 address is not in a private range")


# --------------------------------------------------------------------------- #
# argv
# --------------------------------------------------------------------------- #

MAX_ARG_LEN: Final = 256
MAX_ARGV: Final = 32
# A value starting with '-' is only ever allowed as an explicit, caller-declared flag
# token (see argv(flags=...) for the argv path, argv_value(allow_flag=True) for a
# standalone one); never implicitly, and never because it looks like a flag.
# Printable ASCII only: control bytes truncate a value or forge a line in
# whatever file the tool writes.
_ARGV_SAFE = re.compile(r"^[ -~]+$")
# A data value is also refused if it looks like an option smuggled in
# mid-string, or carries shell-ish syntax the tool might re-parse. A lone "&" is
# allowed because a query string is a legal argument ("?a=1&b=2"); every operator
# that could chain a second command is not.
_ARGV_SUSPECT = re.compile(r"(?:^|\s)-{1,2}[A-Za-z]|\$[(\{]|;|\||&&|`")
# The end-of-options delimiter, which every tool accepts and which carries no payload.
# It is the one dash-token argv() recognises without being told; option names themselves
# have to be declared per call (see argv), because a rule about *shape* is a rule a
# scraped string can satisfy -- "--no-sandbox" is a perfectly formed long option.
_END_OF_OPTIONS = "--"


def argv_value(value: Any, *, field: str = "arg", allow_flag: bool = False) -> str:
    """One argv element carrying *data*.

    ``shell=False`` alone is not enough: `--config=/tmp/x` passed as a plain
    value is still an option-injection primitive for the tool we are calling,
    and a NUL or newline truncates or forges whatever the tool does with it.
    """
    if not isinstance(value, str):
        raise UnsafeInput(field, "argument values must be text")
    text = value
    if len(text) > MAX_ARG_LEN:
        raise UnsafeInput(field, "argument value over length")
    if any(ch in text for ch in ("\x00", "\n", "\r", "\x1b", "\x7f")):
        raise UnsafeInput(field, "control characters in argument value")
    if text.startswith("-") and not allow_flag:
        raise UnsafeInput(field, "value begins with a dash and could parse as an option")
    if allow_flag:
        if not re.match(r"^--?[A-Za-z0-9][A-Za-z0-9:_./=-]{0,255}$", text):
            raise UnsafeInput(field, "flag token outside the permitted form")
        return text
    if not _ARGV_SAFE.match(text):
        raise UnsafeInput(field, "character class not permitted")
    if _ARGV_SUSPECT.search(text):
        raise UnsafeInput(field, "option-like or shell-like sequence in data value")
    return text


def argv(executable: str, args: Sequence[Any], *,
         flags: frozenset[str] = frozenset()) -> tuple[str, ...]:
    """Full argv tuple. Caller must have resolved ``executable`` already.

    An argv list mixes two kinds of element that cannot share one rule: the option
    tokens our own call sites author, and data that came from outside. Treating them
    alike is what breaks the lane in both directions -- refusing every leading dash
    makes ``--url`` an unsafe input and no collector can run, and accepting every
    leading dash turns a scraped string into an option of our own tool. So a token is
    an option only if the caller declared it in ``flags`` (memory.TOOL_FLAGS holds the
    vocabulary next to the executable allowlist, so the pairing of tool to option is
    reviewable in one place), and everything else is validated as data.
    """
    if len(args) > MAX_ARGV:
        raise UnsafeInput("argv", "argument count over budget")
    parts = [argv_value(executable, field="executable", allow_flag=False)]
    for i, a in enumerate(args):
        # the isinstance guard is load-bearing: `a in flags` on an unhashable element
        # raises TypeError, which would escape as a crash instead of an UnsafeInput.
        token = isinstance(a, str) and (a == _END_OF_OPTIONS or a in flags)
        parts.append(a if token else argv_value(a, field=f"arg{i}"))
    return tuple(parts)


def bounded_int(value: Any, *, lo: int, hi: int, field: str = "n") -> int:
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise UnsafeInput(field, "must be an integer") from exc
    if not lo <= n <= hi:
        raise UnsafeInput(field, f"must be between {lo} and {hi}")
    return n


def sql_ident(value: Any, field: str = "column") -> str:
    """Column/table name for the few places a name is dynamic (sort fields)."""
    text = str(value)
    if not re.match(r"^[a-z][a-z0-9_]{0,63}$", text):
        raise UnsafeInput(field, "not a bare lowercase identifier")
    return text


def sha256_hex(value: Any) -> str:
    text = str(value).strip().lower()
    if not re.match(r"^[0-9a-f]{64}$", text):
        raise UnsafeInput("digest", "must be 64 hex characters")
    return text
