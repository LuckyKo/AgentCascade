"""BUG_0491: pre-hoc drift guard tying DNA_VERSION to PROMPT_HASH.

PROMPT_HASH is a content fingerprint that deliberately EXCLUDES DNA_VERSION
(see agent_cascade/prompts/dna.py:9-19), so a DNA content edit that forgets to
bump DNA_VERSION silently emits a new hash under a stale label. The AFK pooler
only detects that gap post-hoc (``dna_cohort.detect_labeling_gap``); this test
makes it a build-time gate: it pins the live (DNA_VERSION, PROMPT_HASH) pair and
fails when the pair is not in the registry.

Workflow when you change DNA content:
  1. Edit a prompt / tool-registry string in agent_cascade/prompts/dna.py.
  2. Bump DNA_VERSION per the convention (dna.py:9-15): MINOR for additive
     instruction changes, MAJOR for a breaking restructure, PATCH for wording.
  3. Add the new (DNA_VERSION, PROMPT_HASH) pair to _KNOWN_DNA_PAIRS below.

A content edit that changes PROMPT_HASH WITHOUT bumping DNA_VERSION produces a
pair that matches no pinned entry -> this test fails, telling you to bump +
register. Bumping DNA_VERSION alone does NOT change the hash (by design), so a
pure version bump only needs the new versioned pair registered.
"""

from agent_cascade.prompts.dna import DNA_VERSION, PROMPT_HASH

# Pinned (DNA_VERSION, PROMPT_HASH) -> reason. Add a new entry each time you bump
# DNA_VERSION after a DNA content change. Keep old entries for history: they document
# the drift the pooler must group by hash (content-truth), never by label.
_KNOWN_DNA_PAIRS = {
    # BUG_0491: re-label of the accumulated "1.1.0" drift (nine distinct hashes
    # shared the 1.1.0 label). The current in-tree content now carries the honest
    # 1.2.0 label; its hash is unchanged by the re-label (DNA_VERSION is excluded
    # from PROMPT_HASH by design).
    ('1.2.0', 'e350118fd6569324'): 'BUG_0491 re-label of accumulated 1.1.0 drift',
    # BUG_0525: additive CRITICAL RULE 5 to compression prompt (security-note
    # carry-forward). MINOR bump 1.2.0 -> 1.3.0; hash changed by content edit.
    ('1.3.0', '66a2c74c6a1a69e4'): 'BUG_0525 compression security-rule addition',
    # 1.3.1: compression prompt noise-exclusion rule (drop SYSTEM NOTIFICATIONS,
    # MEMORY HINT, context warnings). PATCH bump; hash changed.
    ('1.3.1', '858f57dbd2f80a9c'): 'compression prompt: drop transient system noise',
}


def test_current_dna_pair_is_pinned():
    """The live (DNA_VERSION, PROMPT_HASH) must be a pinned pair.

    RED when a DNA content edit changes PROMPT_HASH without a matching DNA_VERSION
    bump (the new pair is unregistered); GREEN after the bump + registry update.
    """
    pair = (DNA_VERSION, PROMPT_HASH)
    assert pair in _KNOWN_DNA_PAIRS, (
        f"DNA drift detected: live pair {pair!r} is not in _KNOWN_DNA_PAIRS.\n"
        f"  If you changed DNA content in agent_cascade/prompts/dna.py, bump "
        f"DNA_VERSION (see the convention at dna.py:9-15) and add the new "
        f"(DNA_VERSION, PROMPT_HASH) pair to _KNOWN_DNA_PAIRS in this file.\n"
        f"  If you only bumped DNA_VERSION (no content change), the hash is "
        f"unchanged by design (DNA_VERSION is excluded from PROMPT_HASH) — "
        f"register the new versioned pair."
    )


def test_dna_version_is_semver_shape():
    """DNA_VERSION must stay a dotted-integer MAJOR.MINOR.PATCH string — the shape
    the telemetry dna_version bin and the pooler's _next_minor both assume."""
    parts = DNA_VERSION.split('.')
    assert len(parts) == 3, f"DNA_VERSION {DNA_VERSION!r} is not MAJOR.MINOR.PATCH"
    assert all(p.isdigit() for p in parts), (
        f"DNA_VERSION {DNA_VERSION!r} has non-integer parts"
    )


def test_prompt_hash_is_16char_lowercase_hex():
    """PROMPT_HASH must be a 16-char lowercase hex string (the [:16] sha256 prefix)."""
    assert len(PROMPT_HASH) == 16, f"PROMPT_HASH {PROMPT_HASH!r} is not 16 chars"
    assert PROMPT_HASH == PROMPT_HASH.lower(), f"PROMPT_HASH {PROMPT_HASH!r} is not lowercase"
    int(PROMPT_HASH, 16)  # raises ValueError if any char is not valid hex
