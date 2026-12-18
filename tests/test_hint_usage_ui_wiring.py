"""Static wiring guard for the BUG_0311 "Hint Usage" telemetry panel.

No browser: like tests/test_slot_queue_timeout_ui_wiring.py, this reads the frontend
source and asserts every seam the feature needs is present, so a later refactor that
renames an id or drops the fetch wiring fails loudly instead of silently rendering
nothing. Complements the behavioural tests in tests/test_api_endpoints.py and
tests/test_telemetry.py.

Covers:
  index.html  — Hint Usage table tbody id + the two new Session-Stats card ids.
  app.js      — updateTelemetryHintTable() + the fetchTelemetry wiring + the two card
                set() calls.
"""

from pathlib import Path


# Read relative to the repo root (the dir above this tests/ folder), so the guard
# works regardless of the pytest working directory.
REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JS = (REPO_ROOT / 'web_ui' / 'app.js').read_text(encoding='utf-8')
INDEX_HTML = (REPO_ROOT / 'web_ui' / 'index.html').read_text(encoding='utf-8')


class TestHintUsageUiWiring:

    def test_html_has_hint_table_tbody(self):
        assert 'id="telem-hint-tbody"' in INDEX_HTML, \
            'index.html: Hint Usage table tbody id missing'

    def test_html_has_two_session_cards(self):
        assert 'id="telem-hints-posted"' in INDEX_HTML, \
            'index.html: telem-hints-posted card id missing'
        assert 'id="telem-hint-chars"' in INDEX_HTML, \
            'index.html: telem-hint-chars card id missing'

    def test_js_has_hint_table_renderer(self):
        assert 'function updateTelemetryHintTable(rows)' in APP_JS, \
            'app.js: updateTelemetryHintTable renderer missing'
        # the renderer must target the HTML tbody id (catches an id rename mismatch)
        assert "document.getElementById('telem-hint-tbody')" in APP_JS, \
            'app.js: renderer not wired to #telem-hint-tbody'

    def test_js_fetch_wires_hint_data(self):
        assert 'data.hints?.skill_table' in APP_JS and \
               'updateTelemetryHintTable(data.hints.skill_table)' in APP_JS, \
            'app.js: fetchTelemetry does not pass data.hints.skill_table to the renderer'

    def test_js_populates_the_two_cards(self):
        assert "set('telem-hints-posted'" in APP_JS, \
            'app.js: telem-hints-posted card never populated'
        assert "set('telem-hint-chars'" in APP_JS, \
            'app.js: telem-hint-chars card never populated'

    def test_js_all_telemetry_tables_sortable(self):
        # Every telemetry table is sortable by clicking a column header, via the shared
        # telemetryRenderSortableTable/telemetryAttachSort helpers. The Hint/Evo/DNA
        # tables are also capped to TELEMETRY_TABLE_CAP rows; the tool/config/agent-class/
        # skill tables are uncapped. Guard those seams so a refactor can't silently drop
        # the shared renderer, the cap, or the per-table sort wiring.
        assert 'TELEMETRY_TABLE_CAP' in APP_JS, \
            'app.js: telemetry-table display cap (TELEMETRY_TABLE_CAP) missing'
        assert 'telemetryRenderSortableTable' in APP_JS, \
            'app.js: shared sortable telemetry-table renderer missing'
        assert 'telemetryAttachSort' in APP_JS, \
            'app.js: shared telemetry-table sort wiring missing'
        # Capped tables
        assert 'data-sort="hinted"' in INDEX_HTML, \
            'index.html: hint-table sortable header (data-sort) missing'
        assert 'data-sort="updates"' in INDEX_HTML, \
            'index.html: evolution-table sortable header (data-sort) missing'
        assert 'data-sort="sessions"' in INDEX_HTML, \
            'index.html: dna-table sortable header (data-sort) missing'
        # Uncapped tables
        assert 'data-sort="calls"' in INDEX_HTML, \
            'index.html: tool-table sortable header (data-sort) missing'
        assert 'data-sort="llm_calls"' in INDEX_HTML, \
            'index.html: config-table sortable header (data-sort) missing'
        assert 'data-sort="runs"' in INDEX_HTML, \
            'index.html: agent-class-table sortable header (data-sort) missing'
        assert 'data-sort="loads"' in INDEX_HTML, \
            'index.html: skill-table sortable header (data-sort) missing'

    # ── BUG_0617: hint_loaded (session-scoped, hint-attributed) column ──
    def test_html_hint_header_has_hint_loaded_column(self):
        """BUG_0617: the hint table header carries the new hint_loaded column."""
        assert 'data-sort="hint_loaded"' in INDEX_HTML, \
            'index.html: hint_loaded sortable column header missing'

    def test_js_renders_hint_loaded_cell(self):
        """BUG_0617: renderTelemetryHintTable reads the new r.hint_loaded field."""
        assert 'r.hint_loaded' in APP_JS, \
            'app.js: renderTelemetryHintTable does not read r.hint_loaded'

    def test_hint_table_empty_state_colspan_is_five(self):
        """BUG_0617 R3: the hint-table empty-state colspan matches the 5-column header in
        BOTH files (the 'No hint data yet' text is unique to this table)."""
        marker = 'colspan="5" style="text-align:center; color:var(--text-secondary)">No hint data yet'
        assert marker in INDEX_HTML, 'index.html: hint-table empty row not bumped to colspan=5'
        assert marker in APP_JS, 'app.js: hint-table empty row not bumped to colspan=5'
