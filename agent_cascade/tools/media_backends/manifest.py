"""Presentation + agent-help metadata for the ``media_gen`` backend registry.

LEAF module: imports only the standard library, never anything from
``agent_cascade`` — so ``base.py`` may reference these types and the backend
classes may declare a ``manifest`` without any import cycle.

Single source of truth: identity fields (``id``, ``media_types``) live on the
backend CLASS and are copied by :func:`build_manifest`; the manifest adds only
presentation fields (UI labels/fields), agent-help metadata (``__help``
sections), and behaviour defaults (VRAM dance). The registry
(``media_backends/__init__``) composes
``BACKEND_MANIFEST`` after the registry-population loop; consumers (the tool's
schema enum, the REST validation set, the UI's tabs/fields, ``__help``) read
the composed dict — adding a backend = adding a class + its ``manifest``.
"""

from dataclasses import dataclass, field, asdict


@dataclass(frozen=True)
class FieldSpec:
    """One config field inside a backend block, as the UI renders it."""
    key: str                    # config key written inside the backend block
    label: str                  # UI label text
    kind: str                   # 'text' | 'path' | 'url' | 'number' | 'checkbox'
    required: bool = False
    placeholder: str = ''
    help: str = ''              # tooltip text (falls back to label)
    min: int | None = None
    max: int | None = None
    step: int | None = None
    default: bool | None = None
        # Checkbox-only: the effective OFF/ON default when the config key is
        # absent. None means "legacy true" (release_model_around_call and any
        # checkbox added before this field). The UI hydrate uses
        # ``spec.default ?? true`` so default-OFF toggles render OFF and persist.


@dataclass(frozen=True)
class BackendManifest:
    """Presentation + agent-help metadata a backend class attaches to itself."""
    label: str                          # human name for tabs / __help headings
    note: str                           # one-line capability warning
    connection_fields: tuple = ()       # rendered by default
    advanced_fields: tuple = ()         # rendered inline after connection fields
    availability: str = 'none'          # 'config_dir' | 'workflow_dir' | 'media_types' | 'none'
    output_kind: str = ''               # '' (binary media) | 'text' (inline text output, e.g. ASR).
                                        # A 'text' backend produces NO media type: it declares an empty
                                        # media_types, is exempt from the non-empty-media_types manifest
                                        # test, and media_gen.call() branches on this to skip save_media_to_media
                                        # and return the transcript inline. Orthogonal to MEDIA_TYPES (which stays
                                        # exactly image/video/audio — see base.py).
    prompt_optional_with_reference_file: bool = False
                                        # When True, media_gen.call() does NOT hard-require a non-empty
                                        # prompt for this backend: the required input may instead come from
                                        # reference_file (e.g. svg2png reading a .svg file). The backend's
                                        # preflight() is then solely responsible for rejecting a request that
                                        # supplies neither. Opt-in; default False keeps every other backend's
                                        # prompt requirement intact.
    agent_args: tuple = ()              # tool args this backend honours, for __help
    overrides_keys: tuple = ()          # voice/config keys passable via overrides={...}
    release_model_supported: bool = True
    defaults: dict = field(default_factory=dict)  # UI defaults; never written unless changed
    teardown_headroom: int = 0          # extra seconds on the holder-DMS bound for
                                        # post-generation teardown (kobold: process-tree wait)
    usage_hints: tuple = ()             # (media_type, usage-tail) pairs for __help; the
                                        # tail is everything after "backend=…, config=…"
    music_notes: tuple = ()             # extra note lines shown when this backend claims audio


def build_manifest(backend) -> dict:
    """Merge the backend CLASS identity with its presentation manifest.

    Identity/capability fields (``id``, ``media_types``) come from the class
    (single source), never re-declared in the manifest. Raises on a backend
    without a ``manifest`` (the T11 consistency guard: a registered backend
    must document itself).
    """
    m = backend.manifest
    return {
        'id': backend.id,
        'media_types': list(backend.media_types),
        'release_model_supported': m.release_model_supported,
        'label': m.label,
        'note': m.note,
        'connection_fields': [asdict(f) for f in m.connection_fields],
        'advanced_fields': [asdict(f) for f in m.advanced_fields],
        'availability': m.availability,
        'output_kind': m.output_kind,
        'prompt_optional_with_reference_file': m.prompt_optional_with_reference_file,
        'agent_args': list(m.agent_args),
        'overrides_keys': list(m.overrides_keys),
        'defaults': dict(m.defaults),
        'teardown_headroom': m.teardown_headroom,
        'usage_hints': dict(m.usage_hints),
        'music_notes': list(m.music_notes),
    }
