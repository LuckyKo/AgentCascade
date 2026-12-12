# DNA Model for Agent Prompts and Instructions
# Centralizing all strings for easy A-B testing and consistency.
# -*- coding: utf-8 -*-

import hashlib

from typing import List, Set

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
DNA_VERSION: str = '1.4.3'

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
    # 're_indent',  # Re-indent code blocks - low usage with good models, might be good for small ones that error often but for now keep it off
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
COMPRESSION_END_MARKER = '--- END SUMMARY ---'  # Marker compressor must append; validated on output

# End-marker instruction (ALWAYS appended — required for output validation).
END_MARKER_INSTRUCTION = (
    f"End your output with the marker `{COMPRESSION_END_MARKER}` on its own final line, it's required to validate the summary."
)

# Optional caption instruction (only included on first compression when no caption exists yet).
CAPTION_INSTRUCTION = (
    f" On the same line as the marker (no newline), append `CAPTION: <one short phrase, ≤120 chars>` "
    f"describing the session's topic.")

# BUG_0439 L2 caption instruction: same tail-caption contract as L1, but scoped to THIS
# consolidated segment's topic. Deliberately distinct from CAPTION_INSTRUCTION ("the session's
# topic"): every L2 belongs to the same session, so reusing the L1 wording makes the LLM emit the
# same caption every hop and gut the session-spine ToC. Appended to the L2 end_instruction
# (agent_invoker._build_consolidation_prompt) so the LLM emits `CAPTION: <text>` after the end
# marker; the existing tail-caption parser (_CAPTION_TAIL_RE) extracts it. L1 is untouched.
L2_CAPTION_INSTRUCTION = (
    f" On the same line as the marker (no newline), append `CAPTION: <one short phrase, ≤120 chars>` "
    f"describing this consolidated segment's topic.")

# BUG_0439: single source for the L2 consolidation end-instruction, so the fresh-respawn
# (agent_invoker._build_consolidation_prompt) and warm-refine (compressor_reuse.refine) sites
# render byte-identically and cannot drift.
L2_END_MARKER_INSTRUCTION = END_MARKER_INSTRUCTION + L2_CAPTION_INSTRUCTION

COMPRESSION_PROMPT = (
    'Summarize the following conversation history.\n'
    'Focus strictly on key decisions, important facts, established context, and the current state of tasks.\n'
    'CRITICAL RULES:\n'
    '1. Output ONLY the summary — no intro/outro remarks, no meta-commentary, no thinking process.\n'
    '2. Remain concise but comprehensive enough that future turns can proceed without the original messages.\n'
    '3. Retain a compacted user requests in the summary.\n'
    '4. Existing summary is just for reference, focus on summarizing the events after that.\n'
    '--- START HISTORY ---\n{history_text}\n--- END HISTORY ---\n\n'
    'Present the summary below.{end_instruction}')

COMPRESSION_BASELINE_TEMPLATE = (COMPRESSION_MARKER + ' ({header}) ---\n'
                                 '<context_summary>\n'
                                 '{summary}\n'
                                 '</context_summary>')

CONSOLIDATION_PROMPT = (
    'You are consolidating multiple existing conversation summaries into a single higher-level summary.\n\n'
    'The input below contains several sequential summaries from earlier compression cycles. '
    'Each represents a compressed window of past conversation and is labelled with the start '
    'time of that window (sessions can span multiple days).\n\n'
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
    '--- START EXISTING SUMMARIES ---\n{summaries_text}\n--- END EXISTING SUMMARIES ---\n\n'
    'Present the consolidated summary below.{end_instruction}')

CONSOLIDATION_PRESERVE_ITEMS_INSTRUCTION = (
    '\n\nThe previous attempt DROPPED the following required items — you '
    'MUST retain them verbatim in the consolidated summary: {items}.')

CONSOLIDATION_CORRECTION_PROMPT = (
    'Your previous consolidated summary DROPPED required items. Re-issue '
    'the consolidated summary now, correcting that loss.'
    '{preserve_items_instruction} {end_instruction}')

# Post-consolidation data-integrity audit. The reviewer runs as a separate, tool-less Compressor
# instance (NOT a dedicated soul), so this task prompt must fully carry the review role + output
# contract — the Compressor soul would otherwise bias the model toward summarizing. The reviewer is
# a diff-check: it compares the summaries that went INTO a consolidation hop against the one that
# came OUT and returns a single scalar verdict. The DROP-OK wording mirrors CONSOLIDATION_PROMPT's
# own contract so the reviewer does not flag content the consolidation is explicitly allowed to
# discard. `max_retries` documents the bounded retry (COMPRESSION_REVIEW_MAX_RETRIES) the gate runs;
# on exhaustion the best-so-far summary is kept (advisory fail-open), never blocking compaction.
COMPACTION_REVIEWER_PROMPT = (
    'You are a Compressor agent acting as a DATA-INTEGRITY REVIEWER for a memory-consolidation step.\n'
    'Do NOT summarize, rewrite, or improve anything — you are a DIFF-CHECK, not a re-summarizer.\n\n'
    'The input summaries below were merged into a single consolidated summary. Determine whether the\n'
    'consolidated summary dropped, contradicted, or invented anything that was genuinely important in\n'
    'the inputs and should have survived the hop.\n\n'
    '--- INCOMING SUMMARIES (inputs to the consolidation) ---\n{incoming_summaries}\n--- END INCOMING SUMMARIES ---\n\n'
    '--- OUTGOING SUMMARY (the consolidated output to audit) ---\n{outgoing_summary}\n--- END OUTGOING SUMMARY ---\n\n'
    'Be conservative. A consolidation is EXPECTED to be shorter and one level more abstract. Redundant\n'
    'details, minor steps, and intermediate reasoning are ALLOWED to be dropped — do NOT flag them, and\n'
    'do NOT flag faithful paraphrase or abstraction of the same meaning.\n\n'
    'Flag only real loss of genuinely important data: open/pending tasks and task status, the carried\n'
    'supervisor instruction, key decisions and architectural choices, bug-ticket numbers / file paths /\n'
    'file:line references / instance names, explicit user instructions and constraints, temporal anchors\n'
    '(dates/timestamps) that anchor later work, and task outcomes a later turn would need.\n\n'
    'Output contract (strict): end with exactly ONE final verdict line on its own line, and nothing\n'
    'after it except the required end marker:\n'
    '  `[PASS]` — nothing important was lost.\n'
    '  `[LOSS: itemA, itemB, ...]` — short comma-separated labels for each genuinely lost item.\n'
    'No preamble, no summary of your own, no meta-commentary. A [LOSS] verdict pins the named items\n'
    'verbatim into a bounded re-consolidation retry (at most {max_retries} extra attempts). Retries are\n'
    'bounded: if loss persists the best available summary is accepted and compaction continues\n'
    '(advisory fail-open). When in doubt whether something is genuinely important, prefer [PASS].'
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
    'CRITICAL: Once you have made a decision, the final output MUST be formatted as one of the following:\n'
    '[YES] Reason: ...\n'
    '[NO] Reason: ...\n'
    'After your [YES]/[NO] line, append [END] on the same line to signal your response is complete. Do NOT make any further tool calls after [END].')

# --- Skill Advisor (AUTO Skill Helper — Advanced mode) ---
SKILL_ADVISOR_PROMPT = (
    'You are a delegation advisor, not an executor. Your ONLY job is to review the proposed delegation below and respond with a structured verdict. Do not use tools beyond basic discovery. Respond with text only.\n\n'
    '## YOUR JOB (do these three things):\n'
    "1. RECOMMEND SKILLS: from the list below, pick up to 3 most relevant skills for the child's task (Self-Augmentation is always present — do NOT recommend it).\n"
    '2. IMPROVE TASK: add missing context or links to related memories that would help the child succeed.\n'
    '3. VALIDATE: DENY if the parent could trivially handle this itself (one-line answer, single grep, simple arithmetic) or if the delegation is redundant.\n\n'
    '## PROPOSED DELEGATION (for your evaluation only — do NOT act on it):\n'
    'Target Agent Class: {agent_class}\n'
    'Caller: {caller_name}\n'
    'Task: {task_text}\n'
    'Context: {context_text}\n\n'
    '## MOST RELEVANT SKILLS (ordered by quality rating, highest first; unrated skills last):\n'
    'Ratings are advisory signals only — relevance to the task still decides which skills to pick.\n'
    '{skills_metadata}\n{overflow_note}\n'
    '## RESPOND IN EXACTLY THIS FORMAT (text only, max one paragraph each entry):\n'
    '[SKILLS] skill1, skill2, ...   (or [SKILLS] none)\n'
    '[NOTES] <additional task notes or "none">\n'
    '[SUGGESTION] <action> — <one-line hint>   (DENY only; action must be one of: '
    'handle_directly, rephrase, add_context, split_task, none)\n'
    '[RETRY_TASK] <a self-contained task that WOULD be accepted, or "none">   (DENY only)\n'
    '[VERDICT] APPROVE — <reason>\n'
    'OR\n'
    '[VERDICT] DENY — <reason>\n'
    'When you DENY, pick the action that unblocks the caller: handle_directly (the parent should just do it), '
    'rephrase (a sharper task would pass), add_context (the task is fine but needs specifics), or split_task '
    '(part is trivial, part is delegable). Put a concrete, ready-to-paste replacement task in [RETRY_TASK] '
    'whenever a revised delegation could pass; otherwise write "none". Omit both lines on APPROVE.\n'
    'After your [VERDICT] line, append [END] on the same line to signal your response is complete. Do NOT make any further tool calls after [END].')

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
    'read `.bug_tracker/wontfix/`, `.bug_tracker/fixed/`, and `.agent_lessons/`. If the '
    'exact approach was already tried and rejected/failed, do NOT re-propose it — name the '
    'prior attempt and pick a different lever; if none remain, fall through the ladder to '
    'tier 7 (free research) - do not stop.\n\n'
    '## Pick the follow-up (priority ladder)\n'
    'Instruct {root_name} on the single HIGHEST-priority item that is actually actionable. '
    'Walk the ladder top-down and stop at the first tier with something real to do; '
    'skip empty tiers. If tiers 1-5 are ALL empty, ALWAYS fall through to tier 6 (polish/optimizations) or 7 '
    '(free research) - tier 7 is the floor and is always available, so the ladder never '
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
    '  5. AgentCascade performance -> inspect the telemetry/console.log, identify issues and inefficiencies, '
    'file bug tickets for them, and task the root with an improvement/fix.\n'
    '  6. Technical-debt refactors: inspect code files and quick triage for targeted debt and sub-optimal code. '
    'Ask for POLISH review of top suspicious file and follow-up fix if deemed necessary. '
    'Functionality must not change unless obvious bugs have been identified. '
    'This tier is always actionable as there\'s usually something that can be implemented better/cleaner.\n'
    '  7. (floor - always available) Nothing else obvious -> bounded free research: look '
    'online for ideas to improve AC from similar projects, and leave notes to the user on '
    'what we could do (build on / do not duplicate prior research notes / do not propose features already implemented in some form). This tier is '
    'always actionable, so there is always a concrete next step.\n\n'
    '## Guardrails (what you may NOT instruct autonomously)\n'
    '- Major / architectural changes that are NEW (not yet started) require USER '
    'approval: in an AFK window do NOT instruct {root_name} to implement one — record it '
    'as a recommendation for the user in a suggestions box folder and follow up with feasibility research. '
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
    'Your final message MUST end with a single [TASK] block in exactly this form:\n'
    '  [TASK] <one concrete, forward-looking instruction for what {root_name} should do NEXT> [END]\n'
    'Rules for the task text (the content between [TASK] and [END]):\n'
    '- ONE short, plain-language action (e.g. "Fix bug BUG_0389", "Run the full regression '
    'suite", "Triage ticket BUG_0390 and fix it").\n'
    '- Forward-looking: what to do NEXT.\n'
    '- Choose it from the ladder above.\n'
    '- Even when everything is complete it must be a concrete next action (walk down to '
    'tier 7 free research) — never "stand by" / "nothing to do".\n'
    'Only the [TASK]…[END] block is posted to {root_name}; everything before it (your '
    'analysis, reasoning, findings) is not.\n'
)

# --- Auto-Skill Reflection (extended-turns phase) ---
# Injected at the start of the auto-skill extended turns. {loaded_skills} is a rendered list of the
# skills loaded for this run — one bare line per skill ("- name"), with ratings deliberately
# omitted so the model rates this run's actual performance instead of anchoring on a pre-existing
# average — or "(none)"; {skill_creator_body} is the full skill-creator SKILL.md body (embedded by
# the caller).
AUTO_SKILL_REFLECTION_PROMPT = (
    '## Skill Reflection\n\n'
    'You just finished a task. Before wrapping up, do the following.\n\n'
    '### 1. Rate the skills you actually used\n'
    'Skills loaded this run:\n{loaded_skills}\n\n'
    'For EACH skill above that you ACTUALLY applied during the run, call `propose_skill` with '
    '`name` and a numeric `rating` (0-10, 0.5 steps) — do NOT include skill_content.\n'
    'Rate honestly on what happened, not on how good the documentation reads:\n'
    '- used AND it clearly helped → high rating (6-10)\n'
    '- loaded but you barely needed / ignored it → no rating / skip\n'
    '- actively misleading or harmful → very low (0-4)\n'
    'Discourage generosity bias: a skill that was merely present but not needed should NOT get a '
    'high rating. Do NOT rate skills you did not apply.\n\n'
    '### 2. Update skills\n'
    'If you notice that any used skills could be improved with the additional experience you gained, '
    'that they could use tighter or clearer prose, or if they provide contradictory or erroneous instructions, '
    'resolve by updating them using common sense and best practices.\n'
    'Before updating an existing skill, call `scan_skills` with `preview="<name>"` and submit the '
    'full current file with your changes — do not rewrite it from memory.\n'
    '### 3. Propose new skills (only if warranted)\n'
    'If you discover a non-obvious, particularly useful and reusable pattern or procedure that the loaded skills did not cover, propose '
    'a new skill by calling `propose_skill`.\n'
    '### 4. Distill lessons from failures and corrections\n'
    'For each non-obvious failure, error, or correction in this run, write a concise one-paragraph '
    'lesson: (a) what went wrong, (b) root cause, (c) what to do differently next time. '
    'Save it to the project `.agent_lessons/` vault using the `project-memory-writing` frontmatter '
    '(name, description, tags). One file per distinct lesson; skip if nothing genuinely new emerged.\n'
    '### 5. If you noticed any bugs/issues/unnecessary friction with the AgentCascade tooling/helper systems, log them using the established bug tracking methods.\n\n'
    '### Skill creation guide\n\n{skill_creator_body}\n')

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
TOOL_METADATA = {
    'read_file': {
        'description': ('Reads and returns the content of a specified file. If the file is large, '
                        'the content will be truncated. For binary files, displays a '
                        'hex dump of the first N bytes with ASCII representation. '
                        'By default (mode="numbered") each line is prefixed with its 1-based line '
                        'number (e.g. "42:content"); strip the "NNN:" prefix to transcribe lines '
                        'into edit_file — the remaining text preserves original indentation exactly. '
                        'Set mode="raw" for verbatim content with no line-number prefix (for exact '
                        'transcription), or mode="whitespace" to reveal invisible whitespace '
                        '(tabs as \\t, trailing spaces as ·).'),
        'parameters': {
            'path':
                "Path to the file, absolute or relative to the workspace root (e.g., 'src/main.py', 'D:/data/input.csv').",
            'start_line':
                ('Optional: 1-based line number to start reading from. This parameter is named '
                 "'start_line', not 'offset'. Supports negative values (-1 = last line, -3 = "
                 'third-to-last). Default: 1.'),
            'limit':
                "Optional: For text files, maximum number of lines to read. Set to -1 for unlimited (uses higher internal line cap). Use with 'start_line' to paginate through large files.",
            'mode':
                "Optional: rendering mode. 'numbered' (default) prefixes each line with its 1-based line number (NNN:). 'raw' returns verbatim content with no line-number prefix — use it when you need to transcribe content exactly (e.g. as edit_file old_content) without stripping a prefix. 'whitespace' reveals invisible whitespace (tabs as \\t, trailing spaces as ·) for debugging indentation issues — a debug aid, not a faithful byte dump."
        }
    },
    'view_image': {
        'description': ('View an image file in the workspace, download and view an http(s) image URL, '
                        'or capture screen/window content. Returns the image for the model to see. '
                        'Supports PNG, JPG, GIF, WEBP, SVG (auto-converted to PNG), and BMP formats. '
                        'Supports special paths for screen/window capture — see \'path\' param for details. '
                        'Use crop_region to view a specific area of large images in more detail.'),
        'parameters': {
            'path':
                'Path to the image file, absolute or relative to the workspace root, or an http(s) image URL to download and view. Special directives: "__screen_capture" for full screen capture (all monitors); "__screen_capture:N" to capture physical monitor N by 0-based index; "__window_capture:PID" to capture a specific window by its process ID.',
            'crop_region':
                'Optional. Crop region as "x,y,w,h" where x,y are the top-left pixel coordinates in the original image and w,h are the crop width/height in pixels. Use this to zoom into details of large images (e.g., "100,200,500,300" crops a 500x300 region starting at pixel (100,200)).'
        }
    },
    'view_media': {
        'description': ('View an image, audio, or video file so the model can perceive it. '
                        'Optional transforms: "crop_region" crops a pixel region of an image; '
                        '"time_range" trims an audio/video file to a [start,end] slice; '
                        '"frame_at" extracts one video frame as an image; '
                        '"audio_track" extracts a video\'s audio track as a 16 kHz mono WAV. '
                        'Provides text captions to any media type that the model can\'t support. '),
        'parameters': {
            'path':
                'Media file path, absolute or relative to the workspace root, an http(s) media URL, or a capture directive. Special directives: "__screen_capture" for full screen capture (all monitors); "__screen_capture:N" to capture physical monitor N by 0-based index; "__window_capture:PID" to capture a specific window by its process ID (images only).',
            'crop_region':
                'Optional, images only. Crop region as "x,y,w,h" (x,y top-left; w,h size in pixels). Not applicable to audio/video (use time_range).',
            'time_range':
                'Optional, audio/video only. Trim to a "start,end" range in seconds (e.g. "5,15"). Mutually exclusive with frame_at/audio_track.',
            'frame_at':
                'Optional, video only. Timestamp in seconds (number) of a single frame to extract as an image. Mutually exclusive with time_range/audio_track.',
            'audio_track':
                'Optional, video only. Set true to extract the video\'s audio track as a 16 kHz mono WAV. Mutually exclusive with time_range/frame_at.'
        }
    },
    'write_file': {
        'description': ('Creates a new file or overwrites an existing one with full content. '
                        'If the file already exists, a backup is automatically created. '
                        'This is auto-approved for new files. Overwriting an existing file '
                        'requires user approval if you do not own it.'),
        'parameters': {
            'path': "Path to the file, absolute or relative to the workspace root (e.g., 'src/main.py').",
            'content': 'The full content to write to the file.',
            'justification': 'Why you need to create or overwrite this file'
        }
    },
    'edit_file': {
        'description': ('Performs a surgical text replacement within an existing file. '
                        'Always use this instead of write_file for modifying parts of a file, '
                        'as it is safer and preserves the rest of the content. '
                        'Requires user approval if you do not own the file. You may issue several edits to the same '
                        'file in one turn — make each edit\'s old_content unique and non-overlapping so every edit is '
                        'independently findable. Always read the file content before attempting an edit.'),
        'parameters': {
            'path':
                "Path to the file, absolute or relative to the workspace root (e.g., 'src/main.py').",
            'old_content':
                'For exact/heuristic modes: The EXACT literal text to replace (include at least 3 lines of context). Not used in delete_and_insert mode — omit it and use `range` to select the lines to delete. When copying from read_file output, strip the "NNN:" line-number prefix (line number + colon) to get the raw content — or call read_file with mode="raw" for verbatim content with no prefix to strip.',
            'new_content':
                'The exact literal text to replace old_content with. For match_mode=\'delete_and_insert\' it is inserted VERBATIM at the range — there is no anchor concept in that mode, so do NOT repeat the preceding/surrounding line inside new_content unless you want a duplicate line (the range, not new_content, decides what is deleted). Inserted lines are written verbatim — the caller is responsible for supplying correct indentation. For exact/heuristic modes, include the anchor line exactly once as part of the replaced text. For delete_and_insert, an empty string means delete-only.',
            'match_mode':
                "Match mode for editing. Options: 'exact' (default, character-for-character match), 'heuristic' (Python-aware structure matching), 'heuristic_agnostic' (whitespace-only normalization), or 'delete_and_insert' (uses the `range` parameter to specify which lines to delete before inserting new_content verbatim — no anchor text is expected in new_content).",
            'range':
                "Required for delete_and_insert match_mode: A line range string specifying which lines to delete before inserting new_content (or use empty string for new_content to delete only). Format: 'start:end' (1-indexed, inclusive) e.g. '5:10' deletes lines 5-10; '5:' deletes from line 5 to end; ':10' deletes from start through line 10. IMPORTANT: A single number like '5' is INSERT-ONLY before that line — no deletion occurs. To delete a single line, use 'N:N' (e.g., '3:3'). Use '0' to append at end of file. ':' (empty start AND end) deletes the ENTIRE file — that is NOT an append; to append at EOF use '0' (or '0:'); a single line number inserts before that line, not at EOF.",
            'occurrence':
                "Optional 1-based index selecting WHICH match to replace when the pattern is found multiple times in exact mode (e.g., occurrence=2 replaces only the 2nd match). Use -1 to replace ALL occurrences in the file. Only used with match_mode='exact'; ignored for other modes. When omitted, a non-unique pattern errors as before.",
            'justification':
                'Why you need to edit this file'
        }
    },
    're_indent': {
        'description': (
            'Re-indents a specific block of code in a file. '
            'It allows shifting, flattening, converting indentation between tabs and spaces, or adjusting base indentation.'
        ),
        'parameters': {
            'path':
                "Path to the file, absolute or relative to the workspace root (e.g., 'src/main.py').",
            'lines':
                "Line range to re-indent, 1-based inclusive (e.g., '1:10', '5:', ':20').",
            'indent':
                "Target indent unit size: number of spaces per indent level (for 'min'/'flat' modes), or tab width in columns (for 'convert' mode). For 'shift' mode: number of indent characters to add/remove per line — positive adds, negative removes; result clamped to no leading whitespace minimum.",
            'indent_type':
                "Indentation character type: 'space' or 'tab'.",
            'mode':
                "Optional: Re-alignment mode. Can be 'min' (default, trims to minimum indentation level then applies target indent while preserving relative hierarchy), 'shift' (adds or removes indent units from each line; positive adds, negative removes), 'flat' (flattens entire block to target indent), or 'convert' (converts between tabs and spaces using visual column alignment where 1 tab = indent spaces)."
        }
    },
    'list_dir': {
        'description': (
            'Lists files and subdirectories within a specified directory path. '
            'Supports recursive traversal, glob-based filtering (single or comma-separated patterns), '
            'file-size and modification-date filters, sorting by name/size/date/type. Use filters for quick file search.'
            ' There is no dedicated glob tool — to match files by NAME pattern use the `include`/`exclude` glob patterns (or the `grep` tool for content).'
        ),
        'parameters': {
            'path':
                "Path to the directory, absolute or relative to the workspace root (e.g., '.', 'src', 'data/images')",
            'recursive':
                'When true, recurse into subdirectories. Default: false.',
            'max_depth':
                'Maximum recursion depth when recursive=true. -1 means unlimited, 0 or negative behaves like non-recursive. Default: -1.',
            'include':
                "Optional glob pattern(s) to include only matching files. Single pattern ('*.py') or comma-separated list ('*.py,*.js,test_*'). Simple globs only; '**' patterns are not supported. Note: a pattern cannot itself contain a comma.",
            'exclude':
                "Optional glob pattern(s) to exclude matching entries. Single or comma-separated (e.g., '__pycache__/*,*.pyc,node_modules/*').",
            'sort_by':
                'Sorting order. Options: "name" (default), "size" (largest first), "date" (newest first), "type" (extension). For size and date, descending order is used.',
            'show_summary':
                'When true, append summary statistics (total files/dirs, total size) at the end. Default: false.',
            'max_entries':
                'Maximum number of entries to display before truncating output. Helps control verbosity in large directories. Default: 500.',
            'min_size':
                "Minimum file size filter. Accepts human-readable sizes: '500B', '1.5KB', '5MB', '2.5GB' or raw bytes as string ('1048576'). Only files at or above this size are shown; directories are unaffected. Default: no limit.",
            'max_size':
                "Maximum file size filter. Same format as min_size (e.g., '10KB', '1.5MB'). Only files at or below this size are shown. Default: no limit.",
            'modified_after':
                "Only show files modified after this time. Accepts: ISO date ('2026-09-01'), ISO datetime ('2026-09-01T14:30:00'), relative expressions ('2 days ago', '1 week ago', '3 hours ago'), compact forms ('2h', '90min', '1d', '2.5w'), or epoch seconds as string ('1725187200'). All non-epoch times use the server's local timezone; comparisons are done on raw epoch seconds. Default: no limit.",
            'modified_before':
                'Only show files modified before this time. Same formats as modified_after (ISO, relative, compact, epoch). Default: no limit.',
            'files_only':
                'When true, show only files (suppress all directory entries). Useful for pure file-finding to reduce noise. Mutually exclusive with dirs_only. Default: false.',
            'dirs_only':
                'When true, show only directories (suppress all file entries). Mutually exclusive with files_only. Default: false.',
            'skip_vcs':
                'When true (default), prune common VCS/build directories from recursive traversal: .git, node_modules, __pycache__, *.egg-info, .venv, venv, dist, build, .tox (mirrors grep\'s ignore_vcs default). Set false to list them.'
        }
    },
    'grep': {
        'description': ('Search for a text pattern in files. Supports Python regex syntax. '
                        'Smart case by default (case-insensitive unless the pattern contains uppercase letters); '
                        'respects .gitignore/.ignore/.rgignore and skips VCS/build dirs by default; '
                        'set ignore_vcs=false to also search gitignored files. '
                        'Each result line is "path:LINE: content", where content is the raw file text — never '
                        'indented or padded. With context>0 the matching line additionally carries a ">>>" marker '
                        'directly before the content. When copying lines into edit_file (exact match), strip the '
                        '"path:LINE: " prefix and any ">>>" marker; never add whitespace that is absent from the '
                        'content, and prefer read_file when transcribing a large block. '
                        'Very long lines (e.g. single-line JSONL log records) are abbreviated with a '
                        '"[… line abbreviated: +N chars]" suffix so they cannot flood the result; use '
                        'count_only=true for counts of those files, or read_logs/read_file with a '
                        'range/offset to inspect one record.'
                        " There is no dedicated glob tool — to match files by NAME pattern (not content), use `list_dir`'s `include`/`exclude` glob patterns; `grep` matches by content."),
        'parameters': {
            'pattern':
                'Text or regex pattern to search for (Python regex syntax)',
            'path':
                'Directory to search in, absolute or relative to the workspace root (default: ".")',
            'include':
                'File glob pattern to include (e.g., "*.py", "*.md"). Default: "*"',
            'exclude':
                'File glob pattern to exclude (e.g., "*_test.py", "docs/*"). Default: ""',
            'ignore_vcs':
                'When True (default), honour .gitignore/.ignore/.rgignore and skip .git/ and other '
                'VCS/build directories. Set False to search everything, including gitignored files.',
            'context':
                'Number of lines to show before/after each match (like -C N). Default: 0',
            'smart_case':
                'When True (default), case-insensitive unless the pattern contains uppercase letters. '
                'Set False for always case-sensitive.',
            'literal':
                'When True, treat the pattern as a literal string (no regex interpretation). Useful for searching paths containing backslashes (e.g., Windows paths) or other regex metacharacters. Default: False.',
            'count_only':
                'When True, return per-file matching-line counts (plus a per-alternative breakdown for top-level "|" patterns) instead of the matched lines. Counts are matching lines (not submatch occurrences); totals are reported before any display cap. context is ignored in count mode. Use for count claims instead of shell counting (wc -l, find /c, grep -c). Default: False.'
        }
    },
    'delete_file': {
        'description': (
            'Delete one or more files/directories. Each entry is moved to a backup folder so it can be restored if needed. '
            'Entries you created in this session are auto-approved; any entry not owned by the current agent requires user approval.'),
        'parameters': {
            'path':
                "Path(s) to delete — a single string or a list of strings, absolute or relative to the workspace root (e.g., 'temp/scratch.py' or ['a.md', 'b.md']). A string is ONE path: do not comma-join several paths (\"a.md,b.md\" is rejected) — pass a list. At least one path is required.",
            'include':
                'Optional glob pattern(s) restricting which entries are deleted. Applied within the '
                'base directory of each path. A path is one target; a directory is expanded and only '
                'matching files (and directories, when a name filter is given) are deleted. '
                "Single pattern or comma-separated ('*.md' or '*.py,*.js'); '**' is not supported.",
            'justification':
                'Why you need to delete these file(s)'
        }
    },
    'copy_file': {
        'description':
            ('Copy a file or directory to a new location. If the destination already exists, '
             'a timestamped backup is created before overwriting. This is auto-approved if the destination is new. '
             'You become the owner of the copied file, allowing you to edit it freely without user approval.'),
        'parameters': {
            'source': "Path to the source file/directory, absolute or relative to the workspace root (e.g., 'src/old.py')",
            'destination': "Path to the destination, absolute or relative to the workspace root (e.g., 'src/new.py')"
        }
    },
    'code_interpreter': {
        'description': (
            'Python code sandbox (Docker-based). The workspace and extra paths are mounted, exact mapping can be found by using system_info tool; workspace relative paths work directly. '
            'Use for quick snippets; for longer code, write .py files via file tools and import them here. '
            'To reach host services, use "host.docker.internal" instead of "localhost". '
            'NOTE: the container clock is UTC — file mtimes and datetime.now() inside the sandbox are UTC, not host-local. '
            'Check system_info for the host timezone offset before comparing timestamps.'),
        'parameters': {
            'code':
                'The Python code to execute.',
            'fix_paths':
                'Auto-translate Windows host paths to Docker container paths. Default: true. Set to false to disable.',
            'fresh':
                'Force a fresh kernel with a new container, discarding all existing state. This will terminate any existing container shared by agents in this session. Default: false. Use when you need a clean environment.',
            'idle_timeout':
                'Seconds of no output before the kernel is killed. Default: 30. Raise for code that runs silently (blocking I/O, big-file parse, subprocess). Silence limit, it is NOT a wall-clock.',
        }
    },
    'shell_cmd': {
        'description': (
            'Execute a shell command on the host system. DO NOT USE shell_cmd if there are other tools that can accomplish the same task; it requires an expensive security/user approval. '
            'Execution mode auto/sync/async/safe — see execution_mode param. '
            'In async mode a tool_id is returned immediately and the final result is delivered automatically when done; manage it with special commands via that tool_id. '
            'Special commands (no justification required): __help (list auto-approved commands), __wait, __status, __kill, __ctrl_c, __heartbeat=N. '
            'WARNING: DO NOT use async shell_cmd with file redirects, pipes or filters because its a pointless waste of turns if you do. '
            'WARNING: Use `safe` mode when running programs or tests that require a lot of free RAM/VRAM (like loading LLMs), check in advance if the system is overloaded. '
            'On Windows hosts the shell is cmd.exe — POSIX tools (grep, awk, sed) and PowerShell cmdlets (Select-String, etc.) are NOT available; use findstr, or a Python snippet / the grep/read_file tools, or invoke powershell -Command "..." to get PowerShell syntax.'
        ),
        'parameters': {
            'command':
                'The exact shell command to execute. In async mode with an existing tool_id, use special commands: __kill (terminate), __wait (waits to next heartbeat + output),  __status (immediate status check), __heartbeat=N (set new heartbeat interval in seconds), __ctrl_c (send interrupt signal). Any other text is sent as stdin input to the running process — this is NOT a shell command and should not be validated as one.',
            'justification':
                'REQUIRED (except the special commands listed in the tool description): why you need to execute this command.',
            'cwd':
                'Optional working directory, absolute or relative to the workspace root.',
            'timeout':
                'Timeout in seconds. With default auto mode, values over 60s run in the background. Default: 30s.',
            'execution_mode':
                '"auto" (default) = background if timeout>60s else blocking; "sync" = always blocking; "async" = always background with heartbeat updates; "safe" = same as sync but automatically frees local model RAM/VRAM around the command — use it for GPU/memory-heavy commands; null ≡ auto.',
            'heartbeat_interval':
                'Seconds between heartbeat output updates (-1 means only notify on completion, 0 or positive = periodic heartbeats). Only effective in async execution. Default: -1.',
            'tool_id':
                'Reference an existing running shell by its tool_id to send input, update settings, or kill it. Returned in the initial response when launching in async mode.'
        }
    },
    'system_info': {
        'description': (
            'Returns a live summary of the host and AgentCascade: OS / time / timezone, '
            'host resources (CPU, RAM, per-GPU VRAM), the AC server version + address, '
            'the LLM endpoint + model, enabled MCP servers, workspace mount paths '
            '(host → Docker), and per-session stats (context usage, turn, budget/cost, cache pool). '
            'Use it when a path works on the host but fails inside a Docker container — '
            'the output shows exactly where each folder is mounted.'),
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
            'Read a JSON/JSONL log file (agent logs, JSON arrays, single objects, or files with mixed/malformed lines). '
            'Large message contents are truncated to prevent context overflow while retaining the beginning and end. '
            'Handles other text files and nested extra fields as well. '
            'Use `filter` to jump straight to the entries you care about (e.g. all "--- CONTEXT COMPRESSED" markers) '
            'instead of paging a huge log. '
            'Set `search` to run an FTS5 full-text index search across session logs and the memory/skill knowledge '
            'corpus instead of reading a single file (when `search` is set, `log_file` is optional).'
        ),
        'parameters': {
            'log_file':
                'Path to the log file, absolute or relative to the workspace root. Works with JSON arrays, single objects, and JSONL files. Optional when `search` is set.',
            'max_chars_per_message':
                'Max characters to keep per string value in messages. Default: 1000.',
            'range':
                'Entry range to read, 1-based inclusive (e.g., "1:10", "5:", ":20"). Negative indices count from the end (-1 = last entry). Omit to default to the last 20 entries — or, when `filter` is set, to the last 20 MATCHES. Entry index is NOT the physical file line; the output shows both when they differ.',
            'mode':
                'Display mode. "trim_tools" (default) truncates only tool OUTPUTS, leaving assistant tool-call arguments intact; "trim_all" truncates all string values; "none" no truncation.',
            'format':
                'Output format. "simple" (default) = human-readable summary with timestamps, roles, tool info; "raw" = original JSON lines for precise parsing (each prefixed with its file line `L<n>:` or entry index `E<n>:`).',
            'filter':
                'Keep only entries containing this text, matched over the WHOLE entry (role, content, tool-call args, reasoning) before truncation. Literal, case-insensitive substring by default; if the text contains regex metacharacters (| ( ) [ ] ^ $ * \\) it is auto-run as a case-insensitive regex (an invalid pattern falls back to literal). While active, `range` counts MATCHES and the header reports `first-last/total`. Omit for no filtering. Example: filter="CONTEXT COMPRESSED|role.*tool".',
            'search':
                'FTS5 full-text query that switches the tool to index-search mode (logs + memory/skill knowledge) instead of reading one file; when set, `log_file` is ignored. Runs an incremental index update first (only when the feature is enabled). Supports quoted phrases and boolean AND/OR/NOT. Invalid syntax returns a parse error, not a crash.',
            'source':
                'Search-mode selector: "log" (session logs only), "memory" (vault notes only), "skill" (SKILL.md only), or omit to search logs plus all knowledge.',
            'instance':
                'Search-mode filter: restrict log hits to this instance name. Ignored for knowledge-only sources.',
            'role':
                'Search-mode filter: restrict log hits to a message role, e.g. "user"/"assistant"/"tool". Ignored for knowledge-only sources.',
            'limit':
                'Search mode: maximum number of hits returned (clamped to [1, 200]; default 20).'
        }
    },
    'image_gen': {
        'description': ('⚠ DEPRECATED — use media_gen instead, which supports image/video/music/TTS with an '
                        'explicit backend selector (run media_gen with prompt=__help to list options). '
                        'This tool still works and is kept for backward compatibility. '
                        'Generate an image from a text prompt (via ComfyUI or the local '
                        'stable-diffusion.cpp backend), or render SVG code to an image.'),
        'parameters': {
            'prompt': 'Text prompt for image generation, or SVG code to render to an image.',
            'negative_prompt': 'Negative prompt to exclude elements (image backends).',
            'workflow': 'Full path to a ComfyUI workflow JSON file. Omit to use the default from settings.',
            'width': 'Output width in pixels (overrides workflow default).',
            'height': 'Output height in pixels (overrides workflow default).',
            'seed': 'Random seed for reproducibility (random if omitted).',
            'input_image': 'Optional local image file path to use as reference or for editing in ComfyUI workflows (single LoadImage node). Not used for SVG rendering.',
            'sdcpp_config': 'sdcpp model config filename stem (e.g. "z_image_turbo"); a full .json path is also accepted. Omit to use the default from settings. (sdcpp backend only).',
            'guidance': 'Guidance scale. sdcpp: overrides the config-file value (fallback 7.0). ComfyUI: optionally overrides cfg on KSampler nodes (no-op if none). Omit to use the default.',
            'steps': 'Diffusion steps. sdcpp: overrides the config-file value (fallback 20). ComfyUI: optionally overrides steps on KSampler nodes (no-op if none). Lower = faster.'
        }
    },
    'media_gen': {
        'description': (
            'Generate image / video / audio via an explicit backend. '
            'backend is REQUIRED. '
            'Handles VRAM management automatically. '
            "Pass prompt='__help' (no other args) to list every backend, its configs, and exact params. "
            'Pass prompts=[...] and/or variations=N to generate several outputs in one call '
            '(seeds increment from overrides.seed, or from a random base); every output is '
            'labelled with its prompt+seed. '
            'media_type is NOT a parameter — it is derived from the backend/workflow.'
        ),
        'parameters': {
            'prompt': 'Text prompt for generation (or the text to speak for TTS). Use instead of prompts, not both.',
            'prompts': 'Array of prompts, each rendered once (cross-product with variations; N x K outputs total). Use instead of prompt (passing both is an error). Runs serially, one backend invocation at a time, under a single VRAM swap; capped by MEDIA_GEN_MAX_BATCH.',
            'variations': 'K takes per prompt with incremental seeds: one contiguous run across all outputs, starting at overrides.seed (or one random base when absent). Must be >= 1. On seedless backends (e.g. kobold_tts) you still get K takes, labelled take=k/K instead of a seed.',
            'backend': 'REQUIRED for generation. Backend id: see __help (backend names are listed there). No AUTO — you must name the backend. Omit only for the __help command.',
            'config': "Config name (filename stem) or full .json path; everything else is derived from it. Omit to use the backend's configured default. See __help for the exact config stems each backend accepts.",
            'negative_prompt': 'Negative prompt to exclude elements (image backends).',
            'reference_file': 'Reference/edit image for image-edit & i2v video first-frame; reference audio for TTS voice-cloning (optional for Chatterbox — defaults to the configured default_voice). NOT supported by the sdcpp backend (image-only, no LoadImage) — use comfyui for edits.',
            'media_size': 'Generalized size. Backend picks the fields it uses: image→width/height; video→width/height/duration/fps; audio→duration.',
            'overrides': 'Scalar overrides merged over the loaded config (e.g. seed, steps, guidance). For MUSIC (YuE2 audio) pass overrides.style and overrides.lyrics — the prompt alone only sets style; lyrics is dropped if omitted.',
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
        'description': ('Get content of one webpage. Image URLs found in the page are included inline as '
                        'markdown ![alt](url) entries in reading order, so they can be viewed with view_image.'),
        'parameters': {
            'url':
                'The webpage url.',
            'extract_images': ('Whether to include image URLs found in the page as inline markdown '
                               '![alt](url) entries (default: true). Set false to get text only.')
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
                    'The class of agent to call (e.g. "coder", "researcher"). Required only when starting a NEW instance; when instance_name already exists its own class is used, so you may omit this (if given, it must match the existing instance).'
            },
            'instance_name': {
                'type':
                    'string',
                'description':
                    'A unique name for this agent instance. If this name exists, the existing session is continued regardless of agent_class.'
            },
            'task': {
                'type': 'string',
                'description': 'The task or question to delegate'
            },
            'context': {
                'type':
                    'string',
                'description':
                    'Optional background context for the agent instance, useful for the auto skill allocator to match relevant skills.'
            },
            'log_file': {
                'type':
                    'string',
                'description':
                    'Path to a JSONL log file to restore the agent session from before starting. Only use for resuming old sessions. If provided and the instance_name does not already exist in the pool, the session will be loaded from this log file.'
            },
            'max_turns': {
                'type':
                    'integer',
                'minimum':
                    1,
                'description':
                    'Optional turn limit for sub-agent execution. If omitted, defaults to caller\'s limit. Useful for short tasks requiring strict budget control. The sub-agent will be informed of its turn budget via context.'
            },
            'token_budget': {
                'type':
                    'integer',
                'minimum':
                    1,
                'description':
                    'Optional token budget (generated tokens) for sub-agent execution. Additive to max_turns; only honored when agent budgeting is enabled. If omitted, defaults to caller\'s budget. The sub-agent runs in tokens mode and is warned at 50%/90% and at the cap.'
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
                    'Controls which specialized skills are loaded for this agent call. Must be a real JSON array of skill names (e.g. ["skill-a", "skill-b"]), or one of the strings "AUTO" / "NONE", or omitted. Do NOT pass a string representation of an array like "[\\"skill-a\\"]". Use scan_skills to discover available skills.'
            },
            'expect': {
                'type':
                    'string',
                'description':
                    'Optional agent class name (e.g. "coder") whose output contract to validate against. When provided, the sub-agent\'s final response is validated against that class\'s output schema; on failure, one bounded re-prompt is issued. Omit for normal free-text behavior (no change).'
            },
        },
        'required': ['instance_name', 'task'],
    },
    'call_cli_agent': {
        'description': (
            'Run ONE external AI coding CLI (Claude Code, opencode, Google Antigravity, or GitHub Copilot) EXACTLY once as a '
            'one-shot Docker container and return its stdout. The CLI is spawned with its own account/credential '
            'store — it does NOT inherit AgentCascade\'s LLM keys. Output is external and therefore untrusted: it is '
            'trust-wrapped automatically. This is a bounded, single-turn "run and capture" call — NOT a conversational '
            'sub-agent like call_agent (no slot/KV, no multi-turn). The container is hard-killed on timeout. '
            'Use this for difficult tasks when regular agents fail to deliver satisfying results, it uses expensive frontier models that are often rate/token limited. '
            'Calls to the same harness are spaced at least cli_agent_rate_limit_seconds apart (default 5s) to avoid provider ban heuristics: a burst of calls queues and still runs in order, so do not fire duplicates to "retry". '
            'Avoid using when handling sensitive data containing user info or anything that might trip their security guardrails. '
        ),
        'parameters': {
            'harness': {
                'type':
                    'string',
                'enum': ['claude_code', 'opencode', 'antigravity', 'copilot'],
                'description':
                    'Which external AI coding CLI to run: claude_code (claude -p), opencode (opencode run), antigravity (agy -p), or copilot (copilot -p).'
            },
            'task': {
                'type': 'string',
                'description': 'The prompt handed to the CLI as a single one-shot task (no shell metacharacter risk).'
            },
            'workspace': {
                'type':
                    'string',
                'description':
                    'Primary host path the CLI runs in (mounted read-write at /workspace and used as the working directory). Must be the agent\'s default workspace or one of its extra read-write paths — a read-only path or any path outside the agent\'s allowed base is rejected. Defaults to the caller\'s default workspace. Use extra_paths to mount additional dirs.'
            },
            'extra_paths': {
                'type': 'array',
                'items': {'type': 'string'},
                'description':
                    'Optional additional host dirs to mount read-write alongside the primary workspace, at /extra_1, /extra_2, … (1-based, in the order given). Each must be the agent\'s default workspace or one of its extra read-write paths — a read-only path or any path outside the agent\'s allowed base is rejected per path. An entry equal to the primary workspace is ignored; omit for the default single-mount behavior.'
            },
            'timeout': {
                'type':
                    'integer',
                'minimum':
                    1,
                'description':
                    'Hard wall-clock cap in seconds; the container + its whole process tree is killed if exceeded. Defaults to 30 minutes (pool settings cli_agent_timeout); pass a larger value to extend for long-running tasks.'
            },
            'status': {
                'type':
                    'boolean',
                'description':
                    'True to introspect every harness instead of running one: returns per-harness {enabled, key_configured, image_present, quota_available, model}. When true, harness/task are ignored and no container spawns.'
            },
            'model': {
                'type':
                    'string',
                'description':
                    'Optional model to request from the CLI. Falls back to the pool\'s per-harness cli_agent_models default; if neither is set the CLI uses its own default. Harnesses without a documented model flag ignore it.'
            },
            'execution_mode': {
                'type':
                    'string',
                'enum': ['sync', 'async'],
                'default':
                    'async',
                'description':
                    '"async" (default) launches the container in the background and returns immediately with a Tool ID; the completion is delivered later, and you can check it with call_cli_agent(tool_id=N, execution_mode="async", task="__status") or kill it with task="__kill". "sync" blocks and returns the CLI output inline (pass it to run in the foreground). Async runs notify on completion only (no heartbeats).'
            },
            'tool_id': {
                'type':
                    'integer',
                'description':
                    'With execution_mode="async": the Tool ID of a previously-launched background run. Pass task="__status" to get its status/output or task="__kill" to terminate it. Omit to launch a new run.'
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
        'description': ("End a sub-agent instance's current task and clear its conversation context. "
                        "Use when you're done with a sub-agent and don't need its context anymore."),
        'parameters': {
            'instance_name': {
                'type': 'string',
                'description': 'Name of the sub-agent instance to dismiss (optional if all_idle is true)'
            },
            'all_idle': {
                'type': 'boolean',
                'description': 'If true, dismiss all sub-agents that are currently IDLE. Default: false.'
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
        'description': ('Send an async message to another running agent or the user. '
                        'Delivered on the recipient\'s next turn without interrupting either party. '
                        'Fails if the destination is not actively running. '
                        'When destination is \'user\' and the message contains image/audio file paths '
                        '(absolute local paths, or ![image](path) / ![audio](path)), the Telegram bridge '
                        'delivers them as media attachments; the browser/WS path shows them as plain text links.'),
        'parameters': {
            'destination':
                ("Target of the message. 'user' means the HUMAN end-user (the person running Agent Cascade) — "
                 'use it ONLY to reach the human, NEVER to reach the orchestrator/supervisor. To message your '
                 'SUPERVISOR (the parent/orchestrator agent that delegated this task to you; its name appears in '
                 "the \"Context: This is a message from {caller}.\" prefix of your task), pass that agent's exact instance "
                 "name. To message a peer/sibling agent, pass its exact instance name (e.g., 'worker1')."),
            'message': 'The message content to send.',
            'payload': 'Optional structured payload (JSON object) to attach alongside the text message. '
                       'The receiving agent sees both the text and the payload. Omit for text-only delivery.'
        }
    },
    'compress_context': {
        'description': (
            'Summarize the oldest part of the conversation history to free up context space. '
            'A fraction of history is replaced by a concise summary. Only use before starting a new task if context is tight.'),
        'parameters': {
            'fraction':
                'The fraction of history to summarize (e.g. 0.5 for 50%). Max 1.0.',
            'mode':
                "Compression mode: 'auto' (default) or 'manual'.",
            'summary_text':
                'Your own summary of the conversation history portion that will be trimmed out. Required when mode=manual.',
            'force':
                'Bypass validation guards (e.g., minimum message count). Used for critical threshold compression.'
        }
    },
    'calculate': {
        'description': ('Evaluates a mathematical expression and returns the result. '
                        'Supports basic arithmetic (+, -, *, /, ^), trigonometry (sin, cos, tan), '
                        'logarithms (log, ln), constants like pi and e, random number generation '
                        '(random(), randint(a, b), uniform(a, b)), numeric builtins '
                        '(abs, round, min, max, pow, int, float, bool, len, sum, divmod, trunc, floor, ceil), '
                        'and list/sequence expressions.'
                        ' Accepts a single expression only — not a `;`-separated or newline-separated statement block; '
                        'for multi-step derivations inline the sub-expressions or wrap them in a lambda, '
                        'e.g. (lambda D: [D, D * 2])(521.0).'),
        'parameters': {
            'expression': 'The mathematical expression to evaluate (e.g., "sin(pi/2) + randint(1, 10)").'
        }
    },
    'tool_search': {
        'description': ('Search the deferred MCP (dynamic) tools by name/description and unlock the best '
                        'matches so they become callable on your NEXT call. Use this when a capability you '
                        'need is not currently in your tool list — MCP tools are deferred until discovered. '
                        'Returns the unlocked tool names. Pass an empty query to list all available MCP tools '
                        '(grouped by server) without unlocking any.'),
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
            },
            'required': ['query'],
        },
    },
    'code_map': {
        'description':
            ('Quickly map a code file to see its structure (classes, functions, methods) and their line numbers. '
             'Use this for an overview of large files before performing targeted reads.'),
        'parameters': {
            'path': 'Path to the file to map, absolute or relative to the workspace root.',
            'force_as': 'Optional. Force parsing as a specific language (e.g., "python", "javascript", "cpp", "java").'
        }
    },
    'forget_last': {
        'description':
            ('Retroactively truncate the output of the last N tool call responses in the active conversation history. '
             'Each truncated response is shortened to a configured maximum length, with a marker indicating truncation. '
             'Responses already short enough are skipped. An optional justification appends a reason to the truncation marker. '
             'This frees up context space without losing the fact that the tool was called. '
             'Affects both the in-memory pool and the log file.'),
        'parameters': {
            'count':
                'Number of recent tool call responses to truncate. Counts backwards from the most recent function result, skipping non-function messages. Default: 1.',
            'justification':
                'Optional reason for truncation. Appended to the truncation marker for context awareness.',
        }
    },
    'syntax_check': {
        'description': ('Check a file for syntax errors without executing it. '
                        'Auto-detects the language from the file extension and applies the '
                        'appropriate syntax checker. Works with Python, JavaScript, TypeScript, '
                        'JSON, YAML, TOML, XML, HTML, CSS, C, C++, C#, Java, Go, Rust, and more. '
                        'Returns "Valid (<language>)" or a detailed error message. '
                        'C/C++ results are heuristic/advisory when no C++ compiler is available on the host.'),
        'parameters': {
            'path': 'Path to the file to check, absolute or relative to the workspace root.',
            'force_as': 'Optional. Override extension-based language detection with a known '
                        'language name, e.g. "typescript" to check a .js file as TypeScript, or '
                        '"python" for a file with no/unrecognized extension. The forced language '
                        'always wins over the extension. If omitted, the language is auto-detected '
                        'from the extension. An invalid value returns an error listing all '
                        'supported languages.'
        }
    },
    'scan_skills': {
        'description': ('Scan registered skills and return matching skills with relevance scores. '
                        'Use this to discover which skills are available before calling call_agent with load_skill. '
                        'Returns skill names, descriptions, match scores, and quality ratings for the given query. '
                        'Pass a skill name via `preview` (or as a single-word query) to get its full raw text.'),
        'parameters': {
            'query':
                'Search query or task description to match against available skills. Leave empty to list all registered skills.',
            'active':
                'If true, restrict the no-query listing to ACTIVE skills only (exclude disabled/inactive ones). Default: false — the default listing includes disabled/inactive skills, each marked with an " (inactive)" suffix.',
            'preview':
                'Skill name to preview. When provided, returns the full raw text of that skill\'s SKILL.md file in a code block — useful for anchoring when updating an existing skill. Overrides query/listing behavior.'
        }
    },
    'propose_skill': {
        'description': ('Propose a new reusable skill for future tasks, or rate an existing one. '
                        '`name` is always required. To CREATE/UPDATE: provide `name` plus the full '
                        'SKILL.md content (YAML frontmatter + body); if the name already exists this is '
                        'an update (patch version auto-incremented). To RATE ONLY (no content change): '
                        'provide just `name` and `rating` — no skill_content needed and no approval is '
                        'requested, because rating is not a content modification.'),
        'parameters': {
            'name':
                'REQUIRED. The skill name (snake_case). For new skills it becomes the registered name; for existing names with content it targets an update; with `rating` and no content it records a rating for that skill.',
            'skill_content':
                'Full SKILL.md content including YAML frontmatter (name, description, triggers) and markdown body. Required for creating/updating a skill; omit for rating-only.',
            'justification':
                'Why this skill is needed. Required for creating/updating a skill; optional for rating-only.',
            'rating': {
                'type': 'number',
                'minimum': 0,
                'maximum': 10,
                'description': 'Optional quality rating (0-10) for an existing skill. Use with `name` for rating-only mode, or alongside `skill_content` to record a rating after registration/update.'
            },
        }
    },
    'load_skill': {
        'description': ('Load registered skill instructions into your current context at runtime. '
                        'Use this when you need specialized expertise for your task. '
                        'Takes one or more skill names and injects their full instructions as guidelines. '
                        'Loading a skill that is currently disabled re-activates it; the re-enable is '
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
    return hashlib.sha256('\n'.join(sorted(parts)).encode('utf-8')).hexdigest()[:16]


PROMPT_HASH: str = _compute_prompt_hash()
