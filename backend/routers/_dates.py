"""Shared date check for route inputs.

The helper lives in utils.dates so services (report_service) can use it without
importing from routers; it is re-exported here so existing route imports keep working.
"""

from utils.dates import is_strict_iso_date

__all__ = ["is_strict_iso_date"]
