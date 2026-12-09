"""The generator and the engine must round a foreign conversion the same way.

The engine reads ``fx.rounding`` from the rule file to price an FX break exactly.
The synthetic generator, a test oracle outside ``src``, keeps its own copy in
``synthetic.yaml`` because it also uses the mode to convert the gateway's gross.
Two copies of one fact drift; this test is what stops them.
"""

from pathlib import Path

import yaml

from recon.rules.loader import load_rule_set

CONFIG = Path(__file__).resolve().parents[2] / "config"
RULES = load_rule_set(CONFIG / "gateways" / "razorpay.yaml", CONFIG)


def test_the_generators_fx_rounding_is_the_rule_files() -> None:
    world = yaml.safe_load((CONFIG / "synthetic.yaml").read_text(encoding="utf-8"))
    assert world["fx"]["rounding"] == RULES.fx.rounding.value
