"""BUG_0662: the repo's Python floor is 3.12 and must stay documented.

The codebase uses PEP 701 same-quote nested f-strings (a `'`-quoted string nested
inside the replacement field of an `f'...'` literal). See
``agent_cascade/dna_cohort.py`` — e.g. ``f'...{coverage.get('labeled', 0)}...'``.
On Python < 3.12 those cannot parse *at all*, so the whole module fails to import
and its tests silently vanish from collection.

The `pre-commit` ``fix double quoted strings`` hook rewrites `"..."` -> `'...'`
without being f-string aware, so it can manufacture *more* such sites at commit time
(see the lesson ``.agent_lessons/double-quote-fixer-can-emit-pep701-only-fstrings.md``).
As long as any same-quote f-string ships, lowering the documented floor would turn
those sites into silent import failures that CI cannot see.

This is a docs/config consistency guard only — it changes no runtime behavior. It
asserts three things so a restored lower floor cannot slip in silently:

  1. The machine-readable floor (`setup.py` ``python_requires``) is >= 3.12 while
     any shipped same-quote f-string exists.
  2. The human-readable floor (``README.md`` Prerequisites) agrees with it exactly.
  3. The CI matrix pins agree with it exactly (we actually test the floor we claim).
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# 3.12 is required for PEP 701 same-quote nested f-strings.
PEP701_MIN = (3, 12)


def _read(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding='utf-8')


def _parse_version(text: str) -> tuple:
    m = re.search(r'(\d+)\.(\d+)', text)
    if not m:
        raise AssertionError(f'no X.Y version found in {text!r}')
    return (int(m.group(1)), int(m.group(2)))


def _python_requires_floor() -> tuple:
    """Parse setup.py python_requires -> (major, minor).

    Anchored at line start (re.MULTILINE) so a commented-out
    ``python_requires='>=3.12'`` above a real downgraded line cannot mask it.
    """
    src = _read('setup.py')
    m = re.search(r"^\s*python_requires\s*=\s*['\"]([^'\"]+)['\"]", src, re.MULTILINE)
    assert m, (
        '[BUG_0662] setup.py has no machine-readable python_requires; the Python floor '
        'is not declared in packaging metadata')
    return _parse_version(m.group(1))


def _readme_prereq_floor() -> tuple:
    """Parse the first 'Python X.Y' token inside the README Prerequisites section."""
    src = _read('README.md')
    m = re.search(r'^### Prerequisites\b(.*)', src, re.MULTILINE | re.DOTALL)
    assert m, '[BUG_0662] README.md has no "### Prerequisites" section'
    # Stop at the next Markdown heading (any level >= 2), so a later section that
    # mentions another "Python X.Y" cannot be mistaken for the Prerequisites floor.
    section = re.split(r'^#{2,} ', m.group(1), maxsplit=1, flags=re.MULTILINE)[0]
    py = re.search(r'Python\s+(\d+)\.(\d+)', section)
    assert py, '[BUG_0662] README Prerequisites does not state a Python X.Y floor'
    return (int(py.group(1)), int(py.group(2)))


def _ci_pins() -> list:
    """Return the set of python-version pins across the test workflow."""
    src = _read('.github/workflows/tests.yml')
    pins = [
        _parse_version(v)
        for v in re.findall(r"python-version:\s*['\"]?(\d+\.\d+)", src)
    ]
    assert pins, '[BUG_0662] .github/workflows/tests.yml declares no python-version pins'
    return pins


def _same_quote_fstring_sites(subdir: str = 'agent_cascade') -> list:
    """Return (path, lineno) for f-strings whose replacement field reuses the same quote.

    Source-scan heuristic (the method the lesson prescribes — do NOT use `tokenize`
    here: Python 3.12 splits f-strings into FSTRING_START/MIDDLE/TOKEN/END, so a
    `tokenize.STRING`-based scan is vacuously empty, the very trap this guards).

    A single- or double-quoted f-string is a PEP 701 "same-quote" site when, after the
    opening quote, the body runs up to a `{` and the same quote char reappears inside
    that replacement field before any nested brace — i.e. a same-quoted string literal
    nested in the field, e.g. ``f'...{d.get('k', 0)}...'``.

    Conservative: it is precise for the common ``.get('k')`` / ``.join('x')`` pattern
    and never under-reports those; a clean implicit concat like ``f'{x}' 'tail'`` may
    over-report (harmless — it only adds a floor requirement already met). It does not
    chase every exotic nesting, but a non-empty result plus the floor check is what the
    guard needs.
    """
    sites = []
    root = REPO_ROOT / subdir
    patterns = [
        re.compile(r"(?<![A-Za-z0-9_])f[rRbBuUfF]*'[^']*\{[^{}]*'"),
        re.compile(r'(?<![A-Za-z0-9_])f[rRbBuUfF]*"[^"]*\{[^{}]*"'),
    ]
    for path in sorted(root.rglob('*.py')):
        try:
            src = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        for pat in patterns:
            for m in pat.finditer(src):
                lineno = src.count('\n', 0, m.start()) + 1
                sites.append((str(path), lineno))
    return sites


def test_shipped_same_quote_fstrings_exist():
    """Guard the detector's premise: shipped code actually uses PEP 701 same-quote
    f-strings, so the 3.12 floor is load-bearing (mirrors the lesson's re-check).

    If this fails, either all same-quote f-strings were removed (the floor may become
    revisitable — update this test deliberately) or the detector regressed.
    """
    sites = _same_quote_fstring_sites()
    assert sites, (
        '[BUG_0662] no same-quote f-string found in agent_cascade/ — the detector for '
        'PEP 701 sites regressed, or the precedent was removed; if the latter, revisit '
        'the documented Python floor together with this test')


def test_documented_floor_satisfies_same_quote_requirement():
    """While any shipped same-quote f-string exists, the machine-readable floor must be
    >= 3.12, or those files fail to import on older interpreters."""
    sites = _same_quote_fstring_sites()
    if not sites:
        return  # no PEP 701 dependency right now
    floor = _python_requires_floor()
    assert floor >= PEP701_MIN, (
        f'[BUG_0662] {len(sites)} PEP 701 same-quote f-string site(s) ship in the tree '
        f'(e.g. {sites[0]}) but setup.py python_requires floor is {floor}, below '
        f'{PEP701_MIN}. Lowering the floor without removing these sites turns them into '
        'silent import failures. See '
        '.agent_lessons/double-quote-fixer-can-emit-pep701-only-fstrings.md')


def test_documented_floors_are_consistent():
    """setup.py, README and CI must all declare the same floor — no silent drift, and
    CI must actually test the floor we advertise."""
    setup_floor = _python_requires_floor()
    readme_floor = _readme_prereq_floor()
    assert readme_floor == setup_floor, (
        f'[BUG_0662] README Prerequisites floor {readme_floor} disagrees with setup.py '
        f'python_requires floor {setup_floor}. Keep the documented floor single-sourced.')
    pins = _ci_pins()
    assert all(p == setup_floor for p in pins), (
        f'[BUG_0662] CI python-version pins {sorted(set(pins))} do not all match the '
        f'documented floor {setup_floor}; CI must exercise the floor we advertise.')
