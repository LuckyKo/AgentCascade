"""Working-set contract invariant for the compression suite (SYSTEM_DOCS §5.2).

The in-memory ``instance.conversation`` is the RAW persisted log: every compression marker
sits at its ORIGINAL, scattered position, with the pre-marker raw history that the LLM
never sees still present. The LLM, however, only ever receives the culled *working set*
derived on the fly by ``ConversationMixin.slice_history_for_llm`` —
``[SYS][U0][COMP1..COMPn][tail]``.

Two invariants are encoded:

1. **Basis invariant** — every LLM-facing quantity must be MEASURED or SHIPPED over the
   derived working set, never the raw superset. This has two halves:
   (a) *consumer side*: a correct consumer derives the working set internally, so its
       measurable quantity is invariant to being handed the raw log or an already
       pre-sliced list (``drive_fn(raw) == drive_fn(slice(raw))``); a consumer that
       measures the raw superset directly gives ``drive_fn(raw) > drive_fn(slice(raw))``.
   (b) *caller side*: the callers that hand the LLM message list to the engine must derive
       it through ``slice_history_for_llm`` rather than pass the raw conversation. A caller
       that passes the raw superset over-fires compression every turn and is invisible to
       the consumer tests — guarded structurally by
       ``test_caller_seams_derive_llm_basis_from_slice``.

2. **Marker-preservation invariant** — a marker may leave the working set ONLY when its
   window is represented elsewhere (a covering L2 roll-up or the spine archive). For an
   un-archived history ``slice_history_for_llm`` drops NO marker:
   ``markers_in(slice(raw)) == markers_in(raw)``.

``test_fixture_discriminates_raw_from_working_set`` is the non-vacuity control on the
fixture: it asserts the raw log and the working set actually differ, so if the fixture ever
degenerates to raw == working set the whole basis suite proves nothing. Each guard here is
falsifiable by reintroducing the regression it names; a guard that has never been observed
failing proves nothing.
"""

from __future__ import annotations

import ast
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from agent_cascade.api_integration_pkg import state_builder  # noqa: E402
from agent_cascade.compression.handler import _authoritative_usage  # noqa: E402
from agent_cascade.compression.helpers import build_marker_message  # noqa: E402
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message  # noqa: E402
from agent_cascade.pool.conversation import ConversationMixin  # noqa: E402
from agent_cascade.prompts.dna import COMPRESSION_MARKER  # noqa: E402


# ── Minimal slice harness (mirrors tests/test_compression_slice_marker_cull.py) ─────
class SlicePool(ConversationMixin):
    """Minimal double: ``slice_history_for_llm`` only needs ``_msg_field`` (+ spine helpers)."""

    @staticmethod
    def _msg_field(msg, field, default=''):
        return msg.get(field, default) if isinstance(msg, dict) else getattr(msg, field, default)

    def get_logger(self, name, agent_class):  # pragma: no cover - unused by the slice path
        raise RuntimeError('unused')


_SLICE_POOL = SlicePool()


def real_slice(conversation):
    """The authoritative on-the-fly working-set derivation over a raw conversation."""
    return _SLICE_POOL.slice_history_for_llm(list(conversation))


# ── Fixture ──────────────────────────────────────────────────────────────────────
NUM_MARKERS = 3
# Shape of the derived working set, used by absolute sanity assertions (so no bare magic
# numbers appear in test bodies): [SYS][U0] + one message per marker + the trailing tail.
FIXTURE_HEAD_MSGS = 2   # [SYS][U0]
FIXTURE_TAIL_MSGS = 1   # trailing [tail] user message
WORKING_SET_LEN = FIXTURE_HEAD_MSGS + NUM_MARKERS + FIXTURE_TAIL_MSGS
# Raw segments are deliberately large so that the RAW log dwarfs the working set:
# the discriminator and the readout basis gap must be unmistakable, not a one- or two-
# message difference that a tokenizer rounding could hide.
RAW_SEGMENT_CHARS = 4000
_RAW_SEGMENT = 'r' * RAW_SEGMENT_CHARS


def _marker(i):
    """A real compression-marker USER message with unique sentinel ``i``."""
    return build_marker_message(f'--- summary {i} ---', first_ts=1000.0 + i,
                                last_ts=1500.0 + i, n_messages=4)


def _raw_conversation():
    """[SYS][U0][raw1][M1][raw2][M2][raw3][M3][tail] — markers scattered among big raw gaps."""
    h = [Message(role=SYSTEM, content='sys prefix'),
         Message(role=USER, content='u0 first task')]
    for i in range(1, NUM_MARKERS + 1):
        h.append(Message(role=ASSISTANT, content=_RAW_SEGMENT + f' raw before marker {i}'))
        h.append(_marker(i))
    h.append(Message(role=USER, content='tail user'))
    return h


def _markers_in(msgs):
    """Marker contents only (the set the marker-preservation invariant compares)."""
    return [m.content for m in msgs
            if isinstance(getattr(m, 'content', None), str)
            and m.content.startswith(COMPRESSION_MARKER)]


@pytest.fixture()
def _raw_vs_working():
    """Return ``(raw_log, working_set)`` for the contract fixture."""
    raw = _raw_conversation()
    return raw, real_slice(raw)


# ── Non-vacuity control on the fixture ──────────────────────────────────────────
def test_fixture_discriminates_raw_from_working_set(_raw_vs_working):
    """Prove the fixture separates the raw log from the working set. If this ever fails,
    every basis-consumer assertion below is vacuous (raw == working set proves nothing)."""
    raw, working = _raw_vs_working
    assert len(working) != len(raw), (
        'fixture no longer separates raw from working set — contract suite is vacuous')
    # The working set is strictly smaller: raw gaps dropped, everything else kept.
    assert len(working) < len(raw)
    # All markers survive into the working set (else the basis gap could be marker loss).
    assert len(_markers_in(working)) == NUM_MARKERS


# ── Marker-preservation half (anti-cull guard) ───────────────────────────────────
def test_slice_preserves_all_unarchived_markers(_raw_vs_working):
    """§5.2: slice_history_for_llm drops NO un-archived marker. The marker set of the
    working set must equal the marker set of the raw log — nothing leaves without
    representation. RED if the slice culls older L1 markers."""
    raw, working = _raw_vs_working
    assert set(_markers_in(working)) == set(_markers_in(raw)), (
        'marker dropped from working set without a covering L2/spine representation')


# ── Consumer registry ────────────────────────────────────────────────────────────
# Each drive_fn(conversation) -> int returns the consumer's measurable quantity. A correct
# consumer derives the working set internally, so it is INVARIANT to being handed the raw
# log versus an already-sliced list. A consumer that regresses to the raw superset returns
# a larger number for the raw input.
_TOKENS_PER_MSG = 100  # deterministic stub token count so threshold math is exact
_MAX_TOKENS = 100_000
_RESERVE = 3000


def _drive_trigger(conversation):
    """Compression-trigger token count: the length of the message list the engine actually
    counts. Drives the engine pre-LLM guard: it is handed the raw log as ``messages`` and
    the derived working set as ``llm_messages``; the engine must count the working set.
    Returns the count basis it used."""
    from agent_cascade.execution_engine import ExecutionEngine

    pool = MagicMock()
    instance = MagicMock()
    lock = MagicMock()
    lock.__enter__ = MagicMock()
    lock.__exit__ = MagicMock()
    instance._compression_lock = lock
    instance.instance_name = 'contract-agent'
    instance.agent_class = 'Coder'
    instance._last_actual_token_count = 0
    instance._allocated_max_input_tokens = 0
    instance._last_token_count_conversation_length = -1
    instance._cached_token_count = 0
    instance._force_compress_count = 0
    instance._last_force_compress_time = 0.0

    class Settings:
        compression_force_threshold = 95.0
        compression_warning_threshold = 90.0
        compression_proactive_threshold = 95.0
        compression_context_reserve_tokens = _RESERVE
        compression_max_attempts = 100
        compression_force_cooldown = 0.0

    pool.settings = Settings()
    engine = ExecutionEngine(pool)

    llm_messages = real_slice(conversation)
    seen = []

    def _recorder(messages, instance=None, functions=None):
        seen.append(list(messages))
        return len(messages) * _TOKENS_PER_MSG

    with patch.object(engine, '_count_history_tokens', side_effect=_recorder), \
         patch.object(engine, '_get_max_tokens', return_value=_MAX_TOKENS), \
         patch.object(engine, '_get_active_functions_for_counting', return_value=[]), \
         patch.object(engine, '_inject_compression_warning'), \
         patch.object(engine, '_force_compression', return_value=True):
        engine._check_and_trigger_compression(instance, list(conversation), llm_messages, None)

    assert seen, 'trigger never counted — cannot judge its basis'
    return len(seen[0])


def _drive_readout(conversation):
    """Post-compression usage readout numerator (``handler._authoritative_usage`` -> pair[0]).
    The function derives ``slice_history_for_llm(conv)`` internally and sums message tokens
    over it; handing it the raw log vs the sliced set must give the SAME numerator."""
    name = 'readout-agent'
    instance = MagicMock()
    instance.instance_name = name
    instance.agent_class = 'Coder'
    pool = MagicMock()
    pool.instances = {name: instance}
    pool.settings = MagicMock()
    pool.settings.compression_context_reserve_tokens = _RESERVE
    # Internally-derived working set must be the REAL slice; tool-schema counting is skipped
    # (get_template -> None) so the numerator is the pure message-token sum over the slice.
    pool.get_template = lambda agent_class: None
    pool.slice_history_for_llm.side_effect = lambda history: real_slice(history)

    pair = _authoritative_usage(pool, instance, list(conversation), 0, _MAX_TOKENS)
    assert pair is not None and pair[0] > 0, (
        'readout numerator unavailable — cannot judge its basis')
    return pair[0]


def _drive_ui(conversation):
    """UI shipped state (``state_builder.get_agent_state_from_pool`` -> shipped message count).
    The chokepoint serializes the internally-derived culled working set; shipping the raw log
    instead would raise the shipped count above the working set."""
    name = 'ui-agent'
    inst = MagicMock()
    inst.instance_name = name
    inst.agent_class = 'assistant'
    inst._state_lock = threading.RLock()
    inst._compression_lock = threading.RLock()
    inst.conversation = list(conversation)
    inst._last_endpoint_config = None
    inst._streaming_responses = []

    pool = MagicMock()
    pool.get_instance = lambda n: inst if n == name else None
    pool.is_instance_halted = lambda n: False
    pool.has_messages = lambda n: False
    pool.get_queue_messages = lambda n: []
    pool.is_paused = lambda: False
    # The shipped messages come from the internally-derived working set, not the raw log.
    pool.slice_history_for_llm.side_effect = lambda history: real_slice(history)

    out = state_builder.get_agent_state_from_pool(pool, name)
    # Absolute sanity: must ship exactly the fixture working set — not a stub/constant list
    # (which would satisfy drive_fn(raw) == drive_fn(working) vacuously), and not the raw
    # superset that never reaches the LLM.
    assert len(out['messages']) == WORKING_SET_LEN, (
        f'ui shipped {len(out['messages'])} messages, expected the working set '
        f'({WORKING_SET_LEN}); a raw-superset or constant-stub regression fails here')
    return len(out['messages'])


WORKING_SET_CONSUMERS = [
    ('trigger', _drive_trigger),
    ('readout', _drive_readout),
    ('ui', _drive_ui),
]


@pytest.mark.parametrize('label,drive_fn', WORKING_SET_CONSUMERS,
                         ids=[label for label, _ in WORKING_SET_CONSUMERS])
def test_every_consumer_measures_working_set(label, drive_fn, _raw_vs_working):
    """Basis invariant: a correct LLM-facing consumer slices internally, so it is invariant
    to pre-slicing — ``drive_fn(raw) == drive_fn(slice(raw))``. A consumer that regresses to
    measuring the raw superset directly gives ``drive_fn(raw) > drive_fn(slice(raw))``."""
    raw, working = _raw_vs_working
    over_raw = drive_fn(raw)
    over_working = drive_fn(working)
    assert over_raw == over_working, (
        f"consumer '{label}' measures the raw superset, not the working set: "
        f'raw yields {over_raw} but the working set yields {over_working} '
        f'(a correct consumer is invariant to pre-slicing)')


# ── Caller-seam basis guard (the LLM basis behind the consumer registry) ────────────
# The consumer registry only proves each consumer measures the working set GIVEN that list.
# It cannot see the CALLERS that derive the LLM-facing message list from the raw log and
# hand it to the engine. If such a caller regresses to passing the raw conversation itself,
# compression over-fires every turn while every consumer test stays green. Those seams are
# not drivable in isolation (full engine + async loop + LLM client), so this is a
# structural guard: every assignment to the LLM-basis variable in each seam must route
# through ``slice_history_for_llm``. Non-vacuity: passing the raw list instead of the slice
# removes that call from the assignment subtree and turns the matching case RED.
_AC_PKG = Path(__file__).resolve().parent.parent / 'agent_cascade'

CALLER_SEAM_FILES = [
    ('engine/turn_setup.py', 'sliced'),                # LLM message list for the main turn
    ('run_agent_unified.py', 'active_h'),              # active history handed to the LLM
    ('api_integration_pkg/streaming.py', 'active_h'),  # streaming active history
]


def _routes_through_slice(value_node):
    """True when ``value_node``'s subtree contains a call to ``slice_history_for_llm``.
    Handles a direct call and a conditional expression where one branch does the slicing."""
    for node in ast.walk(value_node):
        if (isinstance(node, ast.Call)
                and getattr(node.func, 'attr', None) == 'slice_history_for_llm'):
            return True
    return False


@pytest.mark.parametrize('rel_path, basis_var', CALLER_SEAM_FILES,
                         ids=[p for p, _ in CALLER_SEAM_FILES])
def test_caller_seams_derive_llm_basis_from_slice(rel_path, basis_var):
    """Each LLM-facing caller must derive its message list via slice_history_for_llm; a
    caller that hands the raw superset to the engine over-fires compression every turn —
    the exact failure mode the consumer tests cannot detect."""
    path = _AC_PKG / rel_path
    assert path.is_file(), f'caller-seam file not found: {path}'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    assigns = [node for node in ast.walk(tree)
               if isinstance(node, ast.Assign)
               and any(isinstance(t, ast.Name) and t.id == basis_var for t in node.targets)]
    assert assigns, (f'no assignment to the LLM-basis variable {basis_var!r} in {rel_path} '
                     '— the seam was renamed or removed, re-check the contract')
    for node in assigns:
        assert _routes_through_slice(node.value), (
            f'{rel_path}:{node.lineno}: LLM basis {basis_var!r} is NOT derived via '
            'slice_history_for_llm — it would measure/ship the raw superset and '
            'over-fire compression every turn')
