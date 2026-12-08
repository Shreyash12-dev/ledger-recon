"""The matching engine: a pure function of canonical records and a rule set.

Nothing here touches a database, a network or a clock. Records come in as plain
values (``records``), match groups and evidence go out (``model``).
"""
