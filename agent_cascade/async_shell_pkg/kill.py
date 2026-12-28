"""Shared best-effort kill helper for in-flight background tool runners.

Provides a single source of truth for the per-tracker ``kill_all`` calls
that both the WS terminate-tools handler and the snapshot/stack-swap park
path need. Each tracker is wrapped in try/except so one tracker's absence
or failure never aborts the other (and never propagates to the caller).
"""

from agent_cascade.log import _AppLoggerProxy

logger = _AppLoggerProxy()


def _kill_tracker(pool, tracker_attr, success_label, failure_label, instance_name) -> int:
    tracker = getattr(pool, tracker_attr, None)
    if tracker is None or not hasattr(tracker, 'kill_all'):
        return 0
    try:
        count = tracker.kill_all(instance_name)
        if count:
            logger.debug(
                f'[kill_instance_tools] killed %d {success_label} for %s',
                count, instance_name,
            )
        return count
    except Exception as e:  # noqa: BLE001 — tracker teardown is non-critical
        logger.debug(
            f'[kill_instance_tools] {failure_label} kill_all failed for %s: %s',
            instance_name, e,
        )
        return 0


def kill_instance_tools(pool, instance_name: str) -> tuple[int, int]:
    """Kill an instance's in-flight background tool runners (best-effort).

    Calls ``kill_all`` on both the async-shell tracker and the CLI-agent
    tracker, wrapping each in try/except so one tracker's absence or
    failure never aborts the other.

    Returns:
        (shell_count, cli_count) — the number of tasks killed in each tracker.
    """
    shell_count = _kill_tracker(
        pool, '_async_shell_tracker', 'async shell task(s)', 'async shell', instance_name,
    )
    cli_count = _kill_tracker(
        pool, '_cli_agent_tracker', 'call_cli_agent run(s)', 'call_cli_agent', instance_name,
    )
    return shell_count, cli_count
