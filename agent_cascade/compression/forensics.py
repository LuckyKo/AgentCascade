"""Capture-only compression-phase marker + bracket (BUG_0353 §6.1-6.3).

The 2026-12-15 investigation located a large RSS spike timed to a ``/compress``
window but could not attribute a mechanism (the death had no in-process
signature). This module adds capture-only instrumentation so the NEXT recurrence
is attributable, exactly mirroring the already-shipped last-state restore marker
in ``agent_cascade.state_ops`` (``_CURRENT_RESTORE`` / ``current_restore_label``):

  * ``_CURRENT_COMPRESS_PHASE`` — which compression phase is in flight, surfaced
    on the crash-forensics heartbeat so the last line names the phase at a silent
    kill (``state=restore=- compress=llm_call inst=5``).
  * ``compress_phase`` — a decorator that brackets a phase function: save the
    previous phase, set the new one, emit a per-phase RSS bracket, and ALWAYS
    restore the previous phase in ``finally``. Nesting therefore composes
    (``llm_call`` inside ``compress_enter`` returns the heartbeat to
    ``compress_enter``), and the single 1 s RSS sampler keeps running for the
    whole compression.

Capture-only contract: every entry point is guarded, never raises, and a
forensics failure can never break compression. This module deliberately imports
ONLY the standard library at top level (and imports ``crash_forensics`` lazily),
so it introduces no new edge INTO the circular-import chain documented in
``agent_cascade/compression/__init__.py`` — it never imports compression
submodules or ``snapshot``. (Importing ``compression.forensics`` does still run
the parent package ``__init__``, which eagerly pulls helpers/result; verified
both import orders are acyclic.)
"""

import functools
from typing import Optional


# BUG_0353 heartbeat compression-phase marker: the ``/compress`` phase currently
# in flight, so the forensic heartbeat (crash_forensics.start_heartbeat) can
# report EXACTLY which phase was running at the moment of a silent hard kill.
# Set on entry to a ``@compress_phase``-decorated step and restored in its
# finally; None == no compression in flight.
# NOTE: single-in-flight by design — compressions run on the single-executor
# path, so one phase label is correct here. If a future refactor ever ran
# compressions concurrently this would need to become per-thread (e.g. a
# ContextVar); otherwise one compression's finally would clear another's marker
# (a brief, harmless forensic mis-report only — never affects compression
# correctness). Same caveat as agent_cascade.state_ops._CURRENT_RESTORE.
_CURRENT_COMPRESS_PHASE = None


def current_compress_phase() -> Optional[str]:
    """Name of the compression phase currently in flight, or None. Never raises.

    Single source of truth for the BUG_0353 compression-phase part of the
    crash-forensics heartbeat state descriptor (see ``start_api_server``).
    """
    try:
        return _CURRENT_COMPRESS_PHASE
    except Exception:
        return None


def set_compress_phase(phase) -> None:
    """Set (or clear, with None) the in-flight compression-phase marker.

    Also manages the lifecycle of the 1 s compression RSS sampler on the
    None <-> phase transitions: the first non-None set starts the sampler, and
    the first set back to None stops it (so the finer-grained sampling is
    scoped to the compression window only, per findings §6.3). Guarded: never
    raises, and a non-string phase is coerced defensively.
    """
    global _CURRENT_COMPRESS_PHASE
    try:
        was_running = _CURRENT_COMPRESS_PHASE is not None
        if phase is not None and not isinstance(phase, str):
            try:
                phase = str(phase)
            except Exception:
                phase = None
        _CURRENT_COMPRESS_PHASE = phase
        is_running = phase is not None
        if is_running and not was_running:
            _start_sampler_guarded()
        elif was_running and not is_running:
            _stop_sampler_guarded()
    except Exception:
        pass


def _start_sampler_guarded() -> None:
    """Best-effort start of the 1 s RSS sampler; never raises, never breaks compression."""
    try:
        from agent_cascade import crash_forensics
        crash_forensics.start_compress_sampler()
    except Exception:
        pass


def _stop_sampler_guarded() -> None:
    """Best-effort stop of the 1 s RSS sampler; never raises, never breaks compression."""
    try:
        from agent_cascade import crash_forensics
        crash_forensics.stop_compress_sampler()
    except Exception:
        pass


def compress_phase(phase):
    """Decorator: bracket a compression step with a phase marker + RSS bracket.

    ``phase`` is the short label reported to the forensic heartbeat (e.g.
    ``'compress_enter'``, ``'llm_call'``, ``'rebuild_enter'``, ``'swap_enter'``).

    The wrapper saves the previous phase, sets ``phase`` (which starts the RSS
    sampler on the None -> phase transition), emits one ``COMPRESS_<PHASE>`` RSS
    bracket line, calls the wrapped function, and restores the previous phase in
    ``finally`` (stopping the sampler when the outermost phase clears back to
    None). The wrapped function's return value and exceptions propagate
    unchanged. Every forensics step is individually guarded, so a forensic
    failure can never break compression.
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # Read the module global defensively so a save can never raise.
            prev = None
            try:
                prev = _CURRENT_COMPRESS_PHASE
            except Exception:
                prev = None
            set_compress_phase(phase)
            try:
                import agent_cascade.crash_forensics as _cf
                _cf.compress_rss_bracket(phase)
            except Exception:
                pass
            try:
                return func(*args, **kwargs)
            finally:
                set_compress_phase(prev)
        return wrapper
    return decorator
