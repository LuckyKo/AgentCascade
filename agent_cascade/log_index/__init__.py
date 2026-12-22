"""Public surface of the SQLite FTS5 log + knowledge index subsystem.

Index build (see :mod:`.indexer`) and query (see :mod:`.search`). Callers import
from here rather than reaching into the submodules.
"""

from __future__ import annotations

from agent_cascade.log import _AppLoggerProxy
from pathlib import Path

from .coverage import (
    INDEX_FULLY_MAX_EXTRA_PASSES,
    INDEX_FULLY_MAX_WALL_S,
    coverage_facts,
    drain_index_to_completion,
    format_last_indexed,
)
from .indexer import (
    DEFAULT_DB_NAME,
    LogIndexer,
    index_path_for,
    is_fts5_available,
    update_index,
)
from .search import (
    FTS5_UNAVAILABLE_MSG,
    INDEX_DISABLED_MSG,
    SearchError,
    SearchHit,
    asdict,
    list_instances,
    search_all,
    search_knowledge,
    search_logs,
)

logger = _AppLoggerProxy()

#: ``agents_dir``-relative location of the shared global skill store the indexer scans.
_GLOBAL_SKILLS_SUBPATH = ('global', 'skills')


def resolve_vault_roots(agent_pool) -> list[Path]:
    """Caller-side builder of the memory-vault roots fed to the indexer.

    Delegates to ``memory_hint.vault.discover_vaults`` (base_dir + extra RO/RW
    folders). The indexer never discovers vaults itself; this is the call-site
    adapter that turns a pool into that argument. Best-effort: returns ``[]`` when
    there is no pool / operation manager, or discovery raises.
    """
    if agent_pool is None:
        return []
    om = getattr(agent_pool, 'operation_manager', None)
    if om is None:
        return []
    try:
        from agent_cascade.memory_hint.vault import discover_vaults
        return discover_vaults(om)
    except Exception as e:  # noqa: BLE001 — input resolution is best-effort
        logger.debug('[LOG_INDEX] vault discovery failed: %s', e)
        return []


def resolve_skill_root(agent_pool) -> Path | None:
    """Caller-side builder of the ``agents/global/skills`` dir fed to the indexer.

    Returns ``None`` when the pool exposes no ``agents_dir``; the indexer skips
    skill scanning for a ``None`` / missing root. Only the shared global store is in
    scope for v1 (per the subsystem's documented coverage).
    """
    if agent_pool is None:
        return None
    agents_dir = getattr(agent_pool, 'agents_dir', None)
    if agents_dir is None:
        return None
    return Path(agents_dir).joinpath(*_GLOBAL_SKILLS_SUBPATH)


__all__ = [
    'DEFAULT_DB_NAME',
    'FTS5_UNAVAILABLE_MSG',
    'INDEX_DISABLED_MSG',
    'INDEX_FULLY_MAX_EXTRA_PASSES',
    'INDEX_FULLY_MAX_WALL_S',
    'LogIndexer',
    'SearchError',
    'SearchHit',
    'asdict',
    'coverage_facts',
    'drain_index_to_completion',
    'format_last_indexed',
    'index_path_for',
    'is_fts5_available',
    'list_instances',
    'resolve_skill_root',
    'resolve_vault_roots',
    'search_all',
    'search_knowledge',
    'search_logs',
    'update_index',
]
