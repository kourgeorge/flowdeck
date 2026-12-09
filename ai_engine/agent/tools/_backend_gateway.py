"""Reach the data gateway the backend sets up at startup (init_data_gateway in backend/main.py).

The chat tools run inside the backend process (ChatService, the brief), so the gateway is
how the backend hands them its report, profile and event services. This is the one place
in ai_engine allowed to import backend's `data_layer`
(backend/tests/test_ai_engine_no_backend_imports.py); callers catch ImportError and
RuntimeError and fall back to the public HTTP API or report an error.
"""

from __future__ import annotations

import os
import sys
from typing import Any

_BACKEND_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "backend")
)


def ensure_backend_importable() -> None:
    """Put backend/ on sys.path once so `data_layer` can be imported.

    The path is cleaned with abspath before the membership check: user_context used to
    check the raw ".../tools/../../../backend" string but insert the cleaned one, so the
    check never matched and every call added another sys.path entry (T-210).
    """
    if _BACKEND_DIR not in sys.path:
        sys.path.insert(0, _BACKEND_DIR)


def backend_gateway() -> Any:
    """Return the backend's data gateway; raises ImportError or RuntimeError without it."""
    ensure_backend_importable()
    from data_layer import get_data_gateway  # type: ignore[import]

    return get_data_gateway()
