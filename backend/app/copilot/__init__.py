"""Assure Copilot: the signed-in, read-only, explain-and-navigate assistant (docs/Assistant/IN_PLATFORM_ASSISTANT_PLAN.md).

Distinct from Evidox (the anonymous public assistant, app/evidox, which must import nothing from the tenant app).
V1 has NO model: the planner is deterministic and every answer is composed from values the platform's own read
endpoints returned to the SAME signed-in caller (INV-02: nothing here decides anything; INV-01: nothing here can act).
"""
