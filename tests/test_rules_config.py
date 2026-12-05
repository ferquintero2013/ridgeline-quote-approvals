"""Rules live in config and change without a code release."""
import shutil
import time
from decimal import Decimal

import pytest
import yaml

from app.routing import RulesError, RulesProvider, parse_rules
from tests.conftest import make_draft
from app.settings import PROJECT_ROOT

RULES_FILE = PROJECT_ROOT / "config" / "approval_rules.yaml"


def raw_rules():
    return yaml.safe_load(RULES_FILE.read_text(encoding="utf-8"))


def test_config_encodes_the_policy(rules):
    assert rules.low_confidence_threshold == Decimal("0.85")
    assert rules.stock_max_age_hours == 24 and rules.export_max_age_hours == 36
    assert rules.duplicate_window_hours == 24
    assert [t.name for t in rules.tiers] == ["vp_sales", "regional_manager", "specialist_only"]
    assert rules.retry.max_attempts == 4


def test_last_tier_must_be_catch_all():
    raw = raw_rules()
    raw["approval_tiers"] = raw["approval_tiers"][:2]
    with pytest.raises(RulesError, match="catch-all"):
        parse_rules(raw)


def test_unknown_condition_is_rejected():
    raw = raw_rules()
    raw["approval_tiers"][0]["when_any"] = [{"discount_more_than": 25}]
    with pytest.raises(RulesError, match="unknown condition"):
        parse_rules(raw)


def _write(path, raw):
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    time.sleep(0.01)  # make sure the mtime moves on coarse filesystems


def test_rules_reload_without_restart(tmp_path, snapshot, now):
    path = tmp_path / "rules.yaml"
    shutil.copy(RULES_FILE, path)
    provider = RulesProvider(path)
    from app.pricing import price_quote
    from app.routing import route

    draft = make_draft([("RL104165", 10)], discount=18)  # 18%: regional manager today
    q = price_quote(draft, snapshot, now)
    assert route(q, draft, snapshot, provider.get(), now).tier == "regional_manager"

    raw = raw_rules()
    raw["version"] = "2026-11-01"
    raw["approval_tiers"][1]["when_any"][0] = {"effective_discount_pct_over": 20}  # raise threshold
    _write(path, raw)

    rules = provider.get()
    assert rules.version == "2026-11-01"
    assert route(q, draft, snapshot, rules, now).tier == "specialist_only"


def test_broken_edit_keeps_last_good_rules(tmp_path):
    path = tmp_path / "rules.yaml"
    shutil.copy(RULES_FILE, path)
    provider = RulesProvider(path)
    good = provider.get()

    path.write_text("approval_tiers: [this is: not valid", encoding="utf-8")
    time.sleep(0.01)
    assert provider.get() is good
    assert provider.last_error
