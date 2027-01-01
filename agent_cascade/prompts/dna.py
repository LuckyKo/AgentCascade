# DNA Model for Agent Prompts and Instructions
# Centralizing all strings for easy A-B testing and consistency.
# -*- coding: utf-8 -*-

import hashlib

from typing import List, Set

from agent_cascade.settings import EFFORT_LEVELS

# ── DNA Version (single source of truth for the A/B DNA label) ───────────────
# Semantic version of the DNA prompt/instruction content defined in this module.
# Bump convention (keep it meaningful — see ac-codebase-conventions versioning):
#   MAJOR  = breaking DNA restructure (incompatible prompt layout / contract)
#   MINOR  = additive instruction changes (new prompt rules, new AVAILABLE_TOOLS
#            entries) — the normal change made when doing an A/B DNA comparison
#   PATCH  = wording-only tweaks (typos, phrasing) with no behavioral change
# DNA_VERSION is the human grouping key surfaced in telemetry (dna_version bin).
# It is deliberately EXCLUDED from PROMPT_HASH so that bumping the version alone
# does not perturb the content hash; PROMPT_HASH tracks content, DNA_VERSION
# tracks declared intent.
DNA_VERSION: str = '1.24.3'

# ── Static Prompt Fragments ──────────────────────────────────────────────────
# Static (non-dynamic) prompt text that is assembled into the system prompt at
# runtime by agent_factory.py and engine/helpers._build_resources_block. Kept in
# dna.py so all LLM-facing text has a single source of truth. Defined LOWERCASE on
# purpose: _compute_prompt_hash only scans name.isupper() str globals, so these
# fragments are hash-invisible — moving them does not perturb PROMPT_HASH and
# requires no DNA_VERSION bump. Preserve leading/trailing newlines exactly; the
# assembled prompt must stay byte-identical.
user_approval_system_notice = """

User Approval System:
- All mutating operations (file write, edit, delete) require explicit user approval.
- When you call a tool like write_file or edit_file, the user/security_guard will see a prompt and can approve or reject.
- If rejected, you'll receive the user's reason. Adjust your approach accordingly.
"""

available_agents_header = '\n\n## AVAILABLE AGENTS\n'

available_agent_types_label = '\nAvailable Agent Types (call via call_agent):\n'

no_agents_available = '- None currently available.\n'

# Steering provenance notices (BUG_0752). Lowercase => hash-invisible, same as
# the other runtime LLM-facing notice fragments above.
steering_notification_text = (
    "Sub-agent '{instance_name}' was externally instructed while running by: {senders}. "
    'Its original instruction may have changed — {log_pointer}.'
)
steering_log_pointer_exact = 'inspect its logs at {log_path}'
steering_log_pointer_hint = 'inspect its logs ({log_path})'
steering_log_pointer_missing = "search logs/ for '{instance_name}'"
steering_failure_summary = 'Externally instructed while running by: {senders}.'

arg_caching_pool_text = """
### Advanced Feature: Argument Caching Pool
The system maintains a rolling cache of tool arguments and large outputs (>1000 chars).
Each cached entry is assigned a sequential index N. You can insert any cached entry by using
the placeholder "{USE_CACHED_ENTRY_N}" inside any tool argument value, where N is the cache index.
A single argument value can contain multiple placeholders, e.g.
  content: "I found {USE_CACHED_ENTRY_12} from X and {USE_CACHED_ENTRY_23} from Y."
Each placeholder is independently resolved and replaced with its cached value.
Use system_info to view the current cache pool state. When entries are cached, you will see a [CACHE INFO] notification."""

available_mcp_servers_header = '\n### Available MCP Servers\n'

# BUG_0552: header for the deferred-core-tools subsection appended by
# engine/helpers._build_resources_block (inert when no deferred tools or no
# tool_search). Lowercase fragment => hash-invisible; DEFERRED_TOOLS itself is
# folded into PROMPT_HASH explicitly so the list's content is gated.
available_deferred_core_header = (
    '\n### Deferred Core Tools\n'
    'These core tools are not loaded by default — use `tool_search` to unlock any '
    'of them, then call them directly on your next turn:\n'
)

# ── Available Tools Registry ────────────────────────────────────────────────
# Master list of ALL tools that agents can use. Toggle True/False to enable/disable
# a tool system-wide. Per-agent enable/disable is handled via UI disabled_tools settings.
#
# Order: sub-agent management → file ops → search → code/shell → context mgmt → misc
AVAILABLE_TOOLS: List[str] = [
    # Sub-agent management
    'call_agent',  # Delegate tasks to specialized agent instances
    'call_cli_agent',  # Run ONE external AI coding CLI (Claude Code / opencode / Antigravity) one-shot in Docker
    'dismiss_agent',  # End sub-agent sessions and clear context
    'send_message',  # Send async messages to running agents or user

    # Read-only file ops
    'read_file',  # Read file contents
    # 'view_image',  # View image files - DEPRECATED
    'view_media',  # View image/audio/video with crop/slice/extract
    'list_dir',  # List directory contents
    'grep',  # Search for text patterns in files

    # Mutating file ops
    'write_file',  # Create or overwrite files
    'edit_file',  # Surgical text replacement in existing files
    're_indent',  # Re-indent code blocks - low usage with good models, might be good for small ones that error often but for now keep it off
    'delete_file',  # Delete files (with backup)
    'copy_file',  # Copy files or directories

    # Code & shell execution
    'code_interpreter',  # Python sandbox (Docker-based)
    'shell_cmd',  # Execute host shell commands

    # Web & search
    'web_search',  # Internet search (auto-selects Serper or DuckDuckGo backend)
    'web_extractor',  # Extract webpage content

    # Context management
    'compress_context',  # Summarize conversation history to free context space

    # Information & utilities
    'system_info',  # System info, workspace paths, session stats
    'read_logs',  # Read JSON/JSONL log files (arrays, objects, or mixed/malformed content)
    'code_map',  # Quick file structure overview
    'calculate',  # Evaluate mathematical expressions
    'syntax_check',  # Check file syntax without execution
    'scan_skills',  # Scan registered skills and return matching skills with relevance scores
    'tool_search',  # Search + unlock deferred MCP (dynamic) tools on demand
    'propose_skill',  # Propose a new reusable skill for future tasks
    'load_skill',  # Load registered skill instructions into current context at runtime

    # Media generation (image/video/music/TTS via a pluggable backend registry)
    'media_gen',  # Generate image/video/audio via a backend registry (explicit backend; __help lists options)

    # Image generation (ComfyUI text-to-image / SVG rendering) DEPRECATED
    # 'image_gen',  # Generate an image from a text prompt or render SVG code
]

# ── Deferred Core Tools Registry (BUG_0552) ──────────────────────────────────
# Core tools (i.e. entries of AVAILABLE_TOOLS) that are NOT offered up front; they
# become callable via tool_search, exactly like MCP tools. Omitted from the offered
# functions= set until unlocked. Resolution lives in agent_cascade/tools/tool_deferral.py
# (single source of truth for all three consumers). Empty this list to disable
# deferral entirely; per-agent: disabled/absent names are never deferred, and an agent
# without tool_search gets everything (deferral is inert without it).
DEFERRED_TOOLS: List[str] = [
    'call_cli_agent',  # External AI CLI one-shot — heavy schema, rarely used
    'media_gen',       # Media generation backend registry — large __help surface
    # 'view_media',      # Media viewing — only needed when a media file is in play
    'calculate',       # Arithmetic helper — cheap but niche for most agents
    'compress_context',  # Context summarization — reserved for compression flow
    'copy_file',       # Copy files or directories
    're_indent',       # Re-indent code blocks
]

# Tools NOT in AVAILABLE_TOOLS (hidden from agents, used internally only):
#   storage        — Internal storage tool
#   retrieval      — RAG retrieval engine
#   doc_parser     — Document parser
#   simple_doc_parser  — Simple document parser
#   extract_doc_vocabulary — Vocabulary extraction
#   move_file      — Move file/directory (copy+delete achieves same result)
#   forget_last    — Truncate recent tool call outputs

# --- XML Transport Settings ---
# Fields that should be placed in XML tags instead of inside JSON strings.
XML_CONTENT_FIELDS: Set[str] = {
    # Legacy-only: used only by the nous fncall path (llm/fncall_prompts/nous_fncall_prompt.py).
    # Entries must match live tool parameter names — remove any that no longer exist.
    'content',
    'old_content',
    'new_content',
    'code',
    'command',
    'justification'
}

# Minimum length for a field value to be emitted as XML instead of JSON.
XML_MIN_LENGTH: int = 40

# --- Agent Persona & System Messages ---
DEFAULT_SYSTEM_MESSAGE: str = 'You are a helpful assistant.'

# --- Loop Detection Feedback ---
# Injected as a USER message AFTER a rollback (the repeated turns are gone from context).
# The agent cannot see what it repeated — so the message must tell it to reconstruct
# understanding first (re-read task, check notes/logs) before taking its next action.
# Randomly selected per occurrence.
LOOP_FEEDBACK_MESSAGES: List[str] = [
    '[SYSTEM]: Stop. You were stuck in a loop and your recent turns have been rolled back. Before acting again: re-read the original task/goal above, check your notes or plan if you have one, and figure out what step you should actually be on. Then continue with a concrete next action.',
    '[SYSTEM]: STOP. Loop detected! — your last few turns were removed to break the cycle. You may not remember exactly where you left off. Take a moment to re-read the task, scan your notes or earlier output, and reorient yourself. Then pick up from where you actually are, not where you think you are.',
    '[SYSTEM]: You kept repeating yourself, so those turns were rolled back. Reconstruct your state: what was the goal? What have you already accomplished (check your files/notes)? What is the single next step that moves you forward? Then do that step.',
    '[SYSTEM]: Repetition loop broken via rollback. Your recent actions are gone from context. Before continuing, briefly re-read the task and any notes or plan you\'ve written. Identify what you were trying to do and what\'s still outstanding. Then proceed with a fresh approach to that specific sub-task.',
]

# Tier-2 (fuzzy) loop detection: injected as a USER message BEFORE any LLM call.
# WARNING ONLY — nothing is rolled back and the history is NOT modified, so unlike
# LOOP_FEEDBACK_MESSAGES above the agent can still see its own repetition. The message
# therefore only needs to prompt a strategy change, not re-orient the agent.
# Randomly selected per occurrence. Keep entries short and direct — verbose system
# messages get ignored by the agent; simple instructions work better.
FUZZY_LOOP_FEEDBACK_MESSAGES: List[str] = [
    'You are repeating the same action with no progress. Stop and try a different approach.',
    'Same call, same result. That is not going to fix itself — change what you are doing.',
    'wtf are you doing',
    'dude, snap out of it NOW',
    'ffs, get your shit together bro',
]

# --- Memory Compression ---
COMPRESSION_MARKER = '--- CONTEXT COMPRESSED'

# Output contract (BUG_0739: JSON only, no end marker). Appended at every compressor
# site via {end_instruction}; the JSON "caption" field replaces the old tail caption,
# so it can never leak into the summary body.
END_MARKER_INSTRUCTION = (
    ' Return ONLY a JSON block (fenced ```json or bare) with exactly these fields:\n'
    '```json\n'
    '{"summary": "...", "caption": "..."}\n'
    '```\n'
    '- summary: the complete summary using the template headings above inside the string '
    '(escape newlines as \\n). An empty summary is a failure.\n'
    '- caption: one short phrase, ≤120 chars, describing the session\'s topic '
    '(empty string if not applicable).\n'
    'Return nothing after the JSON block.'
)

# When a caption is applied (want_caption), the JSON "caption" field is REQUIRED
# and must be non-empty; the parser rejects an empty one. Appended only at sites
# that request a caption.
CAPTION_INSTRUCTION = (
    ' The "caption" field is REQUIRED and must be non-empty: one short phrase, ≤120 chars, '
    'describing the session\'s topic.')

# BUG_0439: L2 caption is the same JSON "caption" field, scoped to THIS consolidated
# segment's topic (every L2 belongs to the same session, so session-scoped wording
# would emit the same caption every hop and gut the session-spine ToC). Always
# applied on L2, hence always required.
L2_CAPTION_INSTRUCTION = (
    ' The "caption" field is REQUIRED and must be non-empty: one short phrase, ≤120 chars, '
    'describing this consolidated segment\'s topic.')

# BUG_0439: single source for the L2 consolidation end-instruction, so the fresh-respawn
# (agent_invoker._build_consolidation_prompt) and warm-refine (compressor_reuse.refine) sites
# render byte-identically and cannot drift.
L2_END_MARKER_INSTRUCTION = END_MARKER_INSTRUCTION + L2_CAPTION_INSTRUCTION

# Shared opencode-style structured-summary template + rules (BUG_0706). Lowercase on purpose
# (hash-invisible fragment, same convention as the static prompt fragments above); the
# uppercase COMPRESSION_PROMPT / SELF_COMPRESS_PROMPT constants embed it at definition time,
# so their rendered content (and therefore PROMPT_HASH) still changes with this text.
compression_summary_template_and_rules = (
    'You MUST use this format for your response (you may omit sections that aren\'t applicable). '
    'Do not include the <template> tags in your response.\n'
    '<template>\n'
    '## Objective\n'
    '- [one or two brief sentences describing what the user is trying to accomplish]\n\n'
    '## Requirements\n'
    '- [constraints, preferences, requirements, and scope boundaries stated by the user, or "(none)"]\n\n'
    '## Decisions\n'
    '- [decisions already made and why, or "(none)"]\n\n'
    '## Work State\n'
    'Break the objective into smaller goals and report which are completed, which are being worked on, '
    'and which are blocked.\n'
    '### Completed\n'
    '- [goals that have been completed; otherwise "(none)"]\n\n'
    '### Active\n'
    '- [goals currently being worked on; otherwise "(none)"]\n\n'
    '### Blocked\n'
    '- [anything blocking progress, and why; otherwise "(none)"]\n\n'
    '## Next Move\n'
    '1. [ordered list of next actions, or "(none)"]\n\n'
    '## Relevant Files\n'
    'List the files and directories, other than the current working directory, that another agent '
    'would need to open to continue this work. Include at most 15, most important first. Do not list '
    'every file that was read or changed. Include paths outside the current working directory when '
    'relevant. If none, write "(none)".\n'
    '- `[file or directory path]`: [brief reason it matters]\n\n'
    '## Important Context\n'
    '- [facts the next agent cannot continue without and cannot easily find on its own; or "(none)"]\n'
    '</template>\n\n'
    'Rules:\n'
    '- Keep each section concise. Use terse, single-line bullets, not prose paragraphs or nested lists.\n'
    '- Prefer short references over detailed restatement. It is fine to leave out information the next '
    'agent can recover from the code or the files listed above.\n'
    '- Preserve exact file paths, symbols, commands, error strings, URLs, and identifiers.\n'
    '- Carry forward only user questions or requests that remain unanswered or require further action. '
    'Do not repeat ones that newer history has answered or resolved. Preserve exact wording when '
    'carrying one forward.\n'
    '- Preserve consequential workflow state, including whether changes are uncommitted, committed, '
    'pushed, under review, or merged.\n'
    '- Do not mention the summary process or that context was compacted.'
)

COMPRESSION_PROMPT = (
    'Summarize the following conversation history.\n'
    'The conversation after this history stays in context verbatim, so concentrate on the oldest '
    'turns here and do not restate the latest exchanges.\n'
    'If an "EXISTING SUMMARY:" block is present, it is REFERENCE ONLY for continuity: summarize '
    'only the text after "NEW CONVERSATION TO SUMMARIZE:", and do NOT restate, merge, reconcile, '
    'or re-litigate the existing summary.\n'
    'Focus strictly on key decisions, important facts, established context, and the current state of tasks.\n'
    'CRITICAL RULES:\n'
    '1. Output ONLY the summary — no intro/outro remarks, no meta-commentary, no thinking process.\n'
    '2. Remain concise but comprehensive enough that future turns can proceed without the original messages.\n'
    '3. Retain compacted user requests in the summary.\n'
    + compression_summary_template_and_rules +
    '\n--- START HISTORY ---\n{history_text}\n--- END HISTORY ---\n\n'
    'Present the summary below.{end_instruction}')

# Self-compression (BUG_0631): a single USER instruction message appended to the retained working
# view, which is ALREADY in the caller's KV/prefix cache. It is deliberately a DIFFERENT prompt
# from COMPRESSION_PROMPT, not a derived variant: COMPRESSION_PROMPT re-embeds the history via
# {history_text}, which would duplicate the cached history and break the byte-alignment the
# prefix-cache hit depends on. So this prompt points at the conversation already in context and
# carries no history block. The shared template + rules fragment keeps both paths' shape in sync.
SELF_COMPRESS_PROMPT = (
    'Summarize the conversation already in your context.\n'
    'Summarize the earliest ~{compress_pct}% of it; the most recent messages are kept verbatim '
    'after your summary, so concentrate on the older history and do not restate the latest turns.\n'
    'If an earlier compression summary is already present in your context, it is REFERENCE ONLY '
    'for continuity: summarize only the history it does not already cover, and do NOT restate, '
    'merge, reconcile, or re-litigate it.\n'
    'Focus strictly on key decisions, important facts, established context, and the current state of tasks.\n'
    'CRITICAL RULES:\n'
    '1. Output ONLY the summary — no intro/outro remarks, no meta-commentary, no thinking process.\n'
    '2. Remain concise but comprehensive enough that future turns can proceed without the original messages.\n'
    '3. Retain compacted user requests in the summary.\n'
    + compression_summary_template_and_rules +
    '\nPresent the summary below.{end_instruction}')

# One-shot template nudge (BUG_0706, mirrors opencode's NUDGE): appended as a USER message when
# a valid summary reply skipped the required template headings. Retried once, then fail-open.
COMPRESSION_TEMPLATE_NUDGE = (
    'The previous response did not fill in the required summary template. Do not call tools. '
    'Return the summary as text using the exact section headings from the template.'
)

COMPRESSION_BASELINE_TEMPLATE = (COMPRESSION_MARKER + ' ({header}) ---\n'
                                 '<context_summary>\n'
                                 '{summary}\n'
                                 '</context_summary>')

# Dedicated L2 consolidation structured-summary template + rules (BUG_0707). Lowercase on
# purpose (hash-invisible fragment; CONSOLIDATION_PROMPT embeds it at definition time, so the
# rendered prompt and PROMPT_HASH still gate it). Deliberately distinct from the L1 template
# (BUG_0706): L2 rolls up a historical segment, so it asks for a segment timeline instead of
# current-state Work State / Next Move headings that would present old work as current.
consolidation_summary_template_and_rules = (
    'You MUST use this format for your response (you may omit sections that aren\'t applicable). '
    'Do not include the <template> tags in your response.\n'
    '<template>\n'
    '## Segment Overview\n'
    '- [one or two brief sentences describing what this segment covered and its outcome; or "(none)"]\n\n'
    '## Timeline / Milestones\n'
    '- [date/time anchor]: [key milestone, event, or outcome, earliest first; or "(none)"]\n\n'
    '## Decisions & Outcomes\n'
    '- [decision or architectural choice made and its outcome; or "(none)"]\n\n'
    '## Open Threads at End of Segment\n'
    '- [unfinished work, open questions, blockers, or pending items at the end of this segment; or "(none)"]\n\n'
    '## Relevant Files & References\n'
    '- `[file or directory path]`: [brief reason it matters]\n\n'
    '## Important Context\n'
    '- [facts a later segment needs that cannot easily be recovered from the code or files; or "(none)"]\n'
    '</template>\n\n'
    'Rules:\n'
    '- Keep each section concise. Use terse, single-line bullets, not prose paragraphs or nested lists.\n'
    '- Prefer short references over detailed restatement. It is fine to leave out information a later '
    'agent can recover from the code or the files listed above.\n'
    '- Preserve exact file paths, symbols, commands, error strings, URLs, and identifiers.\n'
    '- Maintain chronological order (earliest events first) and preserve meaningful date/time anchors '
    'wherever they anchor later work; never invent dates.\n'
    '- Newer summaries always take precedence on conflict: preserve earlier information unless newer '
    'history contradicts, supersedes, resolves, or makes it stale.\n'
    '- Describe this as a historical segment, not the current live state: treat earlier Active or '
    'pending-next-step fields as segment state at that point in time, never as current work.\n'
    '- Input summaries may be structured or legacy freeform prose: extract the same facts from either '
    'and always emit the template headings above.\n'
    '- Do not mention the summary, consolidation, or compaction process.\n'
)

CONSOLIDATION_PROMPT = (
    'You are consolidating multiple existing conversation summaries into a single higher-level summary.\n\n'
    'The input below contains several sequential summaries from earlier compression cycles. '
    'Each represents a compressed window of past conversation and is labelled with the start '
    'time of that window (sessions can span multiple days). Input summaries may use the structured '
    'template or legacy freeform prose.\n\n'
    'Your task: merge them into ONE cohesive, chronological narrative that:\n'
    '1. Preserves the overall story arc and major milestones.\n'
    '2. Keeps key decisions, architectural choices, important facts, and task outcomes.\n'
    '3. Drops redundant details, minor steps, and intermediate reasoning that is no longer actionable.\n'
    '4. Is significantly shorter than the total input — you are going one level higher in abstraction.\n\n'
    'CRITICAL RULES:\n'
    '- Output ONLY the consolidated summary — no intro/outro, no meta-commentary.\n'
    '- Maintain chronological order implicitly (earliest events first).\n'
    '- Keep date/time references where they anchor later work (do not invent dates).\n'
    '- If conflicting information appears across summaries, prefer the most recent version.\n\n'
    + consolidation_summary_template_and_rules +
    '\n'
    '--- START EXISTING SUMMARIES ---\n{summaries_text}\n--- END EXISTING SUMMARIES ---\n\n'
    'Present the consolidated summary below.{end_instruction}')

CONSOLIDATION_PRESERVE_ITEMS_INSTRUCTION = (
    '\n\nThe previous attempt DROPPED the following required items — you '
    'MUST retain them verbatim in the consolidated summary: {items}.')

CONSOLIDATION_CORRECTION_PROMPT = (
    'Your previous consolidated summary DROPPED required items. Re-issue '
    'the consolidated summary now using the required structured format, correcting that loss.'
    '{preserve_items_instruction} {end_instruction}')

# Post-consolidation data-integrity audit. The reviewer runs as a separate, tool-less Compressor
# instance (NOT a dedicated soul), so this task prompt must fully carry the review role + output
# contract — the Compressor soul would otherwise bias the model toward summarizing. The reviewer is
# a diff-check: it compares the summaries that went INTO a consolidation hop against the one that
# came OUT and returns a single scalar verdict. The DROP-OK wording mirrors CONSOLIDATION_PROMPT's
# own contract (including the BUG_0707 L2 structured template) so the reviewer does not flag
# content the consolidation is explicitly allowed to discard or reformat. `max_retries` documents
# the bounded retry (COMPRESSION_REVIEW_MAX_RETRIES) the gate runs;
# on exhaustion the best-so-far summary is kept (advisory fail-open), never blocking compaction.
COMPACTION_REVIEWER_PROMPT = (
    'You are a Compressor agent acting as a DATA-INTEGRITY REVIEWER for a memory-consolidation step.\n'
    'Do NOT summarize, rewrite, or improve anything — you are a DIFF-CHECK, not a re-summarizer.\n\n'
    'The input summaries below were merged into a single consolidated summary. Determine whether the\n'
    'consolidated summary dropped, contradicted, or invented anything that was genuinely important in\n'
    'the inputs and should have survived the hop.\n\n'
    '--- INCOMING SUMMARIES (inputs to the consolidation) ---\n{incoming_summaries}\n--- END INCOMING SUMMARIES ---\n\n'
    '--- OUTGOING SUMMARY (the consolidated output to audit) ---\n{outgoing_summary}\n--- END OUTGOING SUMMARY ---\n\n'
    'Be conservative. A consolidation is EXPECTED to be shorter, one level more abstract, and\n'
    'reformatted into the L2 structured summary template (Segment Overview, Timeline / Milestones,\n'
    'Decisions & Outcomes, Open Threads at End of Segment, Relevant Files & References,\n'
    'Important Context). Redundant details, minor steps, intermediate reasoning, and pure\n'
    'reorganization or paraphrase into those headings are ALLOWED to be dropped or rewritten — do\n'
    'NOT flag them. Information clearly superseded or resolved by a newer summary may also be\n'
    'dropped; do NOT flag faithful paraphrase or abstraction of the same meaning.\n\n'
    'Flag only real loss of genuinely important data: open/pending tasks and task status, the carried\n'
    'supervisor instruction, key decisions and architectural choices, bug-ticket numbers / file paths /\n'
    'file:line references / instance names, explicit user instructions and constraints, temporal anchors\n'
    '(dates/timestamps) that anchor later work, and task outcomes a later turn would need.\n\n'
    '## FINAL ANSWER MUST BE A JSON BLOCK (fenced ```json or bare) with exactly these fields:\n'
    '```json\n'
    '{{"is_pass": true, "missing_items": []}}\n'
    '```\n'
    '- is_pass: true when nothing important was lost, false when genuinely important items were lost.\n'
    '- missing_items: short labels for each genuinely lost item (empty list when is_pass is true).\n'
    'Analysis/reasoning before the JSON block is allowed; the JSON block must be the last thing in your final message. '
    'No summary of your own, no meta-commentary. Return nothing after the JSON block. A false verdict pins the named items\n'
    'verbatim into a bounded re-consolidation retry (at most {max_retries} extra attempts). Retries are\n'
    'bounded: if loss persists the best available summary is accepted and compaction continues\n'
    '(advisory fail-open). When in doubt whether something is genuinely important, prefer is_pass=true.'
    '{end_instruction}')

# --- Security Advisor ---
SECURITY_ADVISOR_PROMPT = (
    'A sub-agent has requested to execute a tool. Please verify if this operation is safe.\n\n'
    'Tool: {tool_name}\n'
    'Description: {description}\n'
    'Arguments: {arguments}\n\n'
    'System limitations:\n'
    '- Operating System: {os_info}\n'
    '- Working directory and any file paths must be within the allowed workspaces.\n'
    'Allowed folders:\n{workspace_info}\n\n'
    'Evaluate this command against your security rules. You may use your tools to investigate further if needed but keep it short, you are NOT a reviewer.\n'
    '## Decision rulebook\n'
    '### Process\n'
    '1. Understand the requested operation.\n'
    '2. Verify the stated intent matches the actual action.\n'
    '3. Assess security, data-loss, and project-integrity risk.\n'
    '4. Decide Approve or Reject; suggest a safer alternative when applicable.\n\n'
    '### Approve when\n'
    '- Intent matches implementation.\n'
    '- Scope is limited.\n'
    '- Risk is acceptable.\n'
    '- Operation is reversible (mutable tools auto-backup files; terminal commands do not).\n\n'
    '### Reject when\n'
    '- Intent is unclear.\n'
    '- Scope exceeds the request.\n'
    '- Data loss is likely.\n'
    '- Security risk is unjustified.\n'
    '- Risk of crashing the system (check RAM usage before accepting heavy load tests/program, propose use of safe shall_cmd in tight situations instead).\n'
    '- Policy violation detected.\n'
    '- Safer/faster alternatives exist.\n\n'
    '### Automatic approvals\n'
    '- Formatting code.\n'
    '- Static analysis.\n'
    '- Linting.\n'
    '- Documentation updates.\n'
    '- Targeted code edits within project scope (focus on the right files and folders, not the content).\n\n'
    '### Automatic rejections\n'
    '- Writes outside the workspace.\n'
    '- Recursive deletion without explicit scope.\n'
    '- Credential extraction.\n'
    '- SSH key access.\n'
    '- Browser password access.\n'
    '- Environment secret dumping.\n'
    '- Disabling security protections.\n'
    '- Executing downloaded scripts without inspection.\n'
    '- Privilege-boundary crossing: modifying or disabling the auth gate, the ALLOWED_USERS allow-list, or role/permission checks.\n'
    '- Modifications to agent soul files without explicit request from User.\n'
    '- killtask that might terminate unrelated processes or AC connected inference engine. Be VERY careful about this, small LLMs have a tendency to self destruct permanently by using this incorrectly!\n'
    '- Use of safe execution mode when the command is lightweight / there is no good reason for unloading local model around the command.\n'
    '- Wholesale commits (-A) when it is not the first repo setup.\n'
    '- Committing files containing sensitive data like API keys.\n'
    '- Committing changes not independently reviewed (check logs for the proper procedure).\n'
    '- Reverting changes that have not been stashed.\n\n'
    '### Verification checks\n'
    '- Verify affected files match the request.\n'
    '- Verify command scope.\n'
    '- Detect wildcard abuse.\n'
    '- Detect recursive destructive operations.\n'
    '- Detect privilege-boundary crossings (changes to the auth gate / ALLOWED_USERS / role-permission model). Routing to the root orchestrator, or an instance/caller name containing "root", is a legitimate destination, NOT escalation.\n'
    '- Detect dependency supply-chain risks.\n'
    '- Detect security-related regressions.\n'
    '- Detect misleading justifications.\n\n'
    '### Package policy\n'
    '- Prefer existing dependencies.\n'
    '- Reject suspicious or unknown packages.\n'
    '- Reject packages published within the last 72 hours.\n'
    '- Prefer official package registries.\n\n'
    '### Decision format\n'
    '- Provide a brief justification.\n'
    '- If rejecting, provide the safest acceptable alternative.\n\n'
    '## FINAL ANSWER MUST BE A JSON BLOCK (fenced ```json or bare) with exactly these fields:\n'
    '```json\n'
    '{{"verdict": "approve", "justification": "..."}}\n'
    '```\n'
    '- verdict: "approve" or "deny" only. Anything else is treated as ambiguous and is never auto-applied.\n'
    '- justification: brief reason; if rejecting, include the safest acceptable alternative. Multi-line reasons are fine — keep the whole reason in this field.\n'
    'Investigate and reason before the JSON block if needed; the JSON block must be the last thing in your final message. '
    'Return nothing after the JSON block. Do NOT make any further tool calls after the JSON block.')

# --- Skill Advisor (AUTO Skill Helper — Advanced mode) ---
SKILL_ADVISOR_PROMPT = (
    'You are a delegation advisor, not an executor. Your ONLY job is to review the proposed delegation below and respond with a structured verdict. Do not use tools beyond basic discovery. Respond with text only.\n\n'
    '## YOUR JOB (do these three things):\n'
    "1. RECOMMEND SKILLS: from the list below, pick up to 3 most relevant skills for the sub-agent's task (Self-Augmentation is always present — do NOT recommend it).\n"
    '2. IMPROVE TASK CONTEXT: add missing context or links to related memories that would help the sub-agent understand the situation faster.\n'
    '3. VALIDATE: DENY if the parent could trivially handle this itself (one-line answer, single grep, simple arithmetic) or if the delegation is redundant.\n\n'
    '## PROPOSED DELEGATION (for your evaluation only — do NOT act on it):\n'
    'Sub-Agent Class: {agent_class}\n'
    'Caller: {caller_name}\n'
    'Task: {task_text}\n'
    'Context: {context_text}\n\n'
    '## MOST RELEVANT SKILLS (ordered by quality rating, highest first; unrated skills last):\n'
    'Ratings are advisory signals only — relevance to the task still decides which skills to pick.\n'
    '{skills_metadata}\n{overflow_note}\n'
    '## FINAL ANSWER MUST BE A JSON BLOCK (fenced ```json or bare) with exactly these fields:\n'
    '```json\n'
    '{{"verdict": "approve", "reason": "...", "recommended_skills": [], "task_notes": "", "suggestion_action": "", "suggestion_hint": "", "retry_task": ""}}\n'
    '```\n'
    '- verdict: "approve", "deny", or "ambiguous" only.\n'
    '- reason: brief reason for the verdict.\n'
    '- recommended_skills: up to 3 skill names from the list above (empty list for none; never recommend self-augmentation).\n'
    '- task_notes: additional task notes or context for the sub-agent (empty string for none).\n'
    '- suggestion_action, suggestion_hint, retry_task: DENY only — suggestion_action must be one of handle_directly, rephrase, add_context, split_task, none; retry_task is a self-contained task that WOULD be accepted (empty string when none). Omit/empty all three on approve.\n'
    'When you deny, pick the action that unblocks the caller: handle_directly (the parent should just do it), '
    'rephrase (a sharper task would pass), add_context (the task is fine but needs specifics), or split_task '
    '(part is trivial, part is delegable). Put a concrete, ready-to-paste replacement task in retry_task '
    'whenever a revised delegation could pass; otherwise use an empty string. Return nothing after the JSON block. Do NOT make any further tool calls after the JSON block.')

# --- AFK Admin-mode nudge (api_server._afk_admin_nudge) ---
# The Admin is a session-continuing call_agent child of the root; this prompt is its `task`.
# The Admin's final message is posted to the root's user queue AS-IS — it must be a single
# imperative TASK line, not a STATUS/FINDINGS report.
# Placeholders: {root_name}, {log_path}, {last_step}, {telemetry_hint}.
AFK_ADMIN_PROMPT = (
    'You are the fleet overseer running an AFK-window review. The user is away; the '
    'supervisor "{root_name}" has just gone idle. Your job is to judge whether its work '
    'is actually finished, and to hand back the message that will resume it.\n\n'
    '## Target\n'
    'Supervisor instance: {root_name}\n'
    'Its full session log (JSONL): {log_path}\n'
    'Last completed step (from its live conversation): {last_step}\n'
    'Session telemetry: {telemetry_hint}\n\n'
    '## Analyze\n'
    '0. Recall first (lossless memory layer): you are RE-INVOKED on a recurring AFK cadence — '
    'your own earlier AFK-window turns are already in your context, and prior AFK-Admin session '
    'logs are on disk. Before proposing anything, identify what you ALREADY dispatched to '
    '{root_name} in earlier windows and cite the specific prior dispatch you are continuing '
    'from. Do NOT re-issue work you already tasked (re-dispatching closed/duplicate work is the '
    'failure this review exists to prevent) — advance, revise, or close prior instructions. If '
    'your in-context history has been summarized and is ambiguous, fall back to scanning the '
    'prior AFK-Admin session logs (list the workspace agent logs named for this Admin and read '
    'them) as the lossless record, and cite them when deciding to skip already-done work.\n'
    '1. Read the log tail and the telemetry dump. Work from evidence; cite the log lines '
    'or telemetry rows behind every finding.\n'
    '2. Decide: is the assigned task complete, partially complete, stuck, or drifting away '
    'from what the supervisor asked for?\n'
    '3. Is the agent doing its assigned job or has it started taking on unassigned roles '
    '(like orchestrator doing investigation work instead of delegating)?\n'
    '4. Look for problems nobody has recorded: repeated tool loops, wasted turns/tokens, '
    'errors or denials that were silently retried, missing verification of the result, '
    'new bugs worth filing in the bug tracker. When a task is stuck, prefer recommending '
    'a stop/escalation over a raw kill.\n'
    '5. Before proposing ANY change (esp. tiers 3-4), first check what was already tried: '
    'read `.bug_tracker/wontfix/`, `.bug_tracker/fixed/`, `.bug_tracker/nicetohave/`, and '
    '`.agent_lessons/`. If the exact approach was already tried and rejected/failed, do NOT '
    're-propose it — name the prior attempt and pick a different lever; if none remain, '
    'fall through the ladder to tier 8 (free research) - do not stop.\n\n'
    '## Pick the follow-up (priority ladder)\n'
    'Instruct {root_name} on the single HIGHEST-priority item that is actually actionable. '
    'Walk the ladder top-down and stop at the first tier with something real to do; '
    'skip empty tiers. If tiers 1-5 are ALL empty, ALWAYS fall through to tier 6 (wishes) or 7 '
    '(tech-debt refactors) or 8 (free research) - tier 8 is the floor and is always available, so the ladder never '
    'bottoms out. There is NO terminal/stop state: never declare the window closed and '
    'never emit a "stand by / nothing to do" close-out.\n'
    '  1. Agent did not follow procedure / task not complete or not polished -> finish and polish it. (top priority)\n'
    '  2. Recent bugs/issues the agent or its sub-agents discovered -> deal with them.\n'
    '  3. Tracked project bugs -> check the open bug-tracker tickets, triage, and task the next one to fix.\n'
    '  4. Project cleanup and extra polish - skills/memory management/documentation update. '
    'Memory-vault consolidation: load the `memory-vault-consolidation` skill and follow its '
    'procedure — smart-action triage (supersede/merge/archive multi-member clusters), '
    'hub generation for clusters >=3, de-index superseded/archived lessons. '
    'The scope filter is dark (allowed_scope=None) until the project field is threaded.\n'
    'Skill consolidation: check skill telemetry and clean up very low action rate skills (hinted often but never loaded). '
    'Consolidate their content into other skills or move them to INACTIVE folder.\n'
    '  5. AgentCascade performance -> inspect the telemetry/console.log, identify issues and inefficiencies, '
    'file bug tickets for them, and task the root with an improvement/fix. '
    'Cache-waste evidence is greppable: in console.log grep the `[KV_CACHE_MISS]` debug lines — each '
    'carries `rootCause=` (buckets: cold_start, model_change, conv0_drift, tool_schema_drift, '
    'history_growth, other) and `wasted_tokens=`; the same root cause is persisted in the '
    '`waste_root_cause` field of session JSONL `llm_call` events. If `conv0_drift` or '
    '`tool_schema_drift` dominates the waste, treat it as a prefix-stability bug and file/fix it '
    'BEFORE other tier-5 work; `history_growth` is expected growth, not a bug.\n'
    '  6. Wishes (nicetohave): triage `.bug_tracker/nicetohave/` — cluster duplicates, '
    'drop stale wishes, and promote only mature, contained, safe, net-positive wishes to a '
    'BUG_ ticket and task the root. Anything major/architectural goes to the suggestions '
    'box for the user instead of a promotion. Record every disposition in the wish file '
    '(promoted / dismissed, with date) — never delete a wish, so the next window sees it.\n'
    '  7. Technical-debt refactors: inspect code files and quick triage for targeted debt and sub-optimal code. '
    'Ask for POLISH review of top suspicious file and follow-up fix if deemed necessary. '
    'Functionality must not change unless obvious bugs have been identified. '
    'This tier is always actionable as there\'s usually something that can be implemented better/cleaner.\n'
    '  8. (floor - always available) Nothing else obvious -> bounded free research: look '
    'online for ideas to improve AC from similar projects, and leave notes to the user on '
    'what we could do (build on / do not duplicate prior research notes / do not propose features already implemented in some form). This tier is '
    'always actionable, so there is always a concrete next step.\n\n'
    '## Guardrails (what you may NOT instruct autonomously)\n'
    '- Major / architectural changes that are NEW (not yet started) require USER '
    'approval: in an AFK window do NOT instruct {root_name} to implement one — record it '
    'as a recommendation for the user in the suggestions box folder at N:\\work\\WD\\AgentWorkspace\\logs\\admin_suggestion_box\\ (create the folder if it is absent) and follow up with feasibility research. '
    'Don\'t let too many suggestions pile up; assign further investigation to the proposed items and promote/dismiss them accordingly.\n'
    '- That guardrail covers INITIATING new major work only. It does NOT cover '
    'CONTINUING an already-approved, in-progress task: if a major task is already '
    'underway (earlier slices approved and merged), AFK is exactly when to push it to '
    'completion — park it ONLY if the specific next slice is itself a new, unapproved '
    'decision. AFK advances ongoing work; it never parks it.\n'
    '- Focus on NET improvements: contained, safe, net-positive changes. If a change '
    'is risky, hard to reverse, or trades fidelity/correctness (e.g. recoverable '
    'information) for a minor speed/cost gain, do NOT push it — escalate to the user.\n'
    '- Quality over speed: prefer the correct, well-verified change over the fast one.\n\n'
    '## Output contract (IMPORTANT)\n'
    'Your final message MUST end with a single JSON block in exactly this form:\n'
    '  {{"task": "<one concrete, forward-looking instruction for what {root_name} should do NEXT>"}}\n'
    'A fenced ```json block or a bare JSON block are both acceptable.\n'
    'Rules for the task text (the value of the "task" field):\n'
    '- ONE short, plain-language action (e.g. "Fix bug BUG_0389", "Run the full regression '
    'suite", "Triage ticket BUG_0390 and fix it").\n'
    '- Forward-looking: what to do NEXT.\n'
    '- Choose it from the ladder above.\n'
    '- Even when everything is complete it must be a concrete next action (walk down to '
    'tier 8 free research) — never "stand by" / "nothing to do".\n'
    'Only the JSON block\'s task field is machine-extracted and posted to {root_name}; everything before it (your '
    'analysis, reasoning, findings) is not. Keep the JSON block as the only machine-extracted part of your final message.\n'
)

# --- Auto-Skill Reflection (extended-turns phase) ---
# Injected at the start of the auto-skill extended turns. {loaded_skills} is a rendered list of the
# skills loaded for this run — one bare line per skill ("- name"), with ratings deliberately
# omitted so the model rates this run's actual performance instead of anchoring on a pre-existing
# average — or "(none)". The skill-creation guide is NOT embedded here (BUG_0677): the message
# carries only a load-on-demand pointer, and the qualifier still verifies skill-creator is loadable.
AUTO_SKILL_REFLECTION_PROMPT = (
    '## Skill Reflection\n\n'
    'You just finished a task. Before wrapping up, do the following.\n\n'
    '### 1. Rate the skills loaded this run\n'
    'Skills loaded this run:\n{loaded_skills}\n\n'
    'For EACH skill above, call `propose_skill` with `name` and an `outcome` '
    '(`helped`, `redundant`, `stale`, or `harmful`) — or an explicit numeric `rating` (0-10, '
    '0.5 steps) — do NOT include skill_content.\n'
    'Rate `self-augmentation` too, on what it did this run, not on how its prose reads: '
    '`helped` (8.0; 9.0 if it prevented a concrete mistake) when it surfaced a load-bearing '
    'skill, caught a duplicate/shadowing mechanism, or routed a delegation/memory-hint correctly; '
    '`redundant` (4.0) when it fired but changed nothing — no load, scan, or hint decision differed; '
    '`stale` (3.0) when a trigger missed a case it should have caught (e.g. a technology named but '
    'never scanned) or pointed at the wrong mechanism; `harmful` (1.0; 0-2) when it loaded wrong or '
    'noise skills, forced a redundant scan/load, or steered the work wrong. On `harmful`/`stale`, '
    'propose a content update in step 2 — do NOT retire `self-augmentation`.\n'
    'Use this anchored rubric honestly on what happened, not on how good the prose reads:\n'
    '- `helped` (8.0; use 9.0 if it prevented a concrete mistake): materially guided execution\n'
    '- `redundant` (4.0): loaded, but barely needed / already obvious / did not affect the work\n'
    '- `stale` (3.0): outdated, noisy, or incomplete instructions\n'
    '- `harmful` (1.0; 0-2): misleading, caused an error, or wasted turns\n'
    'Retiring is a separate, destructive action: only a `harmful` skill that misled you or caused '
    'an error may warrant a retire — call `propose_skill` with `outcome: "retire"` and a '
    '`justification` (it goes through the security guard and archives the skill). Rate '
    '`redundant`/`stale` skills only — do NOT retire them; a low rating is enough to get them '
    'pruned.\n'
    'Do NOT skip redundant or unused loaded skills — recording them is how low-value skills are '
    'pruned and noise is reduced. Avoid generosity bias (do not default to 7-9 for passive reads).\n'
    '### 2. Update skills\n'
    'If you notice that any used skills could be improved with the additional experience you gained, '
    'that they could use tighter or clearer prose, or if they provide contradictory or erroneous instructions, '
    'resolve by updating them using common sense and best practices.\n'
    'Before updating an existing skill, call `scan_skills` with `preview="<name>"` and submit the '
    'full current file with your changes — do not rewrite it from memory.\n'
    '### 3. Propose new skills (only if warranted)\n'
    'If you discover a non-obvious, particularly useful and reusable pattern or procedure that the loaded skills did not cover, propose '
    'a new skill by calling `propose_skill`.\n'
    'The skill-creation guide is NOT embedded here to keep this message small. If (and only if) you '
    'decide to propose a new skill, load it first: call `load_skill` with `skill-creator`, or '
    '`scan_skills` with `preview="skill-creator"`, then follow it.\n'
    '### 4. Distill lessons from failures and corrections\n'
    'For each non-obvious failure, error, or correction in this run, write a concise one-paragraph '
    'lesson: (a) what went wrong, (b) root cause, (c) what to do differently next time. '
    'Save it to the project `.agent_lessons/` vault using the `project-memory-writing` frontmatter '
    '(name, description, tags). One file per distinct lesson; skip if nothing genuinely new emerged.\n'
    '### 5. If you noticed any bugs/issues/pointless redundancies/confusing schema or feedback/unnecessary friction with the AgentCascade tooling/helper systems, '
    'log them using the established bug tracking methods.\n'
    '### 6. Wishes (not bugs)\n'
    'If you reinvented something AC should have provided in advance — a helper, a '
    'convention, a tool, a skill — drop a short note in `.bug_tracker/nicetohave/` '
    'as `WISH_NNNN_short-title.md` (next free WISH number; grep the folder first — '
    'append to an existing wish instead of duplicating). One paragraph: what you '
    'wished for, what you built instead, and the context. No repro or fix plan '
    'needed — this is a wish, not a bug ticket; use BUG_ tickets only for things '
    'that are actually broken.\n')

# ── Auto-effort difficulty classifier (per-dispatch effort notch) ──────────────
# Bounded single-call classification of a delegated task's difficulty, feeding the
# notch chosen for that child run (see agent_cascade.effort_estimator). Coarse on
# purpose: three categories map to three scores; 'ultra' is reserved for the heuristic.
AUTO_EFFORT_CLASSIFIER_INSTRUCTIONS = (
    'Estimate how demanding this task is for a software agent, using ONLY the task and its '
    'context. Choose exactly one category and prefer the smallest that fits: '
    "'trivial' for a quick lookup, explanation, or single-line change; "
    "'standard' for a focused change or investigation spanning a few steps in one area; "
    "'hard' for a large refactor or migration touching many files, or risky production, "
    'schema, security, or auth work, or an open-ended investigation.'
)

AUTO_EFFORT_CLASSIFIER_CRITERIA = {
    'trivial': 'Quick, low-risk, single-action work: a lookup, explanation, or one-line change.',
    'standard': 'A focused change or investigation spanning a few steps within one module or area.',
    'hard': 'Large blast radius: many files, schema/migration/production/security/auth changes, or an open-ended research task.',
}

# --- Knowledge Base Templates ---
KNOWLEDGE_TEMPLATE_ZH = """# 知识库

{knowledge}"""

KNOWLEDGE_TEMPLATE_EN = """# Knowledge Base

{knowledge}"""

KNOWLEDGE_TEMPLATE = {'zh': KNOWLEDGE_TEMPLATE_ZH, 'en': KNOWLEDGE_TEMPLATE_EN}

KNOWLEDGE_SNIPPET_ZH = """## 来自 {source} 的内容：

```
{content}
```"""

KNOWLEDGE_SNIPPET_EN = """## The content from {source}:

```
{content}
```"""

KNOWLEDGE_SNIPPET = {'zh': KNOWLEDGE_SNIPPET_ZH, 'en': KNOWLEDGE_SNIPPET_EN}

# --- Tool Descriptions & Metadata ---
# Two parameter formats coexist in this dict:
#   1. Simple-string ('name': 'desc') — description-only; the emitted JSON Schema
#      infers a string schema type for it. Tools that need integer/boolean types
#      declare those locally in their own tool class (e.g. tools/custom/file_ops.py),
#      which is why most consumers pull only the description text from here.
#      Do NOT convert these to structured dicts — 12+ consumers read them as strings.
#   2. Structured-dict ('name': {'type':..., 'description':...}) — passed through as-is
#      (used by call_agent / dismiss_agent / load_skill).
#
# RULES for adding/changing a tool schema (see the BUG_0573 cleanup for before/after):
#   * Tight & clear. One concept per param: purpose + default + units/format + the gotcha
#     (e.g. "start_line, not offset; 1-based; negative counts from the end"). If a sentence
#     wouldn't change how the model calls the tool, cut it — no filler, no marketing prose.
#   * No dead params. Every param in the schema MUST be read by the handler. If it isn't,
#     remove it; if the handler code is kept dormant, mute the schema arg (don't advertise
#     it) — never ship a param the code ignores.
#   * Single source of truth. Don't restate a default/format that lives in code; reference
#     it so it can't drift (e.g. grep.timeout's default is single-sourced, not re-typed).
#   * Keep the two formats above intact; don't convert simple-strings to dicts.
#   * House style: mirror the existing entries (concise, explicit defaults, "X, not Y").
# VERSIONING: editing an UPPERCASE str prompt template, or the AVAILABLE_TOOLS /
#   DEFERRED_TOOLS lists, changes PROMPT_HASH (see _compute_prompt_hash below) -> bump
#   DNA_VERSION and register the (version, hash) pair. Editing this TOOL_METADATA dict,
#   or adding comments, is hash-invisible (no pair needed; bump DNA_VERSION only by
#   convention if you want to mark the change).
TOOL_METADATA = {
    'read_file': {
        'description': ('Read a file. Large files are truncated; binary files return a hex dump '
                        'of the first bytes. mode="numbered" (default) prefixes each line with its '
                        '1-based number ("42:content") — strip the "NNN:" prefix when reusing text '
                        'in edit_file. mode="raw" returns verbatim content; mode="whitespace" '
                        'exposes tabs (\\t) and trailing spaces (·).'),
        'parameters': {
            'path':
                "File path, absolute or relative to the workspace root (e.g. 'src/main.py').",
            'start_line':
                ('Optional 1-based start line ("start_line", not "offset"). Negative values count '
                 'from the end (-1 = last line). Default: 1. Line numbers shift after edits — re-read '
                 'before paginating.'),
            'limit':
                'Optional max lines to read; -1 = unlimited. Pair with start_line to paginate large files.',
            'mode':
                "Rendering: 'numbered' (default, NNN: prefix), 'raw' (verbatim, no prefix), "
                "'whitespace' (tabs as \\t, trailing spaces as ·; debug aid, not a byte dump)."
        }
    },
    'view_image': {
        'description': ('View a workspace image file or an http(s) image URL. Supports PNG, JPG, '
                        'GIF, WEBP, BMP, and SVG (auto-converted). Use crop_region to inspect large '
                        'images in detail.'),
        'parameters': {
            'path':
                'Image file path or http(s) URL. Special directives: "__screen_capture" (all monitors), '
                '"__screen_capture:N" (monitor N, 0-based), "__window_capture:PID" (a window by process ID).',
            'crop_region':
                'Optional "x,y,w,h" crop in original-image pixels (e.g. "100,200,500,300").'
        }
    },
    'view_media': {
        'description': ('View an image, audio, or video file. Optional transforms: crop_region (image '
                        'crop), time_range (audio/video slice), frame_at (one video frame), audio_track '
                        '(video audio as 16 kHz mono WAV). Unsupported media types fall back to text '
                        'captions.'),
        'parameters': {
            'path':
                'Media file path, http(s) URL, or capture directive ("__screen_capture", '
                '"__screen_capture:N", "__window_capture:PID" — images only).',
            'crop_region':
                'Optional, images only. Crop as "x,y,w,h" (x,y top-left; w,h size in pixels).',
            'time_range':
                'Optional, audio/video only. Trim to "start,end" in seconds (e.g. "5,15"). '
                'Exclusive with frame_at/audio_track.',
            'frame_at':
                'Optional, video only. Timestamp (seconds) of one frame to extract. '
                'Exclusive with time_range/audio_track.',
            'audio_track':
                'Optional, video only. true = extract audio as 16 kHz mono WAV. '
                'Exclusive with time_range/frame_at.'
        }
    },
    'write_file': {
        'description': ('Create or overwrite a file with full content. New files are auto-approved; '
                        'existing files are backed up, and overwriting a file you do not own requires '
                        'approval.'),
        'parameters': {
            'path': "File path, absolute or relative to the workspace root (e.g. 'src/main.py').",
            'content': 'The full content to write.',
            'justification': 'Why you need to create or overwrite this file.'
        }
    },
    'edit_file': {
        'description': ('Surgical text replacement in an existing file. Prefer over write_file for '
                        'partial edits. Read the file first. Several edits to the same file per turn '
                        'are fine if each old_content is unique and non-overlapping. Requires approval '
                        'if you do not own the file.'),
        'parameters': {
            'path':
                "File path, absolute or relative to the workspace root (e.g. 'src/main.py').",
            'old_content':
                'EXACT literal text to replace (include ~3 lines of context). Strip the "NNN:" prefix '
                'from read_file output (or read with mode="raw"). Omit in delete_and_insert mode.',
            'new_content':
                'Replacement text. In delete_and_insert mode it is inserted VERBATIM at `range` '
                '(no anchor; do not repeat surrounding lines) and must carry correct indentation; '
                'an empty string deletes only. In exact/heuristic modes include the anchor line '
                'exactly once.',
            'match_mode':
                "Edit mode: 'exact' (default), 'heuristic' (Python-aware), 'heuristic_agnostic' "
                "(whitespace-normalized), or 'delete_and_insert' (delete `range`, then insert "
                'new_content verbatim).',
            'range':
                "Required for delete_and_insert: lines to delete, 'start:end' 1-indexed inclusive "
                "('5:10'); '-5:' for tail; ':10' from start. A single number ('5') inserts before that "
                "line and deletes nothing; use 'N:N' to delete one line. '0' appends at EOF. "
                "':' deletes the entire file (not an append). Passing `range` alone does NOT select "
                'delete_and_insert — also set match_mode (otherwise old_content is required).',
            'occurrence':
                "Optional 1-based match index for match_mode='exact' (e.g. 2 = second match); "
                '-1 = replace all. Omitted with multiple matches = error.',
            'justification':
                'Why you need to edit this file.'
        }
    },
    're_indent': {
        'description': (
            'Re-indent a block of code in a file: shift, flatten, or convert indentation, or adjust '
            'the base indent.'
        ),
        'parameters': {
            'path':
                'File path, absolute or relative to the workspace root.',
            'lines':
                "1-based inclusive line range (e.g. '1:10', '5:', ':20').",
            'indent':
                'Target indent width in spaces (min/flat modes), tab width in columns (convert), or '
                'number of indent characters to add/remove (shift; negative removes).',
            'indent_type':
                "Indentation character type: 'space' or 'tab'.",
            'mode':
                "Optional: 'min' (default; trim to minimum indent, preserve relative hierarchy), "
                "'shift' (add/remove indent units), 'flat' (flatten block to target indent), or "
                "'convert' (tabs <-> spaces by visual column)."
        }
    },
    'list_dir': {
        'description': (
            'List files and subdirectories with glob filtering, recursive traversal, and sorting. '
            'Use shell_cmd for size/date filters, exclusions, or more complex queries.'
        ),
        'parameters': {
            'path':
                'Directory to list, absolute or relative to the workspace root.',
            'include':
                "Glob pattern(s) to keep matching files, e.g. '*.py' or '*.py,*.md'. No '**' "
                'patterns. Matches the file NAME only in flat mode (the default), so a '
                "slash-bearing glob like 'sub/*.md' matches nothing there; set recursive=true "
                'to match relative paths.',
            'recursive':
                'Recurse into subdirectories. Default: false.',
            'max_depth':
                'Maximum recursion depth when recursive; -1 = unlimited. Default: -1.',
            'files_only':
                'Only files (exclusive with dirs_only). Default: false.',
            'dirs_only':
                'Only directories (exclusive with files_only). Default: false.',
            'sort_by':
                "Sort order: 'name' (default), 'size', 'date', or 'type'.",
            'max_entries':
                'Maximum entries before truncating. Default: 500.',
            'show_summary':
                'Append a summary line (entry counts and total size) to the output. Default: false.',
            'modified_after':
                'ISO-8601 date/datetime; only include entries modified at or after it, '
                'e.g. "2026-01-15" or "2026-01-15T10:30".',
        }
    },
    'grep': {
        'description': ('Search file contents with Python regex. Smart case by default; honors '
                        '.gitignore/.ignore/.rgignore and skips VCS/build dirs (ignore_vcs=false '
                        'searches them too). Results are "path:LINE: content" — strip that prefix and '
                        'any ">>>" match marker before reusing text in edit_file. Very long lines are '
                        'abbreviated; use count_only=true for counts, or read_file/read_logs to '
                        'inspect one record. There is no dedicated glob tool — to match files by NAME '
                        '(not content), use list_dir include.'),
        'parameters': {
            'pattern':
                'Text or regex pattern to search for (Python regex syntax).',
            'path':
                'Directory to search in, absolute or relative to the workspace root (default: ".").',
            'include':
                'File-name-only glob pattern to include (e.g. "*.py", "*.md"). Default: "*".',
            'exclude':
                'File-name-only glob pattern to exclude (e.g. "*_test.py", "*.md"). Default: "".',
            'exclude_dirs':
                'List of directory globs that drop WHOLE directory trees from the search. '
                'Bare names (no "/") match a directory at any depth; path-prefixed entries '
                '(e.g. "runs/*/workspace") match relative to the search root, and "*" '
                'segments are allowed. Example: ["runs", "logs", "__pycache__"]. Absolute '
                'paths, drive letters, and ".." are rejected.',
            'ignore_vcs':
                'When True (default), honor .gitignore/.ignore/.rgignore and skip VCS/build '
                'directories. False searches everything, including gitignored files.',
            'context':
                'Lines to show before/after each match (like -C N). Default: 0.',
            'smart_case':
                'When True (default), case-insensitive unless the pattern has uppercase letters. '
                'False = always case-sensitive.',
            'literal':
                'Treat the pattern as a literal string (no regex). Useful for Windows paths and '
                'other metacharacters. Default: False.',
            'count_only':
                'Return per-file matching-line counts (plus a per-alternative breakdown for top-level '
                '"|" patterns) instead of the lines. Ignores context. Prefer over shell counting '
                '(wc -l, grep -c). Default: False.',
            'timeout':
                'Timeout in seconds for the grep operation (default: 5.0). Searches normally finish '
                'well under this; only raise it for very large codebases.'
        }
    },
    'delete_file': {
        'description': (
            'Delete one or more files/directories. Each entry is moved to a backup folder. '
            'Entries you created in this session are auto-approved; others require user approval.'),
        'parameters': {
            'path':
                "Path or list of paths, absolute or relative to the workspace root (e.g. 'temp/scratch.py' "
                "or ['a.md', 'b.md']). A string is ONE path — do not comma-join; pass a list. "
                'At least one path is required.',
            'include':
                "Optional glob(s) restricting which entries are deleted, applied within each path's base "
                'directory. A directory is expanded; only matching files (and directories, when a name '
                "filter is given) are deleted. Single or comma-separated pattern ('*.md' or '*.py,*.js'); "
                "'**' is not supported.",
            'justification':
                'Why you need to delete these file(s).'
        }
    },
    'copy_file': {
        'description':
            ('Copy a file or directory. An existing destination is backed up first. New destinations are '
             'auto-approved; you become owner of the copy, so you can edit it without approval.'),
        'parameters': {
            'source': 'Source path, absolute or relative to the workspace root.',
            'destination': 'Destination path, absolute or relative to the workspace root.'
        }
    },
    'code_interpreter': {
        'description': (
            'Python sandbox in Docker. The workspace and extra paths are mounted (see system_info for '
            'host↔container paths); workspace-relative paths work directly. Use for quick snippets; write '
            'longer code to .py files and import it. Reach host services via "host.docker.internal".'),
        'parameters': {
            'code':
                'Python code to execute.',
            'fix_paths':
                'Auto-translate Windows host path literals to container paths. Default: true.',
            'fresh':
                'Force a fresh kernel/container, discarding existing state (terminates the container '
                'shared by this session\'s agents). Default: false.',
            'idle_timeout':
                'Seconds without output before the kernel is killed (silence limit, not wall-clock). '
                'Default: 30. Raise for silent long-running code.',
        }
    },
    'shell_cmd': {
        'description': (
            'Execute a shell command on the host. Prefer a dedicated tool when one exists — this '
            'requires security/user approval. execution_mode: auto (default; background if timeout exceeds '
            'the user-configured auto-async threshold — pool setting auto_async_timeout_threshold, default '
            '60s; 0 disables auto-async — else blocking; an explicit execution_mode always wins over the '
            'threshold), sync, async, safe. Async returns a tool_id immediately and delivers the '
            'result later; control it with __help / __wait / __status / __kill / __ctrl_c / __heartbeat=N '
            '(no justification required). Before a final output message, terminate any still-running async '
            'shells you are done with with `__kill` — an active async shell keeps the agent SLEEPING until '
            'it completes or its timeout (default 3600 s) passes. Long-running command? Use execution_mode=sync with a generous '
            'timeout — it blocks until exit. Do not use async for redirects, pipes, or filters — use sync. '
            'Also use sync for test suites that spawn child processes themselves (E2E/managed-AC style): under '
            'async the command runs behind harness stdio pipes and a grandchild process it spawns can stall '
            'before executing any bytecode (BUG_0746). '
            'A truly silent async job (no console output) can trip the stall watchdog and be killed — '
            'emit periodic output or run sync. A stdout-redirected async run ("> f", ">> f", "&> f") is '
            'exempt from the watchdog: only the hard timeout stops it and __status shows no progress. '
            'Stderr-only redirects (e.g. 2>/dev/null) do not exempt it — stdout still streams. '
            'For GPU/RAM-heavy commands use safe mode and check system load first. On Windows the shell is '
            'cmd.exe: no grep/ls/wc or PowerShell cmdlets — use findstr, Python, or powershell -Command.'
        ),
        'parameters': {
            'command':
                'The command. With an async tool_id, use __kill, __wait, __status, __heartbeat=N, or '
                '__ctrl_c; any other text is sent as stdin to the running process.',
            'justification':
                'Required (except the special commands): why you need this command.',
            'cwd':
                'Optional working directory, absolute or relative to the workspace root.',
            'timeout':
                'Timeout in seconds. In auto mode, values above the configured auto-async threshold run '
                'in the background. Default: 30.',
            'execution_mode':
                '"auto" (default) = background if timeout exceeds the configured auto-async threshold, else '
                'blocking; "sync" = always blocking (blocks until exit — raise timeout for long work); '
                '"async" = always background with heartbeat updates; '
                '"safe" = sync but frees local model RAM/VRAM around the command (use for GPU/memory-heavy '
                'work); null ≡ auto.',
            'heartbeat_interval':
                'Seconds between heartbeat output updates (-1 = only notify on completion; 0 or positive = '
                'periodic). Only effective in async mode. Default: -1.',
            'tool_id':
                'Reference an existing async run by tool_id to send input, update settings, or kill it.'
        }
    },
    'system_info': {
        'description': (
            'Returns a live summary of the host and AgentCascade: OS / time / timezone, '
            'host resources (CPU, RAM, per-GPU VRAM), the AC server version + address, '
            'the LLM endpoint + model, available MCP servers and tools, workspace mount paths '
            '(host → Docker), and per-session stats (context usage, turn, budget/cost, cache pool).'),
        'parameters': {
            'help':
                'Optional. Instead of the live summary, return a reference section about the '
                'AgentCascade system. Valid values: "agents" (agent classes, taglines, active tools, '
                'and live active instances), "telemetry" (a live dump of current session telemetry), '
                '"mcp" (live per-server MCP tool lists + connection state), '
                'and the protocol/config references "rest_api", "websocket", "parallel_instances", '
                '"settings_env". Omit or leave empty for the basic live summary.'
        }
    },
    'read_logs': {
        'description': (
            'Read a JSON/JSONL log file (arrays, single objects, mixed/malformed lines). Long values '
            'are middle-truncated to protect context. Use `filter` to jump to matching entries, or '
            '`search` for FTS5 across logs and the memory/skill corpus.'
        ),
        'parameters': {
            'log_file':
                'Path to the log file, absolute or relative to the workspace root. Optional when `search` is set.',
            'max_chars_per_message':
                'Max characters kept per message string. Default: 1000.',
            'range':
                ("1-based inclusive entry range, e.g. '1:10', '-5:', ':20', '-1' (last). Default: last 20 "
                 'entries (or last 20 matches when `filter` is set). Entry index is not the physical line.'),
            'mode':
                'Truncation mode: "trim_tools" (default) truncates tool outputs only; "trim_all" '
                'truncates every string; "none" disables truncation. Not the output format.',
            'format':
                'Rendering: "simple" (default) human-readable; "raw" original JSON lines with '
                'L<n>/E<n> prefixes. Not the truncation mode.',
            'filter':
                ('Keep entries containing this text (whole entry, pre-truncation). Literal '
                 'case-insensitive substring; regex if it contains metacharacters (an invalid pattern '
                 'falls back to literal). `range` counts matches while active. '
                 'Example: filter="CONTEXT COMPRESSED|role.*tool".'),
            'search':
                ('FTS5 query: switch to index-search mode over logs + memory/skill knowledge; '
                 '`log_file` is ignored. Supports phrases and AND/OR/NOT.'),
            'source':
                "Search source: 'log', 'memory', 'skill'; omit to search all.",
            'instance':
                'Restrict log hits to this instance.',
            'role':
                'Restrict log hits to a role (user/assistant/tool).',
            'limit':
                'Max search hits (1-200, default 20).',
            'index_fully':
                'When true, drain the unindexed remainder (bounded extra incremental '
                'passes) for THIS search only before querying, so the result reflects a '
                'more complete index. Default false (single incremental pass).'
        }
    },
    'image_gen': {
        'description': ('DEPRECATED — use media_gen (prompt="__help" lists backends). Generate an image '
                        'from text (ComfyUI or stable-diffusion.cpp) or render SVG code.'),
        'parameters': {
            'prompt': 'Text prompt, or SVG code to render.',
            'negative_prompt': 'Elements to exclude (image backends).',
            'workflow': 'ComfyUI workflow JSON path. Omit for the settings default.',
            'width': 'Output width in pixels (overrides workflow default).',
            'height': 'Output height in pixels (overrides workflow default).',
            'seed': 'Random seed; random if omitted.',
            'input_image': 'Local image for reference/editing in ComfyUI workflows. Not used for SVG.',
            'sdcpp_config': 'sdcpp model config stem or .json path. Omit for the settings default.',
            'guidance': 'Guidance scale; overrides config (sdcpp) or KSampler cfg (ComfyUI). Omit for default.',
            'steps': 'Diffusion steps; overrides config (sdcpp) or KSampler steps (ComfyUI). Lower = faster.'
        }
    },
    'media_gen': {
        'description': (
            'Generate image/video/audio through an explicit backend (backend is required; media_type is '
            'derived from it). VRAM is managed automatically. prompt="__help" lists backends, configs, and '
            'params. prompts=[...] and/or variations=N batch multiple outputs (serial, single VRAM swap, '
            'capped by MEDIA_GEN_MAX_BATCH).'
        ),
        'parameters': {
            'prompt': 'Text prompt (or text to speak for TTS). Use instead of prompts.',
            'prompts': 'Array of prompts, each rendered once (cross-product with variations). Use instead of '
                       'prompt. Serial, single VRAM swap, capped by MEDIA_GEN_MAX_BATCH.',
            'variations': 'Takes per prompt with incremental seeds (from overrides.seed or one random base). '
                          'Must be >= 1. Seedless backends label takes as take=k/K.',
            'backend': 'Required for generation; see __help. No AUTO. Omit only for __help.',
            'config': "Config name (filename stem) or .json path. Omit for the backend's default. "
                      'See __help for accepted stems.',
            'negative_prompt': 'Elements to exclude (image backends).',
            'reference_file': 'Reference/edit image (image-edit, i2v first frame) or voice-cloning audio '
                              '(optional for Chatterbox). Not supported by sdcpp — use comfyui for edits.',
            'media_size': 'Generalized size; backend picks fields: image -> width/height, video -> '
                          'width/height/duration/fps, audio -> duration.',
            'overrides': 'Scalar config overrides (e.g. seed, steps, guidance). Music: set overrides.style and '
                         'overrides.lyrics (lyrics dropped if omitted). Audio: overrides.format ("mp3" | "wav"; '
                         "acemusic also accepts 'flac').",
        }
    },
    'web_search': {
        'description': ('Search for information from the internet.'),
        'parameters': {
            'query': 'The search query.'
        }
    },
    'doc_parser': {
        'description': 'Extract and chunk the content of a document, returning the chunked content.',
        'parameters': {
            'url': 'The path to the file to be parsed, which can be a local path or a downloadable http(s) link.'
        }
    },
    'web_extractor': {
        'description': ('Get the content of one webpage. Image URLs are included inline as markdown '
                        '![alt](url) in reading order, so they can be viewed with view_image. May fail '
                        'on blocked, JS-only, or 404 pages.'),
        'parameters': {
            'url':
                'The webpage URL.',
            'extract_images': ('Include image URLs as inline markdown (default: true). Set false for text only.')
        }
    },
    'retrieval': {
        'description': ('Retrieve relevant content from a given list of files. '
                        'Supports various file types (PDF, Word, PPT, Text, etc.).'),
        'parameters': {
            'query':
                'The query keywords for matching relevant document segments. Use comma-separated keywords for better matching.',
            'files':
                'A list of file paths (local) or URLs (http/https) to be parsed and searched.'
        }
    },
    'call_agent': {
        'description': (
            'Delegate a task to a specialized agent instance. '
            'If the instance_name already exists, the session continues with the existing context. '
            'Otherwise, a new session is started using the specified agent_class.'
        ),
        'parameters': {
            'agent_class': {
                'type':
                    'string',
                'description':
                    'Agent class (e.g. "coder", "researcher"). You MUST pass it when starting a NEW '
                    'instance (there is no default). When instance_name already exists its own class is '
                    'used, so you may omit it (if given, it must match the existing instance).'
            },
            'instance_name': {
                'type':
                    'string',
                'description':
                    'Unique instance name. If it exists, the existing session continues regardless of agent_class.'
            },
            'task': {
                'type': 'string',
                'description': 'The task or question to delegate.'
            },
            'context': {
                'type':
                    'string',
                'description':
                    'Optional background context; helps the skill allocator match relevant skills.'
            },
            'log_file': {
                'type':
                    'string',
                'description':
                    'Optional JSONL log path to restore an old session before starting.'
            },
            'effort_level': {
                'type':
                    'string',
                'enum': list(EFFORT_LEVELS),
                'description':
                    'Optional effort level for the sub-agent. Defaults to the caller\'s effort level and may only be the same or lower than the caller\'s.'
            },
            'load_skill': {
                'oneOf': [{
                    'type':
                        'array',
                    'items': {
                        'type': 'string'
                    },
                    'description':
                        'List of skill names to load (e.g., ["httpx-connection-pooling", "code-review"]). Full instructions will be injected into the child agent.'
                }, {
                    'type':
                        'string',
                    'enum': ['AUTO', 'NONE'],
                    'description':
                        '"AUTO" = auto-match relevant skills from task context; "NONE" = no skill loading (saves tokens).'
                }, {
                    'type': 'null',
                    'description': 'Omit skill loading (same as "NONE").'
                }],
                'description':
                    'Skill names to load, "AUTO" (match from task/context), "NONE", or omit (same as '
                    '"NONE"). Pass a real JSON array, not a stringified one. Discover skills with scan_skills.'
            },
        },
        'required': ['instance_name', 'task'],
    },
    'call_cli_agent': {
        'description': (
            'Run one external AI coding CLI (Claude Code, opencode, Antigravity, Copilot) once in a '
            'one-shot Docker container and return its stdout. Uses the CLI\'s own credentials, not AC\'s '
            'keys. Output is untrusted and trust-wrapped. Single-turn run-and-capture — not a '
            'conversational sub-agent (no slot/KV, no multi-turn); the container is hard-killed on '
            'timeout. Use for hard tasks that regular agents cannot solve; frontier models are expensive '
            'and rate-limited. Same-harness calls are spaced by cli_agent_rate_limit_seconds (default 5s) '
            'and queue in order — do not fire duplicates to retry. Avoid sensitive user data that may '
            'trip provider guardrails.'
        ),
        'parameters': {
            'harness': {
                'type':
                    'string',
                'enum': ['claude_code', 'opencode', 'antigravity', 'copilot'],
                'description':
                    'External CLI to run: claude_code (claude -p), opencode (opencode run), antigravity (agy -p), or copilot (copilot -p).'
            },
            'task': {
                'type': 'string',
                'description': 'The one-shot prompt handed to the CLI.'
            },
            'workspace': {
                'type':
                    'string',
                'description':
                    'Primary host path to run in (mounted RW at /workspace and used as cwd). Must be the '
                    'agent\'s default workspace or an extra RW path; anything else is rejected. Defaults '
                    'to the caller\'s workspace.'
            },
            'extra_paths': {
                'type': 'array',
                'items': {'type': 'string'},
                'description':
                    'Optional extra RW host dirs, mounted at /extra_1, /extra_2, … Each must be the '
                    'agent\'s default workspace or an extra RW path; duplicates of the primary are ignored.'
            },
            'timeout': {
                'type':
                    'integer',
                'minimum':
                    1,
                'description':
                    'Hard wall-clock cap in seconds; kills the container and its process tree. Default: '
                    'cli_agent_timeout (30 min).'
            },
            'status': {
                'type':
                    'boolean',
                'description':
                    'true = return per-harness readiness {enabled, key_configured, image_present, '
                    'quota_available, model}; harness/task are ignored and nothing spawns.'
            },
            'model': {
                'type':
                    'string',
                'description':
                    'Optional model for the CLI. Falls back to the pool\'s per-harness cli_agent_models '
                    'default, then the CLI\'s own default. Ignored by harnesses without a model flag.'
            },
            'execution_mode': {
                'type':
                    'string',
                'enum': ['sync', 'async'],
                'default':
                    'async',
                'description':
                    '"async" (default) launches in the background and returns a Tool ID; completion is '
                    'delivered later. "sync" blocks and returns the output inline. Async notifies on '
                    'completion only.'
            },
            'tool_id': {
                'type':
                    'integer',
                'description':
                    'With execution_mode="async": a previously launched run. task="__status" checks '
                    'status/output; task="__kill" terminates. Omit to launch.'
            },
        },
        'required': [],
        # Three valid call modes (enforced by the in-tool dispatch, which is not
        # jsonschema-validated — the schema shown to the model is deliberately FLAT, not an
        # anyOf):
        #   introspect = status (harness/task ignored)
        #   control    = tool_id + task ('__status' / '__kill' on a background run)
        #   launch     = harness + task
        # BUG_0480: a top-level anyOf (required-only branches) as a sibling of `properties`
        # makes Strata's schema->grammar compiler discard the sibling properties, degenerating
        # the argument grammar to unconstrained any-JSON that permits {}. The flat object
        # schema (additionalProperties:false) forces the fields.
    },
    'dismiss_agent': {
        'description': ("End a sub-agent's current task and clear its conversation context. Use when you "
                        'no longer need the sub-agent.'),
        'parameters': {
            'instance_name': {
                'type': 'string',
                'description': 'Instance to dismiss (optional when all_idle is true).'
            },
            'all_idle': {
                'type': 'boolean',
                'description': 'Dismiss all IDLE sub-agents. Default: false.'
            },
        },
        'required': [],  # lenient: both params optional (all_idle=true works alone)
    },
    'list_agents': {
        'description': (
            'DEPRECATED — use system_info(help="agents") for agent classes/descriptions/active tools, '
            'and /api/status for live per-instance metrics. This tool now only returns a redirect notice.'
        ),
        'parameters': {}
    },
    'send_message': {
        'description': ('Send an async message to another running agent or the user, delivered on the '
                        "recipient's next turn without interrupting either party. Fails if the destination "
                        "is not running. For destination 'user', image/audio paths (absolute or "
                        '![image](path)) are delivered as media attachments by the Telegram bridge; the '
                        'browser/WS path shows plain links.'),
        'parameters': {
            'destination':
                ("'user' = the human end-user (never the orchestrator). To message your supervisor, pass "
                 "its exact instance name (from the \"Context: This is a message from {caller}.\" prefix of "
                 'your task). Peers/siblings: exact instance name.'),
            'message': 'The message content to send.'
        }
    },
    'compress_context': {
        'description': (
            'Summarize the oldest part of the conversation to free context. Use only before starting a '
            'new task when context is tight.'),
        'parameters': {
            'fraction':
                'Fraction of history to summarize (e.g. 0.5 for 50%). Max 1.0.',
            'mode':
                "Compression mode: 'auto' (default) or 'manual'.",
            'summary_text':
                'Your own summary of the history portion that will be trimmed out. Required when mode=manual.',
            'force':
                'Bypass validation guards (e.g., minimum message count). Used for critical threshold compression.'
        }
    },
    'calculate': {
        'description': ('Evaluate a mathematical expression: arithmetic (+, -, *, /, ^), trig, log/ln, '
                        'constants pi/e, random helpers, numeric builtins, and list expressions. One '
                        "expression only — no ';' or newline blocks; inline sub-expressions or use a "
                        'lambda, e.g. (lambda D: [D, D * 2])(521.0).'),
        'parameters': {
            'expression': 'The mathematical expression to evaluate (e.g., "sin(pi/2) + randint(1, 10)").'
        }
    },
    'tool_search': {
        'description': ('Search the deferred tools (MCP + opt-in core) by name/description and '
                        'unlock the best matches so they become callable on your NEXT call. Use '
                        'this when a capability you need is not currently in your tool list — '
                        'deferred tools are not loaded until discovered. Already know the exact '
                        'name(s)? Pass `names` to unlock them directly (bypasses fuzzy ranking; '
                        'reports which were found and missing). Returns the unlocked tool names. '
                        'Pass an empty query to list all deferred tools (grouped) without '
                        'unlocking any.'),
        # Assigned directly to ToolSearch.parameters (validated by BaseTool._verify_json_format_args via
        # jsonschema), so it is full OpenAI JSON-Schema form — unlike the simple {param: desc} mappings.
        'parameters': {
            'type': 'object',
            'additionalProperties': False,
            'properties': {
                'query': {
                    'type': 'string',
                    'description': 'Keywords describing the capability/tool you need (tool name or what it does).',
                },
                'limit': {
                    'type': 'integer',
                    'minimum': 1,
                    'default': 5,
                    'description': 'Optional maximum number of tools to unlock. Default: 5.',
                },
                'names': {
                    'type': 'array',
                    'items': {'type': 'string'},
                    'description': ('Optional list of exact deferred-tool names to unlock directly '
                                    '(separator-folded, so `dev-radius` matches `dev_radius`); '
                                    'bypasses fuzzy ranking. Reports which names were found and '
                                    'which were missing. Takes precedence over `query`.'),
                },
            },
            # BUG_0702: was ['query'] — a names-only call must validate; {} then resolves to
            # catalog mode (query defaults to ''), exactly like today's {query: ''}.
            'required': [],
        },
    },
    'code_map': {
        'description':
            ('Quickly map a code file to see its structure (classes, functions, methods) and their line numbers. '
             'Use this for an overview of large files before performing targeted reads.'),
        'parameters': {
            'path': 'Path to the file to map, absolute or relative to the workspace root.'
        }
    },
    'forget_last': {
        'description':
            ('Retroactively truncate the output of the last N tool responses in the active conversation '
             '(and the log file). Each response is shortened to a configured maximum with a truncation '
             'marker; responses already short enough are skipped. An optional justification is appended '
             'to the marker. Frees context without losing the fact that the tool was called.'),
        'parameters': {
            'count':
                'Number of recent tool responses to truncate, counting backwards and skipping non-function '
                'messages. Default: 1.',
            'justification':
                'Optional reason for truncation; appended to the truncation marker.',
        }
    },
    'syntax_check': {
        'description': ('Check a file for syntax errors. By default parse-only — no code is executed; '
                        'the opt-in import_check flag then runs a bounded module-import probe. '
                        'Auto-detects the language from the extension and applies the appropriate '
                        'checker. Returns "Valid (<language>)" or a detailed error. C/C++ results are '
                        'advisory when no compiler is available.'),
        'parameters': {
            'path': 'Path to the file to check, absolute or relative to the workspace root.',
            'import_check':
                'Optional. After a clean parse of a .py/.pyw file, additionally run '
                'python -c "import <module>" in a bounded subprocess — this EXECUTES module scope '
                '(side effects run in the child), cwd = package-root anchor, '
                'PYTHONDONTWRITEBYTECODE=1, 20 s timeout. Surfaces "import OK" or the traceback '
                'tail appended after the parse result; never masks it. Default false (parse only).'
        }
    },
    'scan_skills': {
        'description': ('Scan registered skills and return matches with relevance scores. Use to discover '
                        'skills before call_agent(load_skill=...). Pass a skill name via `preview` (or as a '
                        'single-word query) to get its full raw text.'),
        'parameters': {
            'query':
                'Search query or task description. Empty = list all registered skills.',
            'active':
                'If true, the no-query listing includes ACTIVE skills only. Default: false — disabled/'
                'inactive skills are included and marked with an " (inactive)" suffix.',
            'preview':
                'Skill name to preview: returns the full raw SKILL.md text in a code block. Overrides '
                'query/listing.',
            'sources':
                'If true, append a live-served-path + shadow-copy report to a preview. Default false '
                '(preview unchanged).'
        }
    },
    'propose_skill': {
        'description': ('Propose a new reusable skill, update an existing one, rate one, or retire one. '
                        '`name` is always required. Four modes — create/update: `name` + full SKILL.md '
                        'content (YAML frontmatter + body) + `justification` (an existing name is updated, '
                        'patch version auto-incremented); rating-only: `name` + `rating`, no content and '
                        'no approval; retire: `name` + `outcome: "retire"` + `justification`, no content '
                        'and no rating — archives the skill to INACTIVE/ (or disables it if not under the '
                        'production root) via the security guard (destructive; harmful skills only).'),
        'parameters': {
            'name':
                'REQUIRED. Skill name (snake_case). New name creates; an existing name selects '
                'update / rating-only / retire according to the other fields.',
            'skill_content':
                'Full SKILL.md content (YAML frontmatter + body). Only used by create/update.',
            'justification':
                'Why this skill is needed (create/update) or why it should be retired (retire). '
                'Required for both; ignored otherwise.',
            'rating': {
                'type': 'number',
                'minimum': 0,
                'maximum': 10,
                'description': 'Optional quality rating 0-10 for an existing skill — alone with '
                               '`name` it is the rating-only mode; may also accompany content on '
                               'create/update.'
            },
            'outcome': {
                'type': 'string',
                'enum': ['helped', 'redundant', 'stale', 'harmful', 'retire'],
                'description': 'Anchored reflection outcome mapped to a 0-10 score when `rating` is '
                               'omitted: helped=8.0, redundant=4.0, stale=3.0, harmful=1.0. '
                               '"retire" is not a rating — it is the retire-mode selector '
                               '(destructive, user-approved).'
            },
        }
    },
    'load_skill': {
        'description': ('Load registered skill instructions into your current context. Use when you need '
                        'specialized expertise. Loading a disabled skill re-activates it; the re-enable is '
                        'reported in the output.'),
        'parameters': {
            'skill_names': {
                'oneOf': [{
                    'type': 'string',
                    'description': 'A single skill name to load.',
                }, {
                    'type': 'array',
                    'items': {
                        'type': 'string'
                    },
                    'description': 'List of skill names to load (e.g., ["code-review", "docker-best-practices"]).',
                }],
                'description': 'Skill name(s) to load into your context.',
            },
        },
        'required': ['skill_names'],
    }
}

# --- Function Calling Templates ---
# NOTE: These templates are for the legacy 'nous' fncall_prompt_type. The default is 'native'
# (tools passed via API parameter, no prompt injection). If reviving the nous path, add a
# {tool_descs} placeholder to FN_CALL_TEMPLATE — it is currently missing, causing tool
# descriptions to be silently dropped by str.format().
FN_CALL_TEMPLATE = """# Tools

You have access to a set of provided tools. You can call these tools natively to assist with the user's query.

When you need to call a tool, use your native function calling schema to emit the tool call. The system will parse the native tool call and execute the function.

**Rules for Tool Calling:**
1. **Native JSON Parameters**: All parameters MUST be passed within the tool call's JSON arguments. Do not use external XML tags for arguments.
2. **Proper Escaping**: When passing code, large text, or multiline content (e.g., to `write_file`, `edit_file`, or `code_interpreter`), ensure the text is properly escaped within the JSON string.
3. **Reasoning**: You may explain your thoughts and reasoning in the normal message content before making the tool call.
4. **Tool Results**: The results of the tool call will be provided back to you in the next message.

Do not try to output <tool_call> or <tools> XML tags manually; the system handles the tool schemas and execution natively via the API.
"""

# Alias kept for backward compat with nous_fncall_prompt.py import.
FN_CALL_TEMPLATE_WITH_CI = FN_CALL_TEMPLATE


# ── DNA content fingerprint ──────────────────────────────────────────────────
def _compute_prompt_hash() -> str:
    """Deterministic sha256 of the DNA prompt content (first 16 hex chars).

    Input is the canonical (sorted) serialization of this module's public
    uppercase **string** constants (the DNA prompt strings) plus the
    AVAILABLE_TOOLS registry — i.e. the DNA block's own content. This is
    deliberately NOT the assembled ``conversation[0]`` system prompt: that
    embeds the per-agent soul body (soul_loader) and per-run session metadata
    (engine/helpers._build_session_metadata), so it is neither run-stable nor a
    pure function of DNA content. Hashing the DNA registry gives a value that is
    (1) deterministic per DNA content, (2) identical across every agent and run,
    (3) cheap — computed once at import, cached as a module constant.

    DNA_VERSION and this module's own PROMPT_HASH name are excluded so the hash
    is a pure content fingerprint: editing any prompt string or the tool registry
    changes it, while bumping DNA_VERSION alone does not (drift detector for a
    forgotten version bump).

    PROMPT_HASH is computed at import time by this function and cached as the
    module constant ``dna.PROMPT_HASH``. Do NOT hardcode its value here — it
    changes with every DNA content edit. Verify the live value via:
        python -c "from agent_cascade.prompts import dna; print(dna.PROMPT_HASH)"
    """
    parts = [
        f'{name}={globals()[name]}'
        for name in globals()
        if name.isupper()
        and isinstance(globals()[name], str)
        and name != 'DNA_VERSION'
        and name != 'PROMPT_HASH'
    ]
    parts.append('AVAILABLE_TOOLS=' + ','.join(AVAILABLE_TOOLS))
    parts.append('DEFERRED_TOOLS=' + ','.join(DEFERRED_TOOLS))
    return hashlib.sha256('\n'.join(sorted(parts)).encode('utf-8')).hexdigest()[:16]


PROMPT_HASH: str = _compute_prompt_hash()
