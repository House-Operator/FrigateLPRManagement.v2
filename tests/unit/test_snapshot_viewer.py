"""History page snapshot popup: opens on demand, shows the right image, closes again.

Escape/backdrop dismissal is Quasar's default for a non-persistent dialog, so the contract tested
here is "do not opt out of it"; the browser behaviour itself is not simulated.
"""

from __future__ import annotations

from datetime import UTC, datetime

from nicegui import ui
from nicegui.testing import user_simulation

from app.domain.models.recognition import PlateRecognition
from app.interfaces.ui.pages import SnapshotViewer

_REC = PlateRecognition(
    id=42,
    plate_id=None,
    plate_number="ABC123",
    vehicle_name=None,
    camera="driveway",
    event_id="evt-1",
    recognized_at=datetime(2026, 12, 11, 8, 30, 5, tzinfo=UTC),
    garage_action=None,
    garage_action_status=None,
    snapshot_id=7,
    created_at=datetime(2026, 12, 11, 8, 30, 5, tzinfo=UTC),
)


async def test_popup_shows_snapshot_and_closes() -> None:
    captured: dict[str, SnapshotViewer] = {}

    def root() -> None:
        viewer = SnapshotViewer()
        captured["viewer"] = viewer
        ui.button("enlarge", on_click=lambda: viewer.show(_REC))

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_not_see("ABC123 · driveway")

        user.find("enlarge").click()
        await user.should_see("ABC123 · driveway · 2026-12-11 08:30:05")
        viewer = captured["viewer"]
        assert viewer.dialog.value is True
        assert viewer.image.source == "/api/v1/recognitions/42/snapshot"

        viewer.dialog.close()
        assert viewer.dialog.value is False


async def test_popup_is_dismissable_with_escape_and_backdrop() -> None:
    captured: dict[str, SnapshotViewer] = {}

    def root() -> None:
        captured["viewer"] = SnapshotViewer()

    async with user_simulation(root) as user:
        await user.open("/")
        props = captured["viewer"].dialog.props
        assert "persistent" not in props
        assert "no-esc-dismiss" not in props
        assert "no-backdrop-dismiss" not in props
