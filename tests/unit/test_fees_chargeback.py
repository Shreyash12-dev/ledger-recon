"""What a chargeback debits beyond the reversed capture: the only place the penalty is read."""

from pathlib import Path

import pytest

from recon.rules.fees import expected_chargeback
from recon.rules.loader import load_rule_set
from recon.rules.schema import TaxBase

CONFIG = Path(__file__).resolve().parents[2] / "config"
RULES = load_rule_set(CONFIG / "gateways" / "razorpay.yaml", CONFIG)


def test_the_penalty_is_the_fixed_fee_and_tax_on_it() -> None:
    charge = expected_chargeback(420_000, RULES)
    assert charge.fee == RULES.chargeback.fixed_fee_minor
    # 18% of a 1,500.00 fee, which the rule file says is the base.
    assert RULES.chargeback.tax.base is TaxBase.FEE
    assert charge.tax == 27_000
    assert charge.tax_bps_used == RULES.chargeback.tax.rate_bps


def test_the_fee_base_does_not_depend_on_the_reversed_amount() -> None:
    assert expected_chargeback(1, RULES) == expected_chargeback(9_999_999, RULES)


def test_a_gross_base_taxes_the_reversed_capture() -> None:
    gross_based = RULES.model_copy(
        update={
            "chargeback": RULES.chargeback.model_copy(
                update={"tax": RULES.chargeback.tax.model_copy(update={"base": TaxBase.GROSS})}
            )
        }
    )
    assert expected_chargeback(420_000, gross_based).tax == 75_600  # 18% of 4,200.00


@pytest.mark.parametrize("original", [0, -1])
def test_a_chargeback_reverses_a_positive_capture(original: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        expected_chargeback(original, RULES)
