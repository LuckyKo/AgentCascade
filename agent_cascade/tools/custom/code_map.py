import ast
import re

from agent_cascade.prompts.dna import TOOL_METADATA
from agent_cascade.tools.base import BaseTool, register_tool
from agent_cascade.tools.schema_common import PATH_PROP, tool_params
from agent_cascade.tools.custom import cpp_lex


@register_tool('code_map')
class CodeMap(BaseTool):
    """Tool to quickly map large code files - with line numbers of functions, classes, and variables."""

    name = 'code_map'
    description = TOOL_METADATA['code_map']['description']
    parameters = tool_params(
        properties={
            'path': {**PATH_PROP, 'description': TOOL_METADATA['code_map']['parameters']['path']}
        },
        required=['path'],
    )

    def __init__(self, agent_pool=None, **kwargs):
        super().__init__(**kwargs)
        self.agent_pool = agent_pool

    def call(self, params: str, **kwargs) -> str:
        params = self._verify_json_format_args(params)
        rel_path = params['path']
        force_as = params.get('force_as', '').lower()

        # Resolve absolute path with validation
        from agent_cascade.utils.tool_path_resolver import resolve_tool_path
        try:
            abs_path = resolve_tool_path(rel_path, mode='ro', agent_pool=self.agent_pool)
        except ValueError as e:
            return f"ERROR: {str(e)}"

        if not abs_path.exists():
            return f"ERROR: File not found at {rel_path}"

        try:
            with open(abs_path, 'r', encoding='utf-8', errors='replace') as f:
                content = f.read()
        except Exception as e:
            return f"Error reading file: {str(e)}"

        # Determine language
        ext = abs_path.suffix.lower().lstrip('.')
        lang = force_as or self._detect_lang(ext)

        if lang == 'python':
            return self._map_python(content)
        else:
            return self._map_generic(content, lang)

    def _detect_lang(self, ext: str) -> str:
        mapping = {
            'py': 'python',
            'js': 'javascript',
            'jsx': 'javascript',
            'ts': 'typescript',
            'tsx': 'typescript',
            'cpp': 'cpp',
            'hpp': 'cpp',
            'cc': 'cpp',
            'cxx': 'cpp',
            'c': 'c',
            'h': 'c',
            'java': 'java',
            'cs': 'csharp',
            'go': 'go',
            'rs': 'rust',
            'php': 'php',
            'rb': 'ruby',
            'sh': 'shell',
            'ps1': 'powershell',
            'sql': 'sql',
            'md': 'markdown',
            'html': 'html',
            'htm': 'html',
            'css': 'css',
            'scss': 'css',
            'less': 'css',
        }
        return mapping.get(ext, 'text')

    def _map_python(self, content: str) -> str:
        try:
            tree = ast.parse(content)
            result = ['# Python Code Map\n']
            # Identity set of the module's direct children, so the "is this a
            # top-level def?" test below is O(1) instead of a per-function O(n)
            # scan of tree.body (ast nodes compare by identity, so id() is exact).
            top_level_ids = {id(stmt) for stmt in tree.body}

            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    result.append(f"L{node.lineno}: class {node.name}")
                    # Map methods inside class
                    for item in node.body:
                        if isinstance(item, ast.FunctionDef):
                            result.append(f"  L{item.lineno}: def {item.name}")
                        elif isinstance(item, ast.AsyncFunctionDef):
                            result.append(f"  L{item.lineno}: async def {item.name}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    # A module-level function is one whose node object is a direct
                    # child of the Module body (identity test via top_level_ids).
                    if id(node) in top_level_ids:
                        prefix = 'async def' if isinstance(node, ast.AsyncFunctionDef) else 'def'
                        result.append(f"L{node.lineno}: {prefix} {node.name}")

            if len(result) == 1:
                return 'No classes or functions found in Python file.'
            return '\n'.join(result)
        except SyntaxError as e:
            return f"Syntax Error parsing Python file: {e.msg} (Line {e.lineno})"
        except Exception as e:
            # AST failed for a non-SyntaxError reason (null bytes -> ValueError,
            # deep nesting -> RecursionError, huge file -> MemoryError). Surface it
            # and fall back to the Python-shaped heuristic map (never the JS fallback).
            note = (f"[note] AST parse failed ({type(e).__name__}: {e}); "
                    f"showing a heuristic Python map instead.\n")
            return note + self._map_generic(content, 'python')

    def _map_generic(self, content: str, lang: str) -> str:
        if lang == 'markdown':
            result = ['# Markdown Code Map\n(ATX headings only; fenced code blocks ignored)\n']
        else:
            result = [f"# {lang.capitalize()} Code Map (Heuristic)\n"]
        # C/C++: run the patterns against a length-preserving code-only view so
        # comments, string/char literals and raw-string bodies cannot invent
        # phantom entries (newlines are preserved, so line numbers stay valid).
        if lang in ('cpp', 'c'):
            content = cpp_lex.neutralize(content)
        lines = content.splitlines()

        # Regex patterns for common languages
        patterns = {
            'javascript': [
                (r'^\s*class\s+(\w+)', 'class'),
                (r'^\s*(?:async\s+)?function\s+(\w+)', 'func'),
                (r'^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[\w$]+)\s*=>', 'arrow'),
            ],
            'typescript': [
                (r'^\s*(?:export\s+)?class\s+(\w+)', 'class'),
                (r'^\s*(?:export\s+)?interface\s+(\w+)', 'interface'),
                (r'^\s*(?:export\s+)?type\s+(\w+)', 'type'),
                (r'^\s*(?:async\s+)?function\s+(\w+)', 'func'),
            ],
            'java': [
                (r'^\s*(?:public|protected|private)?\s*(?:static\s+)?(?:class|interface|enum)\s+(\w+)', 'class'),
                (r'^\s*(?:public|protected|private)?\s*(?:static\s+)?[\w<>[\]]+\s+(\w+)\s*\(', 'method'),
            ],
            'cpp': [
                (r'^\s*(?:class|struct|enum|namespace)\s+(\w+)', 'class'),
                (r'^\s*(?:[\w:*&<>]+)\s+(\w+)\s*\([^)]*\)\s*(?:const|override|final)?\s*(?:[:{]|$)', 'func'),
                # 1) definition with the body opener on the same line (accepts
                #    indentation). The lazy return-type prefix is word-boundary-
                #    guarded by (?<![\w:]) so the qualified name is not truncated
                #    (e.g. SessionHasher::SessionHasher must not capture as
                #    essionHasher::SessionHasher).
                (r'^\s*(?:[\w:*&<>,\s]*?)(?<![\w:])(\w+(?:::\w+)+)\s*\([^)]*\)\s*'
                 r'(?:const|noexcept|override|final|volatile)*\s*(?:\{|:|$)', 'member'),
                # 2) column-0 qualified definition (optional return type) whose
                #    signature continues on the next line. Deduped against
                #    pattern 1 per line below. The (?<![\w:]) guard keeps the
                #    optional return-type prefix from truncating the name.
                #    NOTE (OQ-2): multi-line *indented* member definitions are
                #    out of scope — a continuation-line heuristic measured 5
                #    false positives on the fixtures, so only the tight
                #    same-line / column-0 patterns are shipped.
                (r'^(?:[\w:*&<>]+\s+)?(?<![\w:])(\w+(?:::\w+)+)\s*\(', 'member_open'),
            ],
            'csharp': [
                (r'^\s*(?:public|protected|private|internal|partial)?\s*(?:static|abstract|sealed|partial)?\s*(?:class|interface|struct|enum|record)\s+(\w+)',
                 'class'),
                (r'^\s*(?:public|protected|private|internal)?\s*(?:static|virtual|override|async|abstract|extern)?\s*(?:[\w<>[\]]+|void)\s+(\w+)\s*\(',
                 'method'),
            ],
            'go': [
                (r'^\s*type\s+(\w+)\s+(?:struct|interface)', 'type'),
                (r'^\s*func\s+(?:\([^)]+\)\s+)?(\w+)\s*\(', 'func'),
            ],
            'rust': [
                (r'^\s*(?:pub(?:\([^)]+\))?\s+)?(?:struct|enum|trait|type)\s+(\w+)', 'type'),
                (r'^\s*(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?fn\s+(\w+)', 'func'),
                (r'^\s*impl(?:\s+[\w:<>, ]+)?\s+for\s+(\w+)', 'impl'),
            ],
            'html': [
                (r'<\w+[^>]*\bid=["\']([^"\']+)["\']', 'id'),
                (r'<\w+[^>]*\bclass=["\']([^"\']+)["\']', 'class'),
                (r'<h([1-6])[^>]*>(.*?)<\/h\1>', 'heading'),
            ],
            'css': [
                (r'^@media\s+([^\{]+)', 'media'),
                (r'^([.#\w][\w\.-]+)\s*\{?', 'rule'),
            ],
            'markdown': [(r'^\s*(\#{1,6})\s+(.+)', 'heading'),]
        }
        # C is a structural subset of C++ for this heuristic (struct/enum + plain
        # functions; no class/namespace/`::`), so it reuses the C++ patterns verbatim.
        # Python gets a small def/class heuristic, used only when _map_python's AST
        # parse fails (null bytes, deep nesting, huge files) — never the JS fallback.
        patterns['c'] = patterns['cpp']
        patterns['python'] = [
            (r'^\s*class\s+(\w+)', 'class'),
            (r'^\s*(?:async\s+)?def\s+(\w+)', 'func'),
        ]

        active_patterns = patterns.get(lang, patterns.get('javascript'))  # Use JS as fallback for many C-like

        # Markdown-specific state tracking (CommonMark-style fence state machine)
        in_code_block = False
        fence_char = None  # '`' or '~'
        fence_len = 0  # length of opening fence

        # Simple line-by-line regex matching (C/C++ runs against the neutralized
        # view, so string/comment bodies no longer produce phantom entries).
        for i, line in enumerate(lines, 1):
            member_emitted = False  # dedup: first matching member pattern per line wins
            # Handle fenced code blocks for markdown
            if lang == 'markdown':
                stripped = line.strip()
                fence_match = re.match(r'^(`{3,}|~{3,})\s*(.*)$', stripped)

                if fence_match:
                    fc = fence_match.group(1)[0]  # '`' or '~'
                    fl = len(fence_match.group(1))

                    if not in_code_block:
                        # Opening a new code block
                        in_code_block = True
                        fence_char = fc
                        fence_len = fl
                    elif fc == fence_char and fl >= fence_len:
                        # Closing the existing code block
                        in_code_block = False

                    continue  # Don't treat fence lines as headings

                if in_code_block:
                    continue  # Skip content inside code blocks

                # Skip indented code blocks (4+ spaces or tab per CommonMark)
                if line.startswith('    ') or line.startswith('\t'):
                    continue

            for pattern, p_type in active_patterns:
                match = re.search(pattern, line)
                if match:
                    name = match.group(1)
                    if p_type == 'class':
                        result.append(f"L{i}: class {name}")
                    elif p_type == 'interface':
                        result.append(f"L{i}: interface {name}")
                    elif p_type in ('func', 'method', 'arrow'):
                        result.append(f"L{i}: function {name}")
                    elif p_type in ('member', 'member_open'):
                        if member_emitted:
                            continue  # same-line definition already emitted by an earlier pattern
                        member_emitted = True
                        result.append(f"L{i}: member {name}")
                    elif p_type == 'type':
                        result.append(f"L{i}: type {name}")
                    elif p_type == 'impl':
                        result.append(f"L{i}: impl for {name}")
                    elif p_type == 'id':
                        result.append(f"L{i}: element with id: {name}")
                    elif p_type == 'heading':
                        if lang == 'markdown':
                            level = len(match.group(1))
                            h_text = re.sub(r'\s*#+\s*$', '', match.group(2).strip())
                            result.append(f"L{i}: H{level} {h_text}")
                        else:
                            # HTML: group(1) is level digit, group(2) is text
                            level = match.group(1)
                            h_text = match.group(2).strip()
                            result.append(f"L{i}: H{level} {h_text}")
                    elif p_type == 'media':
                        result.append(f"L{i}: @media {name}")
                    elif p_type == 'rule':
                        result.append(f"L{i}: css rule: {name}")

        if len(result) == 1:
            if lang == 'markdown':
                return 'No headings found in Markdown file.'
            return f"No recognizable structures found for {lang}."

        # Stub-map warning: flag suspiciously sparse results
        entry_count = len(result) - 1  # exclude header
        line_count = len(lines)
        if (entry_count < 3 and line_count > 100) or (line_count > 100 and entry_count < line_count * 0.02):
            result.append(
                f"\n[heuristic parser produced {entry_count} entries for a {line_count}-line file — map may be incomplete]"
            )

        return '\n'.join(result)
