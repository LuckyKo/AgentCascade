"""Regression test for BUG_0745.

The grep tool's ``include``/``exclude`` schema examples in TOOL_METADATA
used to advertise a slash-bearing glob (``"docs/*"``) even though those
parameters are file-name-only globs (enforced since BUG_0592). The example
itself would be rejected. Assert every quoted example in both schema
descriptions is a basename glob (no path separator) and that the wording
says so.
"""
import re

from agent_cascade.prompts.dna import TOOL_METADATA

_QUOTED = re.compile(r'"([^"]*)"')


def _examples(param: str) -> list[str]:
    desc = TOOL_METADATA['grep']['parameters'][param]
    return _QUOTED.findall(desc)


def test_grep_schema_examples_are_basename_only():
    for param in ('include', 'exclude'):
        desc = TOOL_METADATA['grep']['parameters'][param]
        assert 'file-name-only' in desc.lower(), (
            f'{param} schema must state file-name-only: {desc!r}'
        )
        examples = _examples(param)
        assert examples, f'non-vacuous: no quoted examples found for {param!r}'
        for example in examples:
            assert '/' not in example and '\\' not in example, (
                f'{param} example {example!r} contains a path separator: {desc!r}'
            )
