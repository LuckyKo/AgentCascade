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
    # 1.3.2: BUG_0509 Option A — strengthen reflection step 4 into explicit
    # lesson-distillation instruction (what went wrong / root cause / do differently).
    ('1.3.2', '5e625aabd26bf54b'): 'BUG_0509 reflection: explicit lesson-distillation step',
    # 1.3.3: removed [SYSTEM NOTIFICATIONS] from compression prompt rule 5
    # (the extract_security_notes carry-forward was the actual source of the
    # noise, not the LLM). Also removed the marker from helpers.py.
    ('1.3.3', '0d1dc5638dc6322d'): 'compression prompt: drop [SYSTEM NOTIFICATIONS] rule (redundant with helpers fix)',
    # 1.4.0: dna-audit clarity edits to TOOL_METADATA descriptions (list_dir/grep
    # "no dedicated glob tool" hint; shell_cmd justification required-ness wording).
    # PROMPT_HASH is UNCHANGED from 1.3.3 because _compute_prompt_hash hashes only
    # the uppercase str constants + AVAILABLE_TOOLS names; TOOL_METADATA (a dict) is
    # excluded by the isinstance(..., str) filter. This is the documented "bump
    # DNA_VERSION, hash unchanged" case (dna.py _compute_prompt_hash docstring).
    ('1.4.0', '0d1dc5638dc6322d'): 'dna-audit: list_dir/grep no-glob-tool hint + shell_cmd justification required-ness',
    # 1.4.1: tightened the User Approval notice (drop move/copy from the mutating
    # list, name security_guard, drop the read-ops "free access" line). PATCH bump;
    # PROMPT_HASH is UNCHANGED because the notice is a hash-invisible lowercase
    # constant (same "bump DNA_VERSION, hash unchanged" case as 1.4.0).
    ('1.4.1', '0d1dc5638dc6322d'): 'User Approval notice tightening (lowercase fragment; hash unchanged)',
    # 1.4.2: BUG_0540 — added the "mcp" help topic to the system_info tool's help-param
    # description (TOOL_METADATA, a dict) so the schema advertises it. PATCH bump;
    # PROMPT_HASH is UNCHANGED because TOOL_METADATA is hash-invisible (only uppercase
    # str constants + AVAILABLE_TOOLS names are hashed).
    ('1.4.2', '0d1dc5638dc6322d'): 'system_info help-param: advertise the mcp help topic (hash-invisible dict; hash unchanged)',
    # 1.4.3: BUG_0548 — grep description now names the ignore_vcs=false escape hatch for
    # gitignored files, and the param description says it toggles ALL ignore rules (not just
    # VCS/build dirs). Wording-only TOOL_METADATA edit; PROMPT_HASH unchanged (dict is
    # hash-invisible, same case as 1.4.0/1.4.1/1.4.2).
    ('1.4.3', '0d1dc5638dc6322d'): 'grep: document the ignore_vcs=false gitignored-file escape hatch (hash-invisible dict; hash unchanged)',
    # 1.4.4: BUG_0550 — list_dir schema diet: dropped size/date/exclude/show_summary/
    # skip_vcs params (0.1–4.8% usage) and pointed complex filters at shell_cmd; grep's
    # "no glob tool" hint no longer claims list_dir has `exclude`. TOOL_METADATA-only
    # edit; PROMPT_HASH unchanged (dict is hash-invisible, same case as 1.4.0–1.4.3).
    ('1.4.4', '0d1dc5638dc6322d'): 'list_dir schema diet: basic args only, complex filters -> shell_cmd (hash-invisible dict; hash unchanged)',
    # 1.4.5: BUG_0551 — read_logs prose compression (all 11 params kept): shorter
    # description/param texts for the file-read core and the FTS search block.
    # TOOL_METADATA-only edit; PROMPT_HASH unchanged (dict is hash-invisible).
    ('1.4.5', '0d1dc5638dc6322d'): 'read_logs schema prose diet (all params kept; hash-invisible dict; hash unchanged)',
    # 1.5.0: BUG_0552 — two edits folded into one bump: (a) tool_search description
    # reworded for deferred CORE tools ("Search the deferred tools (MCP + opt-in core)...")
    # — TOOL_METADATA-only, PROMPT_HASH-invisible; (b) DEFERRED_TOOLS registry added
    # (call_cli_agent, media_gen, view_media, calculate, compress_context) and folded
    # into PROMPT_HASH via an explicit 'DEFERRED_TOOLS=' part in _compute_prompt_hash
    # (mirrors AVAILABLE_TOOLS), so the registry's content is hash-gated. MINOR bump
    # (additive registry); NEW hash.
    ('1.5.0', 'f708595cb3185623'): 'BUG_0552 tool_search description reword + DEFERRED_TOOLS registry/hash fold (new hash)',
    # 1.6.0: BUG_0573 follow-on — TOOL_METADATA prose diet (34,705 -> 22,477 chars,
    # hash-invisible dict) + copy_file added to DEFERRED_TOOLS (folded into PROMPT_HASH
    # via the explicit 'DEFERRED_TOOLS=' part, mirroring AVAILABLE_TOOLS). MINOR bump
    # (new deferred-tool entry); NEW hash.
    ('1.6.0', '31ec68173d9f7fdc'): 'prose diet (hash-invisible) + copy_file DEFERRED_TOOLS entry (new hash)',
    # 1.7.0: BUG_0573 — structural TOOL_METADATA cleanup (A/B): removed
    # send_message.payload, code_map.force_as and syntax_check.force_as (call_agent.log_file
    # was reverted — required for agent resurrection, no other capability path);
    # exposed list_dir show_summary + modified_after (option 3, deleted the 5 undeclared reads);
    # grep.timeout moved to single-source. All are TOOL_METADATA (dict) param add/remove =
    # PROMPT_HASH-INVISIBLE, so the hash is UNCHANGED from 1.6.0 (documented "bump DNA_VERSION,
    # hash unchanged" case; see dna.py _compute_prompt_hash docstring).
    ('1.7.0', '31ec68173d9f7fdc'): 'BUG_0573 param removals/exposures (hash-invisible dict; hash unchanged)',
    # 1.8.0: SKILL_ADVISOR_PROMPT reword (child -> sub-agent; "IMPROVE TASK CONTEXT")
    # + AFK_ADMIN_PROMPT skill-consolidation duty. Both are uppercase str constants, so
    # PROMPT_HASH moved 31ec68173d9f7fdc -> f8561d1276507c5d. MINOR bump 1.7.0 -> 1.8.0.
    ('1.8.0', 'f8561d1276507c5d'): 'SKILL_ADVISOR + AFK_ADMIN prompt tuning (uppercase-constant edit; hash changed)',
    # 1.8.1: BUG_0607 — two sentences of stall-watchdog guidance added to the
    # shell_cmd TOOL_METADATA description. TOOL_METADATA-only edit; PROMPT_HASH
    # UNCHANGED (dict is hash-invisible, same case as 1.4.2–1.4.5).
    ('1.8.1', 'f8561d1276507c5d'): 'shell_cmd: stall-watchdog guidance (hash-invisible dict; hash unchanged)',
    # 1.9.0: BUG_0651 — anchored 4-outcome reflection rubric in AUTO_SKILL_REFLECTION_PROMPT
    # (uppercase str constant -> PROMPT_HASH changed) + propose_skill `outcome` param.
    ('1.9.0', 'af479208377123f7'): 'AUTO_SKILL_REFLECTION_PROMPT calibrated rubric + propose_skill outcome (BUG_0651)',
    # 1.10.0: reflection step 6 — wishes (nicetohave) lane in AUTO_SKILL_REFLECTION_PROMPT
    # (uppercase str constant -> PROMPT_HASH changed).
    ('1.10.0', 'ceef3b5343c0eb2c'): 'AUTO_SKILL_REFLECTION_PROMPT wishes lane (nicetohave)',
    # 1.11.0: AFK_ADMIN_PROMPT ladder — wishes (nicetohave) as tier 6; tech-debt 6->7,
    # free research 7->8, Analyze step 5 checks nicetohave/ (uppercase str -> PROMPT_HASH changed).
    ('1.11.0', '3ee77a0a2c118f75'): 'AFK_ADMIN_PROMPT wishes tier 6 in priority ladder',
    # 1.12.0: BUG_0677 — AUTO_SKILL_REFLECTION_PROMPT: defer the skill-creator body to a
    # load-on-demand pointer (drop {skill_creator_body} inlining) + explicit meta-skill skip
    # line in step 1 (uppercase str constant -> PROMPT_HASH changed).
    ('1.12.0', '5477e95366449dbb'): 'AUTO_SKILL_REFLECTION_PROMPT defer skill-creator body + meta-skill skip (BUG_0677)',
    # 1.13.0: BUG_0680 — additive opt-in import_check flag on syntax_check (bounded
    # python -c "import <module>" probe, default OFF) + amended top-level
    # description. PROMPT_HASH is UNCHANGED from 1.12.0 because TOOL_METADATA is a
    # dict, excluded from the hash (the documented "bump DNA_VERSION, hash
    # unchanged" case — see the 1.4.0 entry).
    ('1.13.0', '5477e95366449dbb'): 'syntax_check opt-in import_check probe (BUG_0680)',
    # 1.14.0: BUG_0685 — AUTO_SKILL_REFLECTION_PROMPT gained retire guidance (harmful may
    # propose outcome='retire' + justification, redundant/stale rate-only). Uppercase str
    # constant -> PROMPT_HASH changed 5477e95366449dbb -> ae13ef8a6cfe66c2. The matching
    # TOOL_METADATA 'retire' enum + propose_skill retire handler are hash-invisible (dict).
    ('1.14.0', 'ae13ef8a6cfe66c2'): 'BUG_0685 propose_skill retire mode (reflection rubric guidance)',
    # 1.15.0: BUG_0706 — opencode-style structured summary template + rules folded into
    # COMPRESSION_PROMPT / SELF_COMPRESS_PROMPT, update variants for re-compression over an
    # existing summary, and one-shot template nudge. Uppercase str constants -> PROMPT_HASH
    # changed ae13ef8a6cfe66c2 -> 0411232bf29515df. Shared template/rules + reconciliation
    # fragments stay lowercase (hash-invisible; embedded into the uppercase constants).
    ('1.15.0', '0411232bf29515df'): 'BUG_0706 structured compaction prompt (template + update + nudge)',
    # 1.16.0: BUG_0707 — dedicated L2 consolidation structured summary template + rules
    # folded into CONSOLIDATION_PROMPT, correction-prompt structured-format wording, and
    # reviewer DROP-OK alignment (reformatting into the L2 template and superseded content
    # allowed). Uppercase str constants -> PROMPT_HASH changed 0411232bf29515df ->
    # f506f46a01ed1082. Shared consolidation template/rules fragment stays lowercase
    # (hash-invisible; embedded into the uppercase constant).
    ('1.16.0', 'f506f46a01ed1082'): 'BUG_0707 L2 consolidation structured summary template (new hash)',
    # 1.17.0: BUG_0713 — unify the L1 compression prompts. Deleted COMPRESSION_UPDATE_PROMPT,
    # SELF_COMPRESS_UPDATE_PROMPT, and the compression_summary_update_reconciliation fragment (the
    # cumulative "merge into one consolidated summary" semantics were L2's job; L1 covers only the
    # new window). COMPRESSION_PROMPT / SELF_COMPRESS_PROMPT reworded to reference-only +
    # focus-the-oldest-turns (dropped the "INCREMENTAL" label — meta-jargon the compressor does not need).
    # Uppercase str constants -> PROMPT_HASH changed f506f46a01ed1082 -> c4694083d8dc11e1.
    ('1.17.0', 'c4694083d8dc11e1'): 'BUG_0713 L1 prompt unification (reference-only + focus oldest)',
    # 1.18.0: BUG_0702 — tool_search schema gains the `names` exact-unlock param, `required`
    # relaxed to [] (names-only calls), description mentions names mode. All TOOL_METADATA
    # (dict) edits = PROMPT_HASH-INVISIBLE (documented case, e.g. 1.13.0 opt-in-param bump).
    # MINOR bump (additive tool-interface change, per the 1.13.0 precedent).
    ('1.18.0', 'c4694083d8dc11e1'): 'BUG_0702 tool_search names-mode schema (hash-invisible dict; hash unchanged)',
    # 1.19.0: BOX_RELOC — AFK_ADMIN_PROMPT Guardrails tier names the canonical suggestion-box
    # absolute path (N:\work\WD\AgentWorkspace\logs\admin_suggestion_box\, create-if-absent)
    # after the box moved from the workspace root into logs/. Additive instruction text in an
    # uppercase str constant -> PROMPT_HASH-INVISIBLE no; it CHANGES the hash:
    # c4694083d8dc11e1 -> a272d716afe151c0. Opening words 'You are the fleet overseer' and the
    # [TASK]/[END] output contract preserved (test_bug0393 startswith pin intact).
    ('1.19.0', 'a272d716afe151c0'): 'BOX_RELOC AFK_ADMIN_PROMPT names canonical logs/admin_suggestion_box path',
    # 1.20.0: AFK_ADMIN_PROMPT tier 5 names greppable cache-waste evidence
    # (`[KV_CACHE_MISS]` rootCause buckets / wasted_tokens, JSONL waste_root_cause)
    # and prefix-stability triage (conv0_drift/tool_schema_drift first; history_growth expected).
    ('1.20.0', '418ef5fc58745bdf'): 'AFK_ADMIN_PROMPT tier 5: greppable cache-waste evidence + prefix-stability triage',
    # 1.21.0: BUG_0738 — removed the `expect` parameter entry from the
    # call_agent TOOL_METADATA schema (dormant contracts.py/tool_dispatcher
    # runtime untouched). TOOL_METADATA (dict) is hash-invisible, so
    # PROMPT_HASH is UNCHANGED from 1.20.0.
    ('1.21.0', '418ef5fc58745bdf'): 'BUG_0738 call_agent: remove expect schema param (hash-invisible dict; hash unchanged)',
    # 1.22.0: BUG_0739 REFACTOR hard cut — security/compaction-reviewer/skill-
    # advisor prompts now demand JSON output (contracts.py schemas); compressor
    # end-marker instruction replaced by JSON contract; AFK_Admin machine-
    # extracted [TASK]...[END] contract stated explicitly (marker kept).
    ('1.22.0', '7ccacf6a76952a32'): 'BUG_0739 JSON-only output contracts (security/reviewer/advisor/compressor)',
    # 1.22.0 (review fix): COMPRESSION_END_MARKER constant deleted from dna.py
    # (JSON-only; no production callers remained) — hash changes, version same.
    ('1.22.0', 'd3d265f04ab639c1'): 'BUG_0739 review fix: COMPRESSION_END_MARKER removed',
    # 1.23.0: AFK_ADMIN_PROMPT output contract migrated from [TASK]...[END] marker
    # to a JSON {"task": ...} block (fenced or bare); child_runner extracts the last
    # valid JSON task block. Uppercase str constant -> PROMPT_HASH changed.
    ('1.23.0', '90aa554bb8bf38de'): 'AFK_Admin output contract: [TASK] marker -> JSON {"task"} block (braces escaped for .format)',
    # 1.24.0: SECURITY_ADVISOR_PROMPT + COMPACTION_REVIEWER_PROMPT ONLY -> FINAL ANSWER
    # (analysis allowed before last JSON block; parsers take last fenced block).
    # Compressor family stays ONLY (one-turn). Skill/AFK already FINAL.
    ('1.24.0', 'c0ca9f53409ffb5f'): 'Security + compaction reviewer: ONLY -> FINAL ANSWER JSON contract',
    # 1.24.1 (PATCH): shell_cmd TOOL_METADATA wording only — sync execution_mode
    # clarified (blocks until exit; raise timeout for long work). TOOL_METADATA
    # is hash-invisible, so PROMPT_HASH is UNCHANGED from 1.24.0.
    ('1.24.1', 'c0ca9f53409ffb5f'): 'shell_cmd sync wording: blocks until exit (hash-invisible dict; hash unchanged)',
    # 1.24.2 (PATCH): AUTO_SKILL_REFLECTION_PROMPT wording only — skill-reflection
    # section 5 now names pointless redundancies / confusing schema or feedback as
    # loggable friction; blank-line tidy. Hash changes (uppercase constant).
    ('1.24.2', '847de31c84e3615a'): 'skill-reflection section 5 wording: redundancies/schema/feedback friction',
    # 1.24.3 (PATCH): AUTO_SKILL_REFLECTION_PROMPT wording only — rate
    # `self-augmentation` on behaviour (not prose clarity), with a no-retire
    # guard; drop the non-meta / clarity wording. Hash changes (uppercase constant).
    ('1.24.3', '09e18000efb7c50f'): 'skill-reflection: rate self-augmentation on behaviour, no-retire guard',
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


# The literal the _compute_prompt_hash docstring was frozen on (BUG_0513). It is a
# historical value only — never a live target. Kept here so the guards below fail if
# content drifts back onto it or if the docstring's hardcoded value is reintroduced.
_STALE_PROMPT_HASH = 'a5b97507cbce60e0'


def test_prompt_hash_is_not_the_stale_docstring_value():
    """PROMPT_HASH must not equal the value the _compute_prompt_hash docstring was
    frozen on before BUG_0513 stripped the hardcoded literal. Guards against the
    live DNA content drifting back onto a value a docstring once claimed as canonical."""
    assert PROMPT_HASH != _STALE_PROMPT_HASH, (
        f"PROMPT_HASH reverted to the stale value {_STALE_PROMPT_HASH!r} — "
        f"check for a DNA content rollback in agent_cascade/prompts/dna.py"
    )


def test_compute_prompt_hash_docstring_has_no_hardcoded_hash():
    """The _compute_prompt_hash docstring must not hardcode a PROMPT_HASH literal:
    it changes with every DNA content edit and rots silently (collection never checks
    docstrings, so a green suite alone is no proof of consistency). This is the real
    catch-test for the BUG_0513 stale-docstring fix — it fails if the literal returns.
    """
    import inspect

    from agent_cascade.prompts import dna as _dna

    src = inspect.getsource(_dna._compute_prompt_hash)
    assert _STALE_PROMPT_HASH not in src, (
        f"hardcoded hash literal {_STALE_PROMPT_HASH!r} reintroduced into "
        f"_compute_prompt_hash docstring — it must be computed, not documented"
    )
    # The docstring must instead point readers at the dynamic verification command.
    assert 'print(dna.PROMPT_HASH)' in src, (
        '_compute_prompt_hash docstring lost the dynamic verify-via-command note'
    )
