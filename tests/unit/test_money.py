"""Example tests for recon.money, pinned to the worked numbers in DESIGN.md.

Rate literals are fine here: these are fixtures, not engine code.
"""

import pytest

from recon.money import RoundMode, apply_bps, format_amount, parse_amount

# --- apply_bps: worked examples from the design document -------------------


def test_fee_and_tax_on_fee_domestic() -> None:
    # Order 1,000.00; fee 2% = 20.00; GST 18% of the fee = 3.60; net 976.40.
    gross = 100_000
    fee = apply_bps(gross, 200, RoundMode.HALF_UP)
    tax = apply_bps(fee, 1_800, RoundMode.HALF_UP)
    assert fee == 2_000
    assert tax == 360
    assert gross - fee - tax == 97_640


def test_tax_on_gross_is_the_wrong_answer_the_doc_warns_about() -> None:
    assert apply_bps(100_000, 1_800, RoundMode.HALF_UP) == 18_000


def test_per_transaction_rounding_example() -> None:
    # Gross 349.50; fee 6.99; GST on fee 1.2582 rounds half-up to 1.26.
    fee = apply_bps(34_950, 200, RoundMode.HALF_UP)
    assert fee == 699
    assert apply_bps(fee, 1_800, RoundMode.HALF_UP) == 126
    assert apply_bps(fee, 1_800, RoundMode.HALF_EVEN) == 126
    assert apply_bps(fee, 1_800, RoundMode.FLOOR) == 125
    assert apply_bps(fee, 1_800, RoundMode.CEIL) == 126


def test_international_mdr_example() -> None:
    # Gross 10,608.00; MDR 3.5% = 371.28; GST on it 66.8304 -> 66.83; net 10,169.89.
    gross = 1_060_800
    fee = apply_bps(gross, 350, RoundMode.HALF_UP)
    tax = apply_bps(fee, 1_800, RoundMode.HALF_UP)
    assert fee == 37_128
    assert tax == 6_683
    assert gross - fee - tax == 1_016_989


def test_chargeback_fee_tax_example() -> None:
    # 1,500.00 chargeback fee; 18% GST on it is 270.00.
    assert apply_bps(150_000, 1_800, RoundMode.HALF_UP) == 27_000


# --- apply_bps: rounding modes on the .5 boundary --------------------------


@pytest.mark.parametrize(
    ("amount", "mode", "expected"),
    [
        (5, RoundMode.HALF_UP, 3),
        (5, RoundMode.HALF_EVEN, 2),
        (5, RoundMode.FLOOR, 2),
        (5, RoundMode.CEIL, 3),
        (7, RoundMode.HALF_UP, 4),
        (7, RoundMode.HALF_EVEN, 4),
        (-5, RoundMode.HALF_UP, -3),
        (-5, RoundMode.HALF_EVEN, -2),
        (-5, RoundMode.FLOOR, -3),
        (-5, RoundMode.CEIL, -2),
    ],
)
def test_ties_at_fifty_percent(amount: int, mode: RoundMode, expected: int) -> None:
    assert apply_bps(amount, 5_000, mode) == expected


@pytest.mark.parametrize("mode", list(RoundMode))
def test_zero_rate_and_zero_amount(mode: RoundMode) -> None:
    assert apply_bps(123_456, 0, mode) == 0
    assert apply_bps(0, 200, mode) == 0


@pytest.mark.parametrize("mode", list(RoundMode))
def test_negative_rate_is_refused(mode: RoundMode) -> None:
    with pytest.raises(ValueError, match="bps"):
        apply_bps(100_000, -1, mode)


def test_negative_fee_on_a_refund_is_allowed() -> None:
    # Negative amount, not negative rate: a refunded fee.
    assert apply_bps(-100_000, 200, RoundMode.HALF_UP) == -2_000


def test_mode_is_required_and_typed() -> None:
    with pytest.raises((TypeError, ValueError)):
        apply_bps(100, 200, "half_up_ish")  # type: ignore[arg-type]


# --- parse_amount ----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "scale", "expected"),
    [
        ("1000", 100, 100_000),
        ("1000.00", 100, 100_000),
        ("1,000.00", 100, 100_000),
        ("976.40", 100, 97_640),
        ("3,94,221.40", 100, 39_422_140),  # Indian grouping, from DESIGN.md
        ("10,00,000", 100, 100_000_000),
        ("12,34,567", 100, 123_456_700),
        ("1,234,567.89", 100, 123_456_789),  # Western grouping
        ("-12.5", 100, -1_250),
        ("+7", 100, 700),
        ("  42.10  ", 100, 4_210),
        ("0.05", 100, 5),
        ("-0.00", 100, 0),
        ("007.50", 100, 750),
        ("1,000", 1, 1_000),
        ("5", 1, 5),
        ("1.234", 1000, 1_234),
        ("1.5", 1000, 1_500),
        ("0.1", 10, 1),
    ],
)
def test_parse_accepts(text: str, scale: int, expected: int) -> None:
    assert parse_amount(text, scale) == expected


@pytest.mark.parametrize(
    ("text", "scale"),
    [
        ("1.234", 100),  # three places where the currency has two
        ("1.000", 100),  # trailing zeros are still too many places
        ("5.0", 1),  # no decimals allowed at all
    ],
)
def test_parse_rejects_excess_decimal_places(text: str, scale: int) -> None:
    with pytest.raises(ValueError, match="decimal"):
        parse_amount(text, scale)


@pytest.mark.parametrize(
    "text",
    [
        "1,00",  # group too short
        "1,0000",  # group too long
        "1,000,00",  # last group of two
        "12,345,67",  # neither Western nor Indian
        "1,23,456,789",  # Indian head with a Western tail
        ",100",
        "1,,000",
        "0,100",  # a zero-led first group proves nothing
        "1.000,00",  # European: comma as decimal mark
        "1,000.00,0",
    ],
)
def test_parse_rejects_unprovable_separators(text: str) -> None:
    with pytest.raises(ValueError, match="separator"):
        parse_amount(text, 100)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "1.",
        ".5",
        "-",
        "--1",
        "+-1",
        "1e3",
        "1_000",
        "nan",
        "inf",
        "0x10",
        "1 000",
        "(1.00)",
        "₹100",
        "100 INR",
        "\u0661\u0662\u0663",  # Arabic-Indic digits: str.isdigit() is True for these
        "\uff11\uff12\uff13",  # fullwidth digits
    ],
)
def test_parse_rejects_malformed(text: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 -- any parse failure is acceptable here
        parse_amount(text, 100)


@pytest.mark.parametrize("scale", [0, 2, 3, 50, -100, 101])
def test_scale_must_be_a_positive_power_of_ten(scale: int) -> None:
    with pytest.raises(ValueError, match="scale"):
        parse_amount("1", scale)
    with pytest.raises(ValueError, match="scale"):
        format_amount(1, scale)


# --- format_amount ---------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "scale", "expected"),
    [
        (97_640, 100, "976.40"),
        (-5, 100, "-0.05"),
        (0, 100, "0.00"),
        (-100, 100, "-1.00"),
        (39_422_140, 100, "394221.40"),
        (1_234, 1, "1234"),
        (-1_234, 1, "-1234"),
        (1_234, 1000, "1.234"),
        (7, 10, "0.7"),
    ],
)
def test_format(amount: int, scale: int, expected: str) -> None:
    assert format_amount(amount, scale) == expected
