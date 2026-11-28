"""表 69-1 正向路径: 合法契约必须通过三层校验并产出 Contract。"""
from __future__ import annotations

from datetime import date

import pytest

from hive.errors import ContractError, ErrorCode
from hive.schema import Contract
from hive.validator import mint_contract_id, validate


def test_valid_contract_passes(signed, tenant_rule, now):
    contract = validate(signed(), tenant_rule, now=now)
    assert isinstance(contract, Contract)
    assert contract.contract_id is None
    assert contract.budget.token == 120000
    assert len(contract.rubric) == 2


def test_valid_contract_with_minted_id(signed, tenant_rule, now):
    contract = validate(signed(contract_id="c-20261115-0007"), tenant_rule, now=now)
    assert contract.contract_id == "c-20261115-0007"


def test_site_backend_entry_allowed(signed, tenant_rule, now):
    assert validate(signed(entry="site-backend"), tenant_rule, now=now).entry == "site-backend"


@pytest.mark.parametrize("seq,expected", [(1, "c-20260101-0001"), (9999, "c-20260101-9999")])
def test_mint_contract_id(seq, expected):
    assert mint_contract_id(seq, on=date(2026, 1, 1)) == expected


@pytest.mark.parametrize("seq", [0, 10000, -1])
def test_mint_contract_id_out_of_range(seq):
    with pytest.raises(ContractError) as exc:
        mint_contract_id(seq, on=date(2026, 1, 1))
    assert exc.value.code == ErrorCode.E_ID_GEN


def test_error_payload_is_human_readable(signed, tenant_rule, now):
    with pytest.raises(ContractError) as exc:
        validate(signed(goal="太短"), tenant_rule, now=now)
    payload = exc.value.to_dict()
    assert payload["error"] == "E_GOAL_TOO_SHORT"
    assert payload["field"] == "goal"
    assert payload["message"]
