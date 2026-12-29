"""Repo-root tooling package (diagnostic / maintenance utilities).

This is the top-level ``tools`` package, distinct from ``agent_cascade.tools``
(the runtime tool implementations).  It holds runnable one-off utilities that
are invoked as ``python -m tools.<module>`` rather than imported by the server,
so this ``__init__`` stays empty of side effects to keep package import cheap.
"""
