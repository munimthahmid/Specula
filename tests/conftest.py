"""Settings shared by every test."""

from __future__ import annotations

import os
import sys

import pytest


@pytest.fixture(autouse=True)
def specular_settings_come_from_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """``SPECULAR_*`` variables of the developer's shell or of an outer Specular run do not reach the tests."""
    for name in [name for name in os.environ if name.startswith("SPECULAR_")]:
        monkeypatch.delenv(name)


# A test of behavior that exists on one platform only carries one of these marks with a reason,
# for example linux_only("signals through a pidfd"), and is skipped elsewhere.
PLATFORM_MARKS = {"linux_only": ("linux", "Linux-only"), "macos_only": ("darwin", "macOS-only")}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip a test marked ``linux_only`` or ``macos_only`` on the other platforms."""
    for item in items:
        for name, (platform, label) in PLATFORM_MARKS.items():
            marker = item.get_closest_marker(name)
            if marker is None:
                continue
            if len(marker.args) != 1 or not isinstance(marker.args[0], str) or not marker.args[0]:
                raise pytest.UsageError(f'{item.nodeid}: {name} needs one reason: {name}("<what the test needs>")')
            item.add_marker(pytest.mark.skipif(sys.platform != platform, reason=f"{label}: {marker.args[0]}"))
