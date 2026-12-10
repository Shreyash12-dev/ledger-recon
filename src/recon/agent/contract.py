"""What the model may return: one cause, one action from a closed list, and words.

``cause`` and ``proposed_action`` are enums. ``action_params`` has a schema per
action, and every one of those schemas holds references only, never an amount:
the model never computes a number, so an amount a proposal needs comes from the
engine's own evidence when a human approves it. Fields outside the contract are
dropped; fields inside it are strict, so ``"7"`` is not a confidence and
``true`` is not a number.

Confidence is whole thousandths, like the engine's own, because there is no
float anywhere in this codebase.

The words name no cause code but ``cause`` itself. UNCLASSIFIED and
UNIDENTIFIED in particular are different causes, and a reader who finds one in
the explanation and the other in ``cause`` cannot tell which the model meant.
A code is a whole upper-case token, so "fee" in prose is a word, and FEE_TAX
does not name FEE.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator

from recon.rules.schema import Cause

Ref = Annotated[StrictStr, Field(min_length=1, max_length=256)]
PERMILLE_MAX = 1000

# Longest first, so that the alternation can never stop at a prefix of a longer code.
_CAUSE_CODE = re.compile(
    r"(?<![A-Za-z0-9_])("
    + "|".join(re.escape(c.value) for c in sorted(Cause, key=lambda c: (-len(c.value), c.value)))
    + r")(?![A-Za-z0-9_])"
)


def cause_codes_in(text: str) -> tuple[str, ...]:
    """Every cause code ``text`` names, once each, in the order they first appear."""
    return tuple(dict.fromkeys(_CAUSE_CODE.findall(text)))


class ProposedAction(StrEnum):
    AUTO_ABSORB = "auto_absorb"
    POST_FEE_ADJUSTMENT = "post_fee_adjustment"
    RECORD_REFUND = "record_refund"
    OPEN_DISPUTE_ENTRY = "open_dispute_entry"
    AWAIT_SETTLEMENT = "await_settlement"
    POST_FX_ADJUSTMENT = "post_fx_adjustment"
    REVERSE_DUPLICATE = "reverse_duplicate"
    POST_BANK_CHARGE = "post_bank_charge"
    MANUAL_MATCH = "manual_match"
    INVESTIGATE = "investigate"


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    def refs(self) -> tuple[str, ...]:
        """Every record reference these parameters name, for the reference check."""
        return tuple(v for v in self.model_dump().values() if isinstance(v, str))


class NoParams(_Params):
    """The action needs nothing the evidence does not already say."""


class FeeAdjustmentParams(_Params):
    gateway_txn_ref: Ref


class RefundParams(_Params):
    refund_ref: Ref


class DisputeParams(_Params):
    original_txn_ref: Ref


class AwaitSettlementParams(_Params):
    pending_ref: Ref


class FxAdjustmentParams(_Params):
    ledger_ref: Ref


class ReverseDuplicateParams(_Params):
    duplicate_ref: Ref


class BankChargeParams(_Params):
    bank_line_ref: Ref


class Pairing(_Params):
    ledger_ref: Ref
    gateway_ref: Ref


class ManualMatchParams(_Params):
    """A pairing for a human to confirm: which ledger row goes with which gateway line."""

    pairs: Annotated[list[Pairing], Field(min_length=1, max_length=20)]

    def refs(self) -> tuple[str, ...]:
        return tuple(ref for pair in self.pairs for ref in (pair.ledger_ref, pair.gateway_ref))


ACTION_PARAMS: Mapping[ProposedAction, type[_Params]] = {
    ProposedAction.AUTO_ABSORB: NoParams,
    ProposedAction.POST_FEE_ADJUSTMENT: FeeAdjustmentParams,
    ProposedAction.RECORD_REFUND: RefundParams,
    ProposedAction.OPEN_DISPUTE_ENTRY: DisputeParams,
    ProposedAction.AWAIT_SETTLEMENT: AwaitSettlementParams,
    ProposedAction.POST_FX_ADJUSTMENT: FxAdjustmentParams,
    ProposedAction.REVERSE_DUPLICATE: ReverseDuplicateParams,
    ProposedAction.POST_BANK_CHARGE: BankChargeParams,
    ProposedAction.MANUAL_MATCH: ManualMatchParams,
    ProposedAction.INVESTIGATE: NoParams,
}


class ModelResponse(BaseModel):
    """A response as the contract allows it. Construct with ``model_validate_json``."""

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)

    cause: Cause
    confidence_permille: Annotated[StrictInt, Field(ge=0, le=PERMILLE_MAX)]
    explanation: Annotated[StrictStr, Field(min_length=1, max_length=1200)]
    proposed_action: ProposedAction
    action_params: dict[str, Any]
    evidence_refs: Annotated[list[Ref], Field(min_length=1, max_length=40)]
    uncertain_about: Annotated[StrictStr, Field(max_length=600)] | None = None

    @model_validator(mode="after")
    def _words_name_only_their_own_cause(self) -> Self:
        words = " ".join(filter(None, (self.explanation, self.uncertain_about)))
        foreign = [code for code in cause_codes_in(words) if code != self.cause.value]
        if foreign:
            raise ValueError(
                f"the words name {', '.join(foreign)} but cause is {self.cause.value}; "
                "name no cause code other than the one in cause"
            )
        return self

    @model_validator(mode="after")
    def _params_fit_the_action(self) -> Self:
        # Raises a ValidationError naming the action if the parameters do not fit it.
        self.params()
        return self

    def params(self) -> _Params:
        """``action_params`` parsed by the schema of ``proposed_action``."""
        return ACTION_PARAMS[self.proposed_action].model_validate(self.action_params)


def response_schema() -> dict[str, Any]:
    """The JSON schema handed to a provider. Enums are spelled out; params are per action."""
    schema = ModelResponse.model_json_schema()
    schema["properties"]["action_params"]["description"] = "; ".join(
        f"{action.value}: {sorted(ACTION_PARAMS[action].model_fields)}" for action in ProposedAction
    )
    return schema
