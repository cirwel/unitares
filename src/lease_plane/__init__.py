"""Back-compat aliases — the canonical home of this package is
``unitares_sdk.lease_plane`` (moved so the SDK is standalone: the public
agent contract must not import ``src.*``, and the substrate-emission path
in ``unitares_sdk._substrate`` depends on this client).

These are *aliases*, not re-exports: ``sys.modules`` entries for every
``src.lease_plane[.submodule]`` name point at the SAME module objects as
the canonical names (with the server-local ``queries`` helper module
attached onto the aliased package so both ``from src.lease_plane.queries
import ...`` and ``import src.lease_plane.queries; src.lease_plane.queries``
hit that identical module object). Imports and ``patch()`` targets using
either spelling therefore hit identical module dicts — existing server code
and tests keep working unchanged, including attribute monkeypatching (e.g.
``src.lease_plane.PROTOCOL_VERSION``, ``src.lease_plane.client`` transport
internals).

New code should import from ``unitares_sdk.lease_plane`` directly.

The server's own package does not carry the SDK. There the client names are
absent, and the server-local ``queries`` and ``file_claims`` still work.
"""

import sys

# Load the server-local helpers before self-replacement swaps
# ``sys.modules[__name__]`` to ``unitares_sdk.lease_plane`` (whose ``__path__``
# does not include ``src/lease_plane``). They are attached onto ``_canonical`` as
# well so attribute access (``import src.lease_plane.queries;
# src.lease_plane.queries``) resolves to the same module object as
# ``from src.lease_plane.queries import ...``.
from . import file_claims as _file_claims, queries as _queries

try:
    import unitares_sdk.lease_plane as _canonical
    from unitares_sdk.lease_plane import advisory, canonicalize, client, models
except ModuleNotFoundError as _missing:
    if _missing.name != "unitares_sdk":
        raise
else:
    setattr(_canonical, "queries", _queries)
    setattr(_canonical, "file_claims", _file_claims)

    for _name, _mod in (
        ("client", client),
        ("models", models),
        ("advisory", advisory),
        ("canonicalize", canonicalize),
        ("queries", _queries),
        ("file_claims", _file_claims),
    ):
        sys.modules[f"{__name__}.{_name}"] = _mod

    # Self-replacement: ``src.lease_plane`` *is* the canonical package object.
    sys.modules[__name__] = _canonical
