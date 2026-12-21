"""Every scraped field is hostile input. These tests are the proof, not the promise."""

from __future__ import annotations

import pytest

from collectors import validate
from collectors.validate import UnsafeInput

# The payloads below are the ones that actually show up in scraped data. They are written
# as literals rather than generated so a reader can see exactly what is being refused.


@pytest.mark.unit
def test_org8_must_be_exactly_eight_lowercase_alnum() -> None:
    assert validate.org8("aa11bb22") == "aa11bb22"
    for hostile in ("AA11BB22", "aa11bb2", "aa11bb223", "aa11-bb2", "", None, "aa11bb22; DROP"):
        with pytest.raises(UnsafeInput):
            validate.org8(hostile)


@pytest.mark.unit
def test_org8_cannot_be_a_sql_or_path_token() -> None:
    for shape in ("../../etc", "a' OR '1'='1", "kalki_t_aa", "%s", "aa11bb2\n"):
        with pytest.raises(UnsafeInput):
            validate.org8(shape)


@pytest.mark.unit
def test_handle_refuses_a_leading_dash_so_a_name_is_not_a_flag() -> None:
    with pytest.raises(UnsafeInput) as exc:
        validate.handle("--config=/tmp/evil")
    assert exc.value.field == "handle"
    assert validate.handle("shopkeeper_42") == "shopkeeper_42"


@pytest.mark.unit
def test_handle_refuses_shell_metacharacters_and_newlines() -> None:
    for hostile in ("a;rm -rf /", "a`id`", "a|nc -e", "a\nb", "$(whoami)", "a b", "a/b", "a\\b"):
        with pytest.raises(UnsafeInput):
            validate.handle(hostile)


@pytest.mark.unit
def test_free_text_strips_control_bytes_and_caps_length() -> None:
    forged = validate.free_text("real line\nfake log line\x1b[31mred")
    assert "\n" not in forged and "\x1b" not in forged
    assert len(validate.free_text("x" * 9000, max_len=200)) == 200
    with pytest.raises(UnsafeInput):
        validate.free_text(12345)  # type: ignore[arg-type]


@pytest.mark.unit
def test_http_url_refuses_credentials_and_non_http_schemes() -> None:
    for hostile in ("https://token@host.example/x", "file:///etc/passwd", "gopher://x/1", "http://", "//host/x"):
        with pytest.raises(UnsafeInput):
            validate.http_url(hostile)
    assert validate.http_url("https://example.com/a?b=1") == "https://example.com/a?b=1"


@pytest.mark.unit
def test_http_url_refuses_backslash_and_control_characters() -> None:
    with pytest.raises(UnsafeInput):
        validate.http_url("https://example.com\\..\\admin")
    with pytest.raises(UnsafeInput):
        validate.http_url("https://example.com/\n\nGET /evil HTTP/1.1")


@pytest.mark.unit
def test_private_host_allows_rfc1918_and_refuses_public() -> None:
    assert validate.private_host("10.0.0.9") == "10.0.0.9"
    assert validate.private_host("192.168.1.40") == "192.168.1.40"
    assert validate.private_host("fd00::12") == "fd00::12"
    for public in ("8.8.8.8", "1.1.1.1", "169.254.1.1", "224.0.0.1"):
        with pytest.raises(UnsafeInput):
            validate.private_host(public)


@pytest.mark.unit
def test_phone_normalises_and_refuses_junk() -> None:
    assert validate.phone_e164("+91-98765-43210") == "+919876543210"
    # 001:86 — three spellings, one lead. A bare national number used to become "+9876543210",
    # which passes the shape check and is a real-looking number in no country.
    for same_lead in ("09876543210", "098765 43210", "9876543210", "919876543210", "0091 9876543210"):
        assert validate.phone_e164(same_lead) == "+919876543210"
    # Refused rather than guessed: a national number that is not an Indian mobile has no
    # determinable country, and a wrong country code is a message to a stranger.
    for junk in ("", "abc", "12", "000", "+0", "1234567", "1234567890"):
        with pytest.raises(UnsafeInput):
            validate.phone_e164(junk)


@pytest.mark.unit
def test_platform_enforces_the_column_shape_not_a_closed_list() -> None:
    """A new industry's surface is configuration; a `:` in it is a Redis key injection.

    ``whatsapp_channel`` and ``app_store`` are rows in db/seed/002-zealer-tenant.sql. A closed
    allowlist refused them inside ``redis_keys.cap_day``, so the playbook died before it ever ran.
    """
    for label in ("whatsapp_channel", "app_store", "justdial", "reddit"):
        assert validate.platform(label) == label.lower()
    for hostile in ("reddit:x", "red\x00dit", "a" * 33, "", "not a platform", "UPPER CASE"):
        with pytest.raises(UnsafeInput):
            validate.platform(hostile)


@pytest.mark.unit
def test_email_refuses_header_injection_shapes() -> None:
    assert validate.email("Sales@BalajiTraders.Example") == "sales@balajitraders.example"
    for hostile in ("a@b..com", ".a@b.com", "a b@c.com", "a@b\n.com", "a@@b.com", ""):
        with pytest.raises(UnsafeInput):
            validate.email(hostile)


@pytest.mark.unit
def test_argv_value_blocks_option_injection_and_shell_syntax() -> None:
    for hostile in ("--config=/tmp/x", "$(id)", "`id`", "a && rm -rf /", "a | nc", "-f", "x\ny", "x\x00y"):
        with pytest.raises(UnsafeInput):
            validate.argv_value(hostile, field="scraped")
    assert validate.argv_value("--json", allow_flag=True) == "--json"
    assert validate.argv_value("shopkeeper_42") == "shopkeeper_42"


@pytest.mark.unit
def test_an_argv_option_is_admissible_only_when_the_caller_declared_it() -> None:
    """The rule that lets a collector pass ``--url`` without letting page content pass an option.

    Shape is not authority: ``--no-sandbox`` is a perfectly well-formed long option, which is
    precisely why accepting anything dash-shaped would be the bug. An element is an option only
    if the caller's own ``flags`` named it; the end-of-options delimiter is the one exception
    because it carries nothing.
    """
    exe = "/usr/local/bin/burst-attest"
    flags = frozenset({"--url"})
    assert validate.argv(exe, ["--url", "example.com", "--"], flags=flags) == (
        exe, "--url", "example.com", "--")
    for undeclared in ("--no-sandbox", "--output=/etc/passwd", "--url=x", "-c", "--org"):
        with pytest.raises(UnsafeInput):
            validate.argv(exe, [undeclared, "example.com"], flags=flags)
    with pytest.raises(UnsafeInput):
        validate.argv(exe, [["--url"]], flags=flags)  # unhashable is a refusal, not a TypeError


@pytest.mark.unit
def test_argv_bounds_the_argument_count() -> None:
    with pytest.raises(UnsafeInput):
        validate.argv("/usr/local/bin/socid", ["a"] * 40)
    assert validate.argv("/usr/local/bin/socid", ["x"]) == ("/usr/local/bin/socid", "x")


@pytest.mark.unit
def test_a_refusal_never_echoes_the_value_it_refused() -> None:
    """A validation error can be logged. The value it carries may be a customer's phone."""
    secret = "--token=9876543210"
    with pytest.raises(UnsafeInput) as exc:
        validate.argv_value(secret, field="phone_arg")
    assert "9876543210" not in str(exc.value) and "token" not in str(exc.value)
    assert exc.value.field == "phone_arg"          # *what* was refused is still reportable
    with pytest.raises(UnsafeInput) as handle_exc:
        validate.handle("a;rm -rf /tmp/9876543210")
    assert "9876543210" not in str(handle_exc.value)


@pytest.mark.unit
def test_bounded_int_and_sha_and_ident_gates() -> None:
    assert validate.bounded_int("3", lo=0, hi=5) == 3
    for bad in ("-1", "6", "x", None):
        with pytest.raises(UnsafeInput):
            validate.bounded_int(bad, lo=0, hi=5, field="tier")
    assert validate.sql_ident("consumer_score") == "consumer_score"
    with pytest.raises(UnsafeInput):
        validate.sql_ident("consumer_score; DROP TABLE x")
    with pytest.raises(UnsafeInput):
        validate.sha256_hex("not-a-digest")


@pytest.mark.unit
def test_uuid4_gate_protects_the_join_keys() -> None:
    assert validate.uuid4("5f0f0f0f-1111-2222-3333-444444444444", "entity_id")
    for bad in ("1", "5f0f0f0f-1111-2222-3333-44444444444", "'; DELETE FROM osint_entities; --"):
        with pytest.raises(UnsafeInput):
            validate.uuid4(bad, "entity_id")
