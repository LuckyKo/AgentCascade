"""Unit and integration tests for the Skills System Phase 1 MVP.

Covers parser, matcher, manager, and DNA/settings integration points.
Uses real SKILL.md files from agents/global/skills/ as test data where possible.
"""

import asyncio
import copy as _copy
import json
import os
import sys
import time
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

# Ensure the project root is on sys.path so imports resolve correctly
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from agent_cascade.skills.manager import (SkillManager, _default_metrics_entry, ORIGIN_DEMAND,
                                          ORIGIN_PROBATION, REASON_CACHE, REASON_MANUAL)
from agent_cascade.tools.custom.load_skill import LoadSkill
from tests.conftest import make_hermetic_skill_manager  # shared hermetic factory (test isolation)
from agent_cascade.skills.matcher import SkillMatcher
from agent_cascade.skills.parser import parse_frontmatter, parse_skill_file
from agent_cascade.skills.scoring import (CLASS_BAD, CLASS_ORDINAL, CLASS_PROTECTED, CLASS_UNPROVEN,
                                          CLASS_USEFUL, CLASS_USELESS, eviction_rank_key, skill_classify,
                                          skill_score)

# ===========================================================================
# Fixtures — paths to real skill files in the repo
# ===========================================================================

_SKILLS_DIR = _PROJECT_ROOT / 'agents' / 'global' / 'skills'


def _skill_path(name: str) -> Path:
    """Return path to a SKILL.md inside agents/global/skills/<name>/"""
    return _SKILLS_DIR / name / 'SKILL.md'


# ===========================================================================
# Per-suite skill-cache gate pinning
# ===========================================================================

@pytest.fixture(autouse=True)
def _pin_skill_cache_gate(request, monkeypatch):
    """Pin the skill-cache gate to the mode a suite ACTUALLY tests, via its ``CACHE_GATE``
    class attribute (``False`` = legacy OFF-mode fallback evictor/scoring/count-cap;
    ``True`` = the cache-on default). Classes that omit ``CACHE_GATE`` are left untouched.

    Why this exists: pool-less hermetic managers fall back to the compiled
    ``SKILL_CACHE_ACTIVE_ENABLED`` constant inside ``SkillManager._cache_enabled()``. That
    default now ships ON, so without an explicit pin a suite built around the OFF-mode
    fallback path would silently retarget to the cache path (and vice-versa) whenever the
    default moves. Pinning per-suite keeps each suite exercising its intended code path and
    makes that intent explicit instead of inherited from a (mutable) global default.

    We patch the constant AS IMPORTED into ``agent_cascade.skills.manager`` — the exact
    symbol ``_cache_enabled()`` reads — not ``agent_cascade.settings``.
    """
    gate = getattr(request.cls, 'CACHE_GATE', None)
    if gate is None:
        return
    monkeypatch.setattr('agent_cascade.skills.manager.SKILL_CACHE_ACTIVE_ENABLED', gate)


# ===========================================================================
# Skill Invalidation (Phase 1) — helpers for hermetic skill trees
# ===========================================================================

def _write_skill_file(root: Path, name: str, version: str = '1.0.0', subdir: str = None) -> Path:
    """Write a minimal valid SKILL.md under ``root`` and return its path.

    Default location is the servable one-level layout ``<root>/<name>/SKILL.md``;
    pass ``subdir`` to place it deeper (e.g. ``'INACTIVE'`` → ``<root>/INACTIVE/<name>``).
    """
    skill_dir = root / subdir / name if subdir else root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    path = skill_dir / 'SKILL.md'
    path.write_text(
        f'---\nname: {name}\ndescription: fixture skill for invalidation tests\n'
        f'version: "{version}"\ntriggers:\n  - test\n---\n# Body\n',
        encoding='utf-8')
    return path


def _seed_v12_store(metrics_file: Path, entries: dict) -> None:
    """Write a legacy schema 1.2 metrics store (no status/last_used fields)."""
    metrics_file.parent.mkdir(parents=True, exist_ok=True)
    metrics_file.write_text(json.dumps({'schema_version': '1.2', 'skills': entries}, indent=2),
                            encoding='utf-8')


def _iso_utc(ts: float) -> str:
    """ISO-8601 UTC string — mirrors manager._iso_utc for seed comparisons."""
    import datetime as _dt
    return _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc).isoformat()


def _read_store(metrics_file: Path) -> dict:
    """Load the on-disk metrics JSON store."""
    return json.loads(metrics_file.read_text(encoding='utf-8'))


@pytest.fixture(scope='module')
def version_control_skill_file():
    """Path to the version-control skill file."""
    p = _skill_path('version-control')
    assert p.exists(), f"version-control skill not found at {p}"
    return p


@pytest.fixture(scope='module')
def debugging_skill_file():
    """Path to the systematic-debugging skill file."""
    p = _skill_path('systematic-debugging')
    assert p.exists(), f"systematic-debugging skill not found at {p}"
    return p


# ===========================================================================
# 1. Parser Tests — agent_cascade.skills.parser
# ===========================================================================


class TestParseFrontmatter:
    """Test parse_frontmatter with valid, missing and malformed YAML."""

    def test_valid_frontmatter_returns_dict_and_body(self):
        content = ('---\n'
                   'name: my-skill\n'
                   'description: Does a thing\n'
                   'triggers:\n'
                   '  - trigger1\n'
                   '---\n'
                   '\n'
                   '# Instructions body\n')
        fm, body = parse_frontmatter(content)
        assert isinstance(fm, dict)
        assert fm['name'] == 'my-skill'
        assert fm['description'] == 'Does a thing'
        assert fm['triggers'] == ['trigger1']
        assert '# Instructions body' in body

    def test_missing_frontmatter_returns_empty_dict(self):
        content = 'Just plain markdown text\nwith no frontmatter at all.'
        fm, body = parse_frontmatter(content)
        assert fm == {}
        assert body.strip() == content.strip()

    def test_stray_list_line_skipped_valid_keys_recovered(self):
        # Strict YAML fails on the stray 'sub' line; the tolerant lenient fallback SKIPS it and
        # recovers the valid keys instead of bailing to {}.
        content = '---\nname: my-skill\ntriggers:\n- trigger1\nsub\n---\nBody text'
        fm, body = parse_frontmatter(content)
        assert fm == {'name': 'my-skill', 'triggers': ['trigger1']}

    def test_empty_content(self):
        fm, body = parse_frontmatter('')
        assert fm == {}
        assert body == ''

    def test_only_delimiters_no_yaml(self):
        content = '---\n---\nsome body'
        fm, body = parse_frontmatter(content)
        assert isinstance(fm, dict)  # empty YAML parses to None → {}
        assert 'some body' in body

    def test_numeric_frontmatter_returns_empty_dict(self):
        """Frontmatter that is a plain number should be treated as non-dict."""
        content = '---\n42\n---\nbody'
        fm, body = parse_frontmatter(content)
        assert fm == {}
        assert 'body' in body

    def test_list_frontmatter_returns_empty_dict(self):
        """Frontmatter that is a plain list should be treated as non-dict."""
        content = '---\n- a\n- b\n---\nbody'
        fm, body = parse_frontmatter(content)
        assert fm == {}

    def test_name_and_description_extracted_correctly(self):
        content = ('---\n'
                   'name: httpx-pooling\n'
                   'description: Fix connection reuse issues\n'
                   'source: auto-skill\n'
                   '---\n'
                   '# Body here\n')
        fm, _ = parse_frontmatter(content)
        assert fm['name'] == 'httpx-pooling'
        assert fm['description'] == 'Fix connection reuse issues'
        assert fm['source'] == 'auto-skill'

    # --- BUG_0018: lenient fallback parser (unescaped colons, BOM) -----------

    def test_unescaped_colon_in_description_parses(self):
        """BUG_0018: unescaped colon in a scalar value must survive via the lenient fallback."""
        content = ('---\n'
                   'name: my-skill\n'
                   'description: This is: x\n'
                   '---\nBody text\n')
        fm, body = parse_frontmatter(content)
        assert fm['description'] == 'This is: x'
        assert fm['name'] == 'my-skill'
        assert 'Body text' in body

    def test_colon_in_generated_from_task_parses(self):
        """BUG_0018: verbatim task text with colons must be preserved."""
        content = ('---\n'
                   'name: my-skill\n'
                   'generated_from_task: Fix X: do Y properly\n'
                   'description: A skill for testing purposes with enough characters\n'
                   '---\nBody text\n')
        fm, _ = parse_frontmatter(content)
        assert fm['generated_from_task'] == 'Fix X: do Y properly'

    def test_lenient_fallback_preserves_block_trigger_list_with_colon_in_scalar(self):
        """BUG_0018: when the unescaped colon is in a SCALAR field (which makes safe_load raise),
        the fallback must still recover a genuine list of str for a block-style triggers: key."""
        content = ('---\n'
                   'name: test-skill\n'
                   'generated_from_task: Fix X: do Y properly\n'
                   'triggers:\n'
                   '  - trigger one\n'
                   '  - trigger two\n'
                   '---\nBody text\n')
        fm, _ = parse_frontmatter(content)
        assert fm['name'] == 'test-skill'
        assert fm['generated_from_task'] == 'Fix X: do Y properly'
        assert fm['triggers'] == ['trigger one', 'trigger two']
        assert all(isinstance(t, str) for t in fm['triggers'])

    def test_lenient_parse_strips_surrounding_quotes(self):
        """BUG_0018 helper-level test: _lenient_parse strips one layer of matching surrounding
        quotes from scalar values (rule 4). A quoted value containing a colon-space is used so the
        same input would also fail yaml.safe_load, keeping this aligned with real fallback usage."""
        from agent_cascade.skills.parser import _lenient_parse
        lines = ['name: my-skill', 'description: "Fix X: do Y"']
        result = _lenient_parse(lines)
        assert result is not None
        assert result['description'] == 'Fix X: do Y'

    def test_lenient_parse_skips_stray_line_no_bail(self):
        """Tolerant fallback: a stray non-key line is SKIPPED (no bail), so valid keys are
        recovered. A fully-garbage block still yields the {} contract via parse_frontmatter."""
        content = '---\nname: my-skill\ntriggers:\n- trigger1\nsub\n---\nBody text'
        fm, body = parse_frontmatter(content)
        assert fm == {'name': 'my-skill', 'triggers': ['trigger1']}
        # Fully-garbage block (no recognizable keys at all) -> {} contract
        garbage = '---\n\t<garbage with no colon>\n---\nBody text\n'
        fm2, _ = parse_frontmatter(garbage)
        assert fm2 == {}

    def test_bom_before_opening_delimiter_parses(self):
        """BUG_0018: a UTF-8 BOM before the opening '---' must not defeat delimiter detection."""
        content = '\ufeff---\nname: x\n---\nBody text\n'
        fm, _ = parse_frontmatter(content)
        assert fm['name'] == 'x'

    # --- Strict-parse fallback logging (path + mark, deduped WARNING) --------

    _BAD_WIKI_LINK_CONTENT = ('---\n'
                              'name: bad-skill\n'
                              'description: A skill with unquoted wiki-links\n'
                              'related: [[alpha]] [[beta]]\n'
                              '---\nBody text\n')

    def test_fallback_log_contains_path_reason_mark_and_line(self, caplog):
        import logging
        from agent_cascade.skills import parser as _parser_mod
        _parser_mod._STRICT_PARSE_FALLBACK_WARNED.clear()
        path = Path('skills/bad-skill/SKILL.md')
        with caplog.at_level(logging.DEBUG, logger='agent_cascade_logger'):
            parse_frontmatter(self._BAD_WIKI_LINK_CONTENT, context=path)
        msgs = [r.getMessage() for r in caplog.records if '[SKILLS] Strict YAML parse failed' in r.getMessage()]
        assert msgs, 'expected a strict-parse fallback log'
        msg = msgs[0]
        assert str(path) in msg
        assert 'ParserError' in msg and 'expected <block end>' in msg
        # yaml_lines[0] is raw line 2: mark.line 2 -> fm_line=3, raw file line 4.
        assert 'fm_line=3' in msg and 'raw file line 4' in msg
        assert 'related: [[alpha]] [[beta]]' in msg
        assert any(r.levelname == 'WARNING' for r in caplog.records)

    def test_fallback_warning_deduped_second_parse_debug_only(self, caplog):
        import logging
        from agent_cascade.skills import parser as _parser_mod
        _parser_mod._STRICT_PARSE_FALLBACK_WARNED.clear()
        path = Path('skills/bad-skill/SKILL.md')
        with caplog.at_level(logging.DEBUG, logger='agent_cascade_logger'):
            parse_frontmatter(self._BAD_WIKI_LINK_CONTENT, context=path)
            parse_frontmatter(self._BAD_WIKI_LINK_CONTENT, context=path)
        fallback = [r for r in caplog.records if '[SKILLS] Strict YAML parse failed' in r.getMessage()]
        assert len([r for r in fallback if r.levelname == 'WARNING']) == 1
        assert len([r for r in fallback if r.levelname == 'DEBUG']) == 2

    def test_fixed_wiki_link_skills_strict_parse(self):
        """Regression pin: the two skills fixed for unquoted ``related: [[...]]`` must
        strict-parse via yaml.safe_load on the parser's frontmatter extraction."""
        root = Path(__file__).resolve().parents[1]
        cases = {
            'extract-plan-citation-forms-before-resolving':
                '[[polish-citation-and-header-hygiene]] [[verify-reviewer-citation-objections-before-applying]] '
                '[[adjudicate-claim-attribution-not-just-line-number]]',
            'triage-engine-integration-fork-and-os-target':
                '[[map-launch-contract-by-executing-launcher-code]], [[prove-live-binary-identity-before-repro]]',
        }
        for name, expected_related in cases.items():
            text = (root / 'agents' / 'global' / 'skills' / name / 'SKILL.md').read_text(encoding='utf-8')
            lines = text.lstrip('\ufeff').strip().split('\n')
            yaml_lines = []
            import re as _re
            for line in lines[1:]:
                if _re.fullmatch(r'-{3,}', line.strip()):
                    break
                yaml_lines.append(line)
            parsed = yaml.safe_load('\n'.join(yaml_lines))  # must not raise
            assert parsed['name'] == name
            assert parsed['related'] == expected_related

    # --- Tolerant parser: positive / edge cases (Layer 2 + Layer 3) -----------

    def test_colon_in_description_recovered(self):
        """Unescaped colon in a scalar forces the lenient path; the value must survive intact."""
        content = ('---\n'
                   'name: x\n'
                   'description: This is: x\n'
                   '---\nBody text\n')
        fm, _ = parse_frontmatter(content)
        assert fm['description'] == 'This is: x'
        assert fm['name'] == 'x'

    def test_four_dash_closer_detected(self):
        """A 4-dash closing delimiter must be recognized (≥3 dashes), not leaked into yaml_lines."""
        content = '---\nname: x\n----\nBody text\n'
        fm, body = parse_frontmatter(content)
        assert fm == {'name': 'x'}
        assert 'Body' in body

    def test_inline_list_split(self):
        """Inline `[a, b]` values become real list[str]."""
        content = ('---\n'
                   'name: x\n'
                   'triggers: [a, b]\n'
                   '---\nBody text\n')
        fm, _ = parse_frontmatter(content)
        assert fm['triggers'] == ['a', 'b']
        assert all(isinstance(t, str) for t in fm['triggers'])

    def test_block_item_colon_is_string_not_dict_strict_path(self):
        """Q1 at the STRICT path: a block-list item with an unescaped colon parses as a one-key
        dict under safe_load; _normalize_frontmatter coerces it to the 'key: value' string."""
        content = ('---\n'
                   'name: colon-trigger-skill\n'
                   'description: A skill whose trigger list contains an unescaped colon item\n'
                   'triggers:\n'
                   '  - fix parser: do Y\n'
                   '  - plain item\n'
                   '---\nBody text\n')
        fm, _ = parse_frontmatter(content)
        assert fm['triggers'] == ['fix parser: do Y', 'plain item']
        assert all(isinstance(t, str) for t in fm['triggers'])

    def test_partially_quoted_trigger_no_crash_clean_string(self):
        """A partially-quoted trigger (todo.md:133 incident shape) must not crash and must yield
        list[str] with no dict-repr glyphs in the matcher text."""
        content = ('---\n'
                   'name: x\n'
                   'description: A skill for testing purposes with enough characters\n'
                   'triggers:\n'
                   '  - "not working" but tests pass\n'
                   '---\nBody text\n')
        fm, _ = parse_frontmatter(content)
        triggers = fm['triggers']
        assert isinstance(triggers, list)
        assert all(isinstance(t, str) for t in triggers), f"non-str trigger leaked: {triggers!r}"
        from agent_cascade.skills.matcher import skill_frontmatter_text
        text = skill_frontmatter_text(fm.get('name', ''), fm.get('description', ''), triggers)
        assert '{' not in text, f"dict repr leaked into matcher text: {text!r}"

    def test_multiline_continuation_value(self):
        """Lenient continuation fold: an indented line after a scalar is space-joined onto it.
        The unescaped colon forces the lenient path so the fold is actually exercised."""
        content = ('---\n'
                   'name: x\n'
                   'description: This is: x\n'
                   '    more text\n'
                   '---\nBody text\n')
        fm, _ = parse_frontmatter(content)
        assert fm['description'] == 'This is: x more text'

    def test_free_form_key_line_ignored_harmlessly(self):
        """A free-form key-looking line that strict rejects is recovered (or skipped) without
        harming the valid keys."""
        content = ('---\n'
                   'name: x\n'
                   'description: d\n'
                   'Note: hand-edited header\n'
                   '---\nBody text\n')
        fm, _ = parse_frontmatter(content)
        assert fm['name'] == 'x'
        assert fm['description'] == 'd'

    def test_duplicate_keys_last_wins(self):
        """Duplicate keys: last value wins (both strict and lenient agree)."""
        content = ('---\n'
                   'name: a\n'
                   'name: b\n'
                   '---\nBody text\n')
        fm, _ = parse_frontmatter(content)
        assert fm['name'] == 'b'

    # --- Strict-vs-lenient oracle (consumed keys only) -------------------------

    def test_strict_vs_lenient_oracle_property(self):
        """Oracle: for well-formed frontmatters, _normalize_frontmatter(strict) and
        _normalize_frontmatter(lenient) agree on the consumed keys. The colon-injection variant
        proves the lenient path recovers exactly what strict would have produced when it fails."""
        from agent_cascade.skills.parser import _lenient_parse, _normalize_frontmatter
        blocks = [
            'name: my-skill\ndescription: Does a thing\ntriggers:\n  - trigger1\n  - trigger two',
            'name: my-skill\ndescription: Does a thing\ntriggers: [a, b]',
            'name: my-skill\ndescription: Does a thing\ntriggers: bare-string-trigger',
        ]
        for block in blocks:
            strict = yaml.safe_load(block) or {}
            lenient = _lenient_parse(block.split('\n'))
            s = _normalize_frontmatter(dict(strict))
            l = _normalize_frontmatter(dict(lenient))
            for k in ('name', 'description', 'triggers'):
                assert s.get(k) == l.get(k), f"divergence on {k!r}: strict={s.get(k)!r} lenient={l.get(k)!r}"
        # Colon-injection variant: inject an unescaped colon into a scalar (forces strict to raise),
        # then lenient must recover the same consumed keys strict would have produced.
        injected = 'name: my-skill\ndescription: This is: x\ntriggers:\n  - trigger1'
        expected = _normalize_frontmatter({'name': 'my-skill', 'description': 'This is: x',
                                           'triggers': ['trigger1']})
        lenient = _lenient_parse(injected.split('\n'))
        l = _normalize_frontmatter(lenient)
        for k in ('name', 'description', 'triggers'):
            assert l.get(k) == expected.get(k), f"colon-injection divergence on {k!r}: {l.get(k)!r}"


class TestAutoFixFrontmatter:
    """Unit tests for the line-surgical auto_fix_frontmatter helper (parser.py).

    auto_fix_frontmatter re-quotes ONLY the offending ``key: value`` / ``- item`` lines
    of a frontmatter that fails STRICT yaml.safe_load, leaving every other line and the
    markdown body byte-for-byte. It returns (content, changed, reason) and only reports
    changed=True when the fixed block BOTH parses strict AND matches the lenient-recovered
    values (no data loss). See plan: autofix-soft-yaml-plan.md.
    """

    @staticmethod
    def _fm_block(content: str) -> str:
        """Return the raw frontmatter VALUE text (between the delimiters) for a fixture."""
        return content.split('---\n')[1]

    def test_needs_quoting_probe(self):
        """The empirical probe flags mid-value colons and number-like strings, not safe scalars."""
        from agent_cascade.skills.parser import _needs_quoting
        assert _needs_quoting('') is False                       # block-list parent marker
        assert _needs_quoting('plain safe text') is False        # round-trips as str
        assert _needs_quoting('Review a guard: establish') is True   # mid-value colon raises
        assert _needs_quoting('1.0') is True                    # would coerce to float
        assert _needs_quoting('1.0.0') is False                # semver is already a YAML str
        assert _needs_quoting('true') is True                   # would coerce to bool
        assert _needs_quoting('null') is True                   # would coerce to None

    def test_clean_content_returned_unchanged(self):
        """Strict-valid frontmatter -> (same content, False, '')."""
        from agent_cascade.skills.parser import auto_fix_frontmatter
        content = ('---\n'
                   'name: clean-skill\n'
                   'description: A perfectly clean description with no special chars\n'
                   'triggers:\n'
                   '  - one\n'
                   '  - two\n'
                   '---\n\n# Body\n\nbody text\n')
        fixed, changed, reason = auto_fix_frontmatter(content)
        assert changed is False
        assert reason == ''
        assert fixed == content

    def test_mid_value_colon_is_fixed_and_value_preserved(self):
        """Unescaped colon mid-value in description -> (fixed, True, reason); the fixed block
        parses strict and the description text is preserved EXACTLY (no data loss)."""
        from agent_cascade.skills.parser import auto_fix_frontmatter
        original_desc = 'Review a guard: establish what it blocks, then confirm downstream.'
        content = ('---\n'
                   'name: autofix-target\n'
                   f'description: {original_desc}\n'
                   'source: auto-generated\n'
                   'triggers:\n'
                   '  - one\n'
                   '  - two\n'
                   '---\n\n# Body\n\nbody text\n')
        fixed, changed, reason = auto_fix_frontmatter(content)
        assert changed is True
        assert reason  # non-empty original YAMLError reason
        # The fixed frontmatter now parses under STRICT yaml.safe_load.
        parsed = yaml.safe_load(self._fm_block(fixed))
        assert parsed['description'] == original_desc
        # Only the description line changed; every other frontmatter line + body untouched.
        olines, flines = content.split('\n'), fixed.split('\n')
        assert len(olines) == len(flines)
        changed_lines = [i for i, (a, b) in enumerate(zip(olines, flines)) if a != b]
        assert changed_lines == [2]  # the description line only (0-indexed)

    def test_body_byte_identical_on_fix(self):
        """The markdown body is returned byte-for-byte when a fix is applied."""
        from agent_cascade.skills.parser import auto_fix_frontmatter
        content = ('---\n'
                   'name: autofix-target\n'
                   'description: A guard: keep the body intact.\n'
                   'triggers:\n'
                   '  - one\n'
                   '---\n\n## Instructions\n\nKeep this body byte-for-byte.\n\n1. a\n2. b\n')
        fixed, changed, _ = auto_fix_frontmatter(content)
        assert changed is True
        assert content.split('---\n', 1)[1].split('---\n', 1)[1] == \
               fixed.split('---\n', 1)[1].split('---\n', 1)[1]

    def test_crlf_input_preserves_line_endings(self):
        """CRLF frontmatter must stay CRLF after a fix (no mixed endings, body intact).

        A caller that reads a file with newline=''/binary and passes CRLF through would
        otherwise get the rebuilt line with its trailing '\\r' stripped (mixed endings).
        """
        import re as _re
        from agent_cascade.skills.parser import auto_fix_frontmatter
        content = ('---\r\n'
                   'name: autofix-crlf\r\n'
                   'description: A guard: keep CRLF intact.\r\n'
                   'triggers:\r\n'
                   '  - one\r\n'
                   '---\r\n\r\n# Body\r\n\r\nbody text\r\n')
        fixed, changed, _ = auto_fix_frontmatter(content)
        assert changed is True
        assert '\r\n' in fixed
        # No lone LF: every '\n' must be preceded by '\r' (no mixed endings).
        assert not _re.search(r'(?<!\r)\n', fixed)
        # Value preserved (parse the CRLF frontmatter block).
        fm_text = fixed.split('---\r\n', 1)[1].split('\r\n---', 1)[0]
        assert yaml.safe_load(fm_text)['description'] == 'A guard: keep CRLF intact.'
        # Body byte-for-byte (everything after the closing delimiter is unchanged).
        assert fixed.split('\r\n---\r\n', 1)[1] == content.split('\r\n---\r\n', 1)[1]

    def test_already_fixed_content_is_idempotent(self):
        """Feeding already-quoted (strict-valid) content back is a no-op (changed=False)."""
        from agent_cascade.skills.parser import auto_fix_frontmatter
        content = ('---\n'
                   'name: autofix-target\n'
                   'description: "Review a guard: establish what it blocks."\n'
                   'triggers:\n'
                   '  - one\n'
                   '---\n\n# Body\n')
        fixed, changed, _ = auto_fix_frontmatter(content)
        assert changed is False
        assert fixed == content

    def test_number_like_version_stays_string(self):
        """A number-like ``version`` value must NOT be coerced to a float/bool by the fix.

        Covers both the already-a-YAML-string case (``1.0.0``) and the genuine float-coercion
        case (``1.0``) — after fixing, the registered value is the STRING, not a number.
        """
        from agent_cascade.skills.parser import auto_fix_frontmatter
        for raw in ('1.0.0', '1.0'):
            content = ('---\n'
                       'name: autofix-target\n'
                       'description: A guard: force the fix path.\n'
                       f'version: {raw}\n'
                       'triggers:\n'
                       '  - one\n'
                       '---\n\n# Body\n')
            fixed, changed, _ = auto_fix_frontmatter(content)
            assert changed is True, f"expected fix for version={raw!r}"
            parsed = yaml.safe_load(self._fm_block(fixed))
            assert isinstance(parsed['version'], str), f"version coerced for {raw!r}"
            assert parsed['version'] == raw

    def test_unfixable_returns_unchanged(self):
        """A strict failure that is NOT a quotable scalar (malformed key with spaces) cannot be
        line-surgically fixed -> (unchanged content, False, reason)."""
        from agent_cascade.skills.parser import auto_fix_frontmatter
        content = ('---\n'
                   'description: valid description text here that is long enough\n'
                   'triggers:\n'
                   '  - one\n'
                   'bad line here: with: multiple: colons: broken\n'
                   '---\n\n# Body\n')
        fixed, changed, reason = auto_fix_frontmatter(content)
        assert changed is False
        assert reason  # still reports why strict parse failed
        assert fixed == content


class TestParseSkillFile:
    """Test parse_skill_file with real SKILL.md files."""

    def test_parse_real_version_control_skill(self, version_control_skill_file):
        result = parse_skill_file(version_control_skill_file)
        assert 'frontmatter' in result
        assert 'body' in result
        assert 'path' in result
        assert isinstance(result['frontmatter'], dict)
        assert result['frontmatter']['name'] == 'version-control'
        assert len(result['body']) > 100

    def test_parse_real_debugging_skill(self, debugging_skill_file):
        result = parse_skill_file(debugging_skill_file)
        assert result['frontmatter']['name'] == 'systematic-debugging'
        assert len(result['body']) > 50

    def test_missing_file_raises(self):
        p = Path('/tmp/nonexistent_skill_SKILL.md')
        with pytest.raises(FileNotFoundError, match='Skill file not found'):
            parse_skill_file(p)

    def test_path_in_result(self, version_control_skill_file):
        result = parse_skill_file(version_control_skill_file)
        assert str(version_control_skill_file) in result['path']


# ===========================================================================
# 2. Matcher Tests — agent_cascade.skills.matcher
# ===========================================================================


class TestSkillMatcher:
    """Test SkillMatcher inverted index building and keyword matching."""

    @pytest.fixture(autouse=True)
    def _fresh_matcher(self):
        self.matcher = SkillMatcher()

    # -- Index Building --

    def test_build_index_from_metadata(self):
        skills_meta = [
            {
                'name': 'httpx-connection-pooling',
                'description': 'Fix connection reuse issues in HTTP clients'
            },
            {
                'name': 'startup-error-audit',
                'description': 'Audit entry points for missing error handling'
            },
        ]
        self.matcher.build_index(skills_meta)
        assert len(self.matcher._field_index) > 0
        # The regex groups hyphenated words, so the full compound token is indexed
        assert 'httpx-connection-pooling' in self.matcher._field_index

    def test_build_index_ignores_empty_name(self):
        skills_meta = [
            {
                'name': '',
                'description': 'No name'
            },
            {
                'name': 'good-skill',
                'description': 'Has a name'
            },
        ]
        self.matcher.build_index(skills_meta)
        # Only good-skill should be in index values
        for kw, names in self.matcher._field_index.items():
            assert '' not in names

    def test_build_index_deduplicates_per_skill(self):
        """Same keyword appearing twice in one skill's text should only add once."""
        skills_meta = [
            {
                'name': 'repeat-repeat',
                'description': 'repeat repeat'
            },
        ]
        self.matcher.build_index(skills_meta)
        for kw, names in self.matcher._field_index.items():
            # No duplicate entries for the same skill name (dict keys are unique)
            assert len(set(names)) == len(names)

    def test_build_empty_list(self):
        self.matcher.build_index([])
        assert len(self.matcher._field_index) == 0

    # -- Matching --

    def test_match_returns_sorted_results(self):
        skills_meta = [
            {
                'name': 'httpx-connection-pooling',
                'description': 'Fix slow API connection reuse issues'
            },
            {
                'name': 'startup-error-audit',
                'description': 'Audit entry points for errors'
            },
        ]
        self.matcher.build_index(skills_meta)

        results = self.matcher.match('slow API calls')
        assert len(results) > 0
        # Results should be sorted by score descending
        scores = [score for _, score in results]
        assert scores == sorted(scores, reverse=True)

    def test_match_returns_tuples_with_name_and_score(self):
        skills_meta = [
            {
                'name': 'httpx-connection-pooling',
                'description': 'Fix connection reuse issues'
            },
        ]
        self.matcher.build_index(skills_meta)
        results = self.matcher.match('connection pooling')
        for item in results:
            assert isinstance(item, tuple)
            assert len(item) == 2
            name, score = item
            assert isinstance(name, str)
            assert isinstance(score, float)
            assert 0.0 <= score <= 1.0

    def test_match_empty_query_returns_empty(self):
        skills_meta = [
            {
                'name': 'httpx-connection-pooling',
                'description': 'Fix connection issues'
            },
        ]
        self.matcher.build_index(skills_meta)
        assert self.matcher.match('') == []

    def test_match_on_empty_index_returns_empty(self):
        # No index built at all
        assert self.matcher.match('anything') == []

    def test_match_only_positive_scores(self):
        skills_meta = [
            {
                'name': 'httpx-connection-pooling',
                'description': 'Fix connection reuse issues'
            },
            {
                'name': 'startup-error-audit',
                'description': 'Audit entry points for errors'
            },
        ]
        self.matcher.build_index(skills_meta)
        results = self.matcher.match('slow API calls')
        for _, score in results:
            assert score > 0

    def test_match_score_capped_at_1_0(self):
        """Score normalization should cap at 1.0."""
        skills_meta = [
            {
                'name': 'httpx-connection-pooling',
                'description': 'Fix connection reuse issues'
            },
        ]
        self.matcher.build_index(skills_meta)
        results = self.matcher.match('httpx connection pooling fix reuse')
        for _, score in results:
            assert score <= 1.0

    def test_match_relevance_ranked_correctly(self):
        """A more relevant skill should rank higher."""
        skills_meta = [
            {
                'name': 'httpx-connection-pooling',
                'description': 'Fix slow API connection reuse issues'
            },
            {
                'name': 'startup-error-audit',
                'description': 'Audit entry points for errors'
            },
        ]
        self.matcher.build_index(skills_meta)
        results = self.matcher.match('slow API connection issues')
        # httpx skill should rank higher than startup audit
        assert len(results) >= 1
        top_name = results[0][0]
        assert 'httpx' in top_name or 'connection' in top_name.lower()


# ===========================================================================
# 3. Manager Tests — agent_cascade.skills.manager
# ===========================================================================


class TestSkillManager:
    """Test SkillManager discovery, metadata queries, loading and resolution."""

    @pytest.fixture(autouse=True)
    def _fresh_manager(self, hermetic_skill_manager):
        # Shared hermetic factory (tests/conftest.py): redirects all four write roots to a
        # per-test tmp tree AND resets the __init__-loaded _metrics/_disabled_names/
        # _global_activity_turns. Resetting _disabled_names is what makes discover([_SKILLS_DIR])
        # see the full real registry regardless of production status=inactive entries — so these
        # discovery tests are order-independent (see plans/test_isolation_AUDIT_PLAN.md §3.1).
        self.manager = hermetic_skill_manager
        yield
        # BUG_0531: release the heavy manager so pytest's session-retained test
        # instance does not pin the ~30 MB full-corpus matcher index across tests.
        self.manager = None

    # -- Discovery --

    def test_discover_from_real_skills_dir(self):
        """Discover skills from the real agents/global/skills/ directory."""
        self.manager.discover([_SKILLS_DIR])
        assert len(self.manager._skills_registry) >= 2
        assert 'version-control' in self.manager._skills_registry
        assert 'systematic-debugging' in self.manager._skills_registry

    def test_discover_from_nonexistent_dir(self):
        """Should not crash on missing directory."""
        self.manager.discover([Path('/tmp/no_such_dir_123')])
        assert len(self.manager._skills_registry) == 0

    def test_discover_empty_dir(self):
        """Empty dir should register zero skills without error."""
        tmp = Path('/tmp/empty_skills_test')
        tmp.mkdir(exist_ok=True)
        self.manager.discover([tmp])
        assert len(self.manager._skills_registry) == 0

    # -- Cache signature (regression: in-place edit of nested SKILL.md not detected) --

    def test_scan_signature_detects_nested_skillmd_edit(self, tmp_path):
        """Regression: editing <root>/<skill>/SKILL.md must change the scan signature.

        Bug: compute_scan_signature only stat'd TOP-LEVEL entries of each scan root.
        Skills live one level deeper (root/<name>/SKILL.md), and editing that file
        updates the file's mtime but NOT the parent dir's mtime — so the signature
        never changed, discover() short-circuited as a cache hit, and agents kept
        serving stale skill content after an in-place edit.

        Uses a temp dir (deterministic) rather than the real skills dir.
        """
        from agent_cascade.skills.cache_helper import compute_scan_signature

        root = tmp_path / 'skills'
        skill_dir = root / 'demo-skill'
        skill_dir.mkdir(parents=True)
        skill_file = skill_dir / 'SKILL.md'
        skill_file.write_text('---\nname: demo-skill\ndescription: x\n---\n# Body v1\n', encoding='utf-8')

        sig_before = compute_scan_signature([root], frozenset())

        # In-place edit of the nested SKILL.md (content change -> new mtime).
        time.sleep(0.02)  # ensure the mtime actually advances on coarse filesystems
        skill_file.write_text('---\nname: demo-skill\ndescription: x\n---\n# Body v2 (edited)\n', encoding='utf-8')

        sig_after = compute_scan_signature([root], frozenset())
        assert sig_before != sig_after, ('Editing a nested <skill>/SKILL.md must change the scan signature so that '
                                         'discover() re-reads from disk instead of serving a stale cache hit.')

    def test_discover_picks_up_nested_skillmd_edit(self, tmp_path):
        """End-to-end: after an in-place edit, discover() re-loads the new body."""
        root = tmp_path / 'skills'
        skill_dir = root / 'demo-skill'
        skill_dir.mkdir(parents=True)
        skill_file = skill_dir / 'SKILL.md'
        skill_file.write_text('---\nname: demo-skill\ndescription: x\n---\n# Body v1\n', encoding='utf-8')

        sm = self.manager
        sm._cache_ttl = 0.0  # force the TTL branch to age out immediately (no sleeping)
        sm.discover([root])
        body1 = sm.load_full_instructions('demo-skill')
        assert 'Body v1' in body1

        time.sleep(0.02)
        skill_file.write_text('---\nname: demo-skill\ndescription: x\n---\n# Body v2 (edited)\n', encoding='utf-8')

        sm._ensure_discovered()  # same path scan_skills / load_skill use
        body2 = sm.load_full_instructions('demo-skill')
        assert 'Body v2' in body2, ('After an in-place edit of a nested SKILL.md, discover() must re-read the '
                                    'file so the updated body is served (regression for stale-cache bug).')

    # -- Cache invalidation (regression: stale discovery cache after NONE-mode clear) --

    def test_invalidate_cache_forces_rediscovery_after_none_mode_clear(self, tmp_path):
        """Regression test for the stale-discovery-cache bug.

        Bug: when ``default_load_skill_mode`` is set to "NONE", the config handler
        clears the registry but did NOT invalidate the discovery cache. A later
        ``_ensure_discovered()`` then hit the TTL/signature early-return and left
        the registry permanently empty — even though all SKILL.md files on disk
        were valid.

        This test reproduces the exact scenario:
          1. Discover from a skills dir -> >0 skills registered.
          2. Simulate the OLD (buggy) NONE-mode handler: clear registry WITHOUT
             invalidating the cache -> re-discovery is a cache hit -> stays empty.
          3. Simulate the FIXED flow: clear registry + invalidate_cache() ->
             re-discovery re-reads from disk -> skills are back.

        Uses an isolated tmp_path skills dir (not the real agents/global/skills) so
        the scan signature and skill count are stable for the duration of the test.
        The old version read the shared real dir, which under parallel xdist runs can
        be mutated by concurrent workers / the skill system between step 1 and steps
        2/3 — changing the signature (breaking the "stale cache hit" assumption in
        step 2) or the count (breaking the == initial_count check in step 3).

        A short TTL (0.0) makes the cache age out immediately, so the test is
        deterministic and fast (no sleeping). The signature check still short-
        circuits in step 2 because the on-disk files did not change, which is
        exactly what the old code relied on to skip re-registration.
        """
        # Build a hermetic skills dir with two fixed, valid skills so discovery
        # registers a known count and the signature is stable across all steps.
        skills_root = tmp_path / 'skills'
        for name in ('version-control', 'systematic-debugging'):
            skill_dir = skills_root / name
            skill_dir.mkdir(parents=True)
            (skill_dir / 'SKILL.md').write_text(
                f'---\nname: {name}\ndescription: fixture skill for cache-invalidation test\n'
                f'version: "1.0.0"\n---\n# Body\n',
                encoding='utf-8')

        sm = self.manager
        # Short TTL so any elapsed time counts as "expired" (no sleeping needed).
        sm._cache_ttl = 0.0

        # Step 1: discover from the isolated skills dir.
        sm.discover([skills_root])
        initial_count = len(sm._skills_registry)
        assert initial_count == 2, f'Expected exactly 2 fixture skills, got {initial_count}'

        # Step 2 (OLD/buggy behavior): clear registry + rebuild index WITHOUT
        # invalidating the cache. The cache still holds a valid signature and a
        # recent timestamp, so re-discovery must short-circuit (cache hit).
        with sm._write_lock:
            sm._skills_registry.clear()
            sm._rebuild_index()
        assert len(sm._skills_registry) == 0

        # _ensure_discovered() is the same path scan_skills / tools use. With a
        # stale-but-valid cache it must NOT re-register (documents the old bug).
        sm._ensure_discovered()
        assert len(sm._skills_registry) == 0, ('Old buggy behavior: registry stayed empty because the discovery '
                                               'cache was not invalidated after the NONE-mode clear')

        # Step 3 (FIXED flow): clear again, then invalidate the cache. The next
        # discovery must bypass the early-return and re-read from disk.
        with sm._write_lock:
            sm._skills_registry.clear()
            sm._rebuild_index()
        sm.invalidate_cache()
        assert sm._cache_signature is None
        assert sm._cache_timestamp == 0.0

        sm._ensure_discovered()
        assert len(sm._skills_registry) == initial_count, (
            'Fixed flow: registry should be fully repopulated after invalidate_cache()')
        assert 'version-control' in sm._skills_registry

    def test_invalidate_cache_resets_fields_under_lock(self):
        """invalidate_cache() must reset both cache fields (thread-safe)."""
        sm = self.manager
        sm.discover([_SKILLS_DIR])
        # After a real discovery the signature is set and timestamp is recent.
        assert sm._cache_signature is not None
        assert sm._cache_timestamp > 0.0

        sm.invalidate_cache()
        assert sm._cache_signature is None
        assert sm._cache_timestamp == 0.0

    def test_discover_failed_rebuild_preserves_previous_index(self, tmp_path):
        """BUG_0020: a failed index rebuild during discover() must leave the PREVIOUS
        matcher index intact — not an empty/partial one that silently disables all
        skill matching (AUTO resolution + scan_skills).

        Pre-fix, discover() cleared self._matcher._inverted_index BEFORE rebuilding
        (manager.py phase 2), and build_index itself also cleared-then-filled in place.
        So any mid-build failure left the shared index empty for every caller until
        the next successful rebuild — with no log at any visible level.
        Post-fix, discover() does not pre-clear and build_index swaps atomically, so
        a failed rebuild is a no-op on the shared state.

        Uses an isolated tmp_path skills dir (not the real agents/global/skills) so the
        skill set is stable for the duration of the test. FAILS pre-fix (index empty).
        """
        # Build a hermetic skills dir with two fixed, valid skills.
        skills_root = tmp_path / 'skills'
        for name in ('alpha-skill', 'beta-skill'):
            skill_dir = skills_root / name
            skill_dir.mkdir(parents=True)
            (skill_dir / 'SKILL.md').write_text(
                f'---\nname: {name}\ndescription: fixture skill for atomic-discovery test\n'
                f'version: "1.0.0"\n---\n# Body\n',
                encoding='utf-8')

        sm = self.manager
        sm._cache_ttl = 0.0

        # Step 1: successful discovery populates the index with known keywords.
        # NOTE: tokenization keeps hyphenated names as single tokens (TOKEN_RE), so
        # assert on the full 'alpha-skill'/'beta-skill' tokens, not bare 'alpha'.
        sm.discover([skills_root])
        assert 'alpha-skill' in sm._matcher._field_index, 'initial discovery did not index alpha-skill'
        assert 'beta-skill' in sm._matcher._field_index, 'initial discovery did not index beta-skill'

        # Step 2: force the rebuild inside discover() to fail (metadata retrieval blows up).
        with patch.object(SkillManager, 'get_all_metadata',
                          side_effect=RuntimeError('simulated metadata corruption')):
            sm.discover([skills_root])  # must NOT raise — _rebuild_index backstop swallows + warns

        # Atomic contract: the previous index must be fully intact after the failed rebuild.
        assert 'alpha-skill' in sm._matcher._field_index, \
            'failed rebuild during discover() emptied/corrupted the previous index (non-atomic)'
        assert 'beta-skill' in sm._matcher._field_index, \
            'failed rebuild during discover() emptied/corrupted the previous index (non-atomic)'

    # -- Tier 1 Metadata Queries --

    def test_get_skill_metadata_known_name(self):
        self.manager.discover([_SKILLS_DIR])
        meta = self.manager.get_skill_metadata('version-control')
        assert meta is not None
        assert meta['name'] == 'version-control'
        assert len(meta['description']) > 10

    def test_get_skill_metadata_unknown_name(self):
        self.manager.discover([_SKILLS_DIR])
        meta = self.manager.get_skill_metadata('nonexistent-skill')
        assert meta is None

    def test_get_all_metadata_excludes_internal_fields(self):
        """get_all_metadata should not leak _priority or _parsed_data."""
        self.manager.discover([_SKILLS_DIR])
        all_meta = self.manager.get_all_metadata()
        for m in all_meta:
            assert '_priority' not in m
            assert '_parsed_data' not in m
            assert 'name' in m
            assert 'description' in m

    def test_get_all_metadata_returns_list(self):
        self.manager.discover([_SKILLS_DIR])
        all_meta = self.manager.get_all_metadata()
        assert isinstance(all_meta, list)
        assert len(all_meta) >= 2

    # -- Tier 2 Loading --

    def test_load_full_instructions_known_skill(self):
        self.manager.discover([_SKILLS_DIR])
        body = self.manager.load_full_instructions('version-control')
        assert body is not None
        assert len(body) > 100
        # Body should contain markdown content from the SKILL.md
        assert '##' in body or '#' in body

    def test_load_full_instructions_unknown_skill(self):
        self.manager.discover([_SKILLS_DIR])
        body = self.manager.load_full_instructions('nonexistent-skill')
        assert body is None

    # -- Resolution: load_skill argument handling --

    def _setup_manager_with_skills(self):
        """Helper to discover real skills before resolution tests."""
        self.manager.discover([_SKILLS_DIR])

    def test_resolve_list_value_returns_loaded_skills(self):
        """resolve_load_skill with a list should return instruction strings."""
        self._setup_manager_with_skills()
        result = self.manager.resolve_load_skill(
            ['version-control'],
            task_text='Fix connection issues',
        )
        assert isinstance(result, list)
        assert len(result) == 1
        assert len(result[0]) > 50

    def test_resolve_auto_mode_uses_matcher(self):
        """resolve_load_skill with 'AUTO' should use the matcher."""
        self._setup_manager_with_skills()
        result = self.manager.resolve_load_skill(
            'AUTO',
            task_text='slow API connection pooling issues',
        )
        # Should match httpx skill based on keywords
        assert isinstance(result, list)
        if len(result) > 0:
            # At least some content loaded
            for body in result:
                assert len(body) > 10

    def test_resolve_none_returns_empty_list(self):
        self._setup_manager_with_skills()
        assert self.manager.resolve_load_skill('NONE') == []

    def test_resolve_null_returns_empty_list(self):
        self._setup_manager_with_skills()
        assert self.manager.resolve_load_skill(None) == []

    def test_resolve_missing_skill_name_skips_gracefully(self):
        """Missing skill names in a list should not crash, just be skipped."""
        self._setup_manager_with_skills()
        result = self.manager.resolve_load_skill(
            ['version-control', 'nonexistent-skill'],
            task_text='test',
        )
        assert len(result) == 1  # Only the valid skill loaded

    def test_resolve_unknown_string_value_returns_empty(self):
        self._setup_manager_with_skills()
        result = self.manager.resolve_load_skill('UNKNOWN_MODE')
        assert result == []

    def test_resolve_list_multiple_skills(self):
        """Loading multiple skills by name should return all available."""
        self._setup_manager_with_skills()
        result = self.manager.resolve_load_skill(['version-control', 'systematic-debugging'],)
        assert len(result) == 2

    def test_resolve_auto_no_match_returns_empty(self):
        """AUTO mode with no relevant query should return empty."""
        self._setup_manager_with_skills()
        result = self.manager.resolve_load_skill(
            'AUTO',
            task_text='quantum physics entanglement experiments',
        )
        assert isinstance(result, list)

    def test_resolve_auto_caps_at_max_skills(self):
        """Basic AUTO mode must return at most MAX_AUTO_SKILLS_PER_CALL matched skills."""
        from agent_cascade.settings import MAX_AUTO_SKILLS_PER_CALL
        self._setup_manager_with_skills()
        # Broad query that should match multiple indexed skills.
        result = self.manager.resolve_load_skill(
            'AUTO',
            task_text='skill matching docker testing code review debugging git version control',
        )
        assert len(result) <= MAX_AUTO_SKILLS_PER_CALL

    def test_resolve_auto_threshold_excludes_below_keeps_above(self, monkeypatch):
        """(iii) AUTO: skill scoring below SKILL_MATCH_THRESHOLD is dropped; >= threshold is kept.

        BUG_0247 raised the default floor 0.15 -> 0.25. This pins the filter behavior at the
        live threshold without relying on keyword scores — the matcher is stubbed with two real,
        loadable skills straddling it, so the assertion holds regardless of env overrides.
        """
        self._setup_manager_with_skills()
        from agent_cascade.skills import manager as _skill_mgr
        thr = _skill_mgr.SKILL_MATCH_THRESHOLD
        monkeypatch.setattr(
            self.manager, 'match_skills',
            lambda q: [('systematic-debugging', thr + 0.05), ('version-control', thr - 0.05)])
        names = self.manager.resolve_load_skill_names('AUTO', task_text='anything at all')
        assert 'systematic-debugging' in names  # >= threshold -> kept
        assert 'version-control' not in names  # < threshold -> excluded

    # -- resolve_load_skill_names (shared name-computation) --

    def test_resolve_names_explicit_returns_only_loadable(self):
        """Explicit list returns only the names that are actually loadable."""
        self._setup_manager_with_skills()
        result = self.manager.resolve_load_skill_names(['version-control', 'nonexistent-skill'],)
        assert result == ['version-control']

    def test_resolve_names_auto_returns_above_threshold_and_loadable(self):
        """AUTO returns names that are above threshold AND loadable."""
        self._setup_manager_with_skills()
        bodies = self.manager.resolve_load_skill(
            'AUTO',
            task_text='slow API connection pooling issues',
        )
        names = self.manager.resolve_load_skill_names(
            'AUTO',
            task_text='slow API connection pooling issues',
        )
        # Every name must be a real registered skill, and count matches bodies.
        assert len(names) == len(bodies)
        for n in names:
            assert n in self.manager._skills_registry

    def test_resolve_names_none_and_null_return_empty(self):
        self._setup_manager_with_skills()
        assert self.manager.resolve_load_skill_names('NONE') == []
        assert self.manager.resolve_load_skill_names(None) == []

    def test_resolve_names_matches_bodies_drift_guard(self):
        """Drift guard: names must be exactly the set backing resolve_load_skill bodies.

        Regression guard against the name-computation and body-loading diverging.
        Verifies not just equal lengths but that each returned name corresponds to a
        real, loadable body (and vice versa) — i.e. the two methods share one source of truth.
        """
        self._setup_manager_with_skills()
        for value, kwargs in [
            (['version-control', 'systematic-debugging'], {}),
            ('AUTO', {
                'task_text': 'slow API connection pooling issues'
            }),
            ('NONE', {}),
            (None, {}),
            ('UNKNOWN_MODE', {}),
        ]:
            bodies = self.manager.resolve_load_skill(value, **kwargs)
            names = self.manager.resolve_load_skill_names(value, **kwargs)
            assert len(names) == len(bodies), f"drift for {value!r}: {len(names)} names vs {len(bodies)} bodies"

            # Each name must be a real registered skill with a loadable (non-empty) body.
            for n in names:
                assert n in self.manager._skills_registry, f"{n!r} not registered for {value!r}"
                assert self.manager.load_full_instructions(n), f"{n!r} has no loadable body for {value!r}"

            # Every produced body must be the body of one of the returned names (no orphans).
            expected_bodies = [self.manager.load_full_instructions(n) for n in names]
            assert sorted(map(repr, bodies)) == sorted(map(repr, expected_bodies)), \
                f"bodies do not correspond to names for {value!r}"

    # -- resolve_load_skill_pairs (name + body) --

    def test_resolve_pairs_explicit_returns_name_body_tuples(self):
        """resolve_load_skill_pairs with an explicit list returns (name, body) tuples."""
        self._setup_manager_with_skills()
        pairs = self.manager.resolve_load_skill_pairs(['version-control'])
        assert isinstance(pairs, list) and len(pairs) == 1
        name, body = pairs[0]
        assert name == 'version-control'
        assert isinstance(body, str) and len(body) > 50
        # Body must match what load_full_instructions returns for that name.
        assert body == self.manager.load_full_instructions('version-control')

    def test_resolve_pairs_skips_missing_names(self):
        """Missing skill names are dropped from the pairs (consistent with resolve_load_skill)."""
        self._setup_manager_with_skills()
        pairs = self.manager.resolve_load_skill_pairs(['version-control', 'nonexistent-skill'])
        assert [n for n, _ in pairs] == ['version-control']

    def test_resolve_pairs_auto_mode(self):
        """AUTO mode returns (name, body) pairs matching the name resolver."""
        self._setup_manager_with_skills()
        kwargs = {'task_text': 'slow API connection pooling issues'}
        pairs = self.manager.resolve_load_skill_pairs('AUTO', **kwargs)
        names = self.manager.resolve_load_skill_names('AUTO', **kwargs)
        # Names from pairs must exactly match the shared name resolver.
        assert [n for n, _ in pairs] == names
        for n, body in pairs:
            assert body == self.manager.load_full_instructions(n)

    def test_resolve_pairs_none_and_null_return_empty(self):
        self._setup_manager_with_skills()
        assert self.manager.resolve_load_skill_pairs('NONE') == []
        assert self.manager.resolve_load_skill_pairs(None) == []

    def test_resolve_pairs_matches_bodies_drift_guard(self):
        """Drift guard: pairs' names must be exactly the shared name resolver's output."""
        self._setup_manager_with_skills()
        for value, kwargs in [
            (['version-control', 'systematic-debugging'], {}),
            ('AUTO', {
                'task_text': 'slow API connection pooling issues'
            }),
            ('NONE', {}),
            (None, {}),
        ]:
            pairs = self.manager.resolve_load_skill_pairs(value, **kwargs)
            names = self.manager.resolve_load_skill_names(value, **kwargs)
            assert [n for n, _ in pairs] == names, f"drift for {value!r}"

    # -- Fix B: Multi-tier discovery with priority resolution --

    def test_discover_picks_up_workspace_tier(self, tmp_path):
        """Skills in workspace/skills/ are discovered with _PRIORITY_USER."""
        from agent_cascade.skills.manager import _PRIORITY_USER

        root = tmp_path / 'workspace' / 'skills' / 'ws-skill'
        root.mkdir(parents=True)
        (root / 'SKILL.md').write_text('---\nname: ws-skill\ndescription: test\n---\n# Body\n', encoding='utf-8')

        sm = self.manager
        sm._cache_ttl = 0.0
        sm.discover([tmp_path / 'workspace' / 'skills'])

        assert 'ws-skill' in sm._skills_registry
        assert sm._skills_registry['ws-skill']['_priority'] == _PRIORITY_USER

    def test_discover_picks_up_agent_tier(self, tmp_path):
        """Skills in agents/<name>/skills/ are discovered with _PRIORITY_AGENT."""
        from agent_cascade.skills.manager import _PRIORITY_AGENT

        root = tmp_path / 'agents' / 'coder' / 'skills' / 'agent-skill'
        root.mkdir(parents=True)
        (root / 'SKILL.md').write_text('---\nname: agent-skill\ndescription: test\n---\n# Body\n', encoding='utf-8')

        sm = self.manager
        sm._cache_ttl = 0.0
        sm.discover([tmp_path / 'agents' / 'coder' / 'skills'])

        assert 'agent-skill' in sm._skills_registry
        assert sm._skills_registry['agent-skill']['_priority'] == _PRIORITY_AGENT

    def test_priority_resolution_user_overrides_system(self, tmp_path):
        """When the same skill name exists in system and user tiers, user wins."""
        from agent_cascade.skills.manager import _PRIORITY_USER

        # System tier: .qwen/skills/dup-skill
        sys_root = tmp_path / '.qwen' / 'skills' / 'dup-skill'
        sys_root.mkdir(parents=True)
        (sys_root / 'SKILL.md').write_text(
            '---\nname: dup-skill\ndescription: system version\n---\n# System body\n',
            encoding='utf-8',
        )

        # User tier: workspace/skills/dup-skill
        user_root = tmp_path / 'workspace' / 'skills' / 'dup-skill'
        user_root.mkdir(parents=True)
        (user_root / 'SKILL.md').write_text(
            '---\nname: dup-skill\ndescription: user version\n---\n# User body\n',
            encoding='utf-8',
        )

        sm = self.manager
        sm._cache_ttl = 0.0
        sm.discover([tmp_path / '.qwen' / 'skills', tmp_path / 'workspace' / 'skills'])

        assert 'dup-skill' in sm._skills_registry
        assert sm._skills_registry['dup-skill']['_priority'] == _PRIORITY_USER
        # User version should be the one registered (higher priority wins).
        assert 'user version' in sm._skills_registry['dup-skill']['description']

    def test_priority_resolution_agent_overrides_system(self, tmp_path):
        """Agent-tier skill should override system-tier duplicate."""
        from agent_cascade.skills.manager import _PRIORITY_AGENT

        # System tier: .qwen/skills/dup-skill
        sys_root = tmp_path / '.qwen' / 'skills' / 'dup-skill'
        sys_root.mkdir(parents=True)
        (sys_root / 'SKILL.md').write_text(
            '---\nname: dup-skill\ndescription: system version\n---\n# System body\n',
            encoding='utf-8',
        )

        # Agent tier: agents/coder/skills/dup-skill
        agent_root = tmp_path / 'agents' / 'coder' / 'skills' / 'dup-skill'
        agent_root.mkdir(parents=True)
        (agent_root / 'SKILL.md').write_text(
            '---\nname: dup-skill\ndescription: agent version\n---\n# Agent body\n',
            encoding='utf-8',
        )

        sm = self.manager
        sm._cache_ttl = 0.0
        sm.discover([tmp_path / '.qwen' / 'skills', tmp_path / 'agents' / 'coder' / 'skills'])

        assert 'dup-skill' in sm._skills_registry
        assert sm._skills_registry['dup-skill']['_priority'] == _PRIORITY_AGENT
        # Agent version should be the one registered (higher priority than system).
        assert 'agent version' in sm._skills_registry['dup-skill']['description']

    def test_ensure_discovered_covers_all_tiers(self, tmp_path):
        """Hot-reload via _ensure_discovered() works for non-system tiers."""
        user_root = tmp_path / 'workspace' / 'skills' / 'ws-skill'
        user_root.mkdir(parents=True)
        skill_file = user_root / 'SKILL.md'
        skill_file.write_text('---\nname: ws-skill\ndescription: test\n---\n# Body v1\n', encoding='utf-8')

        sm = self.manager
        sm._cache_ttl = 0.0
        sm.discover([tmp_path / 'workspace' / 'skills'])
        body1 = sm.load_full_instructions('ws-skill')
        assert 'Body v1' in body1

        # Edit the user-tier skill in place.
        time.sleep(0.02)
        skill_file.write_text(
            '---\nname: ws-skill\ndescription: test\n---\n# Body v2 (edited)\n',
            encoding='utf-8',
        )

        sm._ensure_discovered()
        body2 = sm.load_full_instructions('ws-skill')
        assert 'Body v2' in body2, ('Hot-reload via _ensure_discovered must pick up edits in non-system tiers.')


# ===========================================================================
# 4. Integration Tests — DNA schema and settings wiring
# ===========================================================================


class TestIntegration:
    """Verify skills system is wired into dna.py TOOL_METADATA and settings."""

    def test_scan_skills_in_tool_metadata(self):
        from agent_cascade.prompts.dna import TOOL_METADATA
        assert 'scan_skills' in TOOL_METADATA, ('scan_skills tool schema missing from TOOL_METADATA')
        meta = TOOL_METADATA['scan_skills']
        assert 'description' in meta
        assert 'parameters' in meta
        assert 'query' in meta['parameters']

    def test_load_skill_in_call_agent_metadata(self):
        """Verify load_skill parameter is defined for call_agent tool."""
        from agent_cascade.prompts.dna import TOOL_METADATA
        assert 'call_agent' in TOOL_METADATA, ('call_agent missing from TOOL_METADATA')
        params = TOOL_METADATA['call_agent']['parameters']
        assert 'load_skill' in params, ('load_skill parameter missing from call_agent TOOL_METADATA')

    def test_default_load_skill_mode_exists(self):
        """Verify DEFAULT_LOAD_SKILL_MODE setting exists and has a valid value."""
        from agent_cascade.settings import DEFAULT_LOAD_SKILL_MODE
        assert isinstance(DEFAULT_LOAD_SKILL_MODE, str)
        # Should be either AUTO or NONE (or empty string for env override)
        upper = DEFAULT_LOAD_SKILL_MODE.upper()
        assert upper in ('AUTO', 'NONE'), (f"DEFAULT_LOAD_SKILL_MODE has unexpected value: {DEFAULT_LOAD_SKILL_MODE}")

    def test_scan_skills_description_mentions_load_skill(self):
        """scan_skills description should mention load_skill for discoverability."""
        from agent_cascade.prompts.dna import TOOL_METADATA
        desc = TOOL_METADATA['scan_skills']['description'].lower()
        assert 'load_skill' in desc or 'load skill' in desc

    def test_available_tools_includes_scan_skills(self):
        """scan_skills should be listed in AVAILABLE_TOOLS."""
        from agent_cascade.prompts.dna import AVAILABLE_TOOLS
        assert 'scan_skills' in AVAILABLE_TOOLS


# ===========================================================================
# 5. Edge Cases and Cross-Module Tests
# ===========================================================================


class TestEdgeCases:
    """Cross-cutting edge cases for the skills system."""

    def test_parse_frontmatter_with_unicode(self):
        content = '---\nname: café-skill\ndescription: Réglage des problèmes\n---\nCorps'
        fm, body = parse_frontmatter(content)
        assert fm['name'] == 'café-skill'
        assert 'Réglage' in fm['description']

    def test_matcher_with_special_characters_in_query(self):
        """Matcher should handle queries with punctuation and special chars."""
        m = SkillMatcher()
        m.build_index([
            {
                'name': 'httpx-connection-pooling',
                'description': 'Fix connection issues'
            },
        ])
        results = m.match('What about slow API calls??? (very slow!)')
        assert isinstance(results, list)

    def test_manager_resolve_with_empty_list(self):
        """Empty list should return empty result."""
        mgr = SkillManager()
        assert mgr.resolve_load_skill([]) == []

    def test_parse_frontmatter_preserves_body_order(self):
        """Body text order should be preserved after frontmatter removal."""
        content = ('---\nname: test\n---\n\n'
                   '## Section 1\nFirst paragraph.\n\n'
                   '## Section 2\nSecond paragraph.')
        fm, body = parse_frontmatter(content)
        assert body.index('Section 1') < body.index('Section 2')

    def test_matcher_rebuild_index_clears_old(self):
        """Rebuilding the index should clear previous entries."""
        m = SkillMatcher()
        m.build_index([{'name': 'old-skill', 'description': 'Old description'}])
        assert 'old' in m._field_index

        m.build_index([{'name': 'new-skill', 'description': 'New stuff here'}])
        # Old skill should be gone from every keyword's field map if it doesn't appear in new data
        for kw, names in m._field_index.items():
            assert 'old-skill' not in names


# ===========================================================================
# 9. Skills Block Formatting — named skills in system prompt injection
# ===========================================================================


class TestSkillsBlockFormatting:
    """_build_skills_block / _inject_skills_to_system_message label skills by name."""

    def test_build_block_named_tuples_use_real_name(self):
        from agent_cascade.engine.helpers import _build_skills_block
        block = _build_skills_block([('docker-best-practices', 'DOCKER BODY')])
        assert '### Skill docker-best-practices' in block
        assert 'DOCKER BODY' in block
        # Must NOT fall back to a positional index label.
        assert '### Skill 1' not in block

    def test_build_block_multiple_named(self):
        from agent_cascade.engine.helpers import _build_skills_block
        block = _build_skills_block([
            ('skill-a', 'BODY A'),
            ('skill-b', 'BODY B'),
        ])
        assert '### Skill skill-a' in block
        assert '### Skill skill-b' in block
        assert '### Skill 1' not in block and '### Skill 2' not in block

    def test_build_block_plain_strings_backward_compat(self):
        """Plain strings (no name) still render with the old positional label."""
        from agent_cascade.engine.helpers import _build_skills_block
        block = _build_skills_block(['BODY ONE', 'BODY TWO'])
        assert '### Skill 1' in block
        assert '### Skill 2' in block

    def test_build_block_mixed_tuple_and_string(self):
        from agent_cascade.engine.helpers import _build_skills_block
        block = _build_skills_block([('named-skill', 'NAMED'), 'PLAIN BODY'])
        assert '### Skill named-skill' in block
        assert '### Skill 2' in block  # plain string gets positional label

    def test_build_block_empty_returns_empty(self):
        from agent_cascade.engine.helpers import _build_skills_block
        assert _build_skills_block([]) == ''

    def test_inject_named_skills_into_system_message(self):
        """End-to-end: named skills produce '### Skill <name>' in the system message."""
        from agent_cascade.engine.helpers import _inject_skills_to_system_message
        from agent_cascade.llm.schema import SYSTEM, Message

        sys_msg = Message(role=SYSTEM, content='You are a helpful agent.')
        injected = _inject_skills_to_system_message(
            pool=None,
            instance_or_sysmsg=sys_msg,
            skills_to_inject=[('docker-best-practices', 'DOCKER INSTRUCTIONS')],
        )
        assert injected is True
        assert '## Active Skills' in sys_msg.content
        assert '### Skill docker-best-practices' in sys_msg.content
        assert 'DOCKER INSTRUCTIONS' in sys_msg.content
        assert '### Skill 1' not in sys_msg.content

    def test_inject_plain_string_backward_compat(self):
        from agent_cascade.engine.helpers import _inject_skills_to_system_message
        from agent_cascade.llm.schema import SYSTEM, Message

        sys_msg = Message(role=SYSTEM, content='You are a helpful agent.')
        injected = _inject_skills_to_system_message(
            pool=None,
            instance_or_sysmsg=sys_msg,
            skills_to_inject=['PLAIN BODY'],
        )
        assert injected is True
        assert '### Skill 1' in sys_msg.content


class TestActiveSkillsBlockCap:
    """BUG_0247: bound the static `## Active Skills` block at assembly time.

    The block is built once at spawn and never rebuilt (helpers.py idempotency guard), so a
    count ceiling (MAX_ACTIVE_SKILLS_PER_SESSION) prunes it at assembly; self-augmentation is
    always emitted first so it survives truncation. The knob is env-reversible (0 = off).
    """

    def _explicit_list(self, n, body_len=2200):
        # Realistic assembly order: explicit skills first, self-augmentation appended LAST.
        skills = [('explicit-%d' % i, 'x' * body_len) for i in range(n)]
        skills.append(('self-augmentation', 'y' * 300))
        return skills

    def test_new_knob_defaults(self):
        from agent_cascade.settings import (MAX_ACTIVE_SKILLS_PER_SESSION, SKILL_MATCH_THRESHOLD)
        assert MAX_ACTIVE_SKILLS_PER_SESSION == 8
        assert abs(SKILL_MATCH_THRESHOLD - 0.25) < 1e-9  # BUG_0247: 0.15 -> 0.25

    def test_order_self_augmentation_first(self):
        from agent_cascade.engine.helpers import _order_self_augmentation_first
        skills = [('a', 'A'), ('self-augmentation', 'S'), ('b', 'B')]
        assert [x[0] for x in _order_self_augmentation_first(skills)] == ['self-augmentation', 'a', 'b']
        plain = [('a', 'A'), ('b', 'B')]
        assert _order_self_augmentation_first(plain) is plain  # no-op returns the same object
        mixed = [('self-augmentation', 'S'), 'PLAIN']
        assert _order_self_augmentation_first(mixed)[1] == 'PLAIN'  # plain string untouched

    def test_explicit_list_capped_by_count(self):
        """(i) 10 explicit skills -> <= count cap entries, self-aug present."""
        from agent_cascade.engine.helpers import _inject_skills_to_system_message
        from agent_cascade.llm.schema import SYSTEM, Message
        from agent_cascade.settings import MAX_ACTIVE_SKILLS_PER_SESSION
        sys_msg = Message(role=SYSTEM, content='base')
        _inject_skills_to_system_message(None, sys_msg, self._explicit_list(10))
        block = sys_msg.content[sys_msg.content.index('## Active Skills'):]
        assert block.count('### Skill') <= MAX_ACTIVE_SKILLS_PER_SESSION
        assert '### Skill self-augmentation' in block

    def test_count_cap_disabled_by_zero(self, monkeypatch):
        """The count knob is env-reversible: 0 disables the cap entirely."""
        import agent_cascade.settings as settings
        from agent_cascade.engine.helpers import _inject_skills_to_system_message
        from agent_cascade.llm.schema import SYSTEM, Message
        monkeypatch.setattr(settings, 'MAX_ACTIVE_SKILLS_PER_SESSION', 0)
        sys_msg = Message(role=SYSTEM, content='base')
        _inject_skills_to_system_message(None, sys_msg, self._explicit_list(10))
        assert sys_msg.content.count('### Skill') == 11  # 10 explicit + self-augmentation, uncapped

    def test_count_cap_is_only_bound_for_small_skills(self):
        """The count cap is the sole bound: skills small enough to fit under any reasonable size
        limit must STILL be count-capped. This is the explicit/advisor long-tail scenario the count
        cap exists for."""
        import agent_cascade.settings as settings
        from agent_cascade.engine.helpers import _inject_skills_to_system_message
        from agent_cascade.llm.schema import SYSTEM, Message
        # Small bodies: nothing but the count cap can bind here.
        sys_msg = Message(role=SYSTEM, content='base')
        _inject_skills_to_system_message(None, sys_msg, self._explicit_list(10, body_len=100))
        block = sys_msg.content[sys_msg.content.index('## Active Skills'):]
        assert block.count('### Skill') == settings.MAX_ACTIVE_SKILLS_PER_SESSION  # count is the only bound
        assert '### Skill self-augmentation' in block  # front survives the count cut


# ===========================================================================
# Async test helper: run async tests with asyncio
# ===========================================================================


def _run_async(coro):
    """Run an async coroutine synchronously."""
    return asyncio.get_event_loop().run_until_complete(coro)


# ===========================================================================
# 6. scan_skills display — rating column + no-query ordering
# ===========================================================================


class TestScanSkillsRatingDisplay:
    """scan_skills shows quality ratings; no-query mode sorts by rating desc (unrated last)."""

    @pytest.fixture(autouse=True)
    def _tool(self, tmp_path):
        from unittest.mock import MagicMock

        from agent_cascade.tools.custom.scan_skills import ScanSkills

        manager = SkillManager()
        manager._metrics_file = tmp_path / 'skills-metrics.json'  # isolate metrics writes
        # Seed a deterministic registry (bypasses disk discovery).
        for name in ('alpha', 'bravo', 'charlie'):
            manager._skills_registry[name] = {
                'name': name,
                'description': f'desc {name}',
                'source': 'system',
                'version': '1.0.2',
            }
        pool = MagicMock()
        pool.skill_manager = manager
        self.manager = manager
        self.tool = ScanSkills(agent_pool=pool)

    def test_no_query_orders_by_rating_desc_unrated_last_name_tiebreak(self):
        # alpha 8.0, bravo 6.5 (tie with charlie), charlie 6.5 → order: alpha, bravo, charlie, delta(unrated)
        self.manager.record_rating('alpha', 8.0)
        self.manager.record_rating('bravo', 6.5)
        self.manager.record_rating('charlie', 6.5)
        # delta stays unrated
        self.manager._skills_registry['delta'] = {
            'name': 'delta',
            'description': 'desc delta',
            'source': 'system',
            'version': '1.0.2',
        }

        out = self.tool.call({'query': ''})
        lines = [l for l in out.splitlines() if l.startswith('- **')]
        names = [l.split('**')[1] for l in lines]
        assert names == ['alpha', 'bravo', 'charlie', 'delta']

        # Rating column present: rated shows avg, unrated shows n/a.
        # Chars field is also displayed (e.g. "~0.0k chars" for empty-body test skills).
        alpha_line = next(l for l in lines if '**alpha**' in l)
        assert 'rating: 8.0' in alpha_line
        delta_line = next(l for l in lines if '**delta**' in l)
        assert 'rating: n/a' in delta_line

    def test_query_mode_appends_rating_without_reordering(self):
        """Query mode keeps matcher ordering; rating is appended to each line."""
        self.manager.record_rating('alpha', 9.0)
        # Force a deterministic matcher order (charlie first, alpha second).
        self.manager.match_skills = lambda q, include_inactive=False: [('charlie', 0.9), ('alpha', 0.5)]

        out = self.tool.call({'query': 'some query'})
        lines = [l for l in out.splitlines() if l.startswith('- **')]
        names = [l.split('**')[1] for l in lines]
        # Order follows the matcher, NOT the rating (charlie unrated comes first).
        assert names == ['charlie', 'alpha']

        alpha_line = next(l for l in lines if '**alpha**' in l)
        assert 'score: 0.50' in alpha_line
        assert 'rating: 9.0' in alpha_line
        charlie_line = next(l for l in lines if '**charlie**' in l)
        assert 'rating: n/a' in charlie_line


def _write_named_skill(root: Path, name: str, desc: str, trigger: str) -> None:
    """Write a SKILL.md with a distinctive trigger token (for match tests)."""
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: {desc}\nversion: "1.0.0"\n'
        f'triggers:\n  - {trigger}\n---\n# Body\n',
        encoding='utf-8')


class TestScanSkillsInactiveMatch:
    """Fix: an INACTIVE skill that exactly matches a query must appear in scan_skills
    match output (marked '(inactive)') while advisor / AUTO-mode still exclude it."""

    @pytest.fixture(autouse=True)
    def _mgr(self, hermetic_skill_manager, tmp_path):
        from unittest.mock import MagicMock
        from agent_cascade.tools.custom.scan_skills import ScanSkills

        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        # G+C3 min-2 gate: the query must share ≥2 distinct tokens with each skill.
        # Use 'zebra quantum' (2 tokens) as both description and trigger so a
        # 'zebra quantum' query matches on name-field + desc-field + trig-field.
        _write_named_skill(root, 'active-zebra',   'zebra quantum fixture', 'zebra quantum')
        _write_named_skill(root, 'inactive-zebra', 'zebra quantum fixture', 'zebra quantum')
        m._cache_ttl = 0.0
        m.discover([root])
        ok, _ = m.disable_skill('inactive-zebra')
        assert ok
        # Re-scan so discover() drops the disabled skill from the registry (it stays
        # servable on disk, so get_all_metadata(False) re-surfaces it).
        m._cache_ttl = 0.0
        m.discover([root])
        assert 'inactive-zebra' not in m.get_skill_names()
        assert 'active-zebra' in m.get_skill_names()

        pool = MagicMock()
        pool.skill_manager = m
        self.m = m
        self.tool = ScanSkills(agent_pool=pool)
        yield

    def test_inactive_match_appears_and_is_marked(self):
        out = self.tool.call({'query': 'zebra quantum'})
        lines = out.splitlines()
        names = [l.split('**')[1] for l in lines if l.startswith('- **')]
        assert 'active-zebra' in names
        assert 'inactive-zebra' in names
        inactive_line = next(l for l in lines if '**inactive-zebra**' in l)
        active_line = next(l for l in lines if '**active-zebra**' in l)
        assert '(inactive)' in inactive_line
        assert '(inactive)' not in active_line

    def test_active_only_flag_excludes_inactive(self):
        out = self.tool.call({'query': 'zebra quantum', 'active': True})
        names = [l.split('**')[1] for l in out.splitlines() if l.startswith('- **')]
        assert 'active-zebra' in names
        assert 'inactive-zebra' not in names

    def test_match_skills_default_stays_active_only(self):
        names = [n for n, _ in self.m.match_skills('zebra quantum')]
        assert 'active-zebra' in names
        assert 'inactive-zebra' not in names

    def test_match_skills_include_inactive_adds_retired(self):
        names = [n for n, _ in self.m.match_skills('zebra quantum', include_inactive=True)]
        assert 'active-zebra' in names
        assert 'inactive-zebra' in names

    def test_auto_mode_load_skill_excludes_inactive(self):
        names = self.m.resolve_load_skill_names('AUTO', task_text='zebra quantum', context_text='')
        assert 'active-zebra' in names
        assert 'inactive-zebra' not in names

    def test_advisor_prompt_excludes_operator_disabled(self):
        """BUG_0408 (operator-intent guard): an operator/manual-disabled (REASON_MANUAL)
        inactive skill stays hidden from the advisor even though the candidate surface is
        widened. The fixture disabled inactive-zebra via disable_skill() -> _apply_status_flip
        -> inactive_reason=REASON_MANUAL, i.e. a human 'turn off' the advisor must honor."""
        from agent_cascade.skills.advisor import build_skill_advisor_prompt
        prompt = build_skill_advisor_prompt(self.m, 'zebra quantum', '', 'coder', 'test')
        assert 'active-zebra' in prompt
        assert 'inactive-zebra' not in prompt  # operator-disabled: never auto-revived

    def test_advisor_prompt_includes_cache_evicted(self):
        """BUG_0408 (the actual bug): a servable skill that was CACHE-EVICTED
        (inactive_reason=REASON_CACHE, BUG_0404) — not turned off by an operator — must be
        offered to the advisor. Pre-fix the advisor was registry-only and could not see it.

        Re-stamps the fixture's inactive-zebra from REASON_MANUAL to REASON_CACHE; it stays
        in _disabled_names and servable on disk (so get_all_metadata(False) re-surfaces it),
        which is exactly the cache_evict_tick commit state."""
        from agent_cascade.skills.advisor import build_skill_advisor_prompt
        from agent_cascade.skills.manager import REASON_CACHE
        m = self.m
        with m._metrics_lock:
            for k, v in list(m._metrics.items()):
                if isinstance(v, dict) and str(k).lower() == 'inactive-zebra':
                    v['inactive_reason'] = REASON_CACHE
        # Sanity: it really is inactive/registry-absent but servable (else the test is vacuous).
        assert 'inactive-zebra' not in m.get_skill_names()
        assert 'inactive-zebra' in m.get_advisor_candidate_names()
        prompt = build_skill_advisor_prompt(m, 'zebra quantum', '', 'coder', 'test')
        assert 'active-zebra' in prompt
        assert 'inactive-zebra' in prompt


    def test_settings_disabled_marker_agrees_with_filter(self):
        """A skill disabled via _disabled_names WITHOUT a metrics status=inactive entry
        (mimics a SKILLS_DISABLED-style disable) must be marked '(inactive)' by the SAME
        source the match filter uses — is_skill_disabled()/_disabled_names, NOT the
        metrics-based get_inactive_names().

        Pre-fix this diverged: such a skill was filtered out of default matches yet left
        unmarked (get_inactive_names() saw no metrics entry). The assertions below only
        hold when the marker reads _disabled_names.
        """
        m = self.m
        # A servable, registry-present skill with NO metrics status=inactive entry:
        assert 'active-zebra' in m.get_skill_names()
        assert 'active-zebra' not in m.get_inactive_names()  # no metrics-based inactive entry

        # Mimic a SKILLS_DISABLED-style disable: add to _disabled_names only.
        m._disabled_names.add('active-zebra')
        assert m.is_skill_disabled('active-zebra')            # marker source sees it
        assert 'active-zebra' not in m.get_inactive_names()   # metrics source still does NOT

        # (1) No-query listing marks it '(inactive)' via is_skill_disabled.
        noq = self.tool.call({'query': ''})
        noq_line = next(l for l in noq.splitlines() if '**active-zebra**' in l)
        assert '(inactive)' in noq_line

        # (2) "No skills matched" fallback points at the no-query listing instead of
        # dumping the full catalog (todo 123): the marker agreement is covered by (1).
        fb = self.tool.call({'query': 'zzznomatch'})
        assert fb.startswith('No skills matched')
        assert 'empty query' in fb

        # (3) Filter: default match_skills excludes it; include_inactive=True includes it.
        default_names = [n for n, _ in m.match_skills('zebra quantum')]
        full_names = [n for n, _ in m.match_skills('zebra quantum', include_inactive=True)]
        assert 'active-zebra' not in default_names
        assert 'active-zebra' in full_names


# ===========================================================================
# Skill Invalidation — Phase 1 (manual toggle + schema 1.3 + migration + Q7 guard)
# ===========================================================================


def _invalidation_manager(hermetic_skill_manager, tmp_path, skill_names=('inv-a', 'inv-b')):
    """Fresh SkillManager (shared hermetic factory) + a hermetic one-level skills tree."""
    m = hermetic_skill_manager
    root = tmp_path / 'skills'
    for name in skill_names:
        _write_skill_file(root, name)
    # discover() is the canonical way to set _skill_paths (prune/servable scans read it);
    # also force a real scan so the cache signature matches the current tree.
    m._cache_ttl = 0.0
    m.discover([root])
    return m


class TestSkillInvalidationToggle:
    """disable_skill/enable_skill: status flips, persistence, cache invalidation."""

    @pytest.fixture(autouse=True)
    def _toggle_manager(self, hermetic_skill_manager, tmp_path):
        self.manager = _invalidation_manager(hermetic_skill_manager, tmp_path)
        yield

    def test_disable_skill_flips_status_and_disables(self):
        m = self.manager
        ok, msg = m.disable_skill('inv-a')
        assert ok, msg
        with m._metrics_lock:
            assert m._metrics['inv-a']['status'] == 'inactive'
        assert 'inv-a' in m._disabled_names
        # Persisted on disk at schema 1.3 with the status field.
        store = _read_store(m._metrics_file)
        assert store['schema_version'] == '1.3'
        assert store['skills']['inv-a']['status'] == 'inactive'

    def test_enable_skill_reverses(self):
        m = self.manager
        ok, _ = m.disable_skill('inv-a')
        assert ok
        ok, msg = m.enable_skill('inv-a')
        assert ok, msg
        with m._metrics_lock:
            assert m._metrics['inv-a']['status'] == 'active'
        assert 'inv-a' not in m._disabled_names
        store = _read_store(m._metrics_file)
        assert store['skills']['inv-a']['status'] == 'active'

    def test_toggle_invalidates_cache_immediately(self, tmp_path):
        """Regression: a toggle must force the very next discover() to re-scan (E1).

        Without invalidate_cache(), discover() short-circuits on TTL+signature and the
        toggled skill stays in (or out of) the registry until the TTL expires.
        """
        m = self.manager
        root = Path(m._skill_paths[0])
        m._cache_ttl = 0.0  # force the TTL branch to age out immediately (no sleeping)

        m.discover([root])
        assert 'inv-a' in m._skills_registry
        assert m._cache_signature is not None  # cache primed by the real scan

        ok, _ = m.disable_skill('inv-a')
        assert ok
        # Cache must be invalidated so the next scan re-reads from disk.
        assert m._cache_signature is None
        assert m._cache_timestamp == 0.0

        m.discover([root])
        assert 'inv-a' not in m._skills_registry, ('disabled skill must be absent after the '
                                                   'immediate post-toggle re-scan')
        assert 'inv-b' in m._skills_registry

        ok, _ = m.enable_skill('inv-a')
        assert ok
        m.discover([root])
        assert 'inv-a' in m._skills_registry, ('re-enabled skill must be back after the '
                                               'immediate post-toggle re-scan')

    def test_disable_unknown_name_returns_error(self):
        m = self.manager
        before_metrics = _copy.deepcopy(m._metrics)
        ok, msg = m.disable_skill('nope-does-not-exist')
        assert not ok
        assert 'not found' in msg
        assert 'nope-does-not-exist' not in m._disabled_names
        assert m._metrics == before_metrics

    def test_get_inactive_names_and_list_skills_with_status(self):
        m = self.manager
        assert m.get_inactive_names() == set()
        m.disable_skill('inv-a')
        assert m.get_inactive_names() == {'inv-a'}

        listing = {s['name']: s for s in m.list_skills_with_status()}
        assert listing['inv-a']['status'] == 'inactive'
        assert listing['inv-a']['active'] is False
        assert listing['inv-b']['status'] == 'active'
        assert listing['inv-b']['active'] is True
        assert listing['inv-a']['total_loads'] == 0
        assert listing['inv-a']['rating_avg'] is None


class TestSkillInvalidationMigration:
    """One-time schema 1.2 → 1.3 migration (orphan guard + servable-set logic)."""

    @pytest.fixture(autouse=True)
    def _mig_manager(self, tmp_path):
        self.tmp = tmp_path
        self.root = tmp_path / 'skills'
        self.metrics_file = tmp_path / 'skills-metrics.json'
        yield

    def _make_manager(self):
        m = SkillManager()
        m._metrics_file = self.metrics_file
        with m._metrics_lock:
            m._metrics = {}
        # Load the seeded legacy store (fresh manager → __init__'s _load_metrics read
        # whatever was on disk at construction; re-point + reload to be explicit).
        m._load_metrics()
        m._cache_ttl = 0.0
        return m

    def test_migration_defaults_present_skills_active(self):
        _write_skill_file(self.root, 'mig-active')
        time.sleep(0.02)  # ensure a distinct mtime is observable
        _seed_v12_store(self.metrics_file, {
            'mig-active': {'total_loads': 3, 'by_version': {'1.0.0': 3}},
        })
        m = self._make_manager()
        m.discover([self.root])
        m._migrate_metrics_to_v13()

        with m._metrics_lock:
            entry = m._metrics['mig-active']
        assert entry['status'] == 'active'
        # last_used seeded from the SKILL.md mtime (D-B).
        expected_seed = _iso_utc((self.root / 'mig-active' / 'SKILL.md').stat().st_mtime)
        assert entry['last_used'] == expected_seed
        store = _read_store(self.metrics_file)
        assert store['schema_version'] == '1.3'
        assert store['skills']['mig-active']['status'] == 'active'

    def test_migration_marks_inactive_location_skills(self):
        """D-A: file only under <root>/INACTIVE/<name>/ → inactive; standard location → active."""
        _write_skill_file(self.root, 'mig-servable')
        _write_skill_file(self.root, 'mig-retired', subdir='INACTIVE')
        # NOTE: the frontmatter name must match the directory name — prune_stale_metrics'
        # live set contains BOTH the frontmatter name and the dir name (rglob walk), so a
        # mismatched frontmatter name would keep the entry alive as an "orphan" of its own.
        _seed_v12_store(self.metrics_file, {
            'mig-servable': {'total_loads': 1, 'by_version': {}},
            'mig-retired': {'total_loads': 7, 'by_version': {}},
        })
        m = self._make_manager()
        m.discover([self.root])
        m._migrate_metrics_to_v13()

        with m._metrics_lock:
            assert m._metrics['mig-servable']['status'] == 'active'
            assert m._metrics['mig-retired']['status'] == 'inactive'
        # The retired skill's name also joins _disabled_names (it must not be served).
        assert 'mig-retired' in m._disabled_names

    def test_migration_creates_record_for_disk_skill_without_entry(self):
        _write_skill_file(self.root, 'mig-fresh')
        _seed_v12_store(self.metrics_file, {})  # empty legacy store
        m = self._make_manager()
        m.discover([self.root])
        m._migrate_metrics_to_v13()

        with m._metrics_lock:
            entry = m._metrics['mig-fresh']
            gt = m._global_activity_turns
        assert entry == {
            'total_loads': 0,
            'by_version': {},
            'status': 'active',
            'last_used': _iso_utc((self.root / 'mig-fresh' / 'SKILL.md').stat().st_mtime),
            # D-SEED: freshly-created records get a fresh activity window (counter here is 0).
            'last_activity_turn': gt,
        }

    def test_migration_orphan_guard(self):
        """A metrics entry whose file was deleted out-of-band is pruned, never resurrected."""
        skill_file = _write_skill_file(self.root, 'mig-orphan')
        _seed_v12_store(self.metrics_file, {
            'mig-orphan': {'total_loads': 5, 'by_version': {}},
        })
        # Delete the backing file out-of-band (simulates manual removal).
        skill_file.unlink()

        m = self._make_manager()
        m.discover([self.root])
        m._migrate_metrics_to_v13()

        with m._metrics_lock:
            assert 'mig-orphan' not in m._metrics, ('orphaned entry must be pruned by the '
                                                    'migration pre-pass, never resurrected as active')
        store = _read_store(self.metrics_file)
        assert 'mig-orphan' not in store['skills']

    def test_migration_idempotent(self):
        _write_skill_file(self.root, 'mig-idem-a')
        _write_skill_file(self.root, 'mig-idem-b', subdir='INACTIVE')
        _seed_v12_store(self.metrics_file, {
            'mig-idem-a': {'total_loads': 2, 'by_version': {}},
            'mig-idem-b': {'total_loads': 1, 'by_version': {}},
        })
        m = self._make_manager()
        m.discover([self.root])
        m._migrate_metrics_to_v13()
        with m._metrics_lock:
            first_run = _copy.deepcopy(m._metrics)

        # Second run (fresh manager, same on-disk store) must change nothing.
        m2 = self._make_manager()
        m2.discover([self.root])
        m2._migrate_metrics_to_v13()
        with m2._metrics_lock:
            second_run = _copy.deepcopy(m2._metrics)

        assert first_run == second_run, 'migration must be idempotent (fill-if-missing only)'


class TestSkillInvalidationQ7Guard:
    """Candidate promotion guard: an inactive incumbent holds its candidate pending."""

    @pytest.fixture(autouse=True)
    def _q7_manager(self, hermetic_skill_manager):
        # Shared hermetic factory: redirects all four roots (incl. the candidate-flow roots
        # this guard exercises) and resets __init__-loaded state. Behavior identical to the old
        # inline body; see plans/test_isolation_AUDIT_PLAN.md §3.1.
        self.manager = hermetic_skill_manager
        yield

    def _write_incumbent(self, name: str, version: str = '1.0.0'):
        """Write a production SKILL.md to the manager's production root and register it."""
        _, prod_root = self.manager._candidate_dirs()
        d = prod_root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / 'SKILL.md').write_text(
            f'---\nname: {name}\ndescription: Incumbent skill for Q7 guard test\n'
            f'version: "{version}"\ntriggers:\n  - candidate\n  - test\n---\n\nINCUMBENT_BODY\n',
            encoding='utf-8')
        from agent_cascade.skills.manager import _PRIORITY_SYSTEM
        from agent_cascade.skills.parser import parse_skill_file
        parsed = parse_skill_file(d / 'SKILL.md')
        self.manager._skills_registry[name] = {
            'name': name,
            'description': parsed.get('frontmatter', {}).get('description', ''),
            'source': 'system',
            'triggers': parsed.get('frontmatter', {}).get('triggers', []),
            'version': version,
            'file_path': str(d / 'SKILL.md'),
            '_priority': _PRIORITY_SYSTEM,
            '_parsed_data': parsed,
        }

    def test_candidate_held_when_incumbent_inactive(self):
        m = self.manager
        name = f'q7-guard-skill-{os.getpid()}'
        self._write_incumbent(name, '1.0.0')

        # Upgrade proposal → live-serving candidate (distinct version 2.0.0).
        # Body must clear MIN_SKILL_BODY_LENGTH (validator.py) — keep it comfortably long.
        content = ('---\nname: %s\n'
                   'description: Better candidate version for the Q7 guard test\n'
                   'version: "2.0.0"\ntriggers:\n  - candidate\n  - test\n---\n\n'
                   '## Instructions\n'
                   'Candidate body with enough characters to pass validation. This paragraph '
                   'exists purely so the body length clears the validator minimum; the actual '
                   'behavior under test is the Q7 hold-when-inactive promotion guard.\n') % name
        success, errors = m.register_skill_from_content(content, task_text='candidate test upgrade')
        assert success, f'candidate registration failed: {errors}'

        # Rated candidate that would normally promote over the unrated incumbent.
        for r in (9.0, 9.0, 9.0, 9.0, 10.0):
            m.record_rating(name, r)

        # Disable the incumbent → the gate must HOLD the candidate (no promote/discard).
        ok, _ = m.disable_skill(name)
        assert ok
        m.evaluate_candidates()

        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE
        reg = m._skills_registry.get(name)
        assert reg is not None and reg['_priority'] == _PRIORITY_CANDIDATE, (
            'candidate must stay pending while the incumbent is inactive')
        assert (m._candidates_dir / name / 'SKILL.md').exists(), (
            'candidate file must remain on disk while held')

        # Re-activate → the gate now promotes.
        ok, _ = m.enable_skill(name)
        assert ok
        m.evaluate_candidates()

        from agent_cascade.skills.manager import _PRIORITY_SYSTEM
        reg = m._skills_registry.get(name)
        assert reg is not None and reg['_priority'] == _PRIORITY_SYSTEM, (
            'candidate must promote after the incumbent is re-activated')
        assert reg['version'] == '2.0.0'
        assert not (m._candidates_dir / name).exists(), 'candidate dir must be deleted on promote'


class TestSkillInvalidationScanMarker:
    """scan_skills no-query listing marks status=inactive skills with " (inactive)"."""

    @pytest.fixture(autouse=True)
    def _marker_tool(self, tmp_path):
        from unittest.mock import MagicMock

        from agent_cascade.tools.custom.scan_skills import ScanSkills

        manager = SkillManager()
        manager._metrics_file = tmp_path / 'skills-metrics.json'
        with manager._metrics_lock:
            manager._metrics = {}
        # Deterministic registry (bypasses disk discovery) + one inactive skill.
        for name in ('alpha', 'bravo'):
            manager._skills_registry[name] = {
                'name': name,
                'description': f'desc {name}',
                'source': 'system',
                'version': '1.0.2',
            }
        # bravo is disabled (in _disabled_names) and status=inactive in metrics. In production a
        # disabled skill is ABSENT from the registry (discover() drops it), so get_all_metadata's
        # active=True branch would exclude it. This fixture deliberately keeps bravo IN the registry
        # (it bypasses discover()), which only exercises the "default listing marks inactive" path —
        # see test_active_only_hides_inactive_skills for why that is a fixture artifact, not prod.
        manager._metrics['bravo'] = {'total_loads': 0, 'by_version': {}, 'status': 'inactive'}
        manager._disabled_names.add('bravo')
        pool = MagicMock()
        pool.skill_manager = manager
        self.manager = manager
        self.tool = ScanSkills(agent_pool=pool)

    def test_no_query_marks_inactive_skills(self):
        """Default listing includes disabled/inactive skills, marked with " (inactive)".

        The default (no `active` param) now surfaces the disabled skill from the registry
        fixture; active=True would hide it. bravo is status=inactive → marked.
        """
        out = self.tool.call({'query': ''})
        lines = [l for l in out.splitlines() if l.startswith('- **')]
        bravo_line = next(l for l in lines if '**bravo**' in l)
        alpha_line = next(l for l in lines if '**alpha**' in l)
        assert ' (inactive)' in bravo_line
        assert ' (inactive)' not in alpha_line

    def test_active_only_hides_inactive_skills(self):
        """active=True returns registry-only skills.

        NOTE: this fixture manually injects bravo into ``_skills_registry`` (bypassing
        discover()), so get_all_metadata(include_active_only=True) — which is a pure
        registry loop — still lists it. In production a disabled skill is ABSENT from the
        registry, so active=True genuinely excludes it; that production path is covered by
        TestScanSkillsIncludeDisabled::test_scan_skills_active_only_excludes_disabled_in_production_path
        (which uses discover()). The real regression guard for "active hides inactive" is there.
        """
        out = self.tool.call({'query': '', 'active': True})
        lines = [l for l in out.splitlines() if l.startswith('- **')]
        names = [l.split('**')[1] for l in lines]
        # alpha (active) is present; bravo is a fixture artifact that lingered in the registry.
        assert 'alpha' in names


# ===========================================================================
# 8b. load_skill re-enable + scan_skills include-disabled (re-enable & scan-all feature)
# ===========================================================================

def _reenable_manager(hermetic_skill_manager, tmp_path, skill_names=('rr-a',)):
    """Hermetic manager + one-level servable skills tree (canonical discover-based setup)."""
    m = hermetic_skill_manager
    root = tmp_path / 'skills'
    for name in skill_names:
        _write_skill_file(root, name)
    m._cache_ttl = 0.0
    m.discover([root])
    return m


def _evict_disabled(hermetic_skill_manager, tmp_path, name):
    """Genuinely evict a disabled skill from an already-built registry (disable + re-discover).

    A status flip alone does NOT clear the registry; re-running discover() after disable_skill
    is what actually drops it (see [[skill-manager-hermetic-test-fixture]]). Returns the manager.
    """
    m = hermetic_skill_manager
    ok, _msg = m.disable_skill(name)
    assert ok, f"disable_skill({name}) failed: {_msg}"
    m._cache_ttl = 0.0
    m.discover([m._skill_paths[0]])
    return m


def _make_load_pool(manager, inst):
    """Minimal pool exposing only what ``LoadSkill.call`` touches (real manager + real tool)."""
    enqueued = []
    pool = SimpleNamespace(
        skill_manager=manager,
        get_instance=lambda name: inst,
        enqueue_message=lambda name, content: enqueued.append((name, content)),
        telemetry=None,  # skip the telemetry branch; we only care about re-enable + injection
    )
    # Post-BUG_0263 LoadSkill.call delegates each per-skill load to pool.inject_skill — bind
    # the REAL method (not auto-mocked) so these re-enable / re-inject tests still exercise the
    # actual load path. The real hermetic manager supplies enable_skill for the disabled-but-
    # servable case. Local import keeps the top-level import block untouched.
    from agent_cascade.pool.core import AgentPool
    pool.inject_skill = lambda agent_name, skill_name, agent_selected=False: AgentPool.inject_skill(
        pool, agent_name, skill_name, agent_selected=agent_selected)
    return pool, enqueued


class TestLoadSkillReenable:
    """Part 1 — loading a disabled skill re-activates it (durable enable_skill)."""

    def test_load_skill_reenables_disabled_servable_skill(self, hermetic_skill_manager, tmp_path):
        """#1: a disabled-but-servable skill is loaded AND re-enabled (status active, persisted)."""
        m = _evict_disabled(_reenable_manager(hermetic_skill_manager, tmp_path), tmp_path, 'rr-a')
        assert 'rr-a' in m._disabled_names          # precondition: genuinely evicted + disabled
        assert 'rr-a' not in m._skills_registry     # ...and absent from the registry

        inst = SimpleNamespace(_loaded_skill_names=None, agent_class='coder')
        pool, enqueued = _make_load_pool(m, inst)
        tool = LoadSkill(agent_pool=pool)
        out = tool.call({'skill_names': 'rr-a'}, agent_instance_name='Main')

        # Body was injected (loaded via the soft-eviction disk fallback).
        assert len(enqueued) == 1
        assert 'Successfully loaded 1 skill(s)' in out
        # Re-enabled: removed from _disabled_names, status active, persisted to the tmp store.
        assert 'rr-a' not in m._disabled_names
        with m._metrics_lock:
            assert m._metrics['rr-a']['status'] == 'active'
        store = _read_store(m._metrics_file)
        assert store['skills']['rr-a']['status'] == 'active'
        assert 'Re-enabled (was disabled): rr-a' in out

    def test_load_skill_disabled_non_servable_not_reenabled(self, hermetic_skill_manager, tmp_path):
        """#2: a disabled skill under INACTIVE/ (non-servable) is NOT re-enabled; it fails."""
        m = _reenable_manager(hermetic_skill_manager, tmp_path, ('rr-a',))
        # Move the file to a non-servable one-level-deeper location so the disk fallback can't find it.
        servable_dir = Path(m._skill_paths[0]) / 'rr-a'
        inactive_dir = Path(m._skill_paths[0]) / 'INACTIVE' / 'rr-a'
        inactive_dir.mkdir(parents=True, exist_ok=True)
        (inactive_dir / 'SKILL.md').write_text((servable_dir / 'SKILL.md').read_text(),
                                               encoding='utf-8')
        (servable_dir / 'SKILL.md').unlink()  # delete the servable copy first...
        servable_dir.rmdir()                  # ...then remove the now-empty servable dir

        ok, _msg = m.disable_skill('rr-a')
        assert ok
        m._cache_ttl = 0.0
        m.discover([m._skill_paths[0]])
        assert 'rr-a' in m._disabled_names

        inst = SimpleNamespace(_loaded_skill_names=None, agent_class='coder')
        pool, enqueued = _make_load_pool(m, inst)
        tool = LoadSkill(agent_pool=pool)
        out = tool.call({'skill_names': 'rr-a'}, agent_instance_name='Main')

        # Not loadable → failed; status must stay inactive (no false re-enable).
        assert len(enqueued) == 0
        assert 'Failed to load' in out
        assert 'Re-enabled' not in out
        assert 'rr-a' in m._disabled_names
        with m._metrics_lock:
            assert m._metrics['rr-a']['status'] == 'inactive'

    def test_load_skill_reenable_reports_in_output(self, hermetic_skill_manager, tmp_path):
        """#3: the summary reports the re-enabled name distinctly from the loaded line."""
        m = _evict_disabled(_reenable_manager(hermetic_skill_manager, tmp_path), tmp_path, 'rr-a')
        inst = SimpleNamespace(_loaded_skill_names=None, agent_class='coder')
        pool, _ = _make_load_pool(m, inst)
        out = LoadSkill(agent_pool=pool).call({'skill_names': 'rr-a'}, agent_instance_name='Main')

        re_line = next(l for l in out.splitlines() if l.startswith('Re-enabled'))
        assert 'rr-a' in re_line
        # The re-enable line is distinct from the loaded line (both present, different wording).
        assert any('Successfully loaded' in l and 'rr-a' in l for l in out.splitlines())

    def test_load_skill_reenable_independent_of_dedup(self, hermetic_skill_manager, tmp_path):
        """#4 (O1/E3): re-enable fires even when injection is deduped (already-loaded)."""
        m = _evict_disabled(_reenable_manager(hermetic_skill_manager, tmp_path), tmp_path, 'rr-a')
        # Pre-seed the instance so the body is treated as already injected (dedup path).
        inst = SimpleNamespace(_loaded_skill_names=['rr-a'], agent_class='coder')
        pool, enqueued = _make_load_pool(m, inst)
        out = LoadSkill(agent_pool=pool).call({'skill_names': 'rr-a'}, agent_instance_name='Main')

        # Injection was deduped (no new message), BUT the disabled state was still corrected.
        assert len(enqueued) == 0
        assert 'Already loaded (skipped)' in out
        assert 'Re-enabled (was disabled): rr-a' in out
        assert 'rr-a' not in m._disabled_names
        with m._metrics_lock:
            assert m._metrics['rr-a']['status'] == 'active'

    def test_load_skill_active_skill_unchanged(self, hermetic_skill_manager, tmp_path):
        """#5 (regression): an active skill loads with no re-enable line; status untouched."""
        m = _reenable_manager(hermetic_skill_manager, tmp_path, ('rr-a',))
        assert 'rr-a' not in m._disabled_names

        inst = SimpleNamespace(_loaded_skill_names=None, agent_class='coder')
        pool, enqueued = _make_load_pool(m, inst)
        out = LoadSkill(agent_pool=pool).call({'skill_names': 'rr-a'}, agent_instance_name='Main')

        assert len(enqueued) == 1
        assert 'Successfully loaded 1 skill(s)' in out
        assert 'Re-enabled' not in out
        # No metrics entry is created for a never-toggled active skill (enable_skill not called).
        with m._metrics_lock:
            assert 'rr-a' not in m._metrics or m._metrics['rr-a'].get('status') != 'inactive'


class TestResolveSkillPairsReenable:
    """call_agent(load_skill=[...]) path — resolving a disabled-but-servable skill re-activates it.

    Drives the manager entry point (resolve_load_skill_pairs / _resolve_skill_names) that
    engine/core.py uses for sub-agent injection, NOT the runtime load_skill tool. Reuses the
    same hermetic fixtures + helpers as TestLoadSkillReenable above.
    """
    CACHE_GATE = False  # OFF-mode: the legacy count-cap / re-enable fallback path

    def test_explicit_list_reenables_disabled_servable(self, hermetic_skill_manager, tmp_path):
        """#1: disabled-but-servable skill in an explicit list -> body returned AND re-enabled."""
        m = _evict_disabled(_reenable_manager(hermetic_skill_manager, tmp_path), tmp_path, 'rr-a')
        assert 'rr-a' in m._disabled_names and 'rr-a' not in m._skills_registry

        pairs = m.resolve_load_skill_pairs(['rr-a'])
        names = [n for n, _b in pairs]
        assert 'rr-a' in names  # body resolved via the soft-eviction disk fallback
        # Re-enabled: removed from _disabled_names, status active (in-mem + persisted).
        assert 'rr-a' not in m._disabled_names
        with m._metrics_lock:
            assert m._metrics['rr-a']['status'] == 'active'
            assert m._metrics['rr-a']['total_loads'] == 1  # exactly one count (no double-count)
        store = _read_store(m._metrics_file)
        assert store['skills']['rr-a']['status'] == 'active'

    def test_explicit_list_disabled_non_servable_not_reenabled(self, hermetic_skill_manager, tmp_path):
        """#2: disabled skill under INACTIVE/ (non-servable) -> dropped, NOT re-enabled."""
        m = _reenable_manager(hermetic_skill_manager, tmp_path, ('rr-a',))
        # Move the file to a non-servable two-level-deep location so the disk fallback can't find it.
        servable_dir = Path(m._skill_paths[0]) / 'rr-a'
        inactive_dir = Path(m._skill_paths[0]) / 'INACTIVE' / 'rr-a'
        inactive_dir.mkdir(parents=True, exist_ok=True)
        (inactive_dir / 'SKILL.md').write_text((servable_dir / 'SKILL.md').read_text(), encoding='utf-8')
        (servable_dir / 'SKILL.md').unlink()
        servable_dir.rmdir()

        ok, _msg = m.disable_skill('rr-a'); assert ok
        m._cache_ttl = 0.0
        m.discover([m._skill_paths[0]])
        assert 'rr-a' in m._disabled_names

        pairs = m.resolve_load_skill_pairs(['rr-a'])
        names = [n for n, _b in pairs]
        assert 'rr-a' not in names          # body None -> guard never reached -> dropped
        assert 'rr-a' in m._disabled_names  # status stays inactive (no false re-enable)
        with m._metrics_lock:
            assert m._metrics['rr-a']['status'] == 'inactive'

    def test_auto_does_not_resurrect_disabled_by_default(self, hermetic_skill_manager, tmp_path):
        """#3 (behavior-preservation): with the minimal fix, AUTO does NOT match a disabled skill.

        match_skills(query) uses include_inactive=False (default), which filters _disabled_names
        BEFORE the load loop -- so a disabled skill never reaches the AUTO guard and is neither
        loaded nor re-enabled. This documents the current active-only AUTO contract. See open
        decision O-AUTO for making AUTO actively resurrect disabled-but-relevant skills.
        """
        m = _evict_disabled(_reenable_manager(hermetic_skill_manager, tmp_path), tmp_path, 'rr-a')
        assert 'rr-a' in m._disabled_names and 'rr-a' not in m._skills_registry

        # match_skills default filters it out (this is WHY AUTO never loads/re-enables it):
        assert all(n.lower() != 'rr-a' for n, _s in m.match_skills('rr-a'))

        pairs = m.resolve_load_skill_pairs('AUTO', task_text='rr-a')
        names = [n for n, _b in pairs]
        assert 'rr-a' not in names           # not matched -> not loaded
        assert 'rr-a' in m._disabled_names   # still disabled (guard is defensive-only here)

    def test_active_skill_no_reenable_side_effect(self, hermetic_skill_manager, tmp_path):
        """#4 (regression): an already-active skill -> loads cleanly, no re-enable, no status flip."""
        m = _reenable_manager(hermetic_skill_manager, tmp_path, ('rr-a',))
        assert 'rr-a' not in m._disabled_names

        pairs = m.resolve_load_skill_pairs(['rr-a'])
        names = [n for n, _b in pairs]
        assert 'rr-a' in names
        # Guard did NOT fire (skill was active): no re-enable; status is active-or-absent, never inactive.
        assert 'rr-a' not in m._disabled_names
        with m._metrics_lock:
            entry = m._metrics.get('rr-a', {})
            assert entry.get('status') != 'inactive'   # enable_skill was never called
            assert entry['total_loads'] == 1          # exactly one count, from _load_skill_bodies

    def test_reenable_idempotent_second_resolve_ok(self, hermetic_skill_manager, tmp_path):
        """#5: re-enable is idempotent; a second resolve does not error and stays consistent."""
        m = _evict_disabled(_reenable_manager(hermetic_skill_manager, tmp_path), tmp_path, 'rr-a')

        first = [n for n, _b in m.resolve_load_skill_pairs(['rr-a'])]
        assert 'rr-a' in first and 'rr-a' not in m._disabled_names  # re-enabled on first pass

        # Second resolve: skill is now active; guard sees is_skill_disabled False -> no-op. No error.
        second = [n for n, _b in m.resolve_load_skill_pairs(['rr-a'])]
        assert 'rr-a' in second
        assert 'rr-a' not in m._disabled_names
        with m._metrics_lock:
            assert m._metrics['rr-a']['status'] == 'active'


class TestScanSkillsIncludeDisabled:
    """Part 2 — scan_skills default lists disabled skills; active=True restricts to active."""

    def _scan(self, manager, params):
        from agent_cascade.tools.custom.scan_skills import ScanSkills
        pool = SimpleNamespace(skill_manager=manager)
        return ScanSkills(agent_pool=pool).call(params)

    def test_scan_skills_default_includes_disabled_in_production_path(
            self, hermetic_skill_manager, tmp_path):
        """#6 (key regression guard): default listing re-surfaces a disabled skill via the REAL
        _ensure_discovered→discover→get_all_metadata(include_active_only=False) path."""
        m = _evict_disabled(_reenable_manager(hermetic_skill_manager, tmp_path), tmp_path, 'rr-a')
        assert 'rr-a' not in m._skills_registry  # discover dropped it

        out = self._scan(m, {'query': ''})  # default: no `active` param
        lines = [l for l in out.splitlines() if l.startswith('- **')]
        rr_line = next((l for l in lines if '**rr-a**' in l), None)
        assert rr_line is not None, f"disabled skill must appear in default listing; got:\n{out}"
        assert ' (inactive)' in rr_line

    def test_scan_skills_active_only_excludes_disabled_in_production_path(
            self, hermetic_skill_manager, tmp_path):
        """#7: active=True hides the disabled skill on the same real production path."""
        m = _evict_disabled(_reenable_manager(hermetic_skill_manager, tmp_path), tmp_path, 'rr-a')
        assert 'rr-a' not in m._skills_registry

        out = self._scan(m, {'query': '', 'active': True})
        lines = [l for l in out.splitlines() if l.startswith('- **')]
        names = [l.split('**')[1] for l in lines]
        assert 'rr-a' not in names

    def test_get_all_metadata_active_only_flag(self, hermetic_skill_manager, tmp_path):
        """#8: default includes a disabled skill; include_active_only=True excludes it; dedup holds."""
        m = _evict_disabled(_reenable_manager(hermetic_skill_manager, tmp_path), tmp_path, 'rr-a')

        default_names = {s['name'] for s in m.get_all_metadata()}
        active_names = {s['name'] for s in m.get_all_metadata(include_active_only=True)}
        assert 'rr-a' in default_names
        assert 'rr-a' not in active_names

        # Dedup guard: if a disabled skill is (unrealistically) also kept in the registry, the
        # default listing must contain it exactly once.
        m._skills_registry['rr-a'] = {
            'name': 'rr-a', 'description': 'desc rr-a', 'source': 'system', 'version': '1.0.0',
        }
        default_names2 = [s['name'] for s in m.get_all_metadata()]
        assert default_names2.count('rr-a') == 1

    def test_scan_skills_dna_schema_declares_active(self):
        """#9: TOOL_METADATA exposes the `active` param and load_skill mentions re-enable."""
        from agent_cascade.prompts.dna import TOOL_METADATA
        params = TOOL_METADATA['scan_skills']['parameters']
        assert 'query' in params
        assert 'active' in params, 'the `active` range parameter must be visible to the LLM'
        assert 'disabled' in params['active'].lower() or 'inactive' in params['active'].lower()

        load_desc = TOOL_METADATA['load_skill']['description'].lower()
        assert 're-activates' in load_desc or 're-enable' in load_desc


class TestToolMetadataSingleSourceOfTruth:
    """Single-source-of-truth snapshot: TOOL_METADATA (dna.py) is the canonical text for tool schemas.

    Locks the invariant that a tool's live description and each parameter's description
    text match the dna.py TOOL_METADATA entry, so future drift (a tool hardcoding stale
    text again, or a dna.py edit a class forgets to pick up) fails loudly. Covers one
    registered tool (scan_skills, which builds its JSON schema in-class from TOOL_METADATA)
    and one proxy tool (call_agent, whose schema the instance proxy builds from
    TOOL_METADATA). The text invariant (not naive dict equality) is asserted because the
    class wraps each param's description in a JSON-schema node (type/properties/required).
    """

    def _assert_schema_text_matches(self, tool_name, tool):
        from agent_cascade.prompts.dna import TOOL_METADATA
        meta = TOOL_METADATA[tool_name]
        # Top-level description must match byte-for-byte.
        assert meta['description'] == tool.description, (
            f"{tool_name}: live description diverged from TOOL_METADATA")
        # Every param's description text must match (string param, or the
        # 'description' field of a structured dict).
        meta_params = meta['parameters']
        props = tool.parameters['properties']
        for pname, mval in meta_params.items():
            meta_text = mval['description'] if isinstance(mval, dict) else mval
            assert pname in props, f"{tool_name}: param '{pname}' missing from live schema"
            class_text = props[pname]['description']
            assert meta_text == class_text, (
                f"{tool_name}.{pname}: live description diverged from TOOL_METADATA\n"
                f"  dna.py: {meta_text!r}\n  class : {class_text!r}")
        # Reverse direction (single-source invariant): a param present in the LIVE schema but
        # absent from TOOL_METADATA means the class defines text dna.py doesn't own — drift the
        # forward loop above cannot see. Fail loudly so dna.py stays the single source of truth.
        for pname in props:
            assert pname in meta_params, (
                f"{tool_name}: live schema has param '{pname}' with no TOOL_METADATA entry "
                f"(class defines text dna.py does not own — add it to TOOL_METADATA)")

    # The 9 tools migrated to source their schema TEXT from TOOL_METADATA (t300). Each is guarded
    # individually so re-hardcoding text in ANY of them fails loudly, not just the representative.
    _MIGRATED_TOOLS = [
        ('image_gen', 'agent_cascade.tools.image_gen', 'ImageGen'),
        ('media_gen', 'agent_cascade.tools.media_gen', 'MediaGen'),
        ('send_message', 'agent_cascade.tools.custom.send_message', 'SendMessage'),
        ('system_info', 'agent_cascade.tools.custom.system_info', 'SystemInfo'),
        ('scan_skills', 'agent_cascade.tools.custom.scan_skills', 'ScanSkills'),
        ('load_skill', 'agent_cascade.tools.custom.load_skill', 'LoadSkill'),
        ('forget_last', 'agent_cascade.tools.custom.forget_last_tool', 'ForgetLast'),
        ('propose_skill', 'agent_cascade.tools.custom.propose_skill', 'ProposeSkill'),
        ('read_logs', 'agent_cascade.tools.custom.read_logs', 'ReadLogs'),
        ('syntax_check', 'agent_cascade.tools.custom.syntax_check', 'SyntaxCheck'),
    ]

    @pytest.mark.parametrize('tool_name, module_path, class_name', _MIGRATED_TOOLS)
    def test_registered_tool_schema_matches_metadata(self, tool_name, module_path, class_name):
        """Each migrated registered tool: live schema text == TOOL_METADATA text (per-file drift guard)."""
        import importlib
        cls = getattr(importlib.import_module(module_path), class_name)
        self._assert_schema_text_matches(tool_name, cls)

    def test_proxy_tool_schema_matches_metadata(self):
        """call_agent (proxy): live schema text == TOOL_METADATA text."""
        from agent_cascade.tools._agent_instance_proxy import _AgentInstanceFunctionProxy
        proxy = _AgentInstanceFunctionProxy('call_agent')
        self._assert_schema_text_matches('call_agent', proxy)


# ===========================================================================
# 8c. scan_skills preview — full raw SKILL.md text by name (todo 140)
# ===========================================================================

def _write_skill_file_custom_body(root: Path, name: str, body: str, version: str = '2.3.4',
                                  source: str = 'user') -> Path:
    """Write a SKILL.md with an EXPLICIT frontmatter (version/source) and a custom body.

    Unlike :func:`_write_skill_file` (fixed ``# Body``), this lets the test pin the exact raw
    file content so preview output can be asserted byte-for-byte, and inject triple-backtick
    fences to exercise the fence-widening logic.
    """
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    path = skill_dir / 'SKILL.md'
    path.write_text(
        f'---\nname: {name}\ndescription: preview fixture for {name}\n'
        f'version: "{version}"\nsource: {source}\ntriggers:\n  - test\n---\n{body}\n',
        encoding='utf-8')
    return path


class TestScanSkillsPreview:
    """todo 140 — scan_skills previews the full raw SKILL.md text (frontmatter + body) in a
    code block, for anchoring when editing an existing skill. Read-only: no load-count bump."""

    def _scan(self, manager, params):
        from agent_cascade.tools.custom.scan_skills import ScanSkills
        pool = SimpleNamespace(skill_manager=manager)
        return ScanSkills(agent_pool=pool).call(params)

    def test_tool_schema_exposes_preview_param(self):
        """The live tool schema (class .parameters → .function) must expose `preview` so the
        LLM can call it. This is the real schema path (base.py .function); scan_skills builds
        it in-class from dna.py's TOOL_METADATA (single source of truth)."""
        from agent_cascade.tools.custom.scan_skills import ScanSkills
        props = ScanSkills.parameters['properties']
        assert 'preview' in props, 'the `preview` param must be visible to the LLM'
        assert props['preview']['type'] == 'string'
        # And it round-trips through the function-info schema the engine hands to the model.
        fn = ScanSkills(agent_pool=None).function
        assert 'preview' in fn['parameters']['properties']

    def test_preview_by_explicit_param_returns_full_raw_text(
            self, hermetic_skill_manager, tmp_path):
        """Explicit `preview` param → full raw file (frontmatter + body) in a code block."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        _write_skill_file_custom_body(root, 'alpha', '# Alpha Body\nSome instructions here.')
        m._cache_ttl = 0.0
        m.discover([root])

        out = self._scan(m, {'preview': 'alpha'})
        # Header carries name + version + source (from the registry entry).
        assert out.startswith('## Skill Preview: alpha')
        assert 'v2.3.4' in out.splitlines()[0]
        assert 'user' in out.splitlines()[0]
        # Byte usage vs the propose_skill cap is shown in the header (BUG_0574). The cap is
        # derived from the same AUTO_SKILL_MAX_SIZE_KB constant the validator enforces, so
        # this assertion stays green across cap bumps.
        import re as _re
        from agent_cascade.settings import AUTO_SKILL_MAX_SIZE_KB
        _cap = AUTO_SKILL_MAX_SIZE_KB * 1024
        assert _re.search(rf'\d+/{_cap} bytes', out.splitlines()[0]), \
            'preview header must show byte usage vs the cap (e.g. 223/16384 bytes)'
        # Full RAW text is present — frontmatter AND body, not just the body.
        assert 'name: alpha' in out          # frontmatter survives (load_full_instructions strips it)
        assert '# Alpha Body' in out         # body present
        # Wrapped in a fenced code block.
        assert '```markdown' in out

    def test_preview_by_single_word_query_matching_name(
            self, hermetic_skill_manager, tmp_path):
        """A single-word query that exactly matches a registered name → preview (not match list)."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        _write_skill_file_custom_body(root, 'bravo', '# Bravo Body\n')
        m._cache_ttl = 0.0
        m.discover([root])

        out = self._scan(m, {'query': 'bravo'})
        assert out.startswith('## Skill Preview: bravo')
        assert 'name: bravo' in out
        # It must NOT be the match-results rendering.
        assert 'Skills Matching Query' not in out

    def test_preview_by_single_word_query_is_case_insensitive(
            self, hermetic_skill_manager, tmp_path):
        """Case-insensitive name match on the single-word query path."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        _write_skill_file_custom_body(root, 'charlie', '# Charlie Body\n')
        m._cache_ttl = 0.0
        m.discover([root])

        out = self._scan(m, {'query': 'Charlie'})
        assert out.startswith('## Skill Preview: charlie')

    def test_preview_unknown_skill_returns_error_no_crash(
            self, hermetic_skill_manager, tmp_path):
        """Unknown name → clean error message, no exception."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        _write_skill_file_custom_body(root, 'alpha', '# Alpha\n')
        m._cache_ttl = 0.0
        m.discover([root])

        out = self._scan(m, {'preview': 'does-not-exist'})
        assert 'not found or not loadable' in out

    def test_preview_does_not_inflate_load_count(
            self, hermetic_skill_manager, tmp_path):
        """Preview must NOT increment total_loads (count_load=False semantics)."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        _write_skill_file_custom_body(root, 'delta', '# Delta\n')
        m._cache_ttl = 0.0
        m.discover([root])

        before = m.get_metrics('delta').get('total_loads', 0)
        self._scan(m, {'preview': 'delta'})
        after = m.get_metrics('delta').get('total_loads', 0)
        assert after == before, f'preview inflated load count: {before} -> {after}'

    def test_multi_word_query_still_returns_match_results(
            self, hermetic_skill_manager, tmp_path):
        """A multi-word query is NOT treated as a preview — it still goes to the matcher."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        _write_named_skill(root, 'quantum-zebra', 'zebra quantum fixture', 'zebra quantum')
        m._cache_ttl = 0.0
        m.discover([root])

        out = self._scan(m, {'query': 'zebra quantum'})
        # Match-results rendering, not a preview header.
        assert 'Skills Matching Query' in out
        assert '## Skill Preview' not in out

    def test_preview_fence_widening_for_triple_backtick_body(
            self, hermetic_skill_manager, tmp_path):
        """A body containing ``` must be wrapped in a longer (4-backtick) fence."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        fenced_body = ('# Fenced\n'
                       'Here is code:\n'
                       '```\nprint("hi")\n```\n')
        _write_skill_file_custom_body(root, 'fenced', fenced_body)
        m._cache_ttl = 0.0
        m.discover([root])

        out = self._scan(m, {'preview': 'fenced'})
        assert out.startswith('## Skill Preview: fenced')
        # The fence must be widened to ```` so the inner ``` doesn't close the block early.
        assert '````markdown' in out
        # The raw triple-backtick content is preserved verbatim inside.
        assert 'print("hi")' in out

    def test_preview_fence_widening_for_four_backtick_body(
            self, hermetic_skill_manager, tmp_path):
        """A body containing a 4-backtick run needs a 5-backtick fence — a fixed ```` would
        close the block early on the inner ```` (the reviewer-flagged edge case)."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        four_body = ('# Four\n'
                     'Outer fence:\n'
                     '````\nsome code\n````\n')
        _write_skill_file_custom_body(root, 'fourbt', four_body)
        m._cache_ttl = 0.0
        m.discover([root])

        out = self._scan(m, {'preview': 'fourbt'})
        assert out.startswith('## Skill Preview: fourbt')
        # The fence must be widened to FIVE backticks (max run in body is 4 → fence = 5).
        assert '`````markdown' in out
        # The raw 4-backtick content is preserved verbatim inside.
        assert 'some code' in out

    def test_preview_evicted_skill_via_servable_path(
            self, hermetic_skill_manager, tmp_path):
        """A disabled/evicted skill (absent from registry) is still previewable via the
        servable-disk index (_find_servable_skill_path) — preview deliberately skips the
        disabled gate so an editing anchor can see retired skill content."""
        m = _evict_disabled(_reenable_manager(hermetic_skill_manager, tmp_path), tmp_path, 'rr-a')
        assert 'rr-a' not in m._skills_registry   # precondition: genuinely evicted from registry

        out = self._scan(m, {'preview': 'rr-a'})
        assert out.startswith('## Skill Preview: rr-a')
        # Full raw text still resolvable from the servable disk path.
        assert 'name: rr-a' in out

    def test_preview_non_utf8_file_returns_error_no_crash(self, hermetic_skill_manager, tmp_path):
        """A backing SKILL.md with invalid UTF-8 bytes returns an error message, not an
        exception — the decode must be caught in _preview_skill's read path.

        We bypass discover() on purpose: it crashes on non-UTF-8 (tracked separately as
        BUG_0047), and call() always runs _ensure_discovered() first, so an on-disk bad file
        would abort discovery before preview ever reads it. Instead we prime the cache with a
        valid skill, then point its registry entry at a file that is written AFTER discovery —
        so _ensure_discovered() cache-hits (no re-scan) and only preview's read path sees the
        invalid bytes."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        _write_skill_file_custom_body(root, 'good', '# Good\n')
        m._cache_ttl = 60.0          # generous TTL so the later call() cache-hits
        m.discover([root])

        # Redirect the registry entry to a not-yet-existing path (mtime unchanged → no re-scan).
        with m._write_lock:
            m._skills_registry['good']['file_path'] = str(root / 'good' / 'SKILL.md.bak')

        # Now plant invalid UTF-8 at that path. 0xFF is not valid UTF-8.
        (root / 'good' / 'SKILL.md.bak').write_bytes(b'---\nname: good\n---\n\xff\xfe binary')

        out = self._scan(m, {'preview': 'good'})
        assert 'not found or not loadable' in out

    def test_preview_empty_body_skill_returns_valid_block(self, tmp_path):
        """A SKILL.md with only frontmatter (no body) still returns a valid fenced block."""
        root = tmp_path / 'skills'
        (root / 'empty-body').mkdir(parents=True)
        (root / 'empty-body' / 'SKILL.md').write_text(
            '---\nname: empty-body\ndescription: test\n---\n', encoding='utf-8')

        m = make_hermetic_skill_manager(tmp_path)
        m._cache_ttl = 0.0
        m.discover([root])

        out = self._scan(m, {'preview': 'empty-body'})
        assert out.startswith('## Skill Preview: empty-body')
        # Has a code fence and the frontmatter survives in the raw text.
        assert '```markdown' in out
        assert 'name: empty-body' in out


def _scan_preview(manager, params):
    """Drive ScanSkills.call against ``manager`` (mirrors TestScanSkillsPreview._scan)."""
    from agent_cascade.tools.custom.scan_skills import ScanSkills
    pool = SimpleNamespace(skill_manager=manager)
    return ScanSkills(agent_pool=pool).call(params)


def _candidate_and_global_corpus(tmp_path, name, global_body, global_version,
                                 cand_body, cand_version):
    """Write two same-named copies: a SYSTEM one under agents/global/skills and a
    CANDIDATE one under agents/global/candidates. The candidate always wins the serving
    race, so the global copy is a shadow. Returns (global_root, candidate_root)."""
    agents = tmp_path / 'agents' / 'global'
    global_root = agents / 'skills'
    cand_root = agents / 'candidates'
    _write_skill_file_custom_body(global_root, name, global_body, global_version, source='system')
    _write_skill_file_custom_body(cand_root, name, cand_body, cand_version, source='user')
    return global_root, cand_root


class TestScanSkillsPreviewSources:
    """scan_skills preview can report the live-served path and enumerate
    shadow copies. Off by default (``sources`` omitted/false → byte-identical preview);
    the differ predicate is the parser-normalised body hash, not the version string."""

    def _scan(self, manager, params):
        return _scan_preview(manager, params)

    def test_sources_live_path_is_candidate_and_global_is_differing_shadow(
            self, hermetic_skill_manager, tmp_path):
        """A. Candidate wins serving; the lower-priority global copy is listed as a shadow
        flagged DIFFERS, and the LIVE line points at the candidate file (absolute)."""
        m = hermetic_skill_manager
        name = 'shadowed'
        g_root, c_root = _candidate_and_global_corpus(
            tmp_path, name, 'GLOBAL BODY AAAA', '1.0.2', 'CANDIDATE BODY BBBB', '1.0.5')
        m._cache_ttl = 0.0
        m.discover([g_root, c_root])

        out = self._scan(m, {'preview': name, 'sources': True})
        assert '### Source & Shadow Copies' in out

        # LIVE (served) line must carry the candidate's absolute SKILL.md path.
        live_line = next(line for line in out.splitlines() if 'LIVE (served)' in line)
        expected_live = str((c_root / name / 'SKILL.md').resolve())
        assert expected_live in live_line, f'live path must be the candidate file:\n{live_line}'

        # The global copy is reported as a shadow, with its tier and a DIFFERS verdict.
        shadow_line = next((line for line in out.splitlines()
                            if '[system]' in line), None)
        assert shadow_line is not None, 'global copy must be listed with its [system] tier'
        assert str((g_root / name / 'SKILL.md').resolve()) in shadow_line
        assert 'DIFFERS' in shadow_line

        # The bug-prevention payoff: exactly one differing shadow triggers a WARNING.
        assert 'WARNING: 1 shadow copy differs' in out
        assert 'Edit the LIVE path' in out

    def test_sources_no_shadow_reports_none_and_no_warning(
            self, hermetic_skill_manager, tmp_path):
        """B. A single copy with sources=True → 'Shadows: none', and NO WARNING."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        _write_skill_file_custom_body(root, 'solo', 'SOLO BODY', '1.0.0')
        m._cache_ttl = 0.0
        m.discover([root])

        out = self._scan(m, {'preview': 'solo', 'sources': True})
        assert '### Source & Shadow Copies' in out
        assert 'Shadows: none (1 total copy of this skill on disk).' in out
        assert 'WARNING' not in out
        assert 'DIFFERS' not in out

    def test_sources_off_is_byte_identical_and_discriminating(
            self, hermetic_skill_manager, tmp_path):
        """C. The additive-only guarantee: on a corpus where sources=True clearly changes
        the bytes, both `sources` omitted and `sources=False` must return the exact
        original preview — byte-identical to each other and a strict prefix of the
        sources=True output (so the footer is purely appended, never perturbing the base)."""
        m = hermetic_skill_manager
        name = 'shadowed'
        g_root, c_root = _candidate_and_global_corpus(
            tmp_path, name, 'GLOBAL BODY AAAA', '1.0.2', 'CANDIDATE BODY BBBB', '1.0.5')
        m._cache_ttl = 0.0
        m.discover([g_root, c_root])

        on_out = self._scan(m, {'preview': name, 'sources': True})
        off_out = self._scan(m, {'preview': name})                 # omitted
        off_false = self._scan(m, {'preview': name, 'sources': False})  # explicit false

        # Omitted and explicit-False are identical.
        assert off_out == off_false
        # The report is entirely absent when off.
        assert '### Source & Shadow Copies' not in off_out
        assert 'WARNING' not in off_out
        # Discriminating inertness proof: the base preview is byte-identical (OFF is a strict
        # prefix of ON), and ON only appends — if the footer leaked when off, the 'not in'
        # assert fails; if the base diverged, the startswith assert fails.
        assert on_out.startswith(off_out), 'OFF output must be a byte-identical prefix of ON'
        assert on_out != off_out, 'ON must differ from OFF (the footer is real, not a no-op)'

    def test_same_version_different_body_still_flags_differs(
            self, hermetic_skill_manager, tmp_path):
        """D. Locks D-DIFFER: two copies with the SAME version but different bodies must
        still be flagged DIFFERS (a version string alone must not hide a real content gap)."""
        m = hermetic_skill_manager
        name = 'liever'
        g_root, c_root = _candidate_and_global_corpus(
            tmp_path, name, 'GLOBAL BODY AAAA', '1.0.2', 'CANDIDATE BODY BBBB', '1.0.2')
        m._cache_ttl = 0.0
        m.discover([g_root, c_root])

        out = self._scan(m, {'preview': name, 'sources': True})
        shadow_line = next((line for line in out.splitlines() if '[system]' in line), None)
        assert shadow_line is not None
        # Same version on both sides, yet the verdict is DIFFERS — driven by body hash.
        assert 'v1.0.2 vs live v1.0.2' in shadow_line
        assert 'DIFFERS' in shadow_line
        assert 'WARNING: 1 shadow copy differs' in out

    def test_same_body_different_version_reports_identical_body(
            self, hermetic_skill_manager, tmp_path):
        """D-inverse. Same body (equal hash) but different version → the verdict is
        'identical body' (no WARNING): content identity, not version, is what matters."""
        m = hermetic_skill_manager
        name = 'eqbody'
        g_root, c_root = _candidate_and_global_corpus(
            tmp_path, name, 'SHARED IDENTICAL BODY', '1.0.0', 'SHARED IDENTICAL BODY', '9.9.9')
        m._cache_ttl = 0.0
        m.discover([g_root, c_root])

        out = self._scan(m, {'preview': name, 'sources': True})
        shadow_line = next((line for line in out.splitlines() if '[system]' in line), None)
        assert shadow_line is not None
        assert 'identical body' in shadow_line
        assert 'DIFFERS' not in out
        assert 'WARNING' not in out

    def test_schema_exposes_sources_param(self):
        """E. The live tool schema (class .parameters → .function) exposes `sources` as a
        boolean defaulting to false, mirroring the `preview` schema-exposure guard. The
        dna.py TOOL_METADATA match is enforced by TestToolMetadataSingleSourceOfTruth."""
        from agent_cascade.tools.custom.scan_skills import ScanSkills
        props = ScanSkills.parameters['properties']
        assert 'sources' in props, 'the `sources` param must be visible to the LLM'
        assert props['sources']['type'] == 'boolean'
        assert props['sources'].get('default') is False
        fn = ScanSkills(agent_pool=None).function
        assert 'sources' in fn['parameters']['properties']

    def test_sources_works_on_single_word_query_preview_path(
            self, hermetic_skill_manager, tmp_path):
        """F. sources threads through the SINGLE-WORD-QUERY preview short-circuit too, not
        just the explicit `preview` param (scan_skills.py single-word branch)."""
        m = hermetic_skill_manager
        name = 'shadowed'
        g_root, c_root = _candidate_and_global_corpus(
            tmp_path, name, 'GLOBAL BODY AAAA', '1.0.2', 'CANDIDATE BODY BBBB', '1.0.5')
        m._cache_ttl = 0.0
        m.discover([g_root, c_root])

        # No `preview` key at all — the query token alone must trigger preview + the report.
        out = self._scan(m, {'query': name, 'sources': True})
        assert out.startswith('## Skill Preview: shadowed')
        assert '### Source & Shadow Copies' in out
        assert 'DIFFERS' in out

    def test_all_skill_paths_superset_and_zero_extra_parse(self, tmp_path):
        """G. Index memory + zero extra I/O: the multi-index keeps every on-disk copy
        (a superset of the first-wins _servable_index, incl. a disabled copy), discover()
        parses each file exactly once (the index is a byproduct), and get_skill_copies does
        not re-parse (it reads the cached parsed dicts)."""
        import agent_cascade.skills.manager as mgr_mod

        agents = tmp_path / 'agents' / 'global'
        glob_root = agents / 'skills'
        cand_root = agents / 'candidates'
        # 'shadowed': two copies (candidate wins serving). 'gone': a single DISABLED copy
        # that must still be indexed (it is servable, just not served).
        _write_skill_file_custom_body(glob_root, 'shadowed', 'GLOBAL BODY', '1.0.2', source='system')
        _write_skill_file_custom_body(cand_root, 'shadowed', 'CANDIDATE BODY', '1.0.5', source='user')
        _write_skill_file_custom_body(glob_root, 'gone', 'GONE DISABLED BODY', '1.0.0', source='system')
        n_files = 3

        m = make_hermetic_skill_manager(tmp_path)
        m._disabled_names = {'gone'}

        real_parse = mgr_mod.parse_skill_file
        counter = {'n': 0}

        def counting_parse(path):
            counter['n'] += 1
            return real_parse(path)

        m._cache_ttl = 0.0
        with patch.object(mgr_mod, 'parse_skill_file', counting_parse):
            m.discover([glob_root, cand_root])
            n_discover = counter['n']
            assert n_discover == n_files, (
                f'discover() must parse each file exactly once (multi-index is a byproduct): '
                f'{n_discover} != {n_files}')
            copies = m.get_skill_copies('shadowed')
            n_after_copies = counter['n']

        # get_skill_copies reads cached parsed dicts — zero new parse calls.
        assert n_after_copies == n_discover, 'get_skill_copies must not re-parse (zero extra I/O)'

        # Superset: the multi-index keeps BOTH copies of 'shadowed'; _servable_index keeps one.
        assert len(m._all_skill_paths.get('shadowed', [])) == 2
        assert m._servable_index.get('shadowed') is not None
        # A disabled copy is still indexed (servable, just not served).
        assert len(m._all_skill_paths.get('gone', [])) == 1
        # Exactly one copy of the shadowed name is flagged live (resolved against the registry).
        assert sum(1 for c in copies if c['is_live']) == 1

    def test_sources_caps_rendered_shadows_but_warns_across_all(
            self, hermetic_skill_manager, tmp_path):
        """When a name is shadowed more than _SHADOW_REPORT_MAX times, only that many
        copy lines render, but the WARNING still counts every differing shadow. The list
        is keyed by the shared frontmatter name, not the directory names."""
        m = hermetic_skill_manager
        agents = tmp_path / 'agents' / 'global'
        g_root = agents / 'skills'
        c_root = agents / 'candidates'
        # Live copy = candidate (highest priority).
        _write_skill_file_custom_body(c_root, 'caps', 'CANDIDATE BODY LIVE', '9.0.0', source='user')
        # 12 same-named system copies in DISTINCT directories, each with a distinct body.
        n_shadows = 12
        for i in range(n_shadows):
            d = g_root / f'sys{i:02d}'
            d.mkdir(parents=True, exist_ok=True)
            (d / 'SKILL.md').write_text(
                '---\n'
                'name: caps\n'
                f'description: caps shadow copy {i}\n'
                'version: "1.0.0"\n'
                'source: system\n'
                'triggers:\n  - test\n'
                f'---\nSYSTEM BODY {i}\n',
                encoding='utf-8')
        m._cache_ttl = 0.0
        m.discover([g_root, c_root])

        out = self._scan(m, {'preview': 'caps', 'sources': True})
        from agent_cascade.tools.custom.scan_skills import ScanSkills
        cap = ScanSkills._SHADOW_REPORT_MAX

        assert 'Shadow copies (12):' in out
        # Only `cap` shadow lines actually render (all differing → each carries the verdict).
        assert out.count(' — DIFFERS') == cap
        # The remainder is summarized with the correct plural ("copies" for 2 hidden).
        assert f'plus {n_shadows - cap} more shadow copies' in out
        # The WARNING counts EVERY differing shadow, not just the rendered slice.
        assert f'WARNING: {n_shadows} shadow copies differ' in out


# ===========================================================================
# 9. Skill Invalidation Phase 2 — adaptive count-cap rebalance pass
# ===========================================================================

def _rebalance_manager(tmp_path, skill_names):
    """Fresh manager (shared hermetic factory) + hermetic one-level skills tree (all servable).

    The factory resets the leaked ``_global_activity_turns`` clock to 0 (these tests assume a
    fresh frozen clock — see _age_out_all's precondition) and clears ``_metrics``/``_disabled_names``,
    matching the prior inline body. See plans/test_isolation_AUDIT_PLAN.md §3.1.
    """
    m = make_hermetic_skill_manager(tmp_path)
    root = tmp_path / 'skills'
    for name in skill_names:
        _write_skill_file(root, name)
    m._cache_ttl = 0.0
    m.discover([root])
    return m


def _migrate_once(m):
    """Run the schema-1.3 migration once so a later rebalance's internal migration is a
    no-op (it only fills *missing* fields) and will not clobber statuses we set afterwards."""
    m.rebalance_active_skills(k=1.0, min_cap=len(_active_names(m)), max_cap=len(_active_names(m)))


def _age_out_all(m: 'SkillManager', age_days: float = 400.0) -> None:
    """Age out every metrics entry's activity clock so NO skill is PROTECTED (Phase C).

    Phase C makes the fair window a hard eviction floor: an entry with no explicit
    ``last_activity_turn`` gets one stamped to the current counter at migration (D-SEED), which
    keeps it PROTECTED for one window. These legacy count-cap fixtures assert cap-driven
    eviction of freshly-migrated skills, so they must first age the store past the window — via
    the wall-clock fallback (counter stays 0) with a far-past ``last_used``. Idempotent; call
    after _migrate_once / _set_metrics, before the pass under test.

    NOTE: this only works when the turns clock is frozen at 0 (fresh manager). If the counter has
    been bumped, entries whose last_activity_turn < counter age by TURNS and stay PROTECTED —
    use explicit last_activity_turn stamps in that case (see _aged_entry).
    """
    now = time.time()
    with m._metrics_lock:
        for entry in m._metrics.values():
            if isinstance(entry, dict):
                entry['last_used'] = _iso_utc(now - age_days * 86400.0)


def _disable_after_migration(m, name):
    """Disable a skill via the public API AFTER migration so the flip survives rebalance's
    internal no-op migration (rebalance re-derives status from disk first; a post-migration
    disable sets both ``_disabled_names`` and the metrics status to inactive)."""
    ok, _ = m.disable_skill(name)
    assert ok


def _set_metrics(m, mapping):
    """Replace the metrics store under the lock (exact-case keys, lowercase names).

    NOTE: rebalance_active_skills() runs the schema-1.3 migration first, which re-derives
    ``status`` from disk for standard-location skills (D-A → active) and D-SEEDs any missing
    ``last_activity_turn`` to the current counter (Phase C fair window). Use this only to set
    *ranking* fields (loads/ratings/last_used) or non-servable statuses; use
    _disable_after_migration() to set an inactive status that must survive the pass.

    Phase C: entries with no explicit ``last_activity_turn`` are stamped to the current counter
    here so a later _age_out_all() (wall-clock fallback) can age them past the fair window —
    mirroring what migration's D-SEED does on the real path.
    """
    with m._metrics_lock:
        counter = m._global_activity_turns
        m._metrics = {k: dict(v, last_activity_turn=v.get('last_activity_turn', counter))
                      for k, v in mapping.items()}


def _active_names(m):
    with m._write_lock:
        return set(m._skills_registry.keys())


def _status_of(m, name):
    with m._metrics_lock:
        entry = m._metrics.get(name) or {}
        return entry.get('status', 'active') if isinstance(entry, dict) else 'active'


class TestSkillInvalidationRebalance:
    """Phase 2: adaptive count-cap pass (target math, determinism, D-A, never-raises)."""
    CACHE_GATE = False  # OFF-mode: the adaptive count-cap rebalance path

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path):
        self.tmp = tmp_path
        yield

    def test_rebalance_target_clamp_min_and_max(self):
        """Value-driven target: the floor sub-case evicts the USELESS junk down to raw(25); the
        ceiling sub-case honors max_cap=200 even when every skill is valuable.

        The active count now floats with N_valuable (BUG_0314): raw = round(k × n_valuable), and the
        eviction threshold is max(min_cap, min(max_cap, raw)). min_cap is a LOWER BOUND ON EVICTION,
        not a force-enable floor. A floor corpus of 25 USEFUL + 5 USELESS has n_valuable=25 (only the
        USEFUL count), so the cap retires the 5 USELESS (the absolute gate selects the same 5). The
        ceiling corpus of 300 USEFUL forces 100 evictions purely to honor max_cap, proving the ceiling
        applies even when nothing is junk. Aged fixtures via _bump_to(200) so the classes hold.
        """
        # Floor: 30 active = 25 USEFUL + 5 USELESS. n_valuable=25 → raw=25 ≥ min_cap(20) →
        # evict_threshold = 25 (the active count to evict DOWN TO). The 5 USELESS are absolute-gate
        # evicted and the cap budget independently selects the same 5 worst-ranked.
        floor_tmp = self.tmp / 'floor'
        floor_names = [f'f{i}' for i in range(30)]
        m = _rebalance_manager(floor_tmp, floor_names)
        _bump_to(m, 200)  # counter=200 ⇒ A=200 ≥ fair_window(50) ⇒ all aged (none PROTECTED)
        entries = {}
        for nm in floor_names[:25]:
            entries[nm] = _aged_entry(10, 9.0)   # USEFUL (valuable)
        for nm in floor_names[25:]:
            entries[nm] = _aged_entry(0, None)   # no loads/ratings → USELESS (absolute gate)
        _set_metrics(m, entries)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1000)
        assert s['n_qualified'] == 25
        assert s['n_valuable'] == 25             # only the 25 USEFUL are valuable (USELESS not)
        assert s['raw'] == 25
        assert s['evict_threshold'] == 25        # raw(25) ≥ min_cap → threshold = raw (clamped into [min,max])
        assert len(s['evicted']) == 5            # retire the 5 USELESS junk (gate ∩ cap budget = 5)
        assert s['target'] == 25                 # post-pass active count

        # Ceiling: N_valuable=300, k=1.0 → raw=300 > max_cap(200) → evict_threshold==200 (ceiling).
        # Isolated to its own subdir so the floor sub-case's on-disk files don't leak into this corpus
        # (the shared self.tmp skills dir would otherwise inflate n_servable + metrics). max_evictions
        # raised to 1000 so the D-SAFE cap doesn't truncate the 100 ceiling evictions this exercises.
        # All USEFUL → the 100 evictions are pure cap-budget (max_cap ceiling), no absolute-gate.
        ceiling_tmp = self.tmp / 'ceiling'
        ceiling_names = [f's{i}' for i in range(300)]
        m2 = _rebalance_manager(ceiling_tmp, ceiling_names)
        _bump_to(m2, 200)
        _set_metrics(m2, {nm: _aged_entry(10, 9.0) for nm in ceiling_names})  # all USEFUL (valuable)
        s2 = m2.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1000)
        assert s2['n_qualified'] == 300
        assert s2['n_valuable'] == 300           # all USEFUL
        assert s2['raw'] == 300
        assert s2['evict_threshold'] == 200      # ceiling-bounded at max_cap
        assert len(s2['evicted']) == 100         # honor max_cap: 300 - 200 (all valuable, none gate)
        assert s2['target'] == 200

    def test_rebalance_evicts_over_cap(self):
        """Over-cap by value: 30 USEFUL (valuable) + 10 USELESS (junk) → raw=30; the cap retires the
        10 USELESS (the gate selects the same 10) and every USEFUL survives active."""
        names = [f's{i:02d}' for i in range(40)]
        m = _rebalance_manager(self.tmp, names)
        _bump_to(m, 200)  # aged so classes hold (USEFUL survive, USELESS gate-evicted)
        # 30 USEFUL (valuable, survive), 10 USELESS junk (evicted).
        entries = {}
        for i in range(30):
            entries[names[i]] = _aged_entry(10, 9.0)   # USEFUL (valuable)
        for i in range(30, 40):
            entries[names[i]] = _aged_entry(0, None)   # USELESS junk (no loads/ratings → gate)
        _set_metrics(m, entries)

        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['n_qualified'] == 30
        assert s['n_valuable'] == 30          # only the USEFUL are valuable
        assert s['raw'] == 30
        # raw=30 ≥ min_cap(20) → evict_threshold = 30 (the ACTIVE count to evict DOWN TO).
        assert s['evict_threshold'] == 30
        assert s['active_before'] == 40
        assert len(s['evicted']) == 10  # retire the 10 USELESS junk (gate ∩ cap budget = 10)
        # The valuable (USEFUL) skills all survive.
        for nm in names[:30]:
            assert _status_of(m, nm) == 'active'
        for nm in s['evicted']:
            assert _status_of(m, nm) == 'inactive'
        # Exactly 30 active remain (the valuable corpus the cap evicts down to).
        assert len(_active_names(m)) == 30

    def test_rebalance_reenables_under_cap(self):
        """Under-cap re-enable admits VALUABLE inactive skills (§3.4): 3 active USEFUL + 2 disabled
        USEFUL (d,e) → reenable_target=5 refills to 5 by re-enabling BOTH valuable inactives."""
        names = ['a', 'b', 'c', 'd', 'e']
        m = _rebalance_manager(self.tmp, names)  # all 5 files exist → d/e not pruned as orphans
        _bump_to(m, 200)
        # All 5 are USEFUL (valuable). a,b,c stay active; d,e are disabled → inactive servable
        # re-enable candidates. Every one being USEFUL (not UNPROVEN) is what makes BOTH d,e eligible
        # under §3.4 — only VALUABLE inactive skills are re-enable candidates.
        entries = {nm: _aged_entry(10, 9.0) for nm in names}
        _set_metrics(m, entries)
        _disable_after_migration(m, 'd')
        _disable_after_migration(m, 'e')

        s = m.rebalance_active_skills(k=1.0, min_cap=5, max_cap=200)
        assert s['n_valuable'] == 5              # 3 active USEFUL + 2 servable-inactive USEFUL
        assert s['target'] == 5
        assert s['active_before'] == 3
        # Both valuable inactives (d, e) are re-enabled to reach reenable_target=5.
        assert set(s['reenabled']) == {'d', 'e'}
        assert _status_of(m, 'd') == 'active'
        assert _status_of(m, 'e') == 'active'
        assert len(_active_names(m)) == 5

    def test_rebalance_min_cap_floor(self):
        """min_cap is a LOWER BOUND ON EVICTION, not a force-enable floor.

        A tiny corpus (1 active USEFUL, raw=1 < min_cap=20) must NOT be padded up to 20 — there are
        no inactive candidates anyway, so nothing is re-enabled. min_cap only matters when evicting.
        """
        m = _rebalance_manager(self.tmp, ['a'])
        _bump_to(m, 200)
        _set_metrics(m, {'a': _aged_entry(10, 9.0)})  # USEFUL (valuable)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['n_qualified'] == 1
        assert s['n_valuable'] == 1            # the lone USEFUL is valuable
        assert s['raw'] == 1
        # Eviction is floored at min_cap (never evict below 20), but re-enable is bounded by the
        # servable corpus (n_servable=1) and raw(1) — so we never force-enable up to 20.
        assert s['evict_threshold'] == 20
        assert s['reenable_target'] == 1
        assert s['n_servable'] == 1
        assert s['evicted'] == [] and s['reenabled'] == []
        assert s['target'] == 1  # post-pass active count stays at the real corpus size

    def test_rebalance_tiny_corpus_not_forced_to_min_cap(self):
        """Regression: a 2-skill USEFUL corpus must NOT be padded to min_cap=20 nor pruned.

        min_cap is a lower bound on eviction, not a force-enable cap: 2 active USEFUL with no
        inactive candidates is a complete no-op even though min_cap(20) >> corpus size.
        """
        m = _rebalance_manager(self.tmp, ['a', 'b'])
        _bump_to(m, 200)
        _set_metrics(m, {nm: _aged_entry(10, 9.0) for nm in ('a', 'b')})  # both USEFUL (valuable)

        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['n_qualified'] == 2
        assert s['n_valuable'] == 2            # both USEFUL are valuable
        assert s['raw'] == 2
        # evict_threshold floored at min_cap(20), but active_before(2) < 20 → nothing evicted.
        assert s['evict_threshold'] == 20
        # reenable_target bounded by the servable corpus (2) and raw(2) → never 20.
        assert s['reenable_target'] == 2
        assert s['n_servable'] == 2
        assert s['evicted'] == []      # no eviction (2 < evict_threshold=20)
        assert s['reenabled'] == []    # no force-enable up to min_cap
        assert s['target'] == 2        # post-pass active count stays at the real corpus size

    def test_rebalance_full_corpus_no_ratchet(self):
        """Value no-ratchet (Q4): deactivating a valuable skill must NOT lower n_valuable, so the
        target stays stable. (Also satisfies the headline value-no-ratchet requirement, new test #6.)"""
        names = [f's{i:02d}' for i in range(30)]
        m = _rebalance_manager(self.tmp, names)
        _bump_to(m, 200)
        _set_metrics(m, {nm: _aged_entry(10, 9.0) for nm in names})  # 30 USEFUL (all valuable)

        s1 = m.rebalance_active_skills(k=1.0, min_cap=1, max_cap=200, max_evictions_per_pass=1000)
        # All 30 valuable → raw=30; there is no junk to retire, so the pass is a no-op at 30.
        assert s1['n_valuable'] == 30
        assert s1['raw'] == 30
        assert s1['evicted'] == []
        assert s1['target'] == 30

        # Deactivate one valuable skill (it stays servable+valuable on disk). n_valuable must NOT
        # ratchet down: serve_names = active ∪ servable-inactive, so the deactivated skill still counts.
        _disable_after_migration(m, 's00')
        s2 = m.rebalance_active_skills(k=1.0, min_cap=1, max_cap=200, max_evictions_per_pass=1000)
        assert s2['n_valuable'] == 30, 'n_valuable must not ratchet down after deactivating a valuable skill'
        assert s2['raw'] == 30
        assert s2['evicted'] == []
        # The deactivated valuable skill is re-enabled back toward raw(30) → the count settles at 30.
        assert s2['target'] == 30

    def test_rebalance_deterministic_ordering(self):
        """Value-driven determinism: 20 USELESS junk + 20 USEFUL valuable (all tied) → the raw target
        equals the 20 VALUABLE (NOT the min_cap floor), so the 20 USELESS are evicted deterministically
        and the 20 USEFUL survive. Identical on re-run.

        The raw target is 20 while min_cap is 5, so the threshold comes from RAW, not the floor — the
        eviction count is genuinely value-driven (non-coincidental), unlike the old floor-pinned case.
        """
        u_names = [f'u{i:02d}' for i in range(20)]   # USELESS junk (tied)
        g_names = [f'g{i:02d}' for i in range(20)]   # USEFUL valuable (tied)
        names = u_names + g_names
        m = _rebalance_manager(self.tmp, names)      # all 40 files exist → no orphan pruning
        _bump_to(m, 200)
        entries = {nm: _aged_entry(3, 5.0) for nm in u_names}          # USELESS (non-valuable, tied)
        entries.update({nm: _aged_entry(10, 9.0) for nm in g_names})   # USEFUL (valuable, tied)
        _set_metrics(m, entries)

        s1 = m.rebalance_active_skills(k=1.0, min_cap=5, max_cap=200, max_evictions_per_pass=1000)
        # n_valuable=20 → raw=20 (≠ min_cap=5, so the threshold comes from RAW, not the floor →
        # non-coincidental). The cap retires the 20 USELESS (the only non-valuable candidates).
        assert s1['n_valuable'] == 20
        assert s1['raw'] == 20
        assert s1['evict_threshold'] == 20
        assert s1['evicted'] == sorted(u_names)      # the 20 USELESS, name-ascending (worst-first)
        assert s1['target'] == 20                    # the 20 USEFUL survive

        # Re-run on an identical fresh store must yield the exact same evicted set.
        m2 = _rebalance_manager(self.tmp, names)
        _bump_to(m2, 200)
        _set_metrics(m2, entries)
        s2 = m2.rebalance_active_skills(k=1.0, min_cap=5, max_cap=200, max_evictions_per_pass=1000)
        assert s2['evicted'] == s1['evicted']

    def test_unrated_ranks_before_rated(self):
        """An unrated skill (-1.0) is evicted before any rated one, even a 0.0-rated one."""
        m = _rebalance_manager(self.tmp, ['unrated', 'zero'])
        # N_qualified=2 → target=min_cap=1. Only one slot: the rated (0.0) survives.
        entries = {
            'unrated': {'total_loads': 0, 'by_version': {}, 'status': 'active'},  # no ratings → USELESS (abs gate)
            'zero': {'total_loads': 0, 'by_version': {}, 'status': 'active',
                     'ratings': {'count': 2, 'sum': 3.0}},  # n=2 avg 1.5 → UNPROVEN (cap-only)
        }
        _set_metrics(m, entries)
        _age_out_all(m)

        s = m.rebalance_active_skills(k=1.0, min_cap=1, max_cap=200)
        assert s['target'] == 1
        assert 'unrated' in s['evicted']
        assert 'zero' not in s['evicted']
        assert _status_of(m, 'unrated') == 'inactive'
        assert _status_of(m, 'zero') == 'active'

    def test_da_non_servable_counts_in_qualified_but_not_reenabled(self):
        """D-A: a non-servable INACTIVE/-located skill counts in N_qualified but is excluded from the
        SERVE set (so it neither counts in n_valuable nor is auto-re-enabled — it needs a file move)."""
        m = SkillManager()
        m._metrics_file = self.tmp / 'skills-metrics.json'
        with m._metrics_lock:
            m._metrics = {}
        # Same clock leak as _rebalance_manager: __init__ read the real production store, so reset
        # the leaked counter before we age fixtures out via _bump_to + _aged_entry stamps.
        m._global_activity_turns = 0
        root = self.tmp / 'skills'
        _write_skill_file(root, 'servable-a')                    # one-level → servable
        _write_skill_file(root, 'retired-b', subdir='INACTIVE')  # deeper → non-servable
        m._cache_ttl = 0.0
        m.discover([root])

        _bump_to(m, 200)  # counter=200 ⇒ servable-a (last_activity_turn=0) is aged → USEFUL
        entries = {
            'servable-a': _aged_entry(10, 9.0),  # USEFUL (valuable)
            'retired-b': {'total_loads': 1, 'by_version': {}, 'status': 'inactive'},  # non-servable
        }
        _set_metrics(m, entries)

        s = m.rebalance_active_skills(k=1.0, min_cap=2, max_cap=200)
        # N_qualified counts BOTH (full corpus, incl. the non-servable retired-b) → 2.
        assert s['n_qualified'] == 2
        # n_valuable counts only SERVE-candidate skills → servable-a USEFUL only (retired-b non-servable
        # is absent from serve_names) → 1 → raw=1. This is the BUG_0314 distinction over n_qualified.
        assert s['n_valuable'] == 1
        assert s['raw'] == 1
        # Only servable-a is at a servable location (n_servable=1); reenable_target is bounded by
        # n_servable so the pass can never push the active count above what's actually servable.
        assert s['n_servable'] == 1
        assert s['reenable_target'] == 1
        # The non-servable retired-b is excluded from re-enable candidates (needs a file move), so
        # the post-pass active count is just servable-a → target=1.
        assert s['target'] == 1
        assert 'retired-b' not in s['reenabled']
        assert _status_of(m, 'retired-b') == 'inactive'

    def test_env_disabled_never_reenabled(self):
        """SKILLS_DISABLED (env) skills are never auto-re-enabled, even as top candidates."""
        m = _rebalance_manager(self.tmp, ['a', 'b'])
        _migrate_once(m)
        # Both qualified + active; then disable 'b' via the public API.
        entries = {
            'a': {'total_loads': 3, 'by_version': {}, 'status': 'active'},
            'b': {'total_loads': 9, 'by_version': {}, 'status': 'active'},  # top-ranked
        }
        _set_metrics(m, entries)
        _disable_after_migration(m, 'b')

        # Monkeypatch the module-level SKILLS_DISABLED so rebalance treats 'b' as env-disabled.
        import agent_cascade.skills.manager as mgr_mod
        original = list(mgr_mod.SKILLS_DISABLED)
        try:
            mgr_mod.SKILLS_DISABLED = ['b']
            s = m.rebalance_active_skills(k=1.0, min_cap=2, max_cap=200)
        finally:
            mgr_mod.SKILLS_DISABLED = original

        # 'b' is the only inactive candidate but is env-disabled → never re-enabled.
        assert 'b' not in s['reenabled']
        assert _status_of(m, 'b') == 'inactive'

    def test_rebalance_never_raises(self):
        """Any internal failure is swallowed: rebalance returns a dict and never raises."""
        m = _rebalance_manager(self.tmp, ['a'])
        # Force an internal step to blow up.
        m._migrate_metrics_to_v13 = lambda: (_ for _ in ()).throw(RuntimeError('boom'))
        result = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)  # must not raise
        assert isinstance(result, dict)
        assert 'target' in result and 'evicted' in result

    def test_rebalance_disabled_flag_noop(self):
        """When nothing to evict/re-enable (already at target), the pass is a no-op."""
        m = _rebalance_manager(self.tmp, ['a'])
        _set_metrics(m, {'a': {'total_loads': 1, 'by_version': {}, 'status': 'active'}})
        # min_cap=1, N_qualified=1 → target=1 == active count. No flips.
        s = m.rebalance_active_skills(k=1.0, min_cap=1, max_cap=200)
        assert s['evicted'] == [] and s['reenabled'] == []
        assert _status_of(m, 'a') == 'active'

    def test_compute_rebalance_preview_matches_and_is_side_effect_free(self):
        """compute_rebalance_preview returns the SAME value-driven math as a real rebalance pass AND
        mutates nothing (no status flips, no _disabled_names change, no metrics flush to disk)."""
        names = [f's{i:02d}' for i in range(30)]
        m = _rebalance_manager(self.tmp, names)
        _bump_to(m, 200)  # counter=200 ⇒ A=200 ≥ fair_window(50) ⇒ all aged (none PROTECTED)
        # 15 USEFUL (valuable) + 15 USELESS junk (no loads/ratings) → n_valuable=15, raw=15 < min_cap(20).
        entries = {}
        for i in range(15):
            entries[names[i]] = _aged_entry(10, 9.0)     # USEFUL (valuable)
        for i in range(15, 30):
            entries[names[i]] = _aged_entry(0, None)     # USELESS (no loads/ratings → gate)
        _set_metrics(m, entries)

        # Snapshot state BEFORE the preview so we can prove it is side-effect-free.
        with m._metrics_lock:
            metrics_before = _copy.deepcopy(m._metrics)
        disabled_before = set(m._disabled_names)
        store_file = m._metrics_file
        store_before = store_file.read_text(encoding='utf-8') if store_file.exists() else None

        # READ-ONLY preview (no migration, no mutation).
        p = m.compute_rebalance_preview(k=1.0, min_cap=20, max_cap=200)
        assert p['ok'] is True and 'error' not in p
        assert p['n_qualified'] == 15            # informational touched-count (only the USEFUL are loaded)
        assert p['n_valuable'] == 15             # only the 15 USEFUL are valuable (USELESS not)
        assert p['raw'] == 15
        assert p['evict_threshold'] == 20        # floored at min_cap (not raw=15)
        assert p['reenable_target'] == 15        # min(max_cap, raw, n_servable)=min(200,15,30)=15
        assert p['n_servable'] == 30
        assert p['active_count'] == 30           # all 30 start active

        # Prove the preview left EVERYTHING untouched (the core "read-only" guarantee).
        with m._metrics_lock:
            metrics_after = _copy.deepcopy(m._metrics)
        assert metrics_after == metrics_before          # no status flip, no counter change
        assert set(m._disabled_names) == disabled_before  # no disable/enable side effect
        store_after = store_file.read_text(encoding='utf-8') if store_file.exists() else None
        assert store_after == store_before              # no flush to disk

        # Real pass on an identical fresh manager → preview numbers match exactly (the "always
        # matches" guarantee). The value driver n_valuable is part of the parity now.
        m2 = _rebalance_manager(self.tmp / 'real', names)
        _bump_to(m2, 200)
        entries2 = {}
        for i in range(15):
            entries2[names[i]] = _aged_entry(10, 9.0)
        for i in range(15, 30):
            entries2[names[i]] = _aged_entry(0, None)
        _set_metrics(m2, entries2)
        s = m2.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['n_valuable'] == p['n_valuable'] == 15
        assert s['n_qualified'] == p['n_qualified']
        assert s['raw'] == p['raw']
        assert s['evict_threshold'] == p['evict_threshold']
        assert s['reenable_target'] == p['reenable_target']
        assert s['n_servable'] == p['n_servable']
        assert s['active_before'] == p['active_count']

    def test_compute_rebalance_preview_never_raises(self):
        """Any internal failure is swallowed: preview returns a dict with ok=False and never raises."""
        m = _rebalance_manager(self.tmp, ['a'])
        # Force the servable walk (the one I/O step) to blow up.
        m._servable_skill_names = lambda: (_ for _ in ()).throw(RuntimeError('boom'))
        p = m.compute_rebalance_preview(k=1.0, min_cap=20, max_cap=200)  # must not raise
        assert isinstance(p, dict)
        assert p['ok'] is False
        assert 'error' in p


# ===========================================================================
# Phase B — Score + Classify as PURE functions (research §5/§7/§8/§17)
# ===========================================================================

class TestSkillScoringPure:
    """skill_score / skill_classify / eviction_rank_key are pure, side-effect-free, and reproduce
    the research-doc worked numbers (§8) exactly. No fixtures needed — these take plain scalars."""

    # ------------------------------------------------------------------ score
    def test_score_reproduces_research_section8(self):
        """Regression anchor: every §8 worked case reproduces q̂, S (and class) to ~3 decimals."""
        # (name, n, avg, L, A) — A chosen so the documented class holds (fresh for case1, aged for the rest).
        cases = [
            ('brand-new',           1, 5.0,   1, 0),    # q̂≈5.000  S≈0.0588  PROTECTED
            ('perfect-rare',        2, 10.0,  2, 60),   # q̂≈6.429  S≈0.1422  UNPROVEN
            ('popular-bad',         30, 3.0,  30, 60),  # q̂≈3.286  S≈0.3208  BAD
            ('loaded-never-rated',  0, None,  50, 60),  # q̂=5.000  S==0.0    USELESS
            ('high-count-nearbase', 40, 5.1,  40, 60),  # q̂≈5.089  S≈0.5055  USELESS
            ('good-rare',           5, 8.0,   5, 60),   # q̂==6.5    S≈0.3021  USEFUL
            ('clearly-bad-low-n',   3, 2.0,   3, 60),   # q̂≈3.875  S≈0.1212  UNPROVEN
        ]
        expected = {
            'brand-new':           (5.000, 0.0588, CLASS_PROTECTED),
            'perfect-rare':        (6.429, 0.1422, CLASS_UNPROVEN),
            'popular-bad':         (3.286, 0.3208, CLASS_BAD),
            'loaded-never-rated':  (5.000, 0.0000, CLASS_USELESS),
            'high-count-nearbase': (5.089, 0.5055, CLASS_USELESS),
            'good-rare':           (6.500, 0.3021, CLASS_USEFUL),
            'clearly-bad-low-n':   (3.875, 0.1212, CLASS_UNPROVEN),
        }
        for name, n, avg, L, A in cases:
            sc = skill_score(n, avg, L, A)
            cls = skill_classify(n, avg, A)
            eq, es, ec = expected[name]
            assert round(sc['qhat'], 3) == eq, f"{name}: q̂ {sc['qhat']} != {eq}"
            assert round(sc['S'], 4) == es, f"{name}: S {sc['S']} != {es}"
            assert cls == ec, f"{name}: class {cls} != {ec}"

    def test_neutral_point_is_half(self):
        """Fully used (u→1), no waste (L<=n), fresh (A=0), q̂≈5 ⇒ S ≈ 0.5 (neutral midpoint)."""
        sc = skill_score(200, 5.0, 0, 0)   # u≈1-4e-11, w=1, r=1, q̂=(1000+25)/205≈4.976→S≈0.498
        assert abs(sc['S'] - 0.5) < 0.01
        # Exact neutral: pick n so q̂ is exactly 5 (avg=5) and u is effectively 1.
        sc2 = skill_score(1000, 5.0, 0, 0)
        assert abs(sc2['S'] - 0.5) < 1e-6

    def test_brand_new_low_score_and_loaded_never_zero(self):
        """Brand-new (n=1,avg=5,L=1,A=0) → low score; loaded-never-rated (n=0,L=50) → S==0.0."""
        assert 0.0 <= skill_score(1, 5.0, 1, 0)['score'] < 0.1
        assert skill_score(0, None, 50, 60)['S'] == 0.0   # u=0 ⇒ core is exactly zero

    def test_monotonic_in_n_for_fixed_quality(self):
        """For fixed quality (avg=5) and no waste, S is non-decreasing in n (usage drives the core)."""
        prev = -1.0
        for n in range(0, 61):
            s = skill_score(n, 5.0, n, 0)['S']
            assert s >= prev - 1e-12, f"S decreased at n={n}"
            prev = s

    def test_score_bounded_0_to_1(self):
        """Random grid over the full input space ⇒ score ∈ [0,1] and r_floor <= r <= 1."""
        import random
        rng = random.Random(20260921)
        for _ in range(5000):
            n = rng.randint(0, 60)
            avg = round(rng.uniform(0.0, 10.0), 1) if n > 0 else None
            L = rng.randint(0, 80)
            A = rng.randint(0, 1000)
            sc = skill_score(n, avg, L, A)
            assert 0.0 <= sc['score'] <= 1.0
            assert 0.5 <= sc['r'] <= 1.0          # r_floor=0.5 default
            assert 0.0 <= sc['u'] <= 1.0
            assert 0.0 < sc['w'] <= 1.0           # w>0 (exp never hits 0), ==1 when L<=n

    def test_recency_is_minor_tiebreaker(self):
        """r ∈ [0.5,1] only reduces the score; identical S with different A keeps class stable (§8 note)."""
        fresh = skill_score(1, 5.0, 1, 10)
        idle = skill_score(1, 5.0, 1, 400)
        assert fresh['S'] == idle['S']                       # core is time-stable
        assert fresh['score'] > idle['score']                # recency lowers the stale one
        assert fresh['score'] / idle['score'] <= (1.0 / 0.5) + 1e-9  # bounded by r_floor

    def test_pure_no_side_effects(self):
        """Repeated calls are deterministic and read only their arguments (no shared/global state)."""
        for _ in range(3):
            a = skill_score(7, 4.0, 9, 30)
            b = skill_classify(7, 4.0, 30)
            assert a == {'score': a['score'], 'S': a['S'], 'qhat': a['qhat'], 'u': a['u'], 'w': a['w'], 'r': a['r']}
            assert b in (CLASS_BAD, CLASS_PROTECTED, CLASS_USEFUL, CLASS_USELESS, CLASS_UNPROVEN)
        # Same inputs → byte-identical outputs across calls.
        assert skill_score(7, 4.0, 9, 30) == skill_score(7, 4.0, 9, 30)
        assert skill_classify(7, 4.0, 30) == skill_classify(7, 4.0, 30)

    # -------------------------------------------------------------- classify
    def test_each_class_hit_by_concrete_input(self):
        """Each of the 5 classes is reachable by a concrete (n, avg, A)."""
        assert skill_classify(1, 5.0, 0) == CLASS_PROTECTED       # fresh, no signal
        assert skill_classify(30, 3.0, 60) == CLASS_BAD           # high-n clearly-bad
        assert skill_classify(5, 8.0, 60) == CLASS_USEFUL         # q̂=6.5≥5.5 & n≥5
        assert skill_classify(1, 5.0, 60) == CLASS_USELESS        # neutral past window
        assert skill_classify(3, 2.0, 60) == CLASS_UNPROVEN       # bad but n<5

    def test_classify_precedence_bad_over_protected(self):
        """A young-but-proven-harmful skill (n≥5, q̂≤4.5, A<window) is BAD, not PROTECTED."""
        assert skill_classify(10, 3.0, 0) == CLASS_BAD            # A=0 < 50 but still BAD
        # Brand-new (n=1) can never be BAD — it fails n>=n_min regardless of quality/age.
        assert skill_classify(1, 1.0, 0) == CLASS_PROTECTED

    def test_useless_covers_low_and_high_count_neutral(self):
        """Both low-count-neutral and high-count-near-baseline are USELESS once past the window."""
        assert skill_classify(1, 5.0, 60) == CLASS_USELESS        # canonical (n=1, r=5) aged out
        assert skill_classify(40, 5.1, 60) == CLASS_USELESS       # confidently neutral

    def test_canonical_useless_baseline_window_flip(self):
        """The same (n=1, q̂=5) state is PROTECTED when fresh and USELESS once past the fair window."""
        assert skill_classify(1, 5.0, 20) == CLASS_PROTECTED      # A < 50
        assert skill_classify(1, 5.0, 50) == CLASS_USELESS        # A >= 50 (boundary)
        assert skill_classify(1, 5.0, 500) == CLASS_USELESS

    def test_classify_handles_none_avg_at_zero_n(self):
        """avg=None is valid when n==0 (shrinkage falls back to the pure prior q0)."""
        assert skill_classify(0, None, 60) == CLASS_USELESS       # q̂=q0=5 → neutral, aged out

    # ------------------------------------------------------- rank key ordering
    def test_rank_key_class_ordinal_ordering(self):
        """BAD(0) < USELESS(1) < UNPROVEN(2) < USEFUL(3) regardless of the score component."""
        # Give each class a deliberately "wrong" score to prove the ordinal dominates.
        keys = [
            eviction_rank_key(CLASS_BAD, 0.99, 'bad'),
            eviction_rank_key(CLASS_USELESS, 0.50, 'useless'),
            eviction_rank_key(CLASS_UNPROVEN, 0.25, 'unproven'),
            eviction_rank_key(CLASS_USEFUL, 0.01, 'useful'),
        ]
        assert keys == sorted(keys)
        # Explicit ordinal table.
        assert CLASS_ORDINAL == {CLASS_BAD: 0, CLASS_USELESS: 1, CLASS_UNPROVEN: 2, CLASS_USEFUL: 3}

    def test_rank_key_within_class_lower_score_first(self):
        """Within a single class, the lower score sorts first (score breaks intra-class ties)."""
        assert eviction_rank_key(CLASS_BAD, 0.10, 'a') < eviction_rank_key(CLASS_BAD, 0.40, 'b')
        # Name is the final stable tiebreak when scores are equal.
        assert eviction_rank_key(CLASS_USELESS, 0.3, 'alpha') < eviction_rank_key(CLASS_USELESS, 0.3, 'beta')

    def test_bad_below_useless_ordering_across_counts(self):
        """§17 guarantee: BAD ALWAYS ranks before USELESS across an n-grid (ordinal dominates)."""
        for n_bad in (5, 10, 20, 30, 40):
            bad = skill_score(n_bad, 3.0, n_bad, 0)              # high-n, clearly-bad
            assert skill_classify(n_bad, 3.0, 60) == CLASS_BAD
            for n_neut in (1, 2, 3):
                neut = skill_score(n_neut, 5.0, n_neut, 0)       # low-n, neutral
                assert skill_classify(n_neut, 5.0, 60) == CLASS_USELESS
                kb = eviction_rank_key(CLASS_BAD, bad['score'], f'bad{n_bad}')
                ku = eviction_rank_key(CLASS_USELESS, neut['score'], f'neut{n_neut}')
                assert kb < ku, f"BAD(n={n_bad}) must rank before USELESS(n={n_neut})"

    def test_section17_counterexample(self):
        """The exact §17 counterexample: S(BAD)=0.3208 > S(USELESS)=0.1106, yet BAD still ranks first."""
        bad = skill_score(30, 3.0, 30, 0)
        use = skill_score(2, 5.0, 2, 0)
        assert round(bad['S'], 4) == 0.3208
        assert round(use['S'], 4) == 0.1106
        assert bad['S'] > use['S']                              # raw score says the WRONG order...
        kb = eviction_rank_key(CLASS_BAD, bad['score'], 'bad')
        ku = eviction_rank_key(CLASS_USELESS, use['score'], 'useless')
        assert kb < ku                                          # ...but the rank key fixes it

    def test_protected_rejected_by_rank_key(self):
        """PROTECTED has no ordinal — handing it to eviction_rank_key raises KeyError by design."""
        with pytest.raises(KeyError):
            eviction_rank_key(CLASS_PROTECTED, 0.1, 'protected')


# ===========================================================================
# Phase A — Persisted Cumulative Activity-Turn Counter (research §15)
# ===========================================================================

class TestActivityClock:
    """Durable global_activity_turns + per-skill last_activity_turn + conservative age helper."""

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path):
        self.tmp = tmp_path
        yield

    def test_bump_advances_persisted_counter(self):
        """bump increments the durable counter and it survives a reload (restart persistence)."""
        m = _rebalance_manager(self.tmp, ['a'])
        for _ in range(7):
            m.bump_activity_turn()
        assert m._global_activity_turns == 7

        # Force a flush, then simulate a restart by loading the on-disk store into a fresh manager.
        m._flush_metrics_to_disk()
        store = _read_store(m._metrics_file)
        assert store['global_activity_turns'] == 7

        m2 = SkillManager()
        m2._metrics_file = m._metrics_file
        m2._load_metrics()
        assert m2._global_activity_turns == 7  # survived restart

    def test_record_rating_stamps_last_activity_turn(self):
        """A rating resets the skill's clock to the current global counter (D-ACT)."""
        m = _rebalance_manager(self.tmp, ['a'])
        for _ in range(10):
            m.bump_activity_turn()
        assert m._global_activity_turns == 10

        m.record_rating('a', 8.0)
        with m._metrics_lock:
            lat = m._metrics['a'].get('last_activity_turn')
        assert lat == 10

    def test_load_stamps_last_activity_turn(self):
        """BUG_0404 Phase 1: a DELIBERATE load (agent_selected=True) resets the activity clock to
        the current global counter and stamps the usage-keyed ``last_load_turn``.

        Replaces the old ``test_load_does_not_stamp_clock``. The auto-load case is covered by the
        negative counterpart ``test_auto_load_does_not_stamp_clock``."""
        m = _rebalance_manager(self.tmp, ['a'])
        for _ in range(4):
            m.bump_activity_turn()
        assert m._global_activity_turns == 4
        m._increment_load_count('a', '1.0.0', agent_selected=True)
        with m._metrics_lock:
            lat = m._metrics['a'].get('last_activity_turn')
            llt = m._metrics['a'].get('last_load_turn')
        assert lat == 4, 'a deliberate load must refresh last_activity_turn to the current turn'
        assert llt == 4, 'a deliberate load must stamp last_load_turn to the current turn'

    def test_load_keeps_unrated_skill_in_fair_window(self):
        """BUG_0404 root cause (end-to-end): a heavily-loaded-but-never-rated skill must NOT age
        into USELESS/eviction from the activity clock alone.

        Seed an aged entry (``last_activity_turn=0``), advance the global clock past the fair
        window, and confirm it classifies USELESS — that is the bug. A deliberate load then pulls
        the clock back to the counter → activity-age 0 → PROTECTED again. Genuinely fails on
        unfixed code: without the load stamp the clock stays at 0, so A stays past the window and
        the unrated skill (q̂ == q0) is USELESS, never PROTECTED."""
        m = _rebalance_manager(self.tmp, ['a'])
        with m._metrics_lock:
            m._metrics['a'] = {'total_loads': 5, 'by_version': {'1.0.0': 5},
                               'status': 'active', 'last_activity_turn': 0}
        for _ in range(60):  # 60 > SKILL_FAIR_WINDOW_TURNS (50)
            m.bump_activity_turn()

        now = time.time()
        with m._metrics_lock:
            gt = m._global_activity_turns
            aged = dict(m._metrics['a'])
        aged_age = m._activity_age(aged, gt, now)
        # The bug state, before the load: aged past the window, an unrated skill is USELESS.
        assert aged_age >= 50
        assert skill_classify(0, None, aged_age, fair_window_turns=50) == CLASS_USELESS

        # The fix: a deliberate load refreshes the clock, bringing A back inside the window.
        m._increment_load_count('a', '1.0.0', agent_selected=True)
        with m._metrics_lock:
            entry = dict(m._metrics['a'])
        age = m._activity_age(entry, gt, now)
        assert age == 0, 'load must reset activity-age to 0 (A = global_turns - last_activity_turn)'
        cls = skill_classify(0, None, age, fair_window_turns=50)
        assert cls == CLASS_PROTECTED, f'loaded skill must stay PROTECTED in its window, got {cls}'

    def test_auto_load_does_not_stamp_clock(self):
        """BUG_0404 Phase 1 (scope): an AUTO load (agent_selected=False) must NOT refresh the
        activity clock. Only deliberate loads earn the fair-window refresh; auto-load-only skills
        must keep aging to USELESS so the active set does not bloat.

        Successor to ``test_load_does_not_stamp_clock``, correctly scoped. Seed a deliberate-load
        stamp at turn 5, advance the clock to 10, then AUTO-load and confirm both stamps stay at 5
        (not refreshed to 10). Fails if a load refreshes the clock unconditionally."""
        m = _rebalance_manager(self.tmp, ['a'])
        for _ in range(5):
            m.bump_activity_turn()
        m._increment_load_count('a', '1.0.0', agent_selected=True)   # deliberate → stamps at 5
        with m._metrics_lock:
            seeded_lat = m._metrics['a'].get('last_activity_turn')
            seeded_llt = m._metrics['a'].get('last_load_turn')
        assert seeded_lat == 5 and seeded_llt == 5, 'precondition: deliberate load must stamp both'
        for _ in range(5):
            m.bump_activity_turn()                                    # clock now 10
        m._increment_load_count('a', '1.0.0', agent_selected=False)   # AUTO load
        with m._metrics_lock:
            lat = m._metrics['a'].get('last_activity_turn')
            llt = m._metrics['a'].get('last_load_turn')
        assert lat == 5, f'auto load must NOT refresh last_activity_turn (expected 5, got {lat!r})'
        assert llt == 5, f'auto load must NOT refresh last_load_turn (expected 5, got {llt!r})'

    def test_age_idle_break_invariance(self):
        """Idle adds zero turns (A frozen); bumping advances A by exactly the bumped count."""
        m = _rebalance_manager(self.tmp, ['a'])
        for _ in range(30):
            m.bump_activity_turn()
        m.record_rating('a', 5.0)  # A == 0 (rated at counter=30)

        now = time.time()
        with m._metrics_lock:
            entry = dict(m._metrics['a'])
            gt = m._global_activity_turns
        assert m._activity_age(entry, gt, now) == 0  # idle → frozen at 0

        for _ in range(50):
            m.bump_activity_turn()
        with m._metrics_lock:
            entry = dict(m._metrics['a'])
            gt = m._global_activity_turns
        assert m._activity_age(entry, gt, now) == 50  # +50 turns → A == 50

    def test_rollout_seed_gives_fresh_window(self):
        """D-SEED: pre-existing skills with last_activity_turn=None are seeded to the counter."""
        m = _rebalance_manager(self.tmp, ['a'])
        for _ in range(12):
            m.bump_activity_turn()
        # Pre-existing skill record with no activity stamp yet (old schema shape).
        with m._metrics_lock:
            m._metrics['a'] = {'total_loads': 3, 'by_version': {}, 'status': 'active'}

        m._migrate_metrics_to_v13()  # first-upgrade migration seeds the missing clock

        now = time.time()
        with m._metrics_lock:
            entry = dict(m._metrics['a'])
            gt = m._global_activity_turns
        assert entry.get('last_activity_turn') == 12
        assert m._activity_age(entry, gt, now) == 0  # fresh window → PROTECTED

    def test_rollout_seed_is_idempotent(self):
        """D-SEED re-run must not clobber an existing last_activity_turn."""
        m = _rebalance_manager(self.tmp, ['a'])
        for _ in range(5):
            m.bump_activity_turn()
        m.record_rating('a', 6.0)  # stamps last_activity_turn == 5
        with m._metrics_lock:
            first = m._metrics['a']['last_activity_turn']
        assert first == 5

        for _ in range(9):
            m.bump_activity_turn()  # counter now 14
        m._migrate_metrics_to_v13()  # second migration run

        with m._metrics_lock:
            lat = m._metrics['a']['last_activity_turn']
        assert lat == first  # NOT re-seeded to the new (14) counter

    def test_wallclock_fallback_when_counter_zero(self):
        """D-FALLBACK: counter==0 + past last_used → bounded wall-clock age (>0, rate-bounded)."""
        m = _rebalance_manager(self.tmp, ['a'])
        assert m._global_activity_turns == 0  # never bumped
        # last_used 2 hours in the past; no activity stamp (old-shape record).
        with m._metrics_lock:
            m._metrics['a'] = {'total_loads': 1, 'by_version': {}, 'status': 'active',
                               'last_used': _iso_utc(time.time() - 2 * 3600)}

        now = time.time()
        from agent_cascade.settings import SKILL_WALLCLOCK_SECONDS_PER_TURN
        age = m._activity_age(dict(m._metrics['a']), 0, now)
        assert age > 0  # wall-clock path engaged
        assert age <= int((2 * 3600) / SKILL_WALLCLOCK_SECONDS_PER_TURN) + 1  # bounded by rate

    def test_age_protected_when_counter_zero_and_no_last_used(self):
        """Safest case: counter==0 and no last_used → A == 0 (PROTECTED, never mass-evict)."""
        m = _rebalance_manager(self.tmp, ['a'])
        now = time.time()
        assert m._activity_age({'total_loads': 0}, 0, now) == 0

    def test_bump_no_per_turn_io_and_reaches_threshold(self):
        """A single sub-threshold bump does no disk I/O; the counter still advances in-memory.

        The "never breaks the loop" guarantee lives at the engine hook (try/except around
        ``sm.bump_activity_turn()``), not inside the manager — _flush_metrics_to_disk already
        swallows its own I/O errors internally, so we verify the no-hot-path contract here.
        """
        m = _rebalance_manager(self.tmp, ['a'])
        assert not m._metrics_file.exists()  # fresh store
        for i in range(1, 5):  # below threshold (4 < 5) → no flush, no file written
            m.bump_activity_turn()
        assert not m._metrics_file.exists()  # no per-turn I/O
        assert m._global_activity_turns == 4

        m.bump_activity_turn()  # 5th bump hits threshold → flushes (writes the file)
        assert m._global_activity_turns == 5
        assert m._metrics_file.exists()  # batched flush fired exactly at threshold


# ===========================================================================
# Phase D — Soft-Eviction Loadability Prerequisite (research §16 / plan §5)
# ===========================================================================

class TestSoftEvictionLoadability:
    """An evicted (registry-removed, inactive) skill stays loadable via the servable-disk
    fallback in ``load_full_instructions`` — without being re-added to the active registry."""

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path):
        self.tmp = tmp_path
        yield

    def _evicted_manager(self, skill_names):
        """Hermetic manager whose named skills are all SOFT-EVICTED: on disk at a servable
        location but excluded from the active registry (``_disabled_names`` + status=inactive),
        exactly as ``disable_skill`` leaves them after discovery filters them out."""
        m = _rebalance_manager(self.tmp, skill_names)  # discover → all in registry
        for name in skill_names:
            ok, _ = m.disable_skill(name)  # adds to _disabled_names + status=inactive
            assert ok
            m._cache_ttl = 0.0
            m.discover([m._skill_paths[0]])  # re-scan → evicted skills dropped from registry
        return m

    def test_evicted_skill_still_loadable_from_disk(self):
        """A soft-evicted skill (absent from registry, present in servable corpus) loads."""
        m = self._evicted_manager(['bravo'])
        with m._write_lock:
            assert 'bravo' not in m._skills_registry  # confirms it is actually evicted
        body = m.load_full_instructions('bravo')
        assert body is not None
        assert '# Body' in body

    def test_evicted_skill_counts_a_load(self):
        """Loading an evicted skill with count_load=True increments total_loads (plan §5.3)."""
        m = self._evicted_manager(['charlie'])
        with m._metrics_lock:
            before = (m._metrics.get('charlie') or {}).get('total_loads', 0)
        body = m.load_full_instructions('charlie', count_load=True)
        assert body is not None
        with m._metrics_lock:
            after = (m._metrics.get('charlie') or {}).get('total_loads', 0)
        assert after == before + 1

    def test_evicted_skill_not_readded_to_registry(self):
        """The fallback only loads instructions — it must NOT re-add the skill to the registry."""
        m = self._evicted_manager(['delta'])
        body = m.load_full_instructions('delta')
        assert body is not None
        with m._write_lock:
            assert 'delta' not in m._skills_registry  # still absent after load
        assert 'delta' in m._disabled_names  # still disabled
        assert _status_of(m, 'delta') == 'inactive'  # status unchanged

    def test_unknown_skill_still_returns_none(self):
        """A name that is neither in the registry nor in the servable corpus → None (no over-broadening)."""
        m = self._evicted_manager(['echo'])
        assert m.load_full_instructions('does-not-exist-anywhere') is None

    def test_case_insensitive_evicted_fallback(self):
        """The disk fallback matches case-insensitively, like the registry path."""
        m = self._evicted_manager(['Foxtrot'])
        body = m.load_full_instructions('fOxTrot')  # mixed case, not in registry
        assert body is not None
        assert '# Body' in body

    def test_non_servable_evicted_skill_returns_none(self):
        """A skill only reachable deeper (e.g. under INACTIVE/) is NOT servable → still None."""
        m = _rebalance_manager(self.tmp, ['golf'])
        root = m._skill_paths[0]
        # Move golf out of the one-level servable location into a deeper subfolder.
        (root / 'INACTIVE' / 'golf').mkdir(parents=True, exist_ok=True)
        import shutil as _shutil
        _shutil.move(str(root / 'golf'), str(root / 'INACTIVE' / 'golf'))
        m._cache_ttl = 0.0
        m.discover([root])  # now golf is not discovered at all (deeper than one level)
        with m._write_lock:
            assert 'golf' not in m._skills_registry
        assert 'golf' not in m._servable_skill_names()  # deeper → not servable
        assert m.load_full_instructions('golf') is None  # no over-broadening to deep locations


# ===========================================================================
# Phase C — OR-composition + class-ordinal eviction ordering + PROTECTED exclusion
#             + D-SAFE safety cap + read-only per-skill preview parity
# ===========================================================================

def _aged_entry(n: int, avg, L: int = None, last_activity_turn: int = 0, age_days: float = 400.0):
    """Build a schema-1.3 metrics entry with an explicit activity clock stamp.

    ``last_activity_turn=0`` + counter advanced past the fair window ⇒ A ≥ window (aged out);
    pass ``last_activity_turn=<counter>`` for PROTECTED (A < window). ``last_used`` is set far in
    the past so that EVEN IF the turns clock is unavailable (counter == 0 → wall-clock fallback),
    A still exceeds the fair window and the entry is NOT PROTECTED — the fixtures stay robust to
    either clock path.
    """
    ratings = {'count': n, 'sum': round(avg * n, 4), 'latest': avg, 'last_version': ''} if n else None
    return {
        'total_loads': L if L is not None else n,
        'by_version': {},
        'status': 'active',
        'ratings': ratings,
        'last_used': _iso_utc(time.time() - age_days * 86400.0),
        'last_activity_turn': last_activity_turn,
    }


def _bump_to(m, n: int) -> None:
    """Advance the durable activity counter to exactly ``n`` (from its current value)."""
    for _ in range(n - m._global_activity_turns):
        m.bump_activity_turn()


class TestSkillScoringRebalance:
    """Phase C: OR-composition, PROTECTED exclusion, class-ordinal ordering, D-SAFE cap, preview parity."""
    CACHE_GATE = False  # OFF-mode: rebalance count-cap/scoring path

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path):
        self.tmp = tmp_path
        yield

    # ------------------------------------------------------------------ OR-composition
    def test_bad_evicted_under_cap_headroom(self):
        """§9 gap fix: at K=1.0 the cap evicts NOTHING (active ≤ threshold), yet a BAD skill is
        still removed by the absolute gate."""
        names = ['bad', 'good']
        m = _rebalance_manager(self.tmp, names)
        _bump_to(m, 200)  # counter=200 ⇒ last_activity_turn=0 → A=200 ≥ fair_window(50)
        entries = {
            'bad': _aged_entry(10, 2.0),   # q̂=(20+25)/15≈3.33 ≤ 4.5, n≥5 → BAD (even if young)
            'good': _aged_entry(5, 8.0),   # q̂=6.5 ≥ 5.5, n≥5 → USEFUL
        }
        _set_metrics(m, entries)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['n_qualified'] == 2 and s['n_valuable'] == 1 and s['raw'] == 1  # only 'good' USEFUL is valuable
        assert s['evict_threshold'] == 20          # min_cap floor ⇒ cap budget = 0
        assert s['evicted'] == ['bad']             # absolute gate, not the cap
        assert s['evicted_absolute_gate'] == ['bad']
        assert s['evicted_cap_only'] == []
        assert _status_of(m, 'bad') == 'inactive'
        assert _status_of(m, 'good') == 'active'

    def test_useless_past_window_evicted_under_headroom(self):
        """A neutral (|q̂−5|≤δ_q) skill past its fair window is USELESS → absolute-gate eviction
        even with full cap headroom."""
        m = _rebalance_manager(self.tmp, ['neutral'])
        _bump_to(m, 200)
        _set_metrics(m, {'neutral': _aged_entry(3, 5.0)})  # q̂=5.0, A=200 → USELESS (not BAD: n<5)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['evicted'] == ['neutral']
        assert s['evicted_absolute_gate'] == ['neutral']

    # ------------------------------------------------------------------ PROTECTED exclusion
    def test_protected_never_evicted_even_over_cap(self):
        """A fresh skill (A < fair_window) is immune to BOTH gates: the cap draws from
        non-PROTECTED candidates only, and the absolute gate skips it entirely."""
        names = ['fresh', 'stale1', 'stale2']
        m = _rebalance_manager(self.tmp, names)
        _bump_to(m, 100)
        entries = {
            # Aged-out neutral skills (A=100 ≥ 50) → USELESS: absolute-gate candidates.
            'stale1': _aged_entry(3, 5.0),
            'stale2': _aged_entry(3, 5.0),
            # Rated at counter=100 → A=0 < 50 → PROTECTED (neutral quality, not BAD).
            'fresh': _aged_entry(3, 5.0, last_activity_turn=100),
        }
        _set_metrics(m, entries)
        s = m.rebalance_active_skills(k=1.0, min_cap=1, max_cap=200)
        assert 'fresh' not in s['evicted']          # PROTECTED: immune to cap AND absolute gate
        assert set(s['evicted']) == {'stale1', 'stale2'}  # both USELESS-past-window evicted
        assert _status_of(m, 'fresh') == 'active'

    def test_young_but_bad_is_evicted(self):
        """BAD beats PROTECTED (precedence §7): a young skill with n≥n_min and q̂≤4.5 is evicted
        even though its fair window has not expired."""
        m = _rebalance_manager(self.tmp, ['youngbad'])
        _bump_to(m, 30)  # counter=30 < fair_window(50) ⇒ A=30 would be PROTECTED if not BAD
        _set_metrics(m, {'youngbad': _aged_entry(6, 2.0)})  # q̂=(12+25)/11≈3.36 ≤ 4.5, n≥5 → BAD
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['evicted'] == ['youngbad']
        assert s['class_counts'][CLASS_BAD] == 1

    # ------------------------------------------------------------------ ordering
    def test_bad_before_useless_ordering(self):
        """§17 counterexample: BAD(n=30, S≈0.32) outscores USELESS(n=2, S≈0.11), yet the
        class ordinal makes BAD evict FIRST in the ordered list."""
        names = ['badhi', 'uselesslo']
        m = _rebalance_manager(self.tmp, names)
        _bump_to(m, 200)
        entries = {
            'badhi': _aged_entry(30, 3.0),     # BAD, high volume → higher raw score
            'uselesslo': _aged_entry(2, 5.0),  # USELESS, low volume → lower raw score
        }
        _set_metrics(m, entries)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['evicted'] == ['badhi', 'uselesslo']  # BAD strictly before USELESS

    def test_max_evictions_per_pass_caps_mass_eviction(self):
        """D-SAFE: with many absolute-gate candidates and max_evictions_per_pass=2, exactly the
        top-2 by rank key are evicted (BAD first, then lowest-scored USELESS)."""
        names = [f'b{i}' for i in range(4)] + ['n1', 'n2']
        m = _rebalance_manager(self.tmp, names)
        _bump_to(m, 200)
        entries = {nm: _aged_entry(10, 2.0) for nm in names[:4]}   # 4× BAD
        entries['n1'] = _aged_entry(3, 5.0)                        # USELESS
        entries['n2'] = _aged_entry(3, 5.0)                        # USELESS
        _set_metrics(m, entries)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=2)
        assert len(s['evicted']) == 2
        assert s['evicted'][0] in ('b0', 'b1', 'b2', 'b3')         # a BAD is always first
        assert all(nm.startswith('b') for nm in s['evicted'])      # both slots go to BADs

    def test_max_evictions_per_pass_zero_disables_all_eviction(self):
        """D-SAFE rollback gate (plan §7): max_evictions_per_pass=0 disables BOTH gates — the
        absolute gate AND the cap — so a misconfigured corpus can never be mass-evicted. The
        master switch ``skill_auto_invalidate_enabled`` (pool level) is the full-off gate; this
        cap is the bounded gate."""
        names = ['bad', 'neutral']
        m = _rebalance_manager(self.tmp, names)
        _bump_to(m, 200)
        entries = {'bad': _aged_entry(10, 2.0), 'neutral': _aged_entry(3, 5.0)}
        _set_metrics(m, entries)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=0)
        assert s['evicted'] == []   # both gates bounded to zero evictions
        assert _status_of(m, 'bad') == 'active'
        assert _status_of(m, 'neutral') == 'active'

    def test_master_switch_off_is_pool_level_gate(self):
        """The master switch lives at pool/core.py (it decides whether to LAUNCH the rebalance
        thread at all), not inside the manager — so "switch off" = the pass never runs. This
        documents the gate location: the manager's absolute gate cannot be toggled independently;
        max_evictions_per_pass=0 is the bounded alternative (see sibling test)."""
        # The pool reads `skill_auto_invalidate_enabled` from llm_cfg before launching the thread
        # (pool/core.py); when False, rebalance_active_skills is never called. We assert the
        # branch exists in the source so a refactor that moves/removes the gate is caught here.
        import agent_cascade.pool.core as core_mod
        src = Path(core_mod.__file__).read_text(encoding='utf-8')
        assert 'skill_auto_invalidate_enabled' in src

    # ------------------------------------------------------------------ never-raises
    def test_rebalance_never_raises_with_scoring(self):
        """A scoring-path failure is swallowed: summary returned, no raise (extends the existing
        never-raises contract to the Phase C code path)."""
        m = _rebalance_manager(self.tmp, ['a'])
        _bump_to(m, 10)
        _set_metrics(m, {'a': _aged_entry(3, 5.0)})
        m._classify_active = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('boom'))
        result = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)  # must not raise
        assert isinstance(result, dict)
        assert 'target' in result and 'evicted' in result

    # ------------------------------------------------------------------ preview parity
    def _parity_fixture(self, base: Path):
        """Identical fresh manager + identical metrics (aged BAD/USELESS + PROTECTED)."""
        names = ['bad', 'useless', 'protected']
        m = _rebalance_manager(base, names)
        _bump_to(m, 200)
        entries = {
            'bad': _aged_entry(10, 2.0),                        # BAD (q̂≈3.33)
            'useless': _aged_entry(3, 5.0),                     # USELESS past window
            'protected': _aged_entry(3, 5.0, last_activity_turn=200),  # A=0 → PROTECTED
        }
        _set_metrics(m, entries)
        return m, names

    def test_preview_per_skill_matches_real_pass(self):
        """Preview == real pass: same per-skill class/score and the SAME projected eviction list
        (OR-composition + D-SAFE cap included), on identical fresh managers."""
        m1, _ = self._parity_fixture(self.tmp / 'preview')
        p = m1.compute_rebalance_preview(k=1.0, min_cap=20, max_cap=200)
        assert p['ok'] is True and 'error' not in p

        # Per-skill breakdown present + correct classes.
        by_name = {row['name']: row for row in p['skills']}
        assert set(by_name) == {'bad', 'useless', 'protected'}
        assert by_name['bad']['class'] == CLASS_BAD
        assert by_name['useless']['class'] == CLASS_USELESS
        assert by_name['protected']['class'] == CLASS_PROTECTED
        assert p['class_counts'][CLASS_BAD] == 1
        assert p['class_counts'][CLASS_PROTECTED] == 1

        # Now a REAL pass on an identical fresh manager.
        m2, _ = self._parity_fixture(self.tmp / 'real')
        s = m2.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)

        # Projected evictions == actual evictions (order included: BAD before USELESS).
        assert p['would_evict'] == s['evicted'] == ['bad', 'useless']
        assert p['would_evict_absolute_gate'] == s['evicted_absolute_gate']
        assert p['would_evict_cap_only'] == s['evicted_cap_only']

        # Per-skill class/score match between preview and the real pass's inputs.
        with m2._metrics_lock:
            for nm, row in by_name.items():
                r_ = (m2._metrics[nm].get('ratings') or {})
                n = r_.get('count', 0)
                avg = (r_['sum'] / n) if n else None
                L = m2._metrics[nm].get('total_loads', 0)
                A = m2._activity_age(m2._metrics[nm], m2._global_activity_turns, time.time())
                assert row['class'] == skill_classify(n, avg, A)
                assert abs(row['score'] - round(skill_score(n, avg, L, A)['score'], 4)) < 1e-9

    def test_preview_is_side_effect_free(self):
        """The Phase C preview mutates NOTHING: no status flips, no _disabled_names change, no
        flush to disk (no migration ran — parity holds because migration is idempotent over an
        already-migrated store; the fixtures here are migrated via _bump_to's flush cadence)."""
        m, names = self._parity_fixture(self.tmp / 'side')
        # Ensure a real on-disk store exists so "no flush" is observable.
        m._flush_metrics_to_disk()

        with m._metrics_lock:
            metrics_before = _copy.deepcopy(m._metrics)
        disabled_before = set(m._disabled_names)
        counter_before = m._global_activity_turns
        store_before = m._metrics_file.read_text(encoding='utf-8')

        p = m.compute_rebalance_preview(k=1.0, min_cap=20, max_cap=200)
        assert p['ok'] is True and p['would_evict'] == ['bad', 'useless']

        with m._metrics_lock:
            metrics_after = _copy.deepcopy(m._metrics)
        assert metrics_after == metrics_before                # no status flip, no counter change
        assert set(m._disabled_names) == disabled_before      # no disable/enable side effect
        assert m._global_activity_turns == counter_before     # clock untouched
        store_after = m._metrics_file.read_text(encoding='utf-8')
        assert store_after == store_before                    # no flush to disk

    def test_preview_never_raises_with_scoring(self):
        """Any scoring-path failure in the preview is swallowed (ok=False + error, no raise)."""
        m = _rebalance_manager(self.tmp / 'boom', ['a'])
        _bump_to(m, 10)
        _set_metrics(m, {'a': _aged_entry(3, 5.0)})
        m._classify_active = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('boom'))
        p = m.compute_rebalance_preview(k=1.0, min_cap=20, max_cap=200)  # must not raise
        assert isinstance(p, dict)
        assert p['ok'] is False and 'error' in p


# ===========================================================================
# Always-protected (unremovable) meta-skill set — feature: skill_always_protected
# ===========================================================================

def _bad_metrics_entry(n=10, avg=2.0):
    """A metrics entry whose metrics classify BAD under default scoring (n>=n_min=5 and q̂<=4.5).

    With n=10, avg=2.0: q̂=(10*2 + 5*5)/(10+5)=(20+25)/15≈3.33 ≤ 4.5 → BAD even if young.
    """
    return {'total_loads': n, 'by_version': {}, 'status': 'active',
            'ratings': {'count': n, 'sum': round(avg * n, 4), 'latest': avg, 'last_version': ''}}


def _fake_pool(llm_cfg):
    """A minimal stand-in for the pool back-reference (SkillManager.pool)."""
    p = type('_FakePool', (), {})()
    p.llm_cfg = llm_cfg
    return p


class TestAlwaysProtectedSkills:
    """Meta/process skills that must NEVER be evicted, even when their metrics classify BAD.

    The single injection point is ``_classify_active`` (shared by the real rebalance pass AND the
    read-only preview), which forces ``cls = CLASS_PROTECTED`` for any name in the always-protected
    set. Because both paths build their eviction candidate set from ``class != CLASS_PROTECTED``, a
    forced-PROTECTED skill is unreachable by EITHER gate (absolute OR count-cap)."""
    CACHE_GATE = False  # OFF-mode: protection/eviction owned by rebalance when cache is OFF

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path):
        self.tmp = tmp_path
        yield

    # ------------------------------------------------------------------ parser
    def test_parse_default_is_exactly_the_constant(self):
        from agent_cascade.settings import parse_skill_always_protected, SKILL_ALWAYS_PROTECTED_DEFAULT
        expected = {t.strip().lower() for t in SKILL_ALWAYS_PROTECTED_DEFAULT.split(',') if t.strip()}
        assert parse_skill_always_protected(None) == expected
        # The default constant is the comma-separated seed string (may grow, never shrink).
        assert SKILL_ALWAYS_PROTECTED_DEFAULT.split(',') == [
            t.strip().lower() for t in SKILL_ALWAYS_PROTECTED_DEFAULT.split(',')]
        assert {'self-augmentation', 'project-memory-writing',
                'bug-tracker-entry-format', 'skill-creator'} <= expected

    def test_parse_case_insensitive_and_strips_whitespace(self):
        from agent_cascade.settings import parse_skill_always_protected
        got = parse_skill_always_protected('  Self-Augmentation , BUG-Tracker-Entry-Format ,')
        assert got == {'self-augmentation', 'bug-tracker-entry-format'}

    def test_parse_empty_tokens_ignored(self):
        from agent_cascade.settings import parse_skill_always_protected
        # Only one real token survives the empty/whitespace ones.
        assert parse_skill_always_protected('my-skill,,,  ,other') == {'my-skill', 'other'}

    def test_parse_blank_falls_back_to_default(self):
        from agent_cascade.settings import parse_skill_always_protected
        # A cleared/blank value must NOT unprotect the meta-skills — it falls back to the default set.
        default = parse_skill_always_protected(None)
        assert parse_skill_always_protected('') == default
        assert parse_skill_always_protected('   ') == default

    def test_parse_empty_collection_falls_back_to_default(self):
        from agent_cascade.settings import parse_skill_always_protected
        # A pre-parsed empty collection (e.g. a stored frozenset) must also fall back to the default
        # set — uniform with the blank-string case, so it can never silently unprotect them.
        expected = parse_skill_always_protected(None)
        assert parse_skill_always_protected(frozenset()) == expected
        assert parse_skill_always_protected([]) == expected
        # A non-empty collection is normalized (case-insensitive, whitespace-stripped).
        assert parse_skill_always_protected(['My-Skill', '  other ', '']) == {'my-skill', 'other'}

    # ------------------------------------------------------------------ config handler
    def test_handler_normalizes_to_canonical_string(self):
        """The handler stores the sorted comma-separated STRING (JSON-safe in llm_cfg);
        the semantic set is recovered via parse_skill_always_protected."""
        from agent_cascade.config_handlers import CONFIG_HANDLERS
        from agent_cascade.settings import parse_skill_always_protected
        pool = _fake_pool({})
        CONFIG_HANDLERS['skill_always_protected']({'skill_always_protected': 'Self-Augmentation, x'}, pool, [])
        assert pool.llm_cfg['skill_always_protected'] == 'self-augmentation,x'
        assert parse_skill_always_protected(pool.llm_cfg['skill_always_protected']) == {'self-augmentation', 'x'}

    def test_handler_missing_key_uses_default(self):
        from agent_cascade.config_handlers import CONFIG_HANDLERS
        from agent_cascade.settings import parse_skill_always_protected
        pool = _fake_pool({})
        CONFIG_HANDLERS['skill_always_protected']({}, pool, [])
        # The handler persists the sorted, comma-separated form of the default set.
        assert pool.llm_cfg['skill_always_protected'] == \
            ','.join(sorted(parse_skill_always_protected(None)))

    # ------------------------------------------------------------------ backward-compat (persistence)
    def test_persist_missing_key_leaves_unset(self, tmp_path):
        """Old config missing the key → llm_cfg unset → manager falls back to the default protected set."""
        from agent_cascade.pool.config_persist import ConfigPersistMixin

        class _Pool(ConfigPersistMixin):
            def __init__(self, path: Path):
                self.llm_cfg = {}
                self._pool_settings_path = path
                self.settings = None

        f = tmp_path / 'pool_settings.json'
        f.write_text(json.dumps({'idle_timeout_seconds': 900}), encoding='utf-8')
        pool = _Pool(f)
        pool._load_pool_settings()  # must not raise
        assert 'skill_always_protected' not in pool.llm_cfg

    def test_persist_restores_parsed_set(self, tmp_path):
        from agent_cascade.pool.config_persist import ConfigPersistMixin

        class _Pool(ConfigPersistMixin):
            def __init__(self, path: Path):
                self.llm_cfg = {}
                self._pool_settings_path = path
                self.settings = None

        f = tmp_path / 'pool_settings.json'
        f.write_text(json.dumps({'skill_always_protected': 'My-Skill, other'}), encoding='utf-8')
        pool = _Pool(f)
        pool._load_pool_settings()
        # Restored as the canonical sorted string (JSON-safe); the semantic set is
        # recovered by consumers via parse_skill_always_protected.
        assert pool.llm_cfg['skill_always_protected'] == 'my-skill,other'

    # ------------------------------------------------------------------ override: BAD → PROTECTED
    def test_bad_meta_skill_forced_protected_not_evicted(self):
        """KEY regression: an always-protected skill with BAD-level metrics is forced PROTECTED and
        NOT evicted — proving the override beats BAD (which normally wins §7 precedence)."""
        m = _rebalance_manager(self.tmp, ['self-augmentation', 'evil'])
        _bump_to(m, 200)  # counter=200 ⇒ last_activity_turn=0 → A=200 ≥ fair_window(50) (aged out)
        entries = {
            'self-augmentation': _bad_metrics_entry(),  # BAD-level metrics, but a default meta-skill
            'evil': _bad_metrics_entry(),               # identical BAD metrics, NOT listed → evicted
        }
        _set_metrics(m, entries)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['class_counts'][CLASS_PROTECTED] == 1   # the meta-skill is forced PROTECTED
        assert s['class_counts'][CLASS_BAD] == 1         # the unlisted twin stays BAD
        assert 'self-augmentation' not in s['evicted']   # immune to BOTH gates
        assert s['evicted'] == ['evil']                  # the non-listed BAD skill IS evicted
        assert _status_of(m, 'self-augmentation') == 'active'
        assert _status_of(m, 'evil') == 'inactive'

    def test_sampled_defaults_protected_out_of_the_box(self):
        """With NO pool/llm_cfg (fresh manager) sampled default meta-skills are protected."""
        names = ['self-augmentation', 'project-memory-writing',
                 'bug-tracker-entry-format', 'skill-creator']
        m = _rebalance_manager(self.tmp, names)  # no .pool set → defaults apply
        _bump_to(m, 200)
        _set_metrics(m, {nm: _bad_metrics_entry() for nm in names})
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['class_counts'][CLASS_PROTECTED] == 4
        assert s['evicted'] == []                      # none of the four evicted
        for nm in names:
            assert _status_of(m, nm) == 'active'

    def test_user_can_add_skill_via_config(self):
        """A user ADDS a skill to the set via llm_cfg → it becomes protected; an identical-metrics
        non-listed skill is still evicted (proves no over-protection)."""
        m = _rebalance_manager(self.tmp, ['my-meta', 'other-bad'])
        m.pool = _fake_pool({'skill_always_protected': {'my-meta'}})  # user-configured set
        _bump_to(m, 200)
        _set_metrics(m, {'my-meta': _bad_metrics_entry(), 'other-bad': _bad_metrics_entry()})
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['class_counts'][CLASS_PROTECTED] == 1   # my-meta forced PROTECTED
        assert s['evicted'] == ['other-bad']             # the unlisted twin is evicted
        assert _status_of(m, 'my-meta') == 'active'

    def test_case_insensitive_matching(self):
        """Setting "Self-Augmentation" protects a live skill stored as "self-augmentation"."""
        m = _rebalance_manager(self.tmp, ['self-augmentation', 'evil'])
        m.pool = _fake_pool({'skill_always_protected': {'Self-Augmentation'}})  # mixed case in config
        _bump_to(m, 200)
        _set_metrics(m, {'self-augmentation': _bad_metrics_entry(), 'evil': _bad_metrics_entry()})
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['class_counts'][CLASS_PROTECTED] == 1
        assert 'self-augmentation' not in s['evicted']   # matched case-insensitively
        assert s['evicted'] == ['evil']

    # ------------------------------------------------------------------ preview parity
    def test_preview_protected_and_absent_from_all_eviction_lists(self):
        """Preview reflects the override: an always-protected BAD skill shows PROTECTED in `skills`
        rows AND is absent from ALL THREE projected-eviction lists (would_evict, absolute-gate, cap)."""
        m = _rebalance_manager(self.tmp / 'preview', ['self-augmentation', 'evil'])
        _bump_to(m, 200)
        _set_metrics(m, {'self-augmentation': _bad_metrics_entry(), 'evil': _bad_metrics_entry()})
        p = m.compute_rebalance_preview(k=1.0, min_cap=20, max_cap=200)
        assert p['ok'] is True and 'error' not in p

        by_name = {row['name']: row for row in p['skills']}
        assert by_name['self-augmentation']['class'] == CLASS_PROTECTED  # forced PROTECTED
        assert by_name['evil']['class'] == CLASS_BAD
        assert p['class_counts'][CLASS_PROTECTED] == 1

        # Absent from ALL THREE projected-eviction lists.
        assert 'self-augmentation' not in p['would_evict']
        assert 'self-augmentation' not in p['would_evict_absolute_gate']
        assert 'self-augmentation' not in p['would_evict_cap_only']
        # And the unlisted BAD skill IS projected for eviction.
        assert p['would_evict'] == ['evil']

    def test_preview_and_real_pass_agree_on_protection(self):
        """Parity: an identical fresh manager run through the REAL pass evicts exactly what the
        preview projected — the always-protected skill survives both."""
        m1 = _rebalance_manager(self.tmp / 'pv', ['skill-creator', 'bad2'])
        _bump_to(m1, 200)
        _set_metrics(m1, {'skill-creator': _bad_metrics_entry(), 'bad2': _bad_metrics_entry()})
        p = m1.compute_rebalance_preview(k=1.0, min_cap=20, max_cap=200)

        m2 = _rebalance_manager(self.tmp / 'rl', ['skill-creator', 'bad2'])
        _bump_to(m2, 200)
        _set_metrics(m2, {'skill-creator': _bad_metrics_entry(), 'bad2': _bad_metrics_entry()})
        s = m2.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)

        assert p['would_evict'] == s['evicted'] == ['bad2']
        assert 'skill-creator' not in s['evicted']
        assert _status_of(m2, 'skill-creator') == 'active'

    # ------------------------------------------------------------------ no over-protection
    def test_non_listed_skill_unchanged(self):
        """A skill NOT in the set classifies exactly as before (BAD) — no behavior change for it."""
        m = _rebalance_manager(self.tmp, ['regular'])
        _bump_to(m, 200)
        _set_metrics(m, {'regular': _bad_metrics_entry()})
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['class_counts'][CLASS_BAD] == 1          # still BAD (not forced PROTECTED)
        assert s['evicted'] == ['regular']                # still evictable


# ===========================================================================
# scan_skills output-volume regression guards (todo 123 — option A)
# ===========================================================================


class TestScanSkillsOutputVolume:
    """Regression guards for the query-mode output cap and the no-match message.

    The matcher returns EVERY skill with a non-zero score; printing all of them per call
    was ~45k chars (~11k tokens). Query mode now caps at SKILL_SCAN_MAX_RESULTS bullets
    and an out-of-domain query gets a short pointer instead of the full catalog dump.
    """

    @pytest.fixture(autouse=True)
    def _tool(self, tmp_path):
        from unittest.mock import MagicMock

        from agent_cascade.tools.custom.scan_skills import ScanSkills

        manager = SkillManager()
        manager._metrics_file = tmp_path / 'skills-metrics.json'  # isolate metrics writes
        pool = MagicMock()
        pool.skill_manager = manager
        self.manager = manager
        self.tool = ScanSkills(agent_pool=pool)

    def test_query_mode_caps_bullets_at_max_results(self):
        """More than SKILL_SCAN_MAX_RESULTS matches → exactly that many bullets + a note.

        Contract pin (POLISH rev122 #4): the cap lives at module level in
        scan_skills.py as ``SKILL_SCAN_MAX_RESULTS`` (not settings.py). If it is
        ever moved to settings, update this import — the test must keep asserting
        against the live constant, never a hardcoded number.
        """
        from agent_cascade.tools.custom.scan_skills import SKILL_SCAN_MAX_RESULTS

        names = [f'bulk-skill-{i:02d}' for i in range(SKILL_SCAN_MAX_RESULTS + 5)]
        self.manager.match_skills = lambda q, include_inactive=False: [(n, 0.5) for n in names]
        # The no-query listing is fetched too; seed a registry so the tool has metadata.
        for n in names:
            self.manager._skills_registry[n] = {
                'name': n, 'description': f'desc {n}', 'source': 'system', 'version': '1.0.0'}

        out = self.tool.call({'query': 'bulk query'})
        bullets = [l for l in out.splitlines() if l.startswith('- **')]
        assert len(bullets) == SKILL_SCAN_MAX_RESULTS
        # Truncation note names the total so callers know more matches exist.
        assert f'(showing top {SKILL_SCAN_MAX_RESULTS} of {len(names)} matches)' in out

    def test_query_mode_under_cap_has_no_truncation_note(self):
        self.manager.match_skills = lambda q, include_inactive=False: [('one', 0.9), ('two', 0.4)]
        for n in ('one', 'two'):
            self.manager._skills_registry[n] = {
                'name': n, 'description': f'desc {n}', 'source': 'system', 'version': '1.0.0'}

        out = self.tool.call({'query': 'small query'})
        bullets = [l for l in out.splitlines() if l.startswith('- **')]
        assert len(bullets) == 2
        assert 'showing top' not in out

    def test_out_of_domain_query_does_not_dump_full_catalog(self):
        """An unmatched query must NOT print the catalog: short message, zero skill bullets."""
        for i, n in enumerate((f'catalog-skill-{i:02d}' for i in range(40))):
            self.manager._skills_registry[n] = {
                'name': n, 'description': f'desc {n}', 'source': 'system', 'version': '1.0.0'}
        self.manager.match_skills = lambda q, include_inactive=False: []

        out = self.tool.call({'query': 'zzz qqq gibberish nonsense'})
        assert out.startswith('No skills matched')
        assert 'empty query' in out
        bullets = [l for l in out.splitlines() if l.startswith('- **')]
        assert bullets == []  # no catalog dump

    def test_no_query_listing_stays_uncapped(self):
        """The no-query listing (intentional full view) is NOT subject to the cap.

        Contract pin (POLISH rev122 #4): same as ``test_query_mode_caps_bullets_at_max_results`` —
        import the live constant, never hardcode the number.
        """
        from agent_cascade.tools.custom.scan_skills import SKILL_SCAN_MAX_RESULTS

        names = [f'list-skill-{i:02d}' for i in range(SKILL_SCAN_MAX_RESULTS + 7)]
        for n in names:
            self.manager._skills_registry[n] = {
                'name': n, 'description': f'desc {n}', 'source': 'system', 'version': '1.0.0'}

        out = self.tool.call({'query': ''})
        bullets = [l for l in out.splitlines() if l.startswith('- **')]
        assert len(bullets) == len(names)  # all of them, rating-sorted


# ===========================================================================
# get_all_metadata disabled re-surface — option P edge cases (todo 123)
# ===========================================================================


class TestGetAllMetadataDisabledResurface:
    """Option P: the disabled re-surface loop iterates _disabled_names directly instead of
    walking the whole corpus via _servable_skill_names() first. These pin the plan §1.5b
    edge-case contract: what gets re-surfaced, and what must stay skipped."""

    def test_disabled_skill_with_servable_file_is_resurfaced(self, tmp_path):
        """Case 1: disabled + file present + absent from registry → re-surfaced with metadata."""
        m = make_hermetic_skill_manager(tmp_path)
        root = Path(m._pending_dir).parent / 'skills'
        _write_skill_file(root, 'alpha', version='2.3.4')
        m._cache_ttl = 0.0
        m.discover([root])
        ok, _ = m.disable_skill('alpha')
        assert ok
        m._cache_ttl = 0.0
        m.discover([root])
        assert 'alpha' not in m.get_skill_names()  # evicted from the registry

        metas = m.get_all_metadata(include_active_only=False)
        names = [x['name'] for x in metas]
        assert 'alpha' in names
        entry = next(x for x in metas if x['name'] == 'alpha')
        assert entry['version'] == '2.3.4'
        assert entry['description']  # frontmatter was re-parsed from disk

    def test_disabled_skill_with_deleted_file_is_skipped(self, tmp_path):
        """Case 2: disabled + SKILL.md DELETED → skipped gracefully, no exception."""
        m = make_hermetic_skill_manager(tmp_path)
        root = Path(m._pending_dir).parent / 'skills'
        path = _write_skill_file(root, 'beta')
        m._cache_ttl = 0.0
        m.discover([root])
        ok, _ = m.disable_skill('beta')
        assert ok
        path.unlink()  # backing file gone; the directory remains
        m._cache_ttl = 0.0
        m.discover([root])

        metas = m.get_all_metadata(include_active_only=False)  # must not raise
        assert 'beta' not in [x['name'] for x in metas]

    def test_on_disk_not_disabled_not_resurfaced(self, tmp_path):
        """Case 3: on disk, NOT disabled, absent from registry → NOT re-surfaced here.
        Active skills come from the registry branch; the disabled loop must not leak them."""
        m = make_hermetic_skill_manager(tmp_path)
        root = Path(m._pending_dir).parent / 'skills'
        _write_skill_file(root, 'gamma')
        # Simulate a registry-absent but undisabled skill: drop it from the registry after
        # discovery (the disabled loop is the only other surface path — it must not pick it up).
        m._cache_ttl = 0.0
        m.discover([root])
        with m._write_lock:
            m._skills_registry.pop('gamma', None)

        metas = m.get_all_metadata(include_active_only=False)
        assert 'gamma' not in [x['name'] for x in metas]

    def test_disabled_name_case_mismatch_still_resurfaced(self, tmp_path):
        """Case 4: _disabled_names holds a different case → lowercased comparison still matches."""
        m = make_hermetic_skill_manager(tmp_path)
        root = Path(m._pending_dir).parent / 'skills'
        _write_skill_file(root, 'delta')
        m._cache_ttl = 0.0
        m.discover([root])
        with m._write_lock:
            m._skills_registry.pop('delta', None)
        m._disabled_names.add('DeLtA')

        metas = m.get_all_metadata(include_active_only=False)
        assert 'delta' in [x['name'] for x in metas]

    def test_disabled_and_still_in_registry_not_duplicated(self, tmp_path):
        """Case 7: disabled AND still in registry → surfaced exactly once (registry branch)."""
        m = make_hermetic_skill_manager(tmp_path)
        root = Path(m._pending_dir).parent / 'skills'
        _write_skill_file(root, 'epsilon')
        m._cache_ttl = 0.0
        m.discover([root])
        with m._write_lock:
            m._disabled_names.add('epsilon')  # disable without re-discovery

        metas = m.get_all_metadata(include_active_only=False)
        assert [x['name'] for x in metas].count('epsilon') == 1


# ===========================================================================
# scan_skills perf fix — revert-proof regression guard (todo L149)
# ===========================================================================

def _write_skill_file_with_name(root: Path, dir_name: str, fm_name: str) -> Path:
    """Write a SKILL.md whose directory name may differ from its frontmatter ``name``.

    Mirrors :func:`_write_skill_file` but lets the two names diverge — needed to pin the
    first-wins / dir-vs-frontmatter keying of the servable index (scan_skills perf fix).
    """
    skill_dir = root / dir_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    path = skill_dir / 'SKILL.md'
    path.write_text(
        f'---\nname: {fm_name}\ndescription: perf-fixture {dir_name}\n'
        f'version: "1.0.0"\ntriggers:\n  - test\n---\n# Body {dir_name}\n',
        encoding='utf-8')
    return path


def _reference_all_metadata(skill_paths, disabled_names):
    """Independent reference implementation of get_all_metadata(include_active_only=False).

    Mirrors the manager's two branches exactly so a divergent output proves a semantic
    regression (the byte-identity oracle for the perf fix):

    1. ACTIVE REGISTRY branch — every servable skill NOT in disabled_names, in scan order,
       with source/version/chars taken from the frontmatter/parsed body (matches how
       _register_single stores them; a missing 'source' key stays '' like the real registry).
    2. DISABLED RE-SURFACE branch — for each disabled name present in the servable index and
       not already surfaced, append an entry whose 'name' is the lowercased disabled key and
       whose source defaults to 'system' (the old per-name re-parse path's exact shape).

    Both branches build a first-wins {lower_name: (path, parsed)} map keyed on BOTH frontmatter
    name and directory name — identical to discover()'s servable-index construction.
    """
    index = {}
    active_entries = []  # (name_key, parsed) in scan order, for the registry branch
    for root in skill_paths:
        if not root.exists():
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for skill_dir in entries:
            if not skill_dir.is_dir():
                continue
            skill_file = skill_dir / 'SKILL.md'
            if not skill_file.exists():
                continue
            try:
                parsed = parse_skill_file(skill_file)
            except (FileNotFoundError, OSError):
                continue
            fm = parsed.get('frontmatter', {})
            name = fm.get('name') or skill_dir.name  # registry key (matches _register_single)
            fm_name = str(fm.get('name') or '').strip()
            if fm_name:
                index.setdefault(fm_name.lower(), (skill_file, parsed))
            index.setdefault(skill_dir.name.lower(), (skill_file, parsed))
            if str(name).lower() not in {n.lower() for n in disabled_names}:
                active_entries.append((str(name), parsed))

    result = []
    present = set()
    # Branch 1: active registry skills (source '' when the frontmatter omits it, like _register_single).
    for name, parsed in active_entries:
        fm = parsed.get('frontmatter', {})
        result.append({
            'name': name,
            'description': fm.get('description', ''),
            'triggers': fm.get('triggers', []),
            'source': fm.get('source', ''),
            'version': parsed.get('version', '1.0.0'),
            'chars': len(parsed.get('body', '')),
        })
        present.add(name.lower())
    # Branch 2: disabled re-surface (source defaults to 'system' — the old loop's exact shape).
    for nm in sorted({n.lower() for n in disabled_names}):
        if nm in present:
            continue
        hit = index.get(nm)
        if hit is None:
            continue
        _path, parsed = hit
        fm = parsed.get('frontmatter', {})
        result.append({
            'name': nm,
            'description': fm.get('description', ''),
            'triggers': fm.get('triggers', []),
            'source': fm.get('source', 'system'),
            'version': parsed.get('version', '1.0.0'),
            'chars': len(parsed.get('body', '')),
        })
    return result


class TestScanSkillsPerfFix:
    """Revert-proof guard for the scan_skills 20s fix (todo L149).

    The fix replaced the O(|disabled| x |corpus|) re-parse walk in
    _find_servable_skill_path / get_all_metadata with a servable index built once per
    discover(). These tests pin two things WITHOUT any timing assertion:

    1. Call-count guard — parse_skill_file is called ~once per file (not per disabled name).
       A revert to the quadratic walk blows through ``n_calls <= 2 * n_files`` by ~5x.
    2. Differential golden — the manager's get_all_metadata(include_active_only=False) output
       is byte-identical to an independent reference implementation, so any semantic drift
       (wrong keying, wrong dedup, wrong name casing, lost first-wins order) fails here.
    """

    def _build_corpus(self, tmp_path):
        """~40 skill dirs across two roots with the edge cases the fix must handle."""
        root_a = tmp_path / 'root_a'
        root_b = tmp_path / 'root_b'
        for r in (root_a, root_b):
            r.mkdir(parents=True)

        # 18 skills per root (36) + cross-root duplicate pair (2) + dir/frontmatter rename (1)
        # + one extra root_b filler (1) = 40 SKILL.md files total.
        for i in range(18):
            _write_skill_file_with_name(root_a, f'alpha{i:02d}', f'alpha{i:02d}')
            _write_skill_file_with_name(root_b, f'beta{i:02d}', f'beta{i:02d}')
        # Cross-root duplicate: SAME frontmatter name in both roots. root_a is scanned first,
        # so the index must resolve 'shared-skill' to root_a's file (first-wins).
        _write_skill_file_with_name(root_a, 'shared-skill', 'shared-skill')
        _write_skill_file_with_name(root_b, 'shared-skill', 'shared-skill')
        # dir-name != frontmatter name: the index must key on BOTH so either resolves it.
        _write_skill_file_with_name(root_a, 'dir-renamed-dir', 'renamed-frontmatter')
        _write_skill_file_with_name(root_b, 'gamma-extra', 'gamma-extra')  # 40th file (root_b filler)
        return root_a, root_b

    def test_parse_call_count_and_differential_golden(self, tmp_path):
        """Call-count guard + differential golden + first-wins ordering (revert-proof core)."""
        import agent_cascade.skills.manager as mgr_mod

        root_a, root_b = self._build_corpus(tmp_path)
        # Every SKILL.md file in the corpus (for the call-count bounds).
        n_files = sum(1 for p in list(root_a.rglob('SKILL.md')) + list(root_b.rglob('SKILL.md')))
        assert n_files == 40, f"fixture must have exactly 40 SKILL.md files, got {n_files}"

        m = make_hermetic_skill_manager(tmp_path)
        # ~10 disabled names: a mix of active-root and cross-root skills.
        disabled_names = [f'alpha{i:02d}' for i in range(5)] + ['beta00', 'beta01',
                                                                'shared-skill', 'renamed-frontmatter']
        m._disabled_names = set(disabled_names)

        # Count parse_skill_file calls through the manager module's own binding (the code path).
        real_parse = mgr_mod.parse_skill_file
        counter = {'n': 0}

        def counting_parse(path):
            counter['n'] += 1
            return real_parse(path)

        m._cache_ttl = 0.0
        with patch.object(mgr_mod, 'parse_skill_file', counting_parse):
            m.discover([root_a, root_b])
            n_after_discover = counter['n']
            # The perf fix parses each file exactly once during discovery (the index is a
            # byproduct). A quadratic re-parse inside get_all_metadata would add ~|disabled|
            # full-corpus walks on top of this.
            assert n_after_discover == n_files, \
                f"discover() must parse each file once: {n_after_discover} != {n_files}"

            metas1 = m.get_all_metadata(include_active_only=False)
            n_after_first = counter['n']
            metas2 = m.get_all_metadata(include_active_only=False)
            n_after_second = counter['n']

        # Call-count guard: the whole sequence must stay O(n_files), not O(|disabled|*n_files).
        assert n_after_second <= 2 * n_files, \
            (f"quadratic re-parse regression: {n_after_second} parse calls "
             f"(<= {2 * n_files} expected; a per-name walk would be ~{n_files * len(disabled_names)})")
        # Guard against a "cheat" that skips discovery entirely (index never built).
        assert n_after_second >= n_files, \
            f"discovery must still parse the corpus: {n_after_second} < {n_files}"

        # The two get_all_metadata calls do NO additional parsing (index reuse / cache).
        assert n_after_first == n_after_discover, '1st get_all_metadata must not re-parse'
        assert n_after_second == n_after_first, '2nd get_all_metadata must not re-parse'

        # Differential golden: byte-identical to the independent reference implementation.
        expected = _reference_all_metadata([root_a, root_b], disabled_names)
        assert metas1 == expected, \
            f"get_all_metadata diverged from reference:\n{metas1}\n!=\n{expected}"

        # First-wins ordering: the cross-root duplicate resolves to root_a's file.
        shared_path = m._find_servable_skill_path('shared-skill')
        assert shared_path is not None, 'cross-root duplicate must be resolvable'
        assert str(shared_path).startswith(str(root_a)), \
            f"'shared-skill' must resolve to root_a (scanned first), got {shared_path}"

    def test_dir_name_vs_frontmatter_name_resolution(self, tmp_path):
        """A skill whose dir name != frontmatter name resolves by BOTH keys."""
        root_a, root_b = self._build_corpus(tmp_path)
        m = make_hermetic_skill_manager(tmp_path)
        m._disabled_names = set()
        m._cache_ttl = 0.0
        m.discover([root_a, root_b])

        # Resolvable by frontmatter name...
        by_fm = m._find_servable_skill_path('renamed-frontmatter')
        assert by_fm is not None and str(by_fm).endswith('dir-renamed-dir' + os.sep + 'SKILL.md')
        # ...and by directory name (both keys are indexed).
        by_dir = m._find_servable_skill_path('dir-renamed-dir')
        assert by_dir == by_fm

    def test_disabled_resurface_after_status_flip_no_rediscovery(self, tmp_path):
        """Disabling a skill WITHOUT re-discovering still re-surfaces it (live _disabled_names).

        Pins the freshness contract: get_all_metadata derives its disabled list from the live
        _disabled_names + the servable index, so a status flip that invalidates the cache (but
        does not re-scan) must not drop a just-disabled skill from the listing. This is exactly
        the case that broke when the resurface list was snapshotted at discovery time.
        """
        root_a = tmp_path / 'root_a'
        root_a.mkdir(parents=True)
        for name in ('flip-a', 'flip-b'):
            _write_skill_file_with_name(root_a, name, name)

        m = make_hermetic_skill_manager(tmp_path)
        m._disabled_names = set()
        m._cache_ttl = 0.0
        m.discover([root_a])

        # Disable 'flip-a' via the public API (adds to _disabled_names + invalidates cache),
        # then drop it from the registry WITHOUT re-discovering — mimicking a mid-flow flip.
        ok, _msg = m.disable_skill('flip-a')
        assert ok
        with m._write_lock:
            m._skills_registry.pop('flip-a', None)

        metas = m.get_all_metadata(include_active_only=False)
        names = [x['name'] for x in metas]
        assert 'flip-a' in names, 'just-disabled skill must still re-surface without re-discovery'
        # 'flip-b' stays active (registry branch); no duplicate.
        assert names.count('flip-a') == 1


# ===========================================================================
# BUG_0189 #5 — Hint-side ledger (skills-metrics.json 'hints' field)
# ===========================================================================

class TestSkillHintLedger:
    """The persistent HINT counter that backs the Gate-4 precision re-rank.

    Shares the durable ``skills-metrics.json`` store with ``total_loads``; these tests
    prove the new field accumulates, persists across a restart, tolerates a record that
    predates it (no 'hints' key → reads back 0), and never touches the load-side fields."""

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path):
        self.tmp = tmp_path
        yield

    def test_bump_accumulates_without_touching_load_fields(self):
        """hints is the ONLY field bump_skill_hints writes; loads stay untouched."""
        m = make_hermetic_skill_manager(self.tmp)
        m.bump_skill_hints(['x'])
        m.bump_skill_hints(['x', 'y'])        # multiple names in one call
        m.bump_skill_hints(['x'])
        with m._metrics_lock:
            x = m._metrics['x']
            y = m._metrics['y']
        assert x['hints'] == 3, 'three hint events must accumulate to 3'
        assert y['hints'] == 1
        assert x.get('total_loads', 0) == 0, 'a hint must never bump total_loads'
        assert 'last_used' not in x, 'a hint must not stamp last_used'

    def test_bump_rejects_empty_and_none(self):
        """No-op on empty/None so the write-site guard is belt-and-braces."""
        m = make_hermetic_skill_manager(self.tmp)
        m.bump_skill_hints([])
        m.bump_skill_hints(None)
        assert m._metrics == {}

    def test_hints_persist_across_reload(self):
        """Force a flush, then simulate a restart by loading the on-disk store fresh."""
        m = make_hermetic_skill_manager(self.tmp)
        for _ in range(3):
            m.bump_skill_hints(['x'])
        m._flush_metrics_to_disk()
        store = _read_store(m._metrics_file)
        assert store['skills']['x']['hints'] == 3, store

        m2 = SkillManager()
        m2._metrics_file = m._metrics_file
        m2._load_metrics()
        assert m2._metrics['x']['hints'] == 3, 'hint counter must survive a restart'

    def test_legacy_record_without_hints_field_reads_zero(self):
        """A record written BEFORE this field (no 'hints' key) must load and read as 0,
        then accept a fresh bump — the .get('hints', 0) read path that Gate 4 relies on."""
        m = make_hermetic_skill_manager(self.tmp)
        # Seed a pre-BUG_0189 entry directly, then flush it as-is (no 'hints' key on disk).
        with m._metrics_lock:
            m._metrics['x'] = {'total_loads': 5, 'by_version': {}, 'status': 'active',
                               'last_activity_turn': None}
        m._flush_metrics_to_disk()
        assert 'hints' not in _read_store(m._metrics_file)['skills']['x']

        m2 = SkillManager()
        m2._metrics_file = m._metrics_file
        m2._load_metrics()
        assert m2._metrics['x'].get('hints', 0) == 0, 'missing hints must read back as 0'
        assert m2._metrics['x'].get('total_loads', 0) == 5, 'load-side field must be preserved'
        m2.bump_skill_hints(['x'])
        assert m2._metrics['x']['hints'] == 1, 'a legacy record must accept a fresh bump'
# ===========================================================================
# BUG_0314 — value-driven active-count cap (raw = round(k × n_valuable))
# ===========================================================================

class TestValueDrivenCap:
    """BUG_0314: the active-count target now floats with N_valuable (PROTECTED ∪ USEFUL over the
    serve-candidate set), not the touched count. Pins the value/no-ratchet/headroom/UNPROVEN policy."""
    CACHE_GATE = False  # OFF-mode: value-driven count-cap eviction path

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path):
        self.tmp = tmp_path
        yield

    # #1 headline: with identical N_qualified, raw floats with value.
    def test_target_floats_with_value(self):
        """30 USEFUL → raw=30 (threshold 30); 30 USELESS → raw=0 (threshold floored to min_cap=20).
        Both corpora have n_qualified=30, but only the valuable one lifts the target above the floor."""
        a_names = [f'a{i:02d}' for i in range(30)]
        b_names = [f'b{i:02d}' for i in range(30)]
        m_a = _rebalance_manager(self.tmp / 'A', a_names)
        _bump_to(m_a, 200)
        _set_metrics(m_a, {nm: _aged_entry(10, 9.0) for nm in a_names})  # 30 USEFUL (valuable)
        pa = m_a.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1000)

        m_b = _rebalance_manager(self.tmp / 'B', b_names)
        _bump_to(m_b, 200)
        _set_metrics(m_b, {nm: _aged_entry(3, 5.0) for nm in b_names})  # 30 USELESS junk (qualified)
        pb = m_b.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1000)

        # Same touched-count for both ...
        assert pa['n_qualified'] == pb['n_qualified'] == 30
        # ...but the VALUE target diverges: raw tracks n_valuable, not the touched count.
        assert pa['n_valuable'] == 30 and pb['n_valuable'] == 0
        assert pa['raw'] == 30 and pb['raw'] == 0
        assert pa['raw'] != pb['raw']
        assert pa['evict_threshold'] == 30   # raw-driven, NOT pinned to max_cap
        assert pb['evict_threshold'] == 20   # raw=0 → floored at min_cap
        assert pa['evict_threshold'] != pb['evict_threshold']

    # #2 evict_threshold always within [min_cap, max_cap]; reenable never exceeds n_servable.
    def test_threshold_bounded_by_min_and_max_cap(self):
        """n_valuable=0 → threshold floored at min_cap; n_valuable>max_cap → threshold capped at max_cap."""
        low_names = [f'l{i:02d}' for i in range(30)]
        low = _rebalance_manager(self.tmp / 'low', low_names)
        _bump_to(low, 200)
        _set_metrics(low, {nm: _aged_entry(3, 5.0) for nm in low_names})  # 30 USELESS (n_valuable=0)
        pl = low.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1000)
        assert pl['n_valuable'] == 0
        assert pl['evict_threshold'] == 20                       # floored at min_cap
        assert pl['reenable_target'] <= pl['n_servable']

        high_names = [f'h{i:03d}' for i in range(300)]
        high = _rebalance_manager(self.tmp / 'high', high_names)
        _bump_to(high, 200)
        _set_metrics(high, {nm: _aged_entry(10, 9.0) for nm in high_names})  # 300 USEFUL
        ph = high.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1000)
        assert ph['n_valuable'] == 300
        assert ph['evict_threshold'] == 200                       # capped at max_cap
        assert ph['reenable_target'] == 200 <= ph['n_servable']

    # #3 re-enable admits valuable inactive only — never the junk it just evicted.
    def test_reenable_does_not_refill_with_low_value(self):
        """§3.4: re-enable refills freed slots with VALUABLE inactive skills; an inactive USELESS stays
        inactive and is never used to top up the corpus."""
        names = ['u_useful', 'u_useless', 'i_useful', 'i_useless']
        m = _rebalance_manager(self.tmp / 'refill', names)
        _bump_to(m, 200)
        entries = {
            'u_useful': _aged_entry(10, 9.0),   # USEFUL (valuable), active
            'u_useless': _aged_entry(0, None),  # USELESS (junk), active → gate-evicted
            'i_useful': _aged_entry(10, 9.0),   # USEFUL (valuable), disabled → inactive servable
            'i_useless': _aged_entry(0, None),  # USELESS (junk), disabled → inactive servable
        }
        _set_metrics(m, entries)
        _disable_after_migration(m, 'i_useful')
        _disable_after_migration(m, 'i_useless')
        s = m.rebalance_active_skills(k=1.0, min_cap=1, max_cap=200)
        assert 'i_useful' in s['reenabled']         # valuable inactive refills the freed slot
        assert 'i_useless' not in s['reenabled']    # junk never refills
        assert 'u_useless' in s['evicted']          # active USELESS gate-evicted
        assert _status_of(m, 'i_useful') == 'active'
        assert _status_of(m, 'i_useless') == 'inactive'

    # #7 preview parity includes the new n_valuable driver.
    def test_preview_parity_includes_n_valuable(self):
        """Preview == real pass including n_valuable, on identical fresh managers (isolated subdirs)."""
        u_names = [f'u{i:02d}' for i in range(10)]   # USELESS active
        g_names = [f'g{i:02d}' for i in range(20)]   # USEFUL active
        i_names = [f'i{i:02d}' for i in range(5)]    # USEFUL disabled-inactive
        names = u_names + g_names + i_names

        m1 = _rebalance_manager(self.tmp / 'pv', names)
        _bump_to(m1, 200)
        entries = {nm: _aged_entry(10, 9.0) for nm in g_names + i_names}  # USEFUL (valuable)
        entries.update({nm: _aged_entry(0, None) for nm in u_names})      # USELESS junk
        _set_metrics(m1, entries)
        for nm in i_names:
            _disable_after_migration(m1, nm)
        p = m1.compute_rebalance_preview(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1000)

        m2 = _rebalance_manager(self.tmp / 'pr', names)
        _bump_to(m2, 200)
        entries2 = {nm: _aged_entry(10, 9.0) for nm in g_names + i_names}
        entries2.update({nm: _aged_entry(0, None) for nm in u_names})
        _set_metrics(m2, entries2)
        for nm in i_names:
            _disable_after_migration(m2, nm)
        s = m2.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1000)

        assert p['raw'] == s['raw']
        assert p['n_valuable'] == s['n_valuable'] == 25   # 20 USEFUL active + 5 USEFUL inactive
        assert p['evict_threshold'] == s['evict_threshold']
        assert p['reenable_target'] == s['reenable_target']
        assert p['n_servable'] == s['n_servable']

    # #8 always-protected counts VALUABLE and is immune to both gates.
    def test_always_protected_counts_valuable_and_is_never_evicted(self):
        """A forced always-protected skill counts VALUABLE (PROTECTED ∈ _VALUE_CLASSES) and is immune
        to both gates even when every other skill is junk under a tight cap."""
        m = _rebalance_manager(self.tmp / 'prot', ['meta', 'j1', 'j2', 'j3'])
        m._always_protected_set = lambda: frozenset({'meta'})  # per-instance; no restore needed
        _bump_to(m, 200)
        entries = {'meta': _aged_entry(0, None)}  # would be USELESS, forced PROTECTED (valuable)
        for nm in ('j1', 'j2', 'j3'):
            entries[nm] = _aged_entry(3, 5.0)     # USELESS junk
        _set_metrics(m, entries)
        s = m.rebalance_active_skills(k=1.0, min_cap=0, max_cap=1)
        assert 'meta' not in s['evicted']
        assert s['n_valuable'] == 1               # meta is PROTECTED → valuable
        assert set(s['evicted']) == {'j1', 'j2', 'j3'}
        assert _status_of(m, 'meta') == 'active'
        assert s['class_counts'][CLASS_PROTECTED] == 1

    # #9 composition (OD-6): retire ALL junk, refill with ALL valuable inactive, zero residue.
    def test_composition_retires_all_junk_refills_valuable(self):
        """OD-6 worked example: 200 active (48 USEFUL + 152 USELESS) + 8 valuable inactive → the pass
        retires all 152 junk, refills with all 8 valuable inactives, lands on 56 with zero junk residue."""
        use_names = [f'us{i:03d}' for i in range(48)]    # USEFUL active (valuable)
        junk_names = [f'ju{i:03d}' for i in range(152)]  # USELESS active (junk, no loads/ratings)
        inact_names = [f'in{i:02d}' for i in range(8)]   # USEFUL disabled-inactive (valuable)
        all_names = use_names + junk_names + inact_names  # 208 on-disk files, isolated subdir
        m = _rebalance_manager(self.tmp / 'comp', all_names)
        _bump_to(m, 200)
        entries = {nm: _aged_entry(10, 9.0) for nm in use_names + inact_names}  # USEFUL
        entries.update({nm: _aged_entry(0, None) for nm in junk_names})         # USELESS junk
        _set_metrics(m, entries)
        for nm in inact_names:
            _disable_after_migration(m, nm)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1000)
        assert s['n_valuable'] == 56                       # 48 USEFUL active + 8 USEFUL inactive
        assert s['raw'] == 56
        assert len(s['evicted']) == 152                    # all USELESS retired
        assert set(s['evicted']) == set(junk_names)
        assert not (set(s['evicted_cap_only']) & set(use_names))  # no valuable evicted by the cap
        assert len(s['reenabled']) == 8                    # all valuable inactives refilled
        assert s['target'] == 56
        active = _active_names(m)
        assert len(active) == 56
        assert not (set(junk_names) & active)              # zero junk residue

    # #10 steady-state decay (OD-5).
    def test_steady_state_decays_to_rated_core(self):
        """OD-5: as evidence ages out, raw decays from corpus-size toward the rated USEFUL core. With
        29 UNPROVEN + 1 USEFUL, raw=1 < min_cap(20) → the cap evicts 10 UNPROVEN (down to the min_cap
        floor) and the single USEFUL survives. UNPROVEN is cap-evictable but NEVER gate-evicted."""
        unproven = [f'u{i:02d}' for i in range(29)]
        m = _rebalance_manager(self.tmp / 'decay', unproven + ['good'])  # isolated subdir
        _bump_to(m, 200)
        entries = {nm: _aged_entry(2, 1.5) for nm in unproven}  # UNPROVEN (n<5, q̂=4.0)
        entries['good'] = _aged_entry(10, 9.0)                 # USEFUL (valuable)
        _set_metrics(m, entries)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1000)
        assert s['n_valuable'] == 1                            # only the USEFUL is valuable
        assert s['raw'] == 1
        assert s['evict_threshold'] == 20                      # raw(1) floored to min_cap(20)
        assert len(s['evicted']) == 10                         # 30 - min_cap(20) cap-evictions
        assert s['evicted_absolute_gate'] == []                # UNPROVEN never gate-evicted
        assert s['target'] == 20                               # settles at the min_cap floor
        assert _status_of(m, 'good') == 'active'               # rated USEFUL survives

    # #11 UNPROVEN policy pin (OD-4=a): cap-evictable, never gate-evicted.
    def test_unproven_is_cap_evictable_never_gate_evicted(self):
        """OD-4=a policy pin: UNPROVEN is NON-valuable (so the cap CAN evict it to honor min_cap), but
        it is NEVER in the absolute gate. 25 UNPROVEN, raw=0 → 5 cap-evictions, 0 gate-evictions."""
        names = [f'u{i:02d}' for i in range(25)]
        m = _rebalance_manager(self.tmp / 'unproven', names)
        _bump_to(m, 200)
        _set_metrics(m, {nm: _aged_entry(2, 1.5) for nm in names})  # 25 UNPROVEN
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['n_valuable'] == 0
        assert s['raw'] == 0
        assert s['evict_threshold'] == 20
        assert len(s['evicted']) == 5
        assert s['evicted_absolute_gate'] == []
        assert len(s['evicted_cap_only']) == 5


# ===========================================================================
# 9b. BUG_0314 OD-1 — bounded convergence loop in rebalance_active_skills
# ===========================================================================

class TestConvergenceLoop:
    """OD-1: one rebalance call now converges the active pool to the value-driven target in a
    single boot (bounded loop) instead of requiring ~ceil(shortfall/max_ev) restarts. Pins the
    single-call drain, the per-pass D-SAFE bound that drives iteration count, the no-progress /
    max_ev=0 / already-at-target exits, and the [1,12] iteration cap."""
    CACHE_GATE = False  # OFF-mode: rebalance convergence loop drives eviction itself

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path):
        self.tmp = tmp_path
        yield

    def _corpus(self, subdir):
        """50 USEFUL (valuable) + 150 USELESS (junk) = 200 active, no inactive candidates.

        n_valuable=50 → raw=50 → evict_threshold=50 → a 150-skill shortfall. Aged via _bump_to(200)
        so no skill is PROTECTED. Every USELESS is absolute-gate junk; no USEFUL is ever evicted.
        """
        useful = [f'u{i:03d}' for i in range(50)]
        junk = [f'j{i:03d}' for i in range(150)]
        names = useful + junk
        m = _rebalance_manager(self.tmp / subdir, names)
        _bump_to(m, 200)
        entries = {nm: _aged_entry(10, 9.0) for nm in useful}      # USEFUL (valuable)
        entries.update({nm: _aged_entry(0, None) for nm in junk})  # USELESS (junk)
        _set_metrics(m, entries)
        return m, useful, junk

    def test_single_call_drains_to_target(self):
        """HEADLINE: a 200-active pool whose value target is 50 drains to ≈50 in ONE call (was ~6)."""
        m, useful, junk = self._corpus('drain')
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)  # default max_ev=25
        assert s['n_valuable'] == 50
        assert s['raw'] == 50
        assert s['evict_threshold'] == 50
        assert s['active_before'] == 200
        assert s['target'] == 50                       # converged to the value-driven floor
        assert len(_active_names(m)) == 50             # registry agrees with the summary
        assert len(s['evicted']) == 150                # all junk retired in one call
        assert set(s['evicted']) == set(junk)
        assert not (set(useful) & set(s['evicted']))   # no valuable evicted
        for nm in useful:
            assert _status_of(m, nm) == 'active'
        for nm in junk:
            assert _status_of(m, nm) == 'inactive'
        assert s['iterations'] > 1                     # it took multiple bounded iterations

    def test_each_iteration_respects_dsaf_bound(self):
        """The per-pass D-SAFE bound caps each iteration's evictions; iteration count == ceil(150/25).

        Retiring 150 junk at ≤25/iteration forces exactly ceil(150/25)=6 productive iterations: any
        iteration evicting >25 is impossible (truncated by max_ev), and fewer than 6 could not reach
        150. So the iteration count is the direct witness of the per-iteration bound holding.
        """
        m, _, _ = self._corpus('bound')
        max_ev = 25
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=max_ev)
        total_evicted = len(s['evicted'])
        iters = s['iterations']
        assert total_evicted == 150
        assert iters == -(-150 // max_ev)              # == 6, the bound is the binding constraint
        # Bound is proven by the CONJUNCTION, not this line alone: iterations == ceil(total/max_ev)
        # (below) ∧ total evicted == the full shortfall (above) ∧ each iteration is truncated to
        # max_ev. Fewer iterations can't reach 150 (each caps at max_ev); more would need an
        # iteration evicting 0 after the target — neither holds, so per-iter eviction stayed ≤ 25.
        assert total_evicted <= iters * max_ev
        assert total_evicted > (iters - 1) * max_ev    # so iters is the MINIMUM count: none was wasted

    def test_no_progress_exits_in_one_iteration(self):
        """Already-at-target / clean pool: iteration 1 finds nothing to evict and nothing to re-enable,
        so it breaks immediately — single-pass behavior for healthy pools is unchanged."""
        names = [f'v{i:02d}' for i in range(30)]      # 30 USEFUL, all valuable, no junk
        m = _rebalance_manager(self.tmp / 'clean', names)
        _bump_to(m, 200)
        _set_metrics(m, {nm: _aged_entry(10, 9.0) for nm in names})
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)
        assert s['n_valuable'] == 30
        assert s['evict_threshold'] == 30
        assert s['active_before'] == 30
        assert s['evicted'] == []
        assert s['reenabled'] == []
        assert s['target'] == 30
        assert s['iterations'] == 1                    # converged on the first no-op iteration

    def test_max_ev_zero_is_a_noop(self):
        """max_evictions_per_pass=0 disables BOTH gates: iteration 1 evicts 0 → no-progress break,
        the junk survives, and it took exactly one iteration (the documented single-pass no-op)."""
        useful = [f'u{i:02d}' for i in range(50)]
        junk = [f'j{i:02d}' for i in range(25)]
        names = useful + junk
        m = _rebalance_manager(self.tmp / 'noev', names)
        _bump_to(m, 200)
        entries = {nm: _aged_entry(10, 9.0) for nm in useful}       # USEFUL (valuable)
        entries.update({nm: _aged_entry(0, None) for nm in junk})   # USELESS (would be gate-evicted)
        _set_metrics(m, entries)
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=0)
        # With max_ev>0 this corpus (n_valuable=50, raw=50, 25 junk) would evict the 25 USELESS.
        assert s['evict_threshold'] == 50
        assert s['evicted'] == []                      # both gates off → nothing evicted
        assert s['reenabled'] == []
        assert s['target'] == 75                       # pool unchanged
        assert s['iterations'] == 1                    # no-progress break at iteration 1
        assert len(_active_names(m)) == 75

    def test_iteration_cap_terminates_unreachable_target(self):
        """Pathological tiny max_ev makes the target unreachable in the cap budget; the loop must
        STOP at the [1,12] iteration cap and return, never spin. max_ev=1 → cap=12, evicts 1/iter."""
        m, _, _ = self._corpus('cap')
        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200, max_evictions_per_pass=1)
        assert s['iterations'] == 12                   # hits the clamp, does not run to shortfall
        assert len(s['evicted']) == 12                 # 1 eviction per iteration × 12
        assert s['target'] == 200 - 12                 # only the capped progress landed
        # It returned (no hang) and the pool is still mostly intact, far above the unreachable target.
        assert 1 < s['target'] < s['active_before']

    def test_reenable_and_evict_in_same_run_is_duplicate_free(self):
        """#10: exercises the re-enable path DURING a multi-iteration convergence run and pins the
        duplicate-free invariant (a skill that is ever evicted is never also re-enabled), which the
        reviewer proved analytically but which had no test coverage.

        Corpus: 50 USEFUL active + 150 USELESS active + 1 valuable USEFUL INACTIVE ('r000'). The
        serve-set is status-invariant, so n_valuable=51 (counting the inactive r000) → raw=51 →
        evict_threshold=51. With default max_ev=25 the loop drains the 150 junk across several
        iterations while the re-enable step admits r000 to pin active at the 51 target — so the
        re-enable and the evictions occur inside the SAME convergence run.
        """
        useful = [f'u{i:03d}' for i in range(50)]
        junk = [f'j{i:03d}' for i in range(150)]
        reenable = 'r000'
        names = useful + junk + [reenable]
        m = _rebalance_manager(self.tmp / 'reenable', names)
        _bump_to(m, 200)
        entries = {nm: _aged_entry(10, 9.0) for nm in useful}       # USEFUL (valuable, active)
        entries[reenable] = _aged_entry(10, 9.0)                    # USEFUL (valuable, to be disabled)
        entries.update({nm: _aged_entry(0, None) for nm in junk})   # USELESS (junk → gate-evicted)
        _set_metrics(m, entries)
        _disable_after_migration(m, reenable)                       # genuinely inactive; survives pass
        assert _status_of(m, reenable) == 'inactive'

        s = m.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200)   # default max_ev=25
        # (a) the valuable inactive was re-enabled and is active at the end.
        assert reenable in s['reenabled']
        assert _status_of(m, reenable) == 'active'
        # (b) it happened inside a genuine multi-iteration drain, not a single pass.
        assert s['iterations'] > 1
        assert len(s['evicted']) == 150                             # all junk retired
        # (c) duplicate-free: nothing is BOTH evicted and re-enabled (the reviewer's invariant).
        assert set(s['evicted']) & set(s['reenabled']) == set()
        # the pool converged exactly onto the value-driven floor (50 useful actives + the re-enabled one).
        assert s['evict_threshold'] == 51
        assert s['target'] == 51


# ===========================================================================
# Task-aware skill cache (BUG_0404 Phase 2) — shadow-mode, gated
# ===========================================================================

def _cache_pool(**cfg):
    """Fake pool exposing an llm_cfg dict so SkillManager._cache_enabled/_cache_num read live config."""
    base = {'skill_cache_active_enabled': True}
    base.update(cfg)
    return SimpleNamespace(llm_cfg=base)


def _cache_active_entry(origin=None, prefetched_turn=None, last_load_turn=None):
    """An active metrics entry with the cache fields set explicitly (so victim order is deterministic)."""
    e = _default_metrics_entry('active')
    e['origin'] = origin
    e['prefetched_turn'] = prefetched_turn
    e['last_load_turn'] = last_load_turn
    return e


class _CacheRec:
    """Records skill-cache boundary calls without touching real state (boundary-firing tests)."""
    def __init__(self):
        self.calls = []

    def _cache_enabled(self):
        return True

    def _cache_commit_enabled(self):
        return False  # shadow default — boundary worker must still record prefetch+evict

    def bump_activity_turn(self):
        pass

    def prefetch_for_task(self, task_text, *, commit=False):
        self.calls.append(('prefetch', task_text))
        return []  # list, mirroring the real return, so the boundary worker can len() it

    def cache_evict_tick(self, *, commit=False):
        self.calls.append(('evict',))
        return []


class TestSkillCachePhase2:
    CACHE_GATE = True   # ON-mode: this suite exercises the new cache-on default path

    def test_probation_promoted_to_demand_on_deliberate_load(self, tmp_path):
        """A deliberate load (agent_selected=True) 'confirms' a prefetched probation skill: it
        promotes to demand and drops its probation marker. An auto-load must NOT promote it."""
        m = make_hermetic_skill_manager(tmp_path)
        m._metrics['proto'] = _cache_active_entry(origin=ORIGIN_PROBATION, prefetched_turn=3)
        m._increment_load_count('proto', '1.0.0', agent_selected=True)
        assert m._metrics['proto']['origin'] == ORIGIN_DEMAND
        assert m._metrics['proto']['prefetched_turn'] is None
        assert m._metrics['proto']['agent_selected_loads'] == 1
        # negative control: harness auto-load (agent_selected=False) leaves it in probation.
        m._metrics['auto'] = _cache_active_entry(origin=ORIGIN_PROBATION, prefetched_turn=5)
        m._increment_load_count('auto', '1.0.0', agent_selected=False)
        assert m._metrics['auto']['origin'] == ORIGIN_PROBATION
        assert m._metrics['auto']['prefetched_turn'] == 5

        # Telemetry: attach a mock collector. A deliberate load that promotes must call
        # record_skill_cache_promotion() exactly once (deferred outside _metrics_lock); an
        # auto-load promotes nothing and records nothing. The manager was pool-less above, so
        # _cache_tel() returned None and no record happened — now we exercise the recorded path.
        from unittest.mock import Mock
        tel = Mock()
        m.pool = SimpleNamespace(llm_cfg={}, telemetry=tel)
        m._metrics['tel'] = _cache_active_entry(origin=ORIGIN_PROBATION, prefetched_turn=9)
        m._increment_load_count('tel', '1.0.0', agent_selected=True)
        assert m._metrics['tel']['origin'] == ORIGIN_DEMAND
        assert tel.record_skill_cache_promotion.call_count == 1
        tel.record_skill_cache_promotion.reset_mock()
        m._metrics['tel_auto'] = _cache_active_entry(origin=ORIGIN_PROBATION, prefetched_turn=9)
        m._increment_load_count('tel_auto', '1.0.0', agent_selected=False)
        assert m._metrics['tel_auto']['origin'] == ORIGIN_PROBATION
        assert tel.record_skill_cache_promotion.call_count == 0

    def test_eviction_victim_order_and_per_tick_cap(self, tmp_path):
        """Over-target eviction retires expired-probation → remaining-probation (oldest prefetch
        first) → demand-LRU (least-recently-loaded first), protects recently-loaded demand, and
        never exceeds SKILL_CACHE_MAX_EVICT_PER_TICK in one tick."""
        m = make_hermetic_skill_manager(tmp_path)
        m.pool = _cache_pool(skill_cache_probation_ttl_turns=5, skill_cache_max_evict_per_tick=10)
        m._global_activity_turns = 100
        m._cache_target = lambda: 3   # deterministically force a 4-victim over-shoot (7 active)
        m._metrics = {
            'ep':    _cache_active_entry(origin=ORIGIN_PROBATION, prefetched_turn=0),   # age100 → expired (oldest)
            'p_old': _cache_active_entry(origin=ORIGIN_PROBATION, prefetched_turn=90),  # age10  → fresh, oldest fresh
            'p_new': _cache_active_entry(origin=ORIGIN_PROBATION, prefetched_turn=98),  # age2   → fresh, newest fresh
            'd_none': _cache_active_entry(last_load_turn=None),  # demand, never loaded → most evictable
            'd_old': _cache_active_entry(last_load_turn=10),     # demand LRU
            'd_mid': _cache_active_entry(last_load_turn=50),     # demand LRU
            'prot':  _cache_active_entry(last_load_turn=100),    # within fair window → protected
        }
        victims = m.cache_evict_tick(commit=False)   # shadow: decide without mutating
        # budget = min(10, 7 - 3) = 4 → expired, then oldest-then-newest fresh probation, then never-loaded demand
        assert victims == ['ep', 'p_old', 'p_new', 'd_none']
        assert 'prot' not in victims and 'd_mid' not in victims   # protected / below budget survive
        # per-tick cap: shrinking the budget can never evict more than the configured max in one tick.
        m.pool.llm_cfg['skill_cache_max_evict_per_tick'] = 2
        assert len(m.cache_evict_tick(commit=False)) == 2
        # shadow ticks mutate nothing — all 7 actives still present.
        assert sum(1 for v in m._metrics.values() if v['status'] == 'active') == 7

    def test_manual_disabled_never_revived_cache_evicted_can_be(self, tmp_path):
        """With the cache on, the re-enable/revival path refuses to resurrect an operator-disabled
        (manual_disabled) skill, while a cache_evicted skill revives normally."""
        m = make_hermetic_skill_manager(tmp_path)
        m.pool = _cache_pool()
        m._metrics['man'] = _default_metrics_entry('inactive')
        m._metrics['man']['inactive_reason'] = REASON_MANUAL
        m._disabled_names.add('man')
        m._metrics['cch'] = _default_metrics_entry('inactive')
        m._metrics['cch']['inactive_reason'] = REASON_CACHE
        m._disabled_names.add('cch')

        m._reenable_if_disabled('man')
        assert m.is_skill_disabled('man')
        assert m._inactive_reason('man') == REASON_MANUAL   # never auto-revived

        m._reenable_if_disabled('cch')
        assert not m.is_skill_disabled('cch')
        assert m._metrics['cch']['status'] == 'active'
        assert m._metrics['cch']['inactive_reason'] is None  # reason cleared on revival

        # negative control: the manual guard is cache-gated — with the cache OFF the pre-existing
        # behavior re-enables even a manual_disabled skill. Pinned OFF explicitly
        # via a pool so it does not rely on the compiled SKILL_CACHE_ACTIVE_ENABLED default (now ON).
        m2 = make_hermetic_skill_manager(tmp_path)
        m2.pool = _cache_pool(skill_cache_active_enabled=False)   # explicit OFF gate
        m2._metrics['man'] = _default_metrics_entry('inactive')
        m2._metrics['man']['inactive_reason'] = REASON_MANUAL
        m2._disabled_names.add('man')
        m2._reenable_if_disabled('man')
        assert not m2.is_skill_disabled('man')

    def test_cache_is_a_noop_when_flag_off(self, tmp_path):
        """Flag OFF: prefetch + eviction make ZERO state change even when called with commit=True —
        active set, disabled set, metrics, and the activity clock are byte-identical before/after."""
        m = make_hermetic_skill_manager(tmp_path)
        m.pool = _cache_pool(skill_cache_active_enabled=False)
        m._global_activity_turns = 100
        m._cache_target = lambda: 1   # would be far over-target if the cache were on
        m._metrics = {nm: _cache_active_entry(origin=ORIGIN_DEMAND, last_load_turn=0)
                      for nm in ('a', 'b', 'c', 'd')}
        m._metrics['a']['inactive_reason'] = REASON_CACHE
        snap_metrics = _copy.deepcopy(m._metrics)
        snap_disabled = set(m._disabled_names)
        snap_turns = m._global_activity_turns

        assert m.prefetch_for_task('deterministic task text here', commit=True) == []
        assert m.cache_evict_tick(commit=True) == []   # commit even — flag OFF must still no-op
        assert m._metrics == snap_metrics
        assert m._disabled_names == snap_disabled
        assert m._global_activity_turns == snap_turns

        # flag ON but shadow (commit=False) computes a decision yet still mutates nothing.
        m.pool.llm_cfg['skill_cache_active_enabled'] = True
        assert m.cache_evict_tick(commit=False)   # non-empty decision, logged only
        assert m._metrics == snap_metrics
        assert m._disabled_names == snap_disabled

    def test_prefetch_fires_on_every_task_boundary(self, tmp_path, monkeypatch):
        """The boundary worker fires prefetch+eviction for BOTH a root run (parent_instance None)
        AND a call_agent sub-agent run (parent_instance set) — BUG_0421 lifts the old root-only
        gate. Worker is driven synchronously via a Thread stub (no real threads / no sleeping)."""
        from agent_cascade.engine import core as ac_core
        from agent_cascade.engine.core import ExecutionEngine

        class _StubThread:
            def __init__(self, target=None, args=(), name=None, daemon=None):
                self._target, self._args = target, args

            def start(self):
                self._target(*self._args)
        monkeypatch.setattr(ac_core.threading, 'Thread', _StubThread)

        class _Eng:
            _consume_turn = ExecutionEngine._consume_turn
            _extract_cache_task_text = ExecutionEngine._extract_cache_task_text
            _run_skill_cache_boundary = ExecutionEngine._run_skill_cache_boundary

            def _telemetry(self):
                return None

        # root run → worker runs prefetch + eviction
        rec = _CacheRec()
        eng = _Eng()
        eng.pool = SimpleNamespace(skill_manager=rec)
        root = SimpleNamespace(instance_name='root', _turn_consumed=False, parent_instance=None,
                               conversation=[{'role': 'user', 'content': 'do the task'}])
        eng._consume_turn(root, 2)
        assert any(c[0] == 'prefetch' for c in rec.calls)
        assert any(c[0] == 'evict' for c in rec.calls)

        # call_agent sub-agent run → worker ALSO runs prefetch + eviction (BUG_0421: no longer gated)
        rec2 = _CacheRec()
        eng2 = _Eng()
        eng2.pool = SimpleNamespace(skill_manager=rec2)
        child = SimpleNamespace(instance_name='child', _turn_consumed=False,
                                parent_instance=SimpleNamespace(),
                                conversation=[{'role': 'user', 'content': 'subtask'}])
        eng2._consume_turn(child, 2)
        assert any(c[0] == 'prefetch' for c in rec2.calls), 'sub-agent must prefetch its task'
        assert any(c[0] == 'evict' for c in rec2.calls)

    def test_boundary_trace_line_carries_instance_name(self, tmp_path, monkeypatch):
        """The boundary worker emits one [SKILL-CACHE] boundary line naming the instance, so a
        call_agent -> prefetch is observable. Driven synchronously through the Thread stub so the
        worker runs in-process; a collector is attached straight to the SHARED app logger
        (agent_cascade.log.logger), so capture is immune to neighbor tests mutating global
        root-propagation (the old root-caplog capture flaked under xdist)."""
        import logging
        from agent_cascade.log import logger as app_logger
        from agent_cascade.engine import core as ac_core
        from agent_cascade.engine.core import ExecutionEngine

        class _StubThread:
            def __init__(self, target=None, args=(), name=None, daemon=None):
                self._target, self._args = target, args

            def start(self):
                self._target(*self._args)
        monkeypatch.setattr(ac_core.threading, 'Thread', _StubThread)

        class _Eng:
            _consume_turn = ExecutionEngine._consume_turn
            _extract_cache_task_text = ExecutionEngine._extract_cache_task_text
            _run_skill_cache_boundary = ExecutionEngine._run_skill_cache_boundary

            def _telemetry(self):
                return None

        rec = _CacheRec()
        eng = _Eng()
        eng.pool = SimpleNamespace(skill_manager=rec)
        child = SimpleNamespace(instance_name='trace-sub', _turn_consumed=False,
                                parent_instance=SimpleNamespace(),
                                conversation=[{'role': 'user', 'content': 'zebra quantum'}])
        # Attach a collector straight to the emitting logger so capture does NOT depend on root
        # propagation (a neighbor leaving app_logger.propagate=False starved the old caplog capture
        # under xdist). prev_level/prev_prop restore + removeHandler in `finally` keep it hermetic.
        records = []
        class _Collect(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())
        h = _Collect(level=logging.INFO)
        prev_level, prev_prop = app_logger.level, app_logger.propagate
        app_logger.addHandler(h)
        app_logger.setLevel(logging.INFO)
        try:
            eng._consume_turn(child, 2)
            # The worker normally runs synchronously in-process (Thread stub), but if it ever
            # lands on a real thread (patch-timing / neighbor interaction), the boundary line and
            # rec.calls arrive asynchronously. Poll — bounded 2s/10ms — WHILE the collector is
            # still attached (before the finally restores level/propagate). The boundary line is
            # logged last, so seeing it implies prefetch+evict already ran.
            boundary, deadline = [], time.monotonic() + 2.0
            while time.monotonic() < deadline:
                boundary = [m for m in records if '[SKILL-CACHE] boundary' in m]
                if boundary:
                    break
                time.sleep(0.01)
            # Primary behavior assertion, independent of log capture: the worker actually ran.
            assert ('prefetch', 'zebra quantum') in rec.calls, \
                f'boundary worker did not prefetch the task text, got {rec.calls}'
            assert ('evict',) in rec.calls, \
                f'boundary worker did not run the eviction tick, got {rec.calls}'
            assert boundary, f'expected a boundary trace line, got {records}'
            assert 'instance=trace-sub' in boundary[-1]
        finally:
            app_logger.removeHandler(h)
            app_logger.setLevel(prev_level)
            app_logger.propagate = prev_prop

    def test_rebalance_yields_eviction_to_cache(self, tmp_path):
        """Finding 1: once the cache owns eviction, rebalance_active_skills must NOT one-way-ratchet
        USELESS skills. The OFF path still evicts exactly as before (regression lock on byte-identical
        OFF behavior); the ON path leaves them for cache_evict_tick (plan §2.6)."""
        names = [f'r{i}' for i in range(30)]

        def _corpus(mgr):
            _bump_to(mgr, 200)  # counter=200 ⇒ all aged ⇒ none PROTECTED (fair window 50)
            ent = {nm: _aged_entry(10, 9.0) for nm in names[:25]}   # 25 USEFUL (valuable)
            ent.update({nm: _aged_entry(0, None) for nm in names[25:]})  # 5 USELESS (absolute gate)
            _set_metrics(mgr, ent)

        # OFF: legacy behavior, cache gate pinned OFF explicitly (the compiled default is now ON).
        m_off = _rebalance_manager(tmp_path / 'off', names)
        m_off.pool = _cache_pool(skill_cache_active_enabled=False)
        _corpus(m_off)
        s_off = m_off.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200,
                                              max_evictions_per_pass=1000)
        assert len(s_off['evicted']) == 5   # OFF path: USELESS still retired (byte-identical lock)

        # ON: identical corpus, cache enabled → rebalance applies ZERO evictions; the cache owns it.
        m_on = _rebalance_manager(tmp_path / 'on', names)
        m_on.pool = _cache_pool(skill_cache_active_enabled=True)
        _corpus(m_on)
        s_on = m_on.rebalance_active_skills(k=1.0, min_cap=20, max_cap=200,
                                            max_evictions_per_pass=1000)
        assert s_on['evicted'] == []        # ON: nothing ratcheted; USELESS survive for the cache tick
        assert all(m_on._metrics[nm]['status'] == 'active' for nm in names[25:])


class TestSkillCacheCommitAndWiring:
    """Commit flag honored at the behavior layer (shadow vs active) AND actually threaded
    (passed) at the two production call sites (the wiring layer)."""

    def _over_target_manager(self, tmp_path, tel):
        """7-active corpus (4 over a target of 3) with a mock collector on the pool.
        Victim order is deterministic: ep(expired prob) p_old p_new d_none."""
        m = make_hermetic_skill_manager(tmp_path)
        m.pool = _cache_pool(skill_cache_probation_ttl_turns=5, skill_cache_max_evict_per_tick=10)
        m.pool.telemetry = tel
        m._global_activity_turns = 100
        m._cache_target = lambda: 3
        m._metrics = {
            'ep':    _cache_active_entry(origin=ORIGIN_PROBATION, prefetched_turn=0),   # expired, oldest
            'p_old': _cache_active_entry(origin=ORIGIN_PROBATION, prefetched_turn=96),  # fresh (age 4<ttl), oldest
            'p_new': _cache_active_entry(origin=ORIGIN_PROBATION, prefetched_turn=98),  # fresh, newest
            'd_none': _cache_active_entry(last_load_turn=None),  # demand, never loaded → next victim
            'd_old': _cache_active_entry(last_load_turn=10),
            'd_mid': _cache_active_entry(last_load_turn=50),
            'prot':  _cache_active_entry(last_load_turn=100),    # within fair window → protected
        }
        return m

    def _prefetch_seed_manager(self, tmp_path):
        """One servable INACTIVE (cache-evicted) skill on disk that matches 'zebra quantum'.

        Mirrors the evict-commit fixture's seed-the-state style, but the admit path runs the
        REAL match_skills (include_inactive=True), so the skill must be discoverable on disk —
        not just present in _metrics. Seed inactive via REASON_CACHE (not disable_skill, which
        sets REASON_MANUAL and is vetoed by prefetch's never-auto-revive guard)."""
        m = make_hermetic_skill_manager(tmp_path)
        root = tmp_path / 'prefetch_skills'
        # G+C3 min-2 token gate: 'zebra quantum' shared by name/desc/trigger (same trick as
        # TestScanSkillsInactiveMatch, proven to match a 'zebra quantum' query).
        _write_named_skill(root, 'cache-zebra', 'zebra quantum fixture', 'zebra quantum')
        m._cache_ttl = 0.0
        m.discover([root])
        m.pool = _cache_pool(skill_cache_commit_enabled=True)
        # Cache-evicted → servable inactive: REASON_CACHE (auto-revivable), not REASON_MANUAL.
        with m._metrics_lock:
            m._metrics['cache-zebra'] = _default_metrics_entry('inactive')
            m._metrics['cache-zebra']['inactive_reason'] = REASON_CACHE
        m._disabled_names.add('cache-zebra')
        return m

    def test_admit_shadow_records_without_mutating(self, tmp_path):
        """active ON + commit OFF: prefetch decides the candidate but mutates nothing —
        symmetric twin of the evict shadow test."""
        m = self._prefetch_seed_manager(tmp_path)
        decided = m.prefetch_for_task('zebra quantum', commit=False)
        assert 'cache-zebra' in decided                      # decision computed
        assert m._metrics['cache-zebra']['status'] != 'active'   # NOT flipped to active
        assert m._metrics['cache-zebra']['status'] == 'inactive'
        assert m._metrics['cache-zebra']['origin'] is None       # no probation tag applied
        assert 'cache-zebra' in m._disabled_names               # not re-enabled

    def test_admit_commit_activates_as_probation(self, tmp_path):
        """active ON + commit ON: the matching cache-evicted skill is admitted — status flips to
        active, origin=probation, removed from _disabled_names (symmetric twin of the evict-commit
        test, which flips the opposite direction to inactive/REASON_CACHE)."""
        m = self._prefetch_seed_manager(tmp_path)
        admitted = m.prefetch_for_task('zebra quantum', commit=True)
        assert 'cache-zebra' in admitted
        assert m._metrics['cache-zebra']['status'] == 'active'
        assert m._metrics['cache-zebra']['origin'] == ORIGIN_PROBATION
        assert 'cache-zebra' not in m._disabled_names          # re-served

    def test_evict_shadow_records_without_mutating(self, tmp_path):
        """active ON + commit OFF: victims decided and recorded, pool untouched."""
        from unittest.mock import Mock
        tel = Mock()
        m = self._over_target_manager(tmp_path, tel)
        victims = m.cache_evict_tick(commit=False)
        assert victims == ['ep', 'p_old', 'p_new', 'd_none']
        assert all(v['status'] == 'active' for v in m._metrics.values())   # zero mutation
        tel.set_skill_cache_active_size.assert_called_once_with(7)        # gauge set even on a shadow tick
        tel.record_skill_cache_evict.assert_called_once_with(
            commit=False, victims_by_category={'probation_expired': 1, 'probation': 2, 'demand': 1})
        tel.record_skill_cache_promotion.assert_not_called()

    def test_evict_commit_applies_and_records_commit(self, tmp_path):
        """active ON + commit ON: victims flipped to inactive/REASON_CACHE; commit recorded."""
        from unittest.mock import Mock
        tel = Mock()
        m = self._over_target_manager(tmp_path, tel)
        victims = m.cache_evict_tick(commit=True)
        assert victims == ['ep', 'p_old', 'p_new', 'd_none']
        for nm in victims:
            assert m._metrics[nm]['status'] == 'inactive'
            assert m._metrics[nm]['inactive_reason'] == REASON_CACHE
        assert m._metrics['prot']['status'] == 'active'   # protected survivor untouched
        tel.record_skill_cache_evict.assert_called_once_with(
            commit=True, victims_by_category={'probation_expired': 1, 'probation': 2, 'demand': 1})

    def test_evict_default_kwarg_is_shadow(self, tmp_path):
        """Default-path twin: omitting commit= behaves as shadow — proves opt-in, not always-on."""
        from unittest.mock import Mock
        tel = Mock()
        m = self._over_target_manager(tmp_path, tel)
        victims = m.cache_evict_tick()   # kwarg omitted → method default commit=False
        assert victims == ['ep', 'p_old', 'p_new', 'd_none']
        assert all(v['status'] == 'active' for v in m._metrics.values())
        tel.record_skill_cache_evict.assert_called_once()
        assert tel.record_skill_cache_evict.call_args.kwargs['commit'] is False

    def test_boundary_worker_threads_commit_flag(self):
        """Wiring layer: the REAL engine worker resolves the flag live and PASSES it to both
        prefetch and evict. Assert the targeted call list is non-empty before the all()."""
        from unittest.mock import MagicMock
        from agent_cascade.engine.core import ExecutionEngine
        sm = MagicMock()
        sm._cache_commit_enabled.return_value = True
        ExecutionEngine._run_skill_cache_boundary(None, sm, 'task text')
        targeted = sm.prefetch_for_task.call_args_list + sm.cache_evict_tick.call_args_list
        assert targeted, 'boundary worker must call prefetch and/or evict'
        assert all((c.kwargs or {}).get('commit') is True for c in targeted)
        # negative twin: flag off → commit threaded as False.
        sm2 = MagicMock()
        sm2._cache_commit_enabled.return_value = False
        ExecutionEngine._run_skill_cache_boundary(None, sm2, 'task text')
        assert sm2.prefetch_for_task.call_args.kwargs['commit'] is False
        assert sm2.cache_evict_tick.call_args.kwargs['commit'] is False

    def test_pool_idle_tick_threads_commit_flag(self):
        """Wiring layer: the REAL pool idle safety tick resolves the flag live and passes it.
        Driven with a stubbed stop event (one body pass, then the loop exits — no sleeping)."""
        from unittest.mock import MagicMock
        from agent_cascade.pool.core import AgentPool
        sm = MagicMock()
        sm._cache_commit_enabled.return_value = True
        stop = MagicMock()
        stop.wait.side_effect = [False, True]   # one body run, then exit
        AgentPool._skill_cache_idle_loop(SimpleNamespace(skill_manager=sm, _skill_cache_idle_stop=stop), 0.0)
        targeted = sm.cache_evict_tick.call_args_list
        assert targeted, 'idle tick must still call cache_evict_tick'
        assert all((c.kwargs or {}).get('commit') is True for c in targeted)
        # negative twin: flag off → commit threaded as False.
        sm2 = MagicMock()
        sm2._cache_commit_enabled.return_value = False
        stop2 = MagicMock()
        stop2.wait.side_effect = [False, True]
        AgentPool._skill_cache_idle_loop(SimpleNamespace(skill_manager=sm2, _skill_cache_idle_stop=stop2), 0.0)
        assert sm2.cache_evict_tick.call_args.kwargs['commit'] is False


# ===========================================================================
# BUG_0618 — active-skill-block residency flag + no-op re-load counter fix
# ===========================================================================

class TestActiveSkillResidencyBug0618:
    """BUG_0618: (a) no-op re-load does not inflate durable counters;
    (b) a skill truncated out of the cap stays out across rebuilds;
    (c) eviction clears residency and an explicit re-load re-injects + counts once."""

    def test_noop_reload_does_not_inflate_counters(self, hermetic_skill_manager, tmp_path):
        """FIX A: re-loading an already-active skill leaves total_loads /
        agent_selected_loads UNCHANGED (pre-fix they were bumped by the no-op)."""
        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        _write_skill_file(root, 'b618-a')
        m._cache_ttl = 0.0
        m.discover([root])

        inst = SimpleNamespace(_loaded_skill_names=None, _resident_skill_names=None,
                               agent_class='coder')
        pool, enqueued = _make_load_pool(m, inst)
        tool = LoadSkill(agent_pool=pool)

        tool.call({'skill_names': 'b618-a'}, agent_instance_name='Main')   # fresh load
        with m._metrics_lock:
            entry = m._metrics['b618-a']
            first = (entry['total_loads'], entry.get('agent_selected_loads', 0))
        assert first == (1, 1), f'fresh load should count once, got {first}'

        tool.call({'skill_names': 'b618-a'}, agent_instance_name='Main')   # no-op re-load
        with m._metrics_lock:
            entry = m._metrics['b618-a']
            second = (entry['total_loads'], entry.get('agent_selected_loads', 0))
        assert second == first, f'no-op re-load inflated counters: {first} -> {second}'
        assert len(enqueued) == 1, 'only the fresh load should enqueue a USER message'

    def test_truncated_skill_stays_out_across_rebuilds(self, hermetic_skill_manager,
                                                        tmp_path, monkeypatch):
        """FIX B load-bearing for the resolver FILTER: with the count cap DISABLED (MAX=0, so
        the `[:max_skills]` slice is a no-op and can NEVER drop a skill), seed the resident set
        to EXCLUDE s3 (simulating it having been evicted earlier). Then the ONLY mechanism that
        can keep s3 out of the rebuilt block is the `_resolve_instance_skill_bodies` residency
        filter — so deleting that filter makes this test fail."""
        import agent_cascade.settings as settings
        from agent_cascade.engine.system_prompt import _resolve_instance_skill_bodies
        from agent_cascade.engine.helpers import mark_resident_skill_names

        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        for name in ('b618-s1', 'b618-s2', 'b618-s3'):
            _write_skill_file(root, name)
        m._cache_ttl = 0.0
        m.discover([root])

        # Cap disabled → production applies NO `[:max_skills]` truncation here.
        monkeypatch.setattr(settings, 'MAX_ACTIVE_SKILLS_PER_SESSION', 0)
        pool = SimpleNamespace(skill_manager=m,
                               settings=SimpleNamespace(default_load_skill_mode='AUTO'))
        # All three are in the name list (resolver re-derives runtime loads), but s3 is NOT
        # resident — this is the simulated eviction. _loaded_skill_names keeps s3 on purpose.
        inst = SimpleNamespace(_loaded_skill_names=['b618-s1', 'b618-s2', 'b618-s3'],
                               _resident_skill_names={'b618-s1', 'b618-s2'},
                               conversation=[], agent_class='coder')

        def rebuild():
            pairs = _resolve_instance_skill_bodies(pool, inst)   # filter is the ONLY remover
            max_skills = int(settings.MAX_ACTIVE_SKILLS_PER_SESSION or 0)
            if max_skills > 0 and len(pairs) > max_skills:       # matches production: no-op at MAX=0
                pairs = _order_self_augmentation_first(pairs)[:max_skills]
            mark_resident_skill_names(inst, pairs)
            return {n for n, _ in pairs}

        kept = rebuild()
        # s3 is in the name list but absent from the resident set → the filter drops it.
        assert 'b618-s3' in inst._loaded_skill_names            # it WAS re-derivable
        assert 'b618-s3' not in kept                            # only the filter removed it
        assert kept == {'b618-s1', 'b618-s2'}
        assert 'b618-s3' not in inst._resident_skill_names
    def test_eviction_clears_residency_and_reinject_counts_once(self, hermetic_skill_manager,
                                                                  tmp_path):
        """FIX B: cap eviction clears residency; a subsequent explicit load_skill
        re-injects the skill AND counts exactly once, re-homing it into residency."""
        from agent_cascade.engine.helpers import mark_resident_skill_names

        m = hermetic_skill_manager
        root = tmp_path / 'skills'
        for name in ('b618-e1', 'b618-e2'):
            _write_skill_file(root, name)
        m._cache_ttl = 0.0
        m.discover([root])

        # e1 is resident in the block (spawn) but never USER-injected, so it is not
        # dedup-blocked on the USER-message channel.
        inst = SimpleNamespace(_loaded_skill_names=[], _resident_skill_names=None,
                               agent_class='coder')
        mark_resident_skill_names(inst, [('b618-e1', 'body')])
        assert 'b618-e1' in inst._resident_skill_names

        mark_resident_skill_names(inst, [('b618-e2', 'body')])   # cap keeps only e2
        assert 'b618-e1' not in inst._resident_skill_names       # residency cleared

        pool, enqueued = _make_load_pool(m, inst)
        tool = LoadSkill(agent_pool=pool)
        tool.call({'skill_names': 'b618-e1'}, agent_instance_name='Main')

        assert len(enqueued) == 1, 'evicted skill must re-inject (not dedup-blocked)'
        with m._metrics_lock:
            entry = m._metrics['b618-e1']
            assert entry['total_loads'] == 1
            assert entry.get('agent_selected_loads', 0) == 1
        assert 'b618-e1' in inst._resident_skill_names   # fresh load re-marked resident
