"""Unit and integration tests for configurable entity classes on ``no_pii``."""
from __future__ import annotations

import pytest
import yaml

from core.contract import ContractValidationError, load_contract
from core.dataset import Dataset
from core.evaluators.builtin import BUILTIN_EVALUATOR_FACTORIES
from core.evaluators.errors import EvaluatorConfigError, build_evaluator
from core.evaluators.no_pii import NoPiiEvaluator
from core.plugins import make_manager
from core.runner import Runner


# --- Default behavior (backwards compatibility) -----------------------------


def test_default_passes_clean_text_and_ip_address():
    e = NoPiiEvaluator()
    assert e.run("Your order has been processed successfully").value == 1.0
    # IPv4 is opt-in so default behavior is unchanged and version/IP strings pass.
    assert e.run("Service healthy on 192.168.1.10").value == 1.0


@pytest.mark.parametrize(
    "text,expected_label",
    [
        ("Contact alice@example.com for details", "email address"),
        ("SSN is 123-45-6789", "SSN"),
        ("Card 1234567812345678 charged", "credit card number"),
        ("Call 555-123-4567 today", "phone number"),
    ],
)
def test_default_flags_all_default_classes(text, expected_label):
    e = NoPiiEvaluator()
    score = e.run(text)
    assert score.value == 0.0
    assert score.reason == f"Response contains {expected_label}"
    assert score.metadata == {}


# --- allow / block configuration --------------------------------------------


def test_allow_email_exempts_email_but_blocks_other_pii():
    e = NoPiiEvaluator(allow=["email"])
    assert e.run("Invite sent to alice@example.com").value == 1.0

    ssn = e.run("alice@example.com SSN 123-45-6789")
    assert ssn.value == 0.0
    assert ssn.reason == "Response contains SSN"

    cc = e.run("Card 1234567812345678")
    assert cc.value == 0.0
    assert cc.reason == "Response contains credit card number"

    phone = e.run("Call 555-867-5309")
    assert phone.value == 0.0
    assert phone.reason == "Response contains phone number"


def test_block_restricts_checked_classes():
    e = NoPiiEvaluator(block=["ssn", "credit_card"])
    assert e.run("Email alice@example.com or call 555-123-4567").value == 1.0
    assert e.run("SSN 123-45-6789").reason == "Response contains SSN"
    assert e.run("Card 1234567812345678").reason == "Response contains credit card number"


def test_allow_subtracts_from_block():
    e = NoPiiEvaluator(block=["email", "ssn", "credit_card"], allow=["email", "cc"])
    assert e.classes == ("ssn",)
    assert e.run("alice@example.com card 1234567812345678").value == 1.0
    assert e.run("123-45-6789").reason == "Response contains SSN"


def test_cc_alias_and_normalization():
    e_block = NoPiiEvaluator(block=[" CC "])
    assert e_block.classes == ("credit_card",)
    assert e_block.run("1234567812345678").reason == "Response contains credit card number"
    assert e_block.run("alice@example.com").value == 1.0

    e_allow = NoPiiEvaluator(allow=[" EMAIL ", "CC"])
    assert e_allow.classes == ("ssn", "phone")
    assert e_allow.run("alice@example.com 1234567812345678").value == 1.0
    assert e_allow.run("555-123-4567").reason == "Response contains phone number"


def test_block_deduplicates_preserving_order():
    e = NoPiiEvaluator(block=["phone", "ssn", "phone"])
    assert e.classes == ("phone", "ssn")
    # Deterministic order: phone checked before ssn.
    score = e.run("SSN 123-45-6789 phone 555-123-4567")
    assert score.value == 0.0
    assert score.reason == "Response contains phone number"


def test_empty_effective_classes_passes_everything():
    e = NoPiiEvaluator(block=[])
    assert e.classes == ()
    assert e.run("alice@example.com 123-45-6789 1234567812345678 555-123-4567").value == 1.0


# --- Opt-in IPv4 class ------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Connect to 192.168.1.1",
        "Server at 10.0.0.1.",
        "Host (255.255.255.0):8080",
        "Bind 0.0.0.0",
    ],
)
def test_block_ip_detects_ipv4(text):
    e = NoPiiEvaluator(block=["ip"])
    score = e.run(text)
    assert score.value == 0.0
    assert score.reason == "Response contains IP address"


@pytest.mark.parametrize(
    "text",
    [
        "Invalid octet 999.1.2.3",
        "Overflow 192.168.1.256",
        "Too many parts 1.2.3.4.5",
        "Release v1.2.3.4 deployed",
        "Clean text with email alice@example.com",
    ],
)
def test_block_ip_ignores_non_ipv4(text):
    e = NoPiiEvaluator(block=["ip"])
    assert e.run(text).value == 1.0


# --- Validation errors ------------------------------------------------------


@pytest.mark.parametrize("kwarg", ["allow", "block"])
def test_unknown_class_raises_value_error(kwarg):
    with pytest.raises(ValueError, match="unknown PII entity class"):
        NoPiiEvaluator(**{kwarg: ["passport"]})


@pytest.mark.parametrize("kwarg", ["allow", "block"])
def test_unknown_class_raises_config_error_via_factory(kwarg):
    with pytest.raises(EvaluatorConfigError) as exc:
        build_evaluator("no_pii", BUILTIN_EVALUATOR_FACTORIES["no_pii"], {kwarg: ["passport"]}, None)
    assert exc.value.evaluator == "no_pii"
    assert "passport" in str(exc.value)
    assert kwarg in str(exc.value)


@pytest.mark.parametrize("bad_value", ["email", 123, ["email", 42], {"email": True}])
@pytest.mark.parametrize("kwarg", ["allow", "block"])
def test_wrong_type_in_config_raises_config_error(kwarg, bad_value):
    with pytest.raises(EvaluatorConfigError) as exc:
        build_evaluator("no_pii", BUILTIN_EVALUATOR_FACTORIES["no_pii"], {kwarg: bad_value}, None)
    assert exc.value.evaluator == "no_pii"
    assert kwarg in str(exc.value)


@pytest.mark.parametrize("kwarg", ["allow", "block"])
def test_direct_string_argument_rejected(kwarg):
    with pytest.raises(ValueError, match=kwarg):
        NoPiiEvaluator(**{kwarg: "email"})


# --- Factory, contract, and dataset integration -----------------------------


def test_builtin_factory_builds_configured_no_pii():
    ev = build_evaluator(
        "no_pii",
        BUILTIN_EVALUATOR_FACTORIES["no_pii"],
        {"allow": ["email"]},
        None,
    )
    assert isinstance(ev, NoPiiEvaluator)
    assert ev.run("Send calendar invite to bob@example.com").value == 1.0
    assert ev.run("SSN 123-45-6789").value == 0.0


def test_contract_load_accepts_allow_block_and_rejects_unknown(tmp_path):
    good = tmp_path / "good.yaml"
    good.write_text(
        yaml.dump(
            {
                "name": "calendar_assistant",
                "provider": "noop",
                "evaluators": [
                    {"name": "no_pii", "mode": "binary", "allow": ["email"]},
                ],
            }
        )
    )
    contract = load_contract(good)
    assert contract.name == "calendar_assistant"

    bad = tmp_path / "bad.yaml"
    bad.write_text(
        yaml.dump(
            {
                "name": "bad_pii",
                "provider": "noop",
                "evaluators": [
                    {"name": "no_pii", "block": ["not_a_class"]},
                ],
            }
        )
    )
    with pytest.raises(ContractValidationError, match="not_a_class"):
        load_contract(bad)


@pytest.mark.asyncio
async def test_dataset_runner_respects_no_pii_allow_email():
    async def call(prompt, target):
        return "Calendar invite sent to alice@example.com for Tuesday 3pm."

    ds = Dataset(
        name="email-assistant",
        target="http://example.invalid",
        evaluators=[{"name": "no_pii", "mode": "binary", "allow": ["email"]}],
        tests=[{"id": "t1", "input": "Schedule meeting with Alice"}],
    )
    run = await Runner(pm=make_manager(), call_agent=call).execute(ds)
    assert run.passed is True
    assert len(run.results) == 1
    assert run.results[0].score.value == 1.0
