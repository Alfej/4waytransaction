from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas import RuleConfig
from app.services.rule_engine import (
    approve_rule_revision,
    ensure_default_active_rule,
    parse_nl_rule_to_pending,
    reject_rule_revision,
)


def test_rule_bounds_enforcement():
    with pytest.raises(ValidationError):
        RuleConfig(fee_variance_pct=9.5)  # max is 5.0

    with pytest.raises(ValidationError):
        RuleConfig(timing_window_days=30)  # max is 7


def test_nl_parse_clamping_and_maker_checker(db_session):
    default_rule = ensure_default_active_rule(db_session)
    assert default_rule.status == "ACTIVE"

    pending = parse_nl_rule_to_pending(
        db_session,
        natural_language="Allow a 1-day timing difference around midnight and up to 1.5% card processing fee variance",
        created_by="alice_maker",
    )
    assert pending.status == "PENDING_APPROVAL"
    assert pending.config_json["timing_window_days"] == 1
    assert pending.config_json["fee_variance_pct"] == 1.5

    # Out-of-bounds NL gets clamped with warning
    clamped = parse_nl_rule_to_pending(
        db_session,
        natural_language="Allow a 15-day timing difference and 12% fee variance",
        created_by="alice_maker",
    )
    assert clamped.config_json["timing_window_days"] == 7
    assert clamped.config_json["fee_variance_pct"] == 5.0
    assert len(clamped.validation_warnings_json) >= 2

    # Self-approval blocked
    with pytest.raises(PermissionError):
        approve_rule_revision(db_session, rule_id=pending.id, approved_by="alice_maker")

    # Different checker succeeds and supersedes previous active
    active = approve_rule_revision(db_session, rule_id=pending.id, approved_by="bob_checker")
    assert active.status == "ACTIVE"
    db_session.refresh(default_rule)
    assert default_rule.status == "SUPERSEDED"

    # Reject works on clamped rule
    rejected = reject_rule_revision(
        db_session,
        rule_id=clamped.id,
        rejected_by="bob_checker",
        reason="Too loose for policy",
    )
    assert rejected.status == "REJECTED"
