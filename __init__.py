"""Neuralwatt Quota — Hermes agent half.

The feature is the desktop status-bar chip plus its dashboard API
(``dashboard/plugin_api.py``, mounted at ``/api/plugins/neuralwatt-quota/``).
Nothing needs registering in the agent process, so ``register`` is a deliberate
no-op: it exists because a ``plugin.yaml`` with no ``__init__.py``,
``desktop/plugin.js`` or ``plugin.json`` beside it fails ``hermes plugins
validate`` ("nothing to load").

The quota data itself comes from the provider profile in
``$HERMES_HOME/plugins/model-providers/neuralwatt/`` — install both: this
package renders the number, that one fetches it (and is what makes ``/usage``
work).
"""

from __future__ import annotations

from typing import Any


def register(ctx: Any) -> None:  # noqa: ARG001 - the plugin API's fixed signature
    """No agent-side registrations: the chip is desktop-side, the fetch is the provider profile's."""
    return None
