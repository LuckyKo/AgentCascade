"""Agent safety: codified constitutional principles + a pure heuristic action gate.

Public surface: ``CONSTITUTION``, ``pre_action_check``, ``post_action_audit``,
``SafetyViolation``. See :mod:`agent_cascade.safety.constitution` for the heuristics.
"""

from agent_cascade.safety.constitution import (CONSTITUTION, SafetyViolation,
                                               describe_violations, post_action_audit,
                                               pre_action_check)

__all__ = ['CONSTITUTION', 'SafetyViolation', 'describe_violations',
           'post_action_audit', 'pre_action_check']
