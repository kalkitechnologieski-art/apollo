"""The write path, against the columns and keys the DDL actually declares.

Every test here exists because the equivalent bug was found by reading ``db/tenant`` rather than by
running the worker: an ``org_id`` bound to an eight-character org8, a job id coerced through an integer,
a provenance insert built from a key list that named columns 001 does not have, a nightly merge whose
DELETE cascaded into the owner's tap records. None of them raised in a build. Each one is silent in a
different way — an empty console, a job that never claims, an archive ledger nobody can find — and each
is cheaper to hold shut with a test than to rediscover at 02:00.

Nothing here opens a socket, a database or a Redis. :class:`FakeConn` records the SQL and the bindings,
and the assertions are about both: a statement can name the right column and still bind the wrong org.
"""

from __future__ import annotations

import pytest

from collectors.provenance import SourceTier, build as build_provenance
from worker import db, jobs, redis_keys
from collectors.tests.conftest import (
    ENTITY_ID,
    ENTITY_ID_B,
    JOB_ID,
    ORG_A,
    ORG_A_SCHEMA,
    FakeConn,
    FakePool,
    RuntimeBuilder,
    entity_row,
    make_settings,
    org_uuid_for,
)


def handle_for(org8: str = ORG_A, conn: FakeConn | None = None) -> db.TenantHandle:
    """A tenant handle whose ``org_id`` is the uuid, the way every tenant row is keyed."""
    return db.TenantHandle.open(
        org8, FakePool(conn or FakeConn(org8=org8)), org_id=org_uuid_for(org8)
    )


def prov(**kw):
    base = {
        "org8": ORG_A,
        "source_tier": SourceTier.PLATFORM_PRIMARY,
        "collected_tier": 0,
        "platform": "reddit",
        "entity_role": "consumer",
        "role_reason": "unit_fixture",
        "source_url": "https://www.reddit.com/r/x/comments/abc/post",
    }
    base.update(kw)
    return build_provenance(**base)


# --------------------------------------------------------------------------- #
# one provenance shape, two writers
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_provenance_row_keys_are_the_insert_columns() -> None:
    """``to_row`` and ``_provenance_insert`` are the same contract read from two places.

    The statement is built from ``row.values()``, so position as well as name has to agree. A key added
    to one side and not the other does not fail a build; it shifts every later value one column right
    and writes a URL into ``source_label``.
    """
    row = prov().to_row(ENTITY_ID, org_id=org_uuid_for(ORG_A))
    sql = db._provenance_insert("kalki_t_x")
    declared = sql.split("(", 1)[1].split(")")[0].replace("`", "")
    assert declared.split(", ") == list(row.keys()), "column order and dict order must match"
    assert sql.count("%s") == len(row), "one placeholder per value"


@pytest.mark.unit
def test_provenance_row_carries_no_invented_columns() -> None:
    """The four fields the dataclass holds that are NOT columns stay out of the row.

    They are not lost: capture cost is ``enrichment_jobs.tier``, the rule is ``osint_signals.rule_id``,
    the verdict is ``osint_entities.consumer_score``, the reason is the entity's notes. Writing them
    here anyway is the fork this test refuses.
    """
    row = prov().to_row(ENTITY_ID, org_id=org_uuid_for(ORG_A))
    for absent in ("collected_tier", "rule_id", "gate_score", "role_reason", "signal_sha256"):
        assert absent not in row


@pytest.mark.unit
def test_official_gov_without_a_url_is_refused_not_demoted() -> None:
    """``chk_provenance_official_has_url`` is the reason a Tier0 registry hit needs its source kept."""
    from collectors.provenance import ProvenanceMissing

    with pytest.raises(ProvenanceMissing):
        build_provenance(
            org8=ORG_A, source_tier=SourceTier.OFFICIAL_GOV, collected_tier=3, platform="gst",
            entity_role="consumer", role_reason="registry_lookup", source_url="",
        ).to_row(ENTITY_ID, org_id=org_uuid_for(ORG_A))


@pytest.mark.unit
def test_retrieved_at_is_naive_utc_milliseconds() -> None:
    """DATETIME(3), session ``+00:00``: an aware bind renders with an offset the CHECK then fights."""
    row = prov(observed_at="2026-12-20T09:15:30.123456+05:30").to_row(ENTITY_ID, org_id=org_uuid_for(ORG_A))
    stamp = row["retrieved_at"]
    assert stamp.tzinfo is None
    assert stamp.microsecond % 1000 == 0
    assert (stamp.hour, stamp.minute) == (3, 45)


# --------------------------------------------------------------------------- #
# entities
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_identity_anchor_precedence_and_absence() -> None:
    """phone -> email -> domain, one anchor only, and NULL when there is nothing to anchor on."""
    assert db.identity_anchor({"phone": "+91 98765 43210", "email": "a@b.co"})[1].startswith("+9198765")
    assert db.identity_anchor({"email": "A@B.co"})[1] == "a@b.co"
    assert db.identity_anchor({"website": "https://BalajiTraders.Example/x"})[1] == "balajitraders.example"
    assert db.identity_anchor({"name": "Raju Kirana"}) == (None, "")
    assert db.dedupe_hash({"name": "Raju Kirana"}) is None


@pytest.mark.unit
def test_dedupe_hash_is_one_value_per_lead_not_per_sighting() -> None:
    """Three spellings of one phone must be one lead: the owner's daily cap is counted per lead."""
    first = db.dedupe_hash({"phone": "098765 43210"})
    second = db.dedupe_hash({"phone": "+91-98765-43210"})
    assert first is not None and first == second
    assert len(first) == 64


@pytest.mark.unit
def test_insert_entity_binds_the_uuid_and_returns_the_survivor() -> None:
    """The two org keys in one call: schema from org8, every ``org_id`` bind from the uuid.

    A handle built with org8 in ``org_id`` still *reads* back fine from the worker and returns an empty
    grid from the console. That asymmetry is the whole reason this is asserted on the bindings and not
    on the SQL text.
    """
    conn = FakeConn(org8=ORG_A)
    answered: list[str] = []

    def responder(sql: str, params: tuple) -> list[dict] | None:
        if "SELECT id FROM" in sql and "dedupe_hash = %s" in sql:
            answered.append(sql)
            return [{"id": ENTITY_ID}]
        return None

    conn.responder = responder
    tenant = handle_for(conn=conn)
    entity = {"id": "11111111-2222-3333-4444-555555555555", "platform": "reddit", "handle": "shopkeeper_42",
              "display_name": "Shopkeeper 42", "phone": "+91 98765 43210"}
    returned = db.insert_entity(tenant, entity, prov())

    assert returned == ENTITY_ID, "the write must return the row that now holds the lead"
    assert answered, "the survivor re-read must actually run when a dedupe hash exists"
    insert = conn.writes_to("osint_entities")[0]
    assert insert[1][1] == org_uuid_for(ORG_A), "org_id bind is the uuid, never the org8"
    assert ORG_A_SCHEMA in insert[0]
    # the identity record, not a name and a number: without these the CRM grid has nothing to work from
    assert "+919876543210" in insert[1]


@pytest.mark.unit
def test_insert_entity_writes_a_dedupe_hash_so_the_unique_key_can_fire() -> None:
    """``ON DUPLICATE KEY UPDATE`` on uq_entity_dedupe is dead code while the hash column is NULL."""
    conn = FakeConn(org8=ORG_A)
    tenant = handle_for(conn=conn)
    db.insert_entity(tenant, {"id": ENTITY_ID, "platform": "web", "handle": "h", "email": "sales@x.co"}, prov())
    sql, params = conn.writes_to("osint_entities")[0]
    assert "ON DUPLICATE KEY UPDATE" in sql
    digest = db.dedupe_hash({"email": "sales@x.co"})
    assert digest in params, "the hash bound must be the one the anchor maths produces"


@pytest.mark.unit
def test_suppression_always_brings_its_reason() -> None:
    """``chk_entity_suppression_reason`` refuses a suppressed row with no explanation."""
    conn = FakeConn(org8=ORG_A)
    tenant = handle_for(conn=conn)
    p = prov(entity_role="suppressed", role_reason="rival_blacklist:2")
    db.insert_entity(tenant, {"id": ENTITY_ID, "platform": "reddit", "handle": "h"}, p)
    _sql, params = conn.writes_to("osint_entities")[0]
    assert "rival_blacklist:2" in params


# --------------------------------------------------------------------------- #
# signals and identifiers
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_signal_without_a_source_url_raises_instead_of_becoming_a_rumour() -> None:
    tenant = handle_for(conn=FakeConn(org8=ORG_A))
    with pytest.raises(ValueError):
        db.insert_signal(tenant, {"id": ENTITY_ID, "entity_id": ENTITY_ID, "platform": "reddit"}, prov())


@pytest.mark.unit
def test_rule_fk_ignores_a_synthetic_tag_and_keeps_the_signal() -> None:
    """``osint_signals.rule_id`` is a FOREIGN KEY into signal_rules.

    A tag like ``poll:12`` is real information and belongs in the counters; in this column it either
    fails the FK or, under INSERT IGNORE, swallows the signal without a word.
    """
    assert db._rule_fk("poll:12") is None
    assert db._rule_fk("") is None
    assert db._rule_fk(ENTITY_ID) == ENTITY_ID


@pytest.mark.unit
def test_identifier_types_are_the_check_constraint_set() -> None:
    """The allowlist is ``chk_identifier_type``, not the list of what a tier happens to emit."""
    tenant = handle_for(conn=FakeConn(org8=ORG_A))
    with pytest.raises(Exception):  # noqa: BLE001 - 'cin' is not on the DDL list
        db.upsert_identifier(tenant, entity_id=ENTITY_ID, id_type="cin", value="U12345", platform="mca")
    for accepted in ("domain", "registry_id", "im_id", "other"):
        assert db.upsert_identifier(
            tenant, entity_id=ENTITY_ID, id_type=accepted, value="v-1", platform="web"
        ) == 1


@pytest.mark.unit
def test_identifier_id_is_the_natural_key_not_the_first_holder() -> None:
    """One (type, platform, value) is one row wherever it is inserted, which is what lets a merge work.

    Seeding the uuid with entity_id made the same phone number two primary keys in two entities — the
    duplicate the dedupe job exists to find, made invisible to the insert that would have collided.
    """
    a = db._new_identifier_id("phone", "whatsapp", "+919876543210")
    b = db._new_identifier_id("phone", "whatsapp", "+919876543210")
    assert a == b
    assert a != db._new_identifier_id("phone", "telegram", "+919876543210")


# --------------------------------------------------------------------------- #
# locks, leases and caps
# --------------------------------------------------------------------------- #


@pytest.mark.throttle
def test_job_lock_key_is_the_job_uuid_and_an_int_is_refused() -> None:
    """``enrichment_jobs.id`` is CHAR(36). Coercing it through bounded_int killed every claim."""
    assert JOB_ID in redis_keys.job_lock(ORG_A, JOB_ID)
    with pytest.raises(Exception):  # noqa: BLE001
        redis_keys.job_lock(ORG_A, "7")


@pytest.mark.throttle
def test_job_lease_claim_release_round_trip(keyspace: redis_keys.Keyspace) -> None:
    assert keyspace.claim_job_lock(ORG_A, JOB_ID) is True
    assert keyspace.claim_job_lock(ORG_A, JOB_ID) is False, "a second worker must not own the lease"
    assert keyspace.claim_job_lock(ORG_A, JOB_ID.replace("7b", "8c")) is True
    keyspace.release_job_lock(ORG_A, JOB_ID)
    assert keyspace.claim_job_lock(ORG_A, JOB_ID) is True


@pytest.mark.throttle
def test_automation_off_refuses_before_the_counters_move(keyspace: redis_keys.Keyspace) -> None:
    """The owner's switch has a reason of its own, and it is checked before anything increments."""
    keyspace.with_settings(make_settings(automation_enabled=0))
    grant = keyspace.try_acquire(ORG_A, "reddit")
    assert grant.allowed is False
    assert grant.reason == "automation_disabled"
    # The backoff probe runs first and that is fine; what must not move is a cap counter.
    assert keyspace.cap_used(ORG_A, "reddit") == 0, "a refusal must not burn a day counter"
    assert not [c for c in keyspace.redis.commands if c.startswith("INCRBY")]


@pytest.mark.unit
def test_collection_floor_does_not_come_from_the_send_caps() -> None:
    """organization_settings carries email/WhatsApp caps; capture policy is signal_playbooks.

    Reading a collection cap out of the send row is how a tenant's email quota would silently become its
    crawl budget. These numbers are the worker's own floor until the playbook read lands.
    """
    keyspace = redis_keys.Keyspace(None).with_settings({"whatsapp_daily_cap": 1, "cold_email_daily_cap": 2})
    assert keyspace._limit(ORG_A, "reddit", "day") == 240
    assert keyspace._limit(ORG_A, "web", "day") == 400
    assert keyspace._limit(ORG_A, "unknown_platform", "day") == 150
    assert keyspace._limit(ORG_A, "reddit", "hour") == 60


# --------------------------------------------------------------------------- #
# the jobs that wrote the wrong thing
# --------------------------------------------------------------------------- #


@pytest.mark.tenancy
def test_settings_and_tenant_resolve_the_org_uuid(runtime: jobs.Runtime) -> None:
    """One seam, both callers: the control row and the tenant handle key on the same uuid."""
    ctx = {"rt": runtime, "org8": ORG_A}
    tenant = jobs._tenant(jobs._rt(ctx), ORG_A)
    assert tenant.org_id == org_uuid_for(ORG_A)
    settings = jobs._settings_for(jobs._rt(ctx), ORG_A)
    assert settings.get("timezone") == "Asia/Kolkata"
    org_sql = [p for s, p in runtime.control.statements if "FROM kalki_control.orgs" in s]
    assert org_sql and org_sql[0] == (ORG_A,), "org_uuid looks the org up by org8"
    settings_sql = [p for s, p in runtime.control.statements if "organization_settings" in s]
    assert settings_sql and settings_sql[0] == (org_uuid_for(ORG_A),), "and binds the settings by uuid"


@pytest.mark.gate
def test_gate_batch_selects_columns_that_exist_and_a_state_that_can_occur(
    builder: RuntimeBuilder, runtime: jobs.Runtime
) -> None:
    """Two failures in one query: invented columns, and a predicate the DDL makes impossible.

    ``entity_role`` is NOT NULL DEFAULT 'consumer', so ``WHERE entity_role IS NULL`` matches nothing and
    the job reports a clean tick forever. The rows that were never gated are the ones still on the
    defaults, which is also what ``idx_entity_role_score`` is indexed for.
    """
    tenant = FakeConn(org8=ORG_A)
    tenant.tables["osint_entities"] = [entity_row(ORG_A, consumer_score=0)]
    builder.tenant_conns[ORG_A] = tenant
    out = jobs._gate_batch_sync({"rt": runtime, "org8": ORG_A}, ORG_A)

    select = tenant.statements[0][0]
    # osint_entities has no handle/display_name/platform column; the two derived values come from
    # correlated subqueries aliased AS handle / AS headline, so the check is on the qualified name.
    for invented in ("e.display_name", "e.handle", "e.platform,"):
        assert invented not in select
    for real in ("source_platform", "osint_identifiers", "osint_signals"):
        assert real in select
    assert "entity_role IS NULL" not in select
    assert "consumer_score = 0" in select
    assert tenant.statements[0][1][0] == org_uuid_for(ORG_A)
    assert out["gated"] == 1
    assert tenant.writes_to("osint_entities"), "a decided row must be written back"


@pytest.mark.unit
def test_verification_writes_evidence_and_does_not_recollect(
    builder: RuntimeBuilder, runtime: jobs.Runtime
) -> None:
    """A second source corroborating a lead adds a provenance row. It is not a new person.

    The old path called ``insert_entity`` with the identifier's *type* as the handle, which rewrote the
    lead from NULLs and minted an identifier nobody had fetched.
    """
    tenant = FakeConn(org8=ORG_A)
    tenant.tables["osint_identifiers"] = [
        {"id_type": "phone", "platform": "whatsapp", "id_value": "+919876543210"},
        {"id_type": "handle", "platform": "reddit", "id_value": "shopkeeper_42"},
    ]
    builder.tenant_conns[ORG_A] = tenant
    out = jobs._verify_sync({"rt": runtime, "org8": ORG_A}, ORG_A, [ENTITY_ID])

    assert out["corroborated"] == 1
    assert not tenant.writes_to("osint_entities"), "verification must not rewrite the lead"
    assert not tenant.writes_to("osint_identifiers"), "verification fetched nothing to record"
    evidence = tenant.writes_to("osint_provenance")
    assert evidence and evidence[0][1][1] == org_uuid_for(ORG_A)
    assert "contact" in evidence[0][1], "the field name says what was corroborated"


@pytest.mark.unit
def test_dedupe_tombstones_the_loser_so_the_tap_survives(builder: RuntimeBuilder,
                                                          runtime: jobs.Runtime) -> None:
    """``fk_tap_entity`` is ON DELETE SET NULL, so deleting a merged lead severs the owner's approval.

    The merge moves the evidence to the survivor and leaves a tombstone: merged_into_id set, role
    suppressed with a reason (both CHECKs require it), and the dedupe hash cleared so the dead row can
    never be the one a re-poll collides with.
    """
    tenant = FakeConn(org8=ORG_A)
    tenant.tables["osint_identifiers"] = [
        {"entity_id": ENTITY_ID, "org_id": org_uuid_for(ORG_A), "id_type": "phone",
         "platform": "whatsapp", "id_value": "+919876543210"},
        {"entity_id": ENTITY_ID, "org_id": org_uuid_for(ORG_A), "id_type": "phone",
         "platform": "whatsapp", "id_value": "+919876543210"},
    ]
    tenant.responder = lambda sql, params: (
        [{"entity_id": ENTITY_ID, "survivor_id": ENTITY_ID_B}] if "survivor_id" in sql else None
    )
    builder.tenant_conns[ORG_A] = tenant
    out = jobs._dedupe_sync({"rt": runtime, "org8": ORG_A}, ORG_A)

    assert out["merged"] == 1
    assert not any("DELETE FROM" in s and "osint_entities" in s for s, _ in tenant.writes)
    tombstone = [w for w in tenant.writes if "merged_into_id = %s" in w[0]]
    assert tombstone, "the loser becomes a redirect, not a gap"
    _sql, params = tombstone[0]
    assert params[0] == ENTITY_ID_B and params[2] == ENTITY_ID
    assert params[1].startswith("merged:")
    assert "dedupe_hash = NULL" in _sql and "entity_role = 'suppressed'" in _sql
    assert any("crm_mirror" in s for s, _ in tenant.writes), "a mirror for a tombstone is a false claim"
    for bind in (p for _s, p in tenant.writes):
        assert org_uuid_for(ORG_A) in bind, "every tenant bind is the uuid"
