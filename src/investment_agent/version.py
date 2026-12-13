"""Application version — single source of truth for dashboard and API."""

from __future__ import annotations

__version__ = "0.9.28"
__release_name__ = "tier-lot position size"
__release_tag__ = "v0.9.28-tier-lot-size"


def version_info() -> dict[str, str]:
    return {
        "version": __version__,
        "release": __release_name__,
        "tag": __release_tag__,
        "label": f"v{__version__} · {__release_name__}",
    }
