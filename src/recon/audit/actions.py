"""What the audit log records: who acts, what they did, and how a subject is named.

The fourteen actions are the design's list. Two more are here because the design
also says no state may change without its event, and two changes the code
already makes are not on that list: a run being marked failed, and a break
moving between states that are not resolved.

Adding an action needs a migration too: ``audit_event.action`` has a check
constraint, so a value the schema does not know fails at the database.
"""

from __future__ import annotations

from enum import StrEnum


class ActorKind(StrEnum):
    HUMAN = "human"
    ENGINE = "engine"
    MODEL = "model"


class Action(StrEnum):
    FILE_INGESTED = "file_ingested"
    RUN_STARTED = "run_started"
    RUN_COMPLETED = "run_completed"
    RUN_FAILED = "run_failed"  # not in the design's list, see the module docstring
    GROUP_MATCHED = "group_matched"
    BREAK_OPENED = "break_opened"
    BREAK_EVIDENCE_ADDED = "break_evidence_added"
    BREAK_TRANSITIONED = "break_transitioned"  # not in the design's list, see above
    PROPOSAL_CREATED = "proposal_created"
    PROPOSAL_REJECTED_BY_VALIDATOR = "proposal_rejected_by_validator"
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_GRANTED = "approval_granted"
    APPROVAL_DENIED = "approval_denied"
    JOURNAL_PROPOSED = "journal_proposed"
    BREAK_RESOLVED = "break_resolved"
    RULE_SET_PUBLISHED = "rule_set_published"


# The engine acting on its own account, for a run or an ingest.
ENGINE_ACTOR = "recon-engine"


# Subjects are named by natural key, never by database id, so a trail can be
# followed across a restore or a replay.


def file_subject(source_type: str, sha256: str) -> str:
    return f"file:{source_type}:{sha256}"


def run_subject(run_key: str) -> str:
    return f"run:{run_key}"


def group_subject(fingerprint: str) -> str:
    return f"group:{fingerprint}"


def break_subject(fingerprint: str) -> str:
    return f"break:{fingerprint}"


def rule_set_subject(rule_set_id: str, version: str) -> str:
    return f"rule_set:{rule_set_id}@{version}"
