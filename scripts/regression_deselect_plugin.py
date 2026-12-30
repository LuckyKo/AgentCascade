"""Pytest plugin: deselect node IDs listed in a file.

Loaded by ``scripts/run_regression.py --resume`` via
``-p regression_deselect_plugin``. The file to read is named by the
``RUN_REGRESSION_DESELECT_FILE`` environment variable, one node ID per
line. Using a file instead of one ``--deselect`` argument per node ID
keeps the command line short enough for large resumed runs.

A missing or unreadable file, or an unset environment variable, is a
no-op. Node IDs in the file that are absent from collection are
harmless no-ops.
"""

from __future__ import annotations

import os

ENV_VAR = 'RUN_REGRESSION_DESELECT_FILE'


def pytest_collection_modifyitems(config, items):
    path = os.environ.get(ENV_VAR)
    if not path:
        return
    try:
        with open(path, encoding='utf-8') as handle:
            node_ids = {line.strip() for line in handle}
    except OSError:
        return
    node_ids.discard('')
    if not node_ids:
        return
    items[:] = [item for item in items if item.nodeid not in node_ids]
