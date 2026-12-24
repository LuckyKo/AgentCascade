# Copyright 2023 The Qwen team, Alibaba Group. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""``tool_search`` — deferred MCP tool discovery.

Core tools are always offered; MCP (dynamic) tools are *deferred* behind this fixed
``tool_search`` tool. Searching unlocks a *subset* of the deferred tools for the calling
instance: the matched names are appended to the instance's ``_discovered_mcp_tools`` tail
(see ``engine/helpers.py`` Seam A) and become part of the ``functions=`` payload from the
next call on. Undiscovered deferred tools are never offered, which is the token win.

The ``description`` is a FIXED class attribute (``dna.py`` ``TOOL_METADATA``) so the tool
itself never shifts in the prompt prefix as MCP servers connect or disconnect.

Ranking is a self-contained Okapi BM25 (``k1=1.2, b=0.75``, name-weighted, local-name
bonus), a port of pi's ``durable/src/search.ts`` adapted to AC's ``server-tool`` naming —
the name-boost and local-name fields split on ``-`` (``mcp_manager.py`` naming rule), not
pi's ``__``. It deliberately avoids ``rank_bm25`` (an optional ``[rag]`` extra) and
``keyword_search`` (coupled to RAG ``Record`` docs): ``tool_search`` is a core, always-on
tool and must not require a soft dependency.
"""

import json
import math
import re
from collections import Counter
from typing import Any, Dict, List, Optional

from agent_cascade.log import logger
from agent_cascade.prompts.dna import TOOL_METADATA
from agent_cascade.tools.base import BaseTool, register_tool
from agent_cascade.tools.tool_deferral import CATALOG_DESC_LEN

# ── JSON result envelope (F2: AC tools return a str; the re-derivation parse target) ──
# ``call()`` returns human text followed by one trailing line that is valid JSON.
# ``pool/session_io.py`` re-derives ``_discovered_mcp_tools`` from these envelope lines on
# session load, so a prose-parsing dependency is avoided. These names are the single
# source of truth — import them (do not hardcode) in tests and in session re-derivation.
TOOL_SEARCH_ENVELOPE_KEY = 'tool_search'
DISCOVERED_KEY = 'loaded'
# BUG_0702 machine-readable match sentinel. ``MATCHED_KEY`` distinguishes a searched-but-
# nothing-relevant miss (False) from the catalog / no-context shapes that also carry
# ``loaded: []``; ``MISSING_KEY`` reports exact-names-mode requests that resolved to no
# deferred tool. Like the catalog keys below, both are emitted only when REQUESTED
# (``is not None``) — session re-derivation reads DISCOVERED_KEY only, so the catalog and
# no-context envelopes stay byte-identical to their pre-BUG_0702 shapes. Names are the
# single source of truth — import (do not hardcode) them in tests.
MATCHED_KEY = 'matched'
MISSING_KEY = 'missing'

# ── Catalog mode (empty query → read-only listing of ALL deferred MCP tools) ──
# The catalog is a bounded tool RESULT (conversation text), NOT part of the ``functions``
# array, so the deferral feature's KV-cache prefix stability is fully preserved. These keys
# extend the envelope alongside DISCOVERED_KEY (which stays present in EVERY mode); session
# re-derivation reads only DISCOVERED_KEY, so it remains compatible. Names are the single
# source of truth — import (do not hardcode) them in tests.
CATALOG_KEY = 'catalog'
COUNT_KEY = 'count'
TRUNCATED_KEY = 'truncated'
# Total tools shown in a catalog listing before it is marked truncated.
_CATALOG_MAX = 50
# Max chars of each tool's one-line (first-line) description in the catalog listing.
# SSoT lives in tool_deferral alongside truncate_catalog_desc; alias kept for the
# test/session imports that reference this module's name.
_CATALOG_DESC_LEN = CATALOG_DESC_LEN

# ── BM25 parameters (port of pi durable/src/search.ts) ──
_K1 = 1.2
_B = 0.75
# A query term present in a tool's NAME counts this many times its IDF, so a name hit
# beats any number of mentions in the description. pi's NAMESPACE_WEIGHT is not used: AC
# MCP names embed the server name inline (``server-tool``), so it is already in name terms.
_NAME_WEIGHT = 3.0

# AC MCP tool naming separator: ``server_name + '-' + tool.name`` (mcp_manager.py). pi
# uses ``__``; the local-name bonus and exact-name match must key on ``-`` for AC.
_NAME_SEP = '-'

# ── Relevance acceptance gate (BUG_0702) ─────────────────────────────────────────────
# A candidate matched by exactly ONE query term outside its NAME is kept only if that term
# carries at least this fraction of the query's TOTAL IDF mass. RELATIVE IDF mass, NOT
# document frequency: in a tiny candidate corpus (n_docs=1, common late in a session) a
# unique query term has df/n_docs == 1.0, so a df-ratio floor would flag the query's only
# term "generic" and drop the sole genuine hit; IDF mass is self-normalising, which also
# makes every single-term query immune (its matched mass equals the total mass, ratio 1.0).
# Exact-name hits, >=2-term coverage, and name-term hits bypass the floor — see the
# acceptance predicate in ``rank_deferred_tools``.
_IDF_COVERAGE_FLOOR = 0.25

# English stop words (subset of pi's), so short queries are not dominated by function
# words. Kept in-module (no dependency on keyword_search's larger list).
_STOP_WORDS = frozenset(
    'a an and are as at be by for from in is it of on or that this to with the our your '
    'we you they them his her its their'.split())


def _stem(term: str) -> str:
    """Naive singularizer (port of pi ``stem``): ``issues`` -> ``issue``, ``searches`` -> ``search``."""
    if len(term) > 4 and term.endswith('ies'):
        return term[:-3] + 'y'
    if len(term) > 4 and re.search(r'(ches|shes|sses|xes|zes)$', term):
        return term[:-2]
    if len(term) > 3 and term.endswith('s') and not term.endswith('ss'):
        return term[:-1]
    return term


def _tokenize(text: str) -> List[str]:
    """Lowercase, split camelCase/PascalCase and any non-alphanumeric (incl. ``-`` and ``_``)
    into words, drop stop words, and stem ASCII words. MCP names are ASCII so this ASCII
    tokenizer is sufficient (pi additionally runs a word segmenter for CJK, which AC does
    not need here)."""
    normalized = text
    normalized = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', normalized)
    normalized = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1 \2', normalized)
    normalized = re.sub(r'[^A-Za-z0-9]+', ' ', normalized).lower()
    out = []
    for word in normalized.split():
        if not word or word in _STOP_WORDS:
            continue
        out.append(_stem(word) if word.isascii() and word.isalnum() else word)
    return out


def _normalize_name(name: str) -> str:
    """Fold a tool name to a comparable form: lowercase, separators (``-``/``_``/space)
    collapsed to ``_`` so ``dev-radius`` matches ``dev_radius``."""
    return re.sub(r'[^a-z0-9]+', '_', name.strip().lower()).strip('_')


def rank_deferred_tools(query: str, documents: List[Dict[str, str]], limit: int) -> List[str]:
    """Okapi BM25 (``k1=1.2, b=0.75``) over ad-hoc ``{'name','text'}`` docs; best-match names
    first, ties keep input order.

    - A term in the tool NAME scores ``NAME_WEIGHT`` times its IDF (beats any text mentions).
    - A tool whose whole local name (after the last ``-``) is covered by the query gets a
      bonus worth one more match of every query term.
    - A query equal to the whole name or its local part ranks that tool first, before coverage.
    - Only ``text`` is length-normalized, so a long name does not penalize a tool.
    - Relevance acceptance gate (BUG_0702): a doc is kept iff it is an exact name hit, covers
      >=2 query terms, hits a term in its NAME, or — for a single text-only term — carries at
      least ``_IDF_COVERAGE_FLOOR`` of the query's total IDF mass. Weak incidental matches are
      dropped HERE so ``ToolSearch.call`` falls to its miss branch instead of unlocking the
      least-wrong top-N.
    """
    query_terms = list(dict.fromkeys(_tokenize(query)))
    if not query_terms or not documents or limit <= 0:
        return []

    query_term_set = set(query_terms)
    indexed = []
    for doc in documents:
        text_counts = Counter(_tokenize(doc['text']))
        name_terms = set(_tokenize(doc['name']))
        local_terms = list(dict.fromkeys(_tokenize(doc['name'].split(_NAME_SEP)[-1])))
        indexed.append({
            'name': doc['name'],
            'text_counts': text_counts,
            'text_length': sum(text_counts.values()),
            'name_terms': name_terms,
            'local_terms': local_terms,
        })

    n_docs = len(indexed)
    avg_length = sum(x['text_length'] for x in indexed) / n_docs or 1.0

    idf = {}
    for term in query_terms:
        freq = sum(1 for x in indexed if term in x['name_terms'] or term in x['text_counts'])
        idf[term] = math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
    local_name_bonus = sum(idf.values())

    exact_query = _normalize_name(query)
    total_idf = sum(idf.values())
    matches = []
    for x in indexed:
        length_norm = _K1 * (1.0 - _B + (_B * x['text_length']) / avg_length)
        score = 0.0
        covered = 0
        matched_idf = 0.0   # IDF mass of the query terms THIS doc matched (BUG_0702 gate)
        name_hit = False    # any matched term is in the doc's name terms (BUG_0702 gate)
        for term in query_terms:
            count = x['text_counts'].get(term, 0)
            in_name = term in x['name_terms']
            weight = ((_NAME_WEIGHT if in_name else 0.0)
                      + (count * (_K1 + 1.0)) / (count + length_norm))
            if weight > 0:
                covered += 1
                matched_idf += idf[term]
                name_hit = name_hit or in_name
            score += idf[term] * weight
        if score == 0:
            continue
        # local-name bonus: the tool's full local name (after the last '-') is in the query.
        if x['local_terms'] and all(term in query_term_set for term in x['local_terms']):
            score += local_name_bonus
        full_norm = _normalize_name(x['name'])
        local_norm = _normalize_name(x['name'].split(_NAME_SEP)[-1])
        exact = exact_query == full_norm or exact_query == local_norm
        # Acceptance gate (BUG_0702): exact name, >=2 covered query concepts, or a name-locked
        # term are always kept; a lone text-only term must carry a meaningful fraction of the
        # query's IDF mass (see _IDF_COVERAGE_FLOOR for why this is relative-IDF, not df).
        if not (exact or covered >= 2 or name_hit
                or matched_idf >= _IDF_COVERAGE_FLOOR * total_idf):
            continue
        matches.append({'name': x['name'], 'score': score, 'covered': covered, 'exact': exact})

    matches.sort(key=lambda m: (not m['exact'], -m['covered'], -m['score']))
    return [m['name'] for m in matches[:limit]]


@register_tool('tool_search')
class ToolSearch(BaseTool):
    # Fixed class-attribute description (never interpolates the deferred-tool list) so the
    # tool does not shift in the prompt prefix as MCP servers connect or disconnect.
    description = TOOL_METADATA['tool_search']['description']
    parameters = TOOL_METADATA['tool_search']['parameters']

    # Default number of matches to unlock when the caller omits ``limit``.
    DEFAULT_LIMIT = 5

    def _resolve_context(self, agent_obj: Any, instance_name: str):
        """Resolve (instance, template) from the dispatch context.

        ``agent_obj`` is the engine (``tool_dispatcher.execute_tool`` passes
        ``agent_obj=self.engine``), which exposes ``.pool``; the instance is looked up by
        name and its template via ``pool.get_template``. Returns ``(None, None)`` when any
        link is missing so an unwired call degrades gracefully instead of crashing.
        """
        pool = getattr(agent_obj, 'pool', None)
        if pool is None or not instance_name:
            return None, None
        get_instance = getattr(pool, 'get_instance', None)
        instance = get_instance(instance_name) if callable(get_instance) else None
        if instance is None:
            return None, None
        get_template = getattr(pool, 'get_template', None)
        template = get_template(getattr(instance, 'agent_class', None)) if callable(get_template) else None
        return instance, template

    def _candidate_docs(self, func_map: Dict[str, Any], discovered: List[str],
                        deferred_core=frozenset(), unloaded=frozenset()) -> List[Dict[str, str]]:
        """Build ``{'name','text'}`` docs for the not-yet-unlocked deferred tools.

        Deferred membership is ``is_deferred_tool`` (MCP ∪ this agent's deferred core set —
        single source of truth, tool_deferral); already-discovered-and-active names and
        non-deferred core tools are never candidates (``tool_search`` itself is PROTECTED →
        never a candidate). A discovered name that is CURRENTLY UNLOADED re-enters here so it
        can be re-unlocked. ``text`` is the description plus parameter names/descriptions
        (mirrors pi ``tool-search.ts``)."""
        from agent_cascade.tools.tool_deferral import is_deferred_tool
        # Skip only ACTIVE discoveries (discovered and not currently unloaded). A discovered
        # name that is currently UNLOADED is deliberately re-exposed so the re-unlock pop in
        # ``call`` can rank and revive it — otherwise the offer-path suppression in
        # engine/helpers.py could never be undone via tool_search. Re-searching an active
        # (not-unloaded) discovery is a pointless no-op, so it stays excluded and the prompt
        # cache does not churn.
        discovered_active = set(discovered) - unloaded
        docs = []
        for name, tool in func_map.items():
            if name in discovered_active or not is_deferred_tool(name, deferred_core=deferred_core):
                continue
            function = getattr(tool, 'function', None) or {}
            parts = [function.get('description', '') or '']
            params = function.get('parameters', None)
            properties = params.get('properties', {}) if isinstance(params, dict) else {}
            for p_name, p_schema in properties.items():
                parts.append(p_name)
                if isinstance(p_schema, dict):
                    parts.append(p_schema.get('description', '') or '')
            docs.append({'name': name, 'text': ' '.join(parts)})
        return docs

    def _catalog(self, func_map: Dict[str, Any], deferred_core=frozenset()) -> List[Dict[str, str]]:
        """Build ``{'name','server','desc'}`` entries for ALL deferred tools in ``func_map``
        — discovered or not — so the agent sees the full landscape. Membership predicate is
        ``is_deferred_tool`` (MCP ∪ deferred core set — same single source of truth as
        ``_candidate_docs``).

        ``server`` is the group key: for MCP tools the segment before the first ``-`` (AC MCP
        naming is ``server-tool``; a name with no ``-`` yields the whole name); deferred CORE
        tools group under the synthetic ``core`` key. ``desc`` is the description's first line
        truncated to ``_CATALOG_DESC_LEN`` chars (``…`` appended when cut); empty desc → empty
        string, and the message formatter omits the ``: desc`` suffix."""
        from agent_cascade.tools.tool_deferral import is_deferred_tool, truncate_catalog_desc
        entries = []
        for name, tool in func_map.items():
            if not is_deferred_tool(name, deferred_core=deferred_core):
                continue
            function = getattr(tool, 'function', None) or {}
            description = function.get('description', '') or ''
            desc = truncate_catalog_desc(description)
            group = 'core' if name in deferred_core else name.split(_NAME_SEP)[0]
            entries.append({'name': name, 'server': group, 'desc': desc})
        return entries

    def _catalog_message(self, entries: List[Dict[str, str]], total_count: int,
                         truncated: bool) -> str:
        """Render the grouped, human-facing catalog text. ``entries`` is the (capped) entry
        list; ``total_count`` is the FULL tool count (so the header reflects what was found,
        not merely what fits). Grouping preserves first-seen server order and, within a
        server, ``function_map`` order — ``dict`` insertion order carries both for free."""
        if not entries:
            return 'No deferred tools are currently enabled.'
        grouped: Dict[str, List[Dict[str, str]]] = {}
        for entry in entries:
            grouped.setdefault(entry['server'], []).append(entry)
        lines = [f'Available deferred tools ({total_count} across {len(grouped)} group(s)):']
        for server, tools in grouped.items():
            lines.append(f'  {server}:')
            for tool in tools:
                name = tool['name']
                desc = tool['desc']
                suffix = f': {desc}' if desc else ''
                lines.append(f'    - {name}{suffix}')
        if truncated:
            lines.append(f'[+{total_count - _CATALOG_MAX} more not shown — use a targeted '
                         'tool_search query to unlock specific tools]')
        return '\n'.join(lines)

    def call(self, params: Any, **kwargs) -> str:
        """Search the deferred MCP tools' metadata and unlock the matches for this instance.

        On a hit the ranked names are appended (dedup, insertion order) to
        ``instance._discovered_mcp_tools`` so Seam A offers them from the next call. Returns
        human-facing text plus a trailing ``{"tool_search": {"loaded": [...]}}`` envelope line
        (F2) that ``session_io`` re-derives on load. GIL-atomic append only — no lock (F5).
        """
        params = self._verify_json_format_args(params)
        query = params.get('query', '') or ''
        try:
            limit = int(params.get('limit', self.DEFAULT_LIMIT))
        except (TypeError, ValueError):
            limit = self.DEFAULT_LIMIT

        instance, template = self._resolve_context(kwargs.get('agent_obj'),
                                                    kwargs.get('agent_instance_name') or kwargs.get('agent_name'))
        if instance is None or template is None:
            logger.debug('tool_search: could not resolve instance/template (agent_obj.pool or name missing)')
            return self._format_result([], 'No MCP discovery context available for this call.')

        func_map = getattr(template, 'function_map', None) or {}

        # BUG_0552: this agent's deferred core set from the ONE resolver, over the SAME
        # canonical identity + disabled resolution the offer path uses (anti-drift). The
        # lazy import keeps helpers ↔ tool_search module-load order uncoupled.
        from agent_cascade.engine.helpers import _resolve_effective_disabled_tools
        from agent_cascade.tools.tool_deferral import agent_identity, deferred_core_tools
        _ts_name, _ts_type = agent_identity(template, instance)
        _ts_pool = getattr(kwargs.get('agent_obj'), 'pool', None)
        deferred_core = deferred_core_tools(
            _ts_name, _ts_type,
            disabled=_resolve_effective_disabled_tools(template, instance, _ts_pool))

        # Precedence (BUG_0702, documented order): 1) non-empty ``names`` → exact names mode
        # (query ignored); 2) blank query → catalog mode; 3) otherwise → BM25 search mode.
        names = self._coerce_names(params)
        if names:
            return self._unlock_names(names, func_map, deferred_core, instance, _ts_pool)

        if not query.strip():
            # Catalog mode: read-only listing of ALL deferred tools. Do NOT touch
            # instance._discovered_mcp_tools (unlocks nothing); loaded stays [].
            entries = self._catalog(func_map, deferred_core=deferred_core)
            capped = entries[:_CATALOG_MAX]
            truncated = len(entries) > _CATALOG_MAX
            message = self._catalog_message(capped, len(entries), truncated)
            return self._format_result([], message, catalog=[e['name'] for e in capped],
                                       count=len(entries), truncated=truncated)

        # ``discovered`` is needed only by the search/unlock path; read it here so a
        # catalog request does no pointless per-call list copy.
        discovered = list(getattr(instance, '_discovered_mcp_tools', None) or [])
        unloaded = set(getattr(instance, '_unloaded_mcp_tools', None) or [])
        docs = self._candidate_docs(func_map, discovered, deferred_core=deferred_core,
                                    unloaded=unloaded)
        ranked = rank_deferred_tools(query, docs, limit)

        if ranked:
            self._apply_unlock(instance, ranked, _ts_pool)
            message = (f'Unlocked {len(ranked)} deferred tool(s) — available on your NEXT call: '
                       f'{', '.join(ranked)}. Call them directly; you do not need to re-search to use them.')
            return self._format_result(ranked, message, matched=True)
        # Search miss (BUG_0702): machine-identical either way — ``loaded: []`` +
        # ``matched: False`` — the wording only differs humanly. ``docs`` empty means there
        # was nothing to search (every candidate is an active discovery or non-deferred);
        # docs present with ``ranked`` empty means nothing relevant survived scoring/gating.
        if not docs:
            message = ('No deferred tools matched the query. '
                       'Try a broader term or pass exact `names`.')
        else:
            message = ('No relevant deferred tool found for that query. '
                       'Try a broader term or pass exact `names`.')
        return self._format_result([], message, matched=False)

    @staticmethod
    def _coerce_names(params: Dict[str, Any]) -> List[str]:
        """Normalize the ``names`` param to a usable exact-name list (BUG_0702): keep only
        non-empty ``str`` entries (stripped). A malformed, non-list, or fully-empty ``names``
        returns ``[]`` so the call falls through to the normal query path."""
        names = params.get('names')
        if not isinstance(names, list):
            return []
        return [n.strip() for n in names if isinstance(n, str) and n.strip()]

    def _unlock_names(self, names: List[str], func_map: Dict[str, Any],
                      deferred_core: frozenset, instance: Any, pool: Any) -> str:
        """Exact-names mode (BUG_0702): deterministic yes/no unlock of already-known tool
        names — no BM25, exact resolution IS the filter. Each name is folded with
        ``_normalize_name`` (the SAME separator fold the ranker uses, so ``dev-radius``
        resolves a registered ``dev_radius``) against the deferred universe — the same
        ``is_deferred_tool`` membership predicate as ``_catalog`` — so already-discovered
        names resolve too and can be classified as already-active no-ops.

        ``loaded`` is reported as the FOUND set (newly unlocked ∪ already-active), in
        ``names`` order: stable for callers and idempotent under session re-derivation
        (already-active names are already in ``_discovered_mcp_tools``, so replaying the
        envelope changes nothing). All-missing → ``loaded: []`` + ``matched: False`` + no
        unlock, matching the sentinel shape of a gated search miss."""
        from agent_cascade.tools.tool_deferral import is_deferred_tool
        discovered = list(getattr(instance, '_discovered_mcp_tools', None) or [])
        unloaded = set(getattr(instance, '_unloaded_mcp_tools', None) or [])
        active = set(discovered) - unloaded
        # norm -> actual deferred name(s). Distinct names folding to one norm (e.g. 'a-b'
        # vs 'a_b') keep ALL actuals so a request deterministically unlocks the whole
        # equivalence class; ``server-tool`` naming makes real collisions vanishingly rare.
        index: Dict[str, List[str]] = {}
        for name in func_map:
            if is_deferred_tool(name, deferred_core=deferred_core):
                index.setdefault(_normalize_name(name), []).append(name)
        found: List[str] = []
        missing: List[str] = []
        to_unlock: List[str] = []
        seen = set()
        for want in names:
            actuals = index.get(_normalize_name(want)) or []
            if not actuals:
                missing.append(want)
                continue
            for actual in actuals:
                if actual in seen:
                    continue
                seen.add(actual)
                found.append(actual)
                if actual not in active:
                    to_unlock.append(actual)
        # Already-active found names never reach _apply_unlock -> no append -> no ``grew``
        # -> the prompt-freeze barrier survives a pointless names request (same invariant
        # as the active-discovery exclusion in search mode).
        self._apply_unlock(instance, to_unlock, pool)
        if found:
            message = (f'Resolved {len(found)} requested tool name(s): {', '.join(found)}'
                       + (f' — {len(to_unlock)} newly unlocked, available on your NEXT call.'
                          if to_unlock else ' — all already active (nothing to unlock).'))
        else:
            message = 'None of the requested names matched a deferred tool.'
        if missing:
            message += f' Missing: {', '.join(missing)}.'
        return self._format_result(found, message, matched=bool(found), missing=missing)

    def _apply_unlock(self, instance: Any, names: List[str], pool: Any) -> bool:
        """The single unlock seam, shared by search mode and exact-names mode (BUG_0702 —
        one path, no drift between two). Appends ``names`` to the instance's discovered tail,
        pops re-unlocked names from the unloaded tail, thaws the toolset-change seam iff the
        offered set actually grew, and best-effort lazy-connects the servers behind unlocked
        MCP names. Returns True iff the offered set grew. Pure extraction from ``call`` —
        every discipline comment below is load-bearing, kept verbatim.

        ``names`` are candidate names (active discoveries already excluded by ``_candidate_docs``
        in search mode); already-active names are not passed in names mode either, so the
        empty-list short-circuit below never skips a required side effect.
        """
        if not names:
            return False
        # Single-writer model: this dispatcher thread appends; the main loop (Seam A)
        # reads only. Do NOT mutate/rebind the list here — append in place (F5).
        if getattr(instance, '_discovered_mcp_tools', None) is None:
            instance._discovered_mcp_tools = []
        existing = set(instance._discovered_mcp_tools)
        grew = False
        for name in names:
            if name not in existing:
                instance._discovered_mcp_tools.append(name)
                existing.add(name)
                grew = True
        # Re-unlock: a name just loaded by this search must drop out of the unloaded tail,
        # or the offer guard would keep suppressing it. Mutate in place (same append-in-place
        # discipline as the discovered list above — never rebind); cheap + idempotent, and a
        # no-op when the knob is off (the list stays empty).
        _unl = getattr(instance, '_unloaded_mcp_tools', None)
        if _unl:
            _loaded = set(names)
            _revived = [n for n in _unl if n in _loaded]
            for name in _revived:
                _unl.remove(name)
            # A re-unlock also grows the offered set (the name was suppressed, now offered
            # again), so it counts as a toolset change for the seam below.
            if _revived:
                grew = True
        # Toolset-change seam: when the offered deferred set actually grew this turn, thaw
        # conv[0] so the per-turn refresh MAY re-derive it and pick up any other stale content.
        # This ONLY clears the freeze barrier — the single NOT-frozen branch in
        # _refresh_system_prompt does the actual rebuild and _sync_turn_cache re-freezes at
        # turn end. No-op when the unlock changed nothing (re-search of already-discovered
        # tools with no re-unlock), so the freeze barrier survives a pointless search.
        if grew:
            instance.request_system_prompt_rebuild()
        # Lazy connect (BUG_0310 follow-up, Q1 primary trigger): fire-and-forget pre-warm
        # of the parked server(s) behind the tools just unlocked, on a background daemon
        # thread, so THIS call never blocks on connect latency (tool_search itself runs in
        # the dispatcher's generic branch, so an inline connect would also make it
        # DMS-vulnerable). The dispatcher pre-flight is the correctness backstop; this is
        # the latency-hiding path (the server is usually live by the time the agent calls).
        try:
            from agent_cascade import settings
            if settings.MCP_LAZY_CONNECT:
                from agent_cascade.tools.mcp_manager import MCPManager
                if pool is not None:
                    # Lazy-connect applies to MCP servers only — a deferred CORE tool
                    # has no server to warm (BUG_0552).
                    _mcp_names = [n for n in names if MCPManager.is_mcp_tool(n)]
                    if _mcp_names:
                        _mgr = MCPManager()
                        _mgr.ensure_connected_async(
                            [_mgr.server_for_tool(n) for n in _mcp_names], pool)
        except Exception as e:  # noqa: BLE001 — must never break the search envelope
            logger.debug('tool_search lazy-connect skipped: %s', e)
        return grew

    def _format_result(self, loaded: List[str], message: str,
                       catalog: Optional[List[str]] = None, count: Optional[int] = None,
                       truncated: Optional[bool] = None, matched: Optional[bool] = None,
                       missing: Optional[List[str]] = None) -> str:
        """Human text plus the trailing JSON envelope line (the re-derivation parse target).

        ``loaded`` (DISCOVERED_KEY) is present in EVERY envelope — populated in search mode,
        ``[]`` in catalog mode — so ``session_io`` re-derivation stays stable. When a catalog
        listing is requested, ``catalog``/``count``/``truncated`` are additionally emitted.
        ``catalog is None`` means "catalog not requested" (search mode) and omits the keys;
        an empty catalog ``[]`` is a DISTINCT shape — requested, zero tools — and still emits
        them. Gate on identity (``is not None``), never truthiness, or ``[]`` would be dropped.
        ``matched``/``missing`` (BUG_0702) follow the same identity discipline: search mode
        emits ``matched`` (True on a hit, False on the relevance-gate/miss branch), names
        mode emits both (``missing`` is always a list there — possibly empty), and catalog /
        no-context modes pass neither, leaving their envelopes byte-identical to pre-BUG_0702.
        """
        inner = {DISCOVERED_KEY: loaded}
        if catalog is not None:
            inner[CATALOG_KEY] = catalog
            inner[COUNT_KEY] = count
            inner[TRUNCATED_KEY] = truncated
        if matched is not None:
            inner[MATCHED_KEY] = matched
        if missing is not None:
            inner[MISSING_KEY] = missing
        envelope = json.dumps({TOOL_SEARCH_ENVELOPE_KEY: inner}, ensure_ascii=False)
        return f'{message}\n{envelope}'
