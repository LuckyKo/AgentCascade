"""BUG_0744 — tests for scripts/collected_test_count.py.

Fixture files are built in tmp_path; one live-tree smoke test uses a real
file. The helper is imported by path (scripts/ is not a package).
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'collected_test_count.py'

_spec = importlib.util.spec_from_file_location('collected_test_count', SCRIPT)
ctc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ctc)


def write(tmp_path, name, source):
    path = tmp_path / name
    path.write_text(source, encoding='utf-8')
    return path


PLAIN = '''
def test_one():
    pass

def test_two():
    pass

def helper():
    pass

async def test_async():
    pass
'''

PARAMETRIZE = '''
import pytest

@pytest.mark.parametrize('x', [1, 2, 3])
def test_values(x):
    pass

@pytest.mark.parametrize('x', [1, 2], ids=['a', 'b'])
def test_with_ids(x):
    pass

@pytest.mark.parametrize('x', (10, 20))
def test_tuple(x):
    pass

@pytest.mark.parametrize('x, y', [(1, 'a'), (2, 'b')])
def test_multi_arg(x, y):
    pass

def test_plain():
    pass
'''

STACKED = '''
import pytest

@pytest.mark.parametrize('x', [1, 2])
@pytest.mark.parametrize('y', ['a', 'b', 'c'])
def test_stacked(x, y):
    pass
'''

CLASS_NESTED = '''
import pytest

class TestGroup:
    def test_method(self):
        pass

    @pytest.mark.parametrize('x', [1, 2])
    def test_param(self, x):
        pass

    class TestInner:
        def test_inner(self):
            pass

def test_top():
    pass
'''

MISMATCH = '''
# def test_ghost():
def test_real():
    pass

DOC = "def test_in_a_string()"
'''

NONLITERAL = '''
import pytest

VALUES = [1, 2, 3]

@pytest.mark.parametrize('x', VALUES)
def test_from_name(x):
    pass

@pytest.mark.parametrize('x', make_values())
def test_from_call(x):
    pass

@pytest.mark.parametrize('x', [1, 2, *EXTRA])
def test_starred(x):
    pass
'''


def test_plain_defs(tmp_path):
    result = ctc.count_file(write(tmp_path, 'test_plain.py', PLAIN))
    assert result['defs'] == 3
    assert result['textual_defs'] == 3
    assert result['parametrize_cases'] == 0
    assert result['collected'] == 3
    assert result['mismatch'] is False
    assert result['nonliteral_parametrize'] is False


def test_parametrize_expansion(tmp_path):
    result = ctc.count_file(write(tmp_path, 'test_param.py', PARAMETRIZE))
    assert result['defs'] == 5
    # 3 + 2 (ids= ignored) + 2 (tuple) + 2 + 1 plain = 10
    assert result['collected'] == 10
    assert result['parametrize_cases'] == 5
    assert result['nonliteral_parametrize'] is False


def test_stacked_parametrize_is_product(tmp_path):
    result = ctc.count_file(write(tmp_path, 'test_stacked.py', STACKED))
    assert result['defs'] == 1
    assert result['collected'] == 6  # 2 x 3, cartesian product
    assert result['parametrize_cases'] == 5


def test_class_nested_tests(tmp_path):
    result = ctc.count_file(write(tmp_path, 'test_nested.py', CLASS_NESTED))
    assert result['defs'] == 4
    assert result['collected'] == 5  # parametrized method expands 2x
    assert result['mismatch'] is False


def test_textual_vs_ast_mismatch_flagged(tmp_path):
    result = ctc.count_file(write(tmp_path, 'test_mismatch.py', MISMATCH))
    assert result['defs'] == 1
    assert result['textual_defs'] == 3  # comment + string literal
    assert result['mismatch'] is True
    assert result['collected'] == 1  # AST is authoritative


def test_nonliteral_parametrize_falls_back_to_one(tmp_path):
    result = ctc.count_file(write(tmp_path, 'test_nonliteral.py', NONLITERAL))
    assert result['defs'] == 3
    assert result['collected'] == 3  # each conservative fallback of 1
    assert result['nonliteral_parametrize'] is True


def test_bare_name_parametrize_not_counted(tmp_path):
    # Only ast.Attribute counts; a bare imported `parametrize` is ignored.
    path = write(tmp_path, 'test_bare.py',
                 'from pytest import parametrize\n\n'
                 "@parametrize('x', [1, 2, 3])\ndef test_bare(x):\n    pass\n")
    result = ctc.count_file(path)
    assert result['defs'] == 1
    assert result['collected'] == 1


def test_main_human_and_json(tmp_path, capsys):
    path = write(tmp_path, 'test_plain.py', PLAIN)
    assert ctc.main([str(path)]) == 0
    out = capsys.readouterr().out
    assert 'defs=3' in out and 'collected=3' in out and 'TOTAL:' in out

    assert ctc.main([str(path), '--json']) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['totals']['collected'] == 3
    assert payload['files'][0]['defs'] == 3
    assert payload['files'][0]['parametrize_cases'] == 0


def test_main_mismatch_exit_1(tmp_path, capsys):
    path = write(tmp_path, 'test_mismatch.py', MISMATCH)
    assert ctc.main([str(path)]) == 1
    assert 'MISMATCH' in capsys.readouterr().out


def test_main_missing_path_exit_2(tmp_path):
    assert ctc.main([str(tmp_path / 'nope.py')]) == 2


def test_main_directory_recursion(tmp_path):
    write(tmp_path, 'test_a.py', PLAIN)
    sub = tmp_path / 'sub'
    sub.mkdir()
    write(sub, 'test_b.py', STACKED)
    proc = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path), '--json'],
                          capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout)
    assert payload['totals']['files'] == 2
    assert payload['totals']['defs'] == 4
    assert payload['totals']['collected'] == 9  # 3 plain + 6 stacked


@pytest.mark.skipif(not (ROOT / 'tests' / 'test_dna_version_bump.py').is_file(),
                    reason='live-tree smoke file absent')
def test_live_tree_smoke():
    path = ROOT / 'tests' / 'test_dna_version_bump.py'
    result = ctc.count_file(path)
    assert result['defs'] > 0
    assert result['collected'] >= result['defs']
    assert result['mismatch'] is False
    assert result['textual_defs'] == result['defs']
