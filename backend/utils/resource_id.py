"""What an Android resource id (package:id/name) says about the app on the screen."""

from typing import Optional

# Ids that Android itself provides, such as android:id/title in lists and dialogs.
# Every app can have them, so they don't tell which one it is.
_SHARED = ("android",)


def app_package(resource_id: Optional[str]) -> Optional[str]:
    """Package of the app an element belongs to, or None if the id doesn't tell."""
    package, separator, _ = (resource_id or "").partition(":id/")
    if not separator or package in _SHARED:
        return None
    return package or None
