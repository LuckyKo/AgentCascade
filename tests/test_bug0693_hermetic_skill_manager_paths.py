"""BUG_0693 — make_hermetic_skill_manager `with_skill_paths` opt-in.

Without the flag, `_skill_paths` stays `[]` and disk-derived helpers
(`_servable_skill_names` etc.) scan an empty corpus: assertions against them
cannot fail. With it, they scan the redirected tmp production root.
"""
from pathlib import Path

from tests.conftest import make_hermetic_skill_manager


def _seed_skill(root: Path, name: str) -> None:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: hermetic fixture skill\n'
        f'version: "1.0.0"\ntriggers:\n  - test\n---\n# Body\n',
        encoding='utf-8')


def test_default_leaves_skill_paths_empty(tmp_path):
    m = make_hermetic_skill_manager(tmp_path)
    assert m._skill_paths == []


def test_with_skill_paths_wires_redirected_production_root(tmp_path):
    m = make_hermetic_skill_manager(tmp_path, with_skill_paths=True)
    assert m._skill_paths == [m._production_skills_dir]
    assert str(m._production_skills_dir).startswith(str(tmp_path))


def test_servable_skill_names_sees_seeded_skill_with_flag(tmp_path):
    m = make_hermetic_skill_manager(tmp_path, with_skill_paths=True)
    _seed_skill(m._production_skills_dir, 'seeded-one')
    assert 'seeded-one' in m._servable_skill_names()


def test_servable_skill_names_vacuous_without_flag(tmp_path):
    """Documents the BUG_0693 trap: same seed, empty corpus -> empty set."""
    m = make_hermetic_skill_manager(tmp_path)
    _seed_skill(m._production_skills_dir, 'seeded-one')
    assert m._servable_skill_names() == set()
