"""Canonical content hash and id of a contract document."""
from core.contract import contract_hash, contract_version_id, parse_contract


def test_hash_ignores_formatting_comments_and_key_order():
    a = "name: c\nprovider: p\nevaluators: []\n"
    b = "# hi\nprovider: p\nevaluators: [ ]\nname: 'c'\n"
    assert contract_hash(a) == contract_hash(b)


def test_hash_changes_with_content():
    assert contract_hash("name: c\nprovider: p\n") != contract_hash("name: c\nprovider: q\n")


def test_assertions_are_part_of_the_hashed_document():
    base = "name: c\nprovider: p\n"
    assert contract_hash(base) != contract_hash(base + "assertions: ['x']\n")


def test_version_id_deterministic_per_hash():
    h = contract_hash("name: c\nprovider: p\n")
    assert contract_version_id(h) == contract_version_id(h)
    assert contract_version_id(h) != contract_version_id(h + "0")


def test_parse_contract_matches_load():
    c = parse_contract("name: c\nprovider: p\nassertions: ['starts with a']\n")
    assert c.name == "c" and c.evaluators[0].name == "prose_assertion"
