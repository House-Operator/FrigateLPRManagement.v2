"""Settings page — MQTT, Frigate, ESPHome config + user management (admin only)."""

from __future__ import annotations

from collections.abc import Callable

from nicegui import ui

from app.container import Container
from app.domain.models.audit import NewAuditLog
from app.domain.models.config import (
    MAX_AUTO_SYNC_INTERVAL_MIN,
    MIN_AUTO_SYNC_INTERVAL_MIN,
    EsphomeConfig,
    FrigateConfig,
    MqttConfig,
)
from app.domain.models.user import User
from app.domain.values.enums import AuditAction, Role, SyncDirection
from app.domain.values.results import DomainError
from app.domain.values.tuning import CameraFilter
from app.interfaces.ui.auth import current_session


def _get_container() -> Container:
    import app.main as _m  # noqa: PLC0415

    return _m.app.state.container  # type: ignore[no-any-return]


async def _admin_guard() -> User | None:
    resolved = await current_session()
    if resolved is None:
        ui.navigate.to("/login")
        return None
    if resolved.user.must_change_password:
        ui.navigate.to("/change-password")
        return None
    if not resolved.user.role.satisfies(Role.ADMIN):  # capped to viewer on password-only sessions
        ui.navigate.to("/")
        return None
    return resolved.user


# ---------------------------------------------------------------------------
# Camera row helper (Frigate config)
# ---------------------------------------------------------------------------


class _CamRow:
    """One editable camera-filter row inside the Frigate config card."""

    def __init__(self, name: str, min_score: float, rows: list[_CamRow]) -> None:
        with ui.row().classes("items-center gap-2 w-full") as self._row:
            self.name_in = (
                ui.input("Camera name", value=name).props("dense").classes("flex-1 max-w-xs")
            )
            self.score_in = (
                ui.number("Min score", value=min_score, min=0.0, max=1.0, step=0.01, format="%.2f")
                .props("dense")
                .classes("w-28")
            )
            ui.button(icon="delete", on_click=lambda: self._delete(rows)).props(
                "flat color=negative size=sm"
            )

    def _delete(self, rows: list[_CamRow]) -> None:
        rows.remove(self)
        self._row.delete()

    def to_filter(self) -> CameraFilter:
        return CameraFilter(
            name=(self.name_in.value or "").strip(),
            min_score=float(self.score_in.value or 0.0),
        )


# ---------------------------------------------------------------------------
# Tab panels
# ---------------------------------------------------------------------------


async def _mqtt_panel(container: Container, actor: User) -> None:
    async with container.uow_factory() as uow:
        cfg = await uow.config.get_mqtt()

    with ui.card().classes("w-full max-w-2xl gap-4"):
        enabled = ui.switch("Enabled", value=cfg.enabled)
        with ui.grid(columns=2).classes("w-full gap-4"):
            host = ui.input("Host", value=cfg.host)
            port = ui.number("Port", value=float(cfg.port), min=1, max=65535, step=1)
        with ui.grid(columns=2).classes("w-full gap-4"):
            username = ui.input("Username", value=cfg.username or "")
            pw_hint = (
                "Password (configured — blank to keep)" if cfg.password_configured else "Password"
            )
            password = ui.input(pw_hint, password=True, password_toggle_button=True)
        client_id = ui.input("Client ID", value=cfg.client_id).classes("w-full")
        tls = ui.switch("TLS", value=cfg.tls_enabled)
        with ui.column().classes("w-full gap-2") as tls_opts:
            tls_ca = ui.textarea("TLS CA Certificate (PEM)", value=cfg.tls_ca_cert or "").classes(
                "w-full font-mono text-xs"
            )
            tls_insecure = ui.switch(
                "Skip certificate verification (insecure)", value=cfg.tls_insecure
            )
        tls_opts.set_visibility(cfg.tls_enabled)
        tls.on_value_change(lambda e: tls_opts.set_visibility(bool(e.value)))

        async def save_mqtt() -> None:
            try:
                new_config = MqttConfig(
                    enabled=bool(enabled.value),
                    host=(host.value or "").strip(),
                    port=int(port.value or 1883),
                    username=(username.value or "").strip() or None,
                    password=password.value or None,
                    client_id=(client_id.value or "").strip() or "frigate-lpr",
                    tls_enabled=bool(tls.value),
                    tls_ca_cert=(tls_ca.value or "").strip() or None,
                    tls_insecure=bool(tls_insecure.value),
                )
                await container.validate_mqtt_config(new_config)
                async with container.uow_factory() as uow:
                    await uow.config.set_mqtt(new_config)
                    await uow.audit.record(
                        NewAuditLog(action=AuditAction.CONFIG_MQTT_UPDATED, actor_id=actor.id)
                    )
                await container.reload_mqtt()
                ui.notify("MQTT config saved", type="positive")
            except DomainError as exc:
                ui.notify(str(exc), type="negative")

        async def test_mqtt_conn() -> None:
            ui.notify("Testing MQTT connection…", type="ongoing", timeout=3000)
            result = await container.test_mqtt_connection(
                MqttConfig(
                    enabled=True,
                    host=(host.value or "").strip(),
                    port=int(port.value or 1883),
                    username=(username.value or "").strip() or None,
                    password=password.value or cfg.password,
                    client_id=(client_id.value or "").strip() or "frigate-lpr",
                    tls_enabled=bool(tls.value),
                    tls_ca_cert=(tls_ca.value or "").strip() or None,
                    tls_insecure=bool(tls_insecure.value),
                )
            )
            ui.notify(result.detail, type="positive" if result.ok else "negative", timeout=8000)

        with ui.row().classes("gap-2"):
            ui.button("Save", on_click=save_mqtt).props("color=primary")
            ui.button("Test connection", on_click=test_mqtt_conn).props("flat color=primary")


async def _frigate_panel(container: Container, actor: User) -> None:
    async with container.uow_factory() as uow:
        cfg = await uow.config.get_frigate()

    with ui.card().classes("w-full max-w-2xl gap-4"):
        topic = ui.input("Recognition Topic", value=cfg.recognition_topic).classes("w-full")
        base_url = ui.input(
            "Frigate Base URL (e.g. http://frigate:5000)", value=cfg.frigate_base_url or ""
        ).classes("w-full")
        global_score = ui.number(
            "Global Min Score",
            value=cfg.global_min_score,
            min=0.0,
            max=1.0,
            step=0.01,
            format="%.2f",
        ).classes("w-40")

        ui.separator()
        ui.label("Per-camera filters").classes("font-semibold")
        ui.label("Leave list empty to accept all cameras.").classes("text-sm text-gray-500")

        cam_col = ui.column().classes("w-full gap-1")
        cam_rows: list[_CamRow] = []

        with cam_col:
            for c in cfg.cameras:
                cam_rows.append(_CamRow(c.name, c.min_score, cam_rows))

        def add_cam() -> None:
            with cam_col:
                cam_rows.append(_CamRow("", 0.0, cam_rows))

        ui.button("Add Camera", on_click=add_cam).props("flat color=primary")

        ui.separator()
        ui.label("Plate sync with Frigate").classes("font-semibold")
        ui.label(
            "Keeps the plates here and Frigate's lpr.known_plates in step. Additive only: "
            "neither side's deletions are copied, and nothing already in Frigate is changed."
        ).classes("text-sm text-gray-500")
        auto_sync = ui.switch("Sync automatically on a schedule", value=cfg.auto_sync_enabled)
        with ui.row().classes("items-center gap-4"):
            direction = ui.select(
                {
                    SyncDirection.BOTH.value: "Both ways",
                    SyncDirection.TO_FRIGATE.value: "App → Frigate only",
                    SyncDirection.FROM_FRIGATE.value: "Frigate → App only",
                },
                value=cfg.auto_sync_direction.value,
                label="Direction",
            ).classes("w-56")
            interval = ui.number(
                "Every (minutes)",
                value=cfg.auto_sync_interval_minutes,
                min=MIN_AUTO_SYNC_INTERVAL_MIN,
                max=MAX_AUTO_SYNC_INTERVAL_MIN,
                step=1,
                format="%.0f",
            ).classes("w-40")
        push_on_change = ui.switch(
            "Push a plate to Frigate shortly after it is added or edited",
            value=cfg.push_on_plate_change,
        )
        restart_after = ui.switch(
            "Restart Frigate whenever plates are added to its config",
            value=cfg.restart_after_change,
        )
        ui.label(
            "A restart briefly interrupts Frigate's detection and recording. Several plates "
            "added close together are pushed (and restarted) once."
        ).classes("text-sm text-gray-500")

        def _interval_minutes() -> int:
            raw = int(interval.value or MIN_AUTO_SYNC_INTERVAL_MIN)
            return max(MIN_AUTO_SYNC_INTERVAL_MIN, min(MAX_AUTO_SYNC_INTERVAL_MIN, raw))

        async def save_frigate() -> None:
            try:
                new_config = FrigateConfig(
                    recognition_topic=(topic.value or "").strip()
                    or "frigate/tracked_object_update",
                    frigate_base_url=(base_url.value or "").strip() or None,
                    cameras=tuple(
                        r.to_filter() for r in cam_rows if (r.name_in.value or "").strip()
                    ),
                    global_min_score=float(global_score.value or 0.0),
                    auto_sync_enabled=bool(auto_sync.value),
                    auto_sync_direction=SyncDirection(direction.value),
                    auto_sync_interval_minutes=_interval_minutes(),
                    push_on_plate_change=bool(push_on_change.value),
                    restart_after_change=bool(restart_after.value),
                )
                ui.notify("Validating Frigate connection…", type="ongoing", timeout=3000)
                await container.validate_frigate_config(new_config)  # fails => not saved
                async with container.uow_factory() as uow:
                    await uow.config.set_frigate(new_config)
                    await uow.audit.record(
                        NewAuditLog(action=AuditAction.CONFIG_FRIGATE_UPDATED, actor_id=actor.id)
                    )
                await container.reload_frigate()
                ui.notify("Frigate config saved", type="positive")
            except DomainError as exc:
                ui.notify(str(exc), type="negative", timeout=10000)

        async def test_frigate_conn() -> None:
            ui.notify("Testing Frigate connection…", type="ongoing", timeout=3000)
            result = await container.test_frigate_connection(
                FrigateConfig(
                    recognition_topic=(topic.value or "").strip()
                    or "frigate/tracked_object_update",
                    frigate_base_url=(base_url.value or "").strip() or None,
                    global_min_score=float(global_score.value or 0.0),
                )
            )
            ui.notify(result.detail, type="positive" if result.ok else "negative", timeout=8000)

        with ui.row().classes("gap-2"):
            ui.button("Save", on_click=save_frigate).props("color=primary")
            ui.button("Test connection", on_click=test_frigate_conn).props("flat color=primary")


async def _esphome_panel(container: Container, actor: User) -> None:
    async with container.uow_factory() as uow:
        cfg = await uow.config.get_esphome()

    with ui.card().classes("w-full max-w-2xl gap-4"):
        with ui.grid(columns=2).classes("w-full gap-4"):
            host = ui.input("Host", value=cfg.host)
            port = ui.number("Port", value=float(cfg.port), min=1, max=65535, step=1)
        api_hint = (
            "API Key (configured — leave blank to clear)"
            if cfg.api_key_configured
            else "API Key (leave blank if none)"
        )
        api_key = ui.input(api_hint, password=True, password_toggle_button=True).classes("w-full")
        with ui.grid(columns=2).classes("w-full gap-4"):
            device_name = ui.input("Device Name", value=cfg.device_name)
            cover_key = ui.number(
                "Cover Entity Key",
                value=float(cfg.cover_entity_key) if cfg.cover_entity_key is not None else None,
                min=0,
                step=1,
            )
        ui.label("Leave Cover Entity Key blank to auto-discover.").classes("text-sm text-gray-500")

        async def save_esphome() -> None:
            try:
                raw_key = cover_key.value
                # Blank field: if a key was previously stored, pass "" to clear it;
                # if nothing was stored, pass None to leave the (empty) state alone.
                new_api_key: str | None
                if api_key.value:
                    new_api_key = api_key.value
                elif cfg.api_key_configured:
                    new_api_key = ""  # explicit clear
                else:
                    new_api_key = None  # nothing to change
                new_config = EsphomeConfig(
                    host=(host.value or "").strip(),
                    port=int(port.value or 6053),
                    api_key=new_api_key,
                    device_name=(device_name.value or "").strip(),
                    cover_entity_key=int(raw_key) if raw_key is not None else None,
                )
                await container.validate_esphome_config(new_config)
                async with container.uow_factory() as uow:
                    await uow.config.set_esphome(new_config)
                    await uow.audit.record(
                        NewAuditLog(action=AuditAction.CONFIG_ESPHOME_UPDATED, actor_id=actor.id)
                    )
                await container.reload_esphome()
                ui.notify("ESPHome config saved", type="positive")
            except DomainError as exc:
                ui.notify(str(exc), type="negative")

        async def test_esphome_conn() -> None:
            ui.notify("Testing ESPHome connection…", type="ongoing", timeout=3000)
            raw_key = cover_key.value
            result = await container.test_esphome_connection(
                EsphomeConfig(
                    host=(host.value or "").strip(),
                    port=int(port.value or 6053),
                    api_key=api_key.value or cfg.api_key,
                    device_name=(device_name.value or "").strip(),
                    cover_entity_key=int(raw_key) if raw_key is not None else None,
                )
            )
            ui.notify(result.detail, type="positive" if result.ok else "negative", timeout=8000)

        with ui.row().classes("gap-2"):
            ui.button("Save", on_click=save_esphome).props("color=primary")
            ui.button("Test connection", on_click=test_esphome_conn).props("flat color=primary")


async def _users_panel(container: Container, actor: User) -> None:
    users_col = ui.column().classes("w-full gap-2")

    async def refresh() -> None:
        users_col.clear()
        all_users = await container.users.list(actor)
        with users_col:
            for u in all_users:
                _build_user_row(u)

    def _build_user_row(u: User) -> None:
        with (
            ui.card().classes("w-full"),
            ui.row().classes("items-center justify-between w-full flex-wrap gap-2"),
        ):
            with ui.column().classes("gap-0"):
                ui.label(u.email).classes("font-medium")
                state = "Active" if u.is_active else "Inactive"
                ui.label(f"{u.role.value.title()} · {state}").classes("text-sm text-gray-500")
            with ui.row().classes("items-center gap-1"):
                toggle_label = "Deactivate" if u.is_active else "Activate"

                async def toggle_active(uid: int = u.id, active: bool = u.is_active) -> None:
                    try:
                        await container.users.update(actor, uid, is_active=not active)
                        await refresh()
                    except DomainError as exc:
                        ui.notify(str(exc), type="negative")

                async def open_role_dialog(uid: int = u.id, current: Role = u.role) -> None:
                    with ui.dialog() as dialog, ui.card().classes("gap-4"):
                        ui.label("Change Role").classes("font-bold")
                        role_sel = ui.select(
                            {r.value: r.value.title() for r in Role},
                            value=current.value,
                            label="Role",
                        ).classes("w-48")

                        async def apply_role(d: ui.dialog = dialog) -> None:
                            try:
                                await container.users.update(
                                    actor, uid, role=Role(str(role_sel.value))
                                )
                                d.close()
                                await refresh()
                            except DomainError as exc:
                                ui.notify(str(exc), type="negative")

                        ui.button("Apply", on_click=apply_role).props("color=primary")
                    dialog.open()

                async def delete_user(uid: int = u.id) -> None:
                    try:
                        await container.users.delete(actor, uid)
                        await refresh()
                    except DomainError as exc:
                        ui.notify(str(exc), type="negative")

                ui.button(toggle_label, on_click=toggle_active).props("flat")
                ui.button("Role", on_click=open_role_dialog).props("flat")
                ui.button("Delete", on_click=delete_user).props("flat color=negative")

    async def add_user_dialog() -> None:
        with ui.dialog() as dialog, ui.card().classes("w-96 gap-4"):
            ui.label("Add User").classes("text-lg font-bold")
            new_email = ui.input("Email").classes("w-full")
            new_pw = ui.input("Password", password=True, password_toggle_button=True).classes(
                "w-full"
            )
            new_role = ui.select(
                {r.value: r.value.title() for r in Role},
                value=Role.VIEWER.value,
                label="Role",
            ).classes("w-full")

            async def do_create() -> None:
                try:
                    await container.users.create(
                        actor,
                        email=new_email.value.strip(),
                        password=new_pw.value,
                        role=Role(str(new_role.value)),
                    )
                except DomainError as exc:
                    ui.notify(str(exc), type="negative")
                    return
                dialog.close()
                await refresh()

            with ui.row().classes("justify-end w-full"):
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Create", on_click=do_create).props("color=primary")
        dialog.open()

    with ui.row().classes("justify-end w-full"):
        ui.button("Add User", on_click=add_user_dialog).props("color=primary")

    await refresh()


async def _audit_panel(container: Container, actor: User) -> None:
    logs_col = ui.column().classes("w-full gap-0")

    async def _load() -> None:
        async with container.uow_factory() as uow:
            logs = await uow.audit.list_all(limit=200)
        all_users = await container.users.list(actor, limit=500)
        user_map = {u.id: u.email for u in all_users}

        _action_colors = {
            "garage": "orange",
            "plate": "teal",
            "user": "blue",
            "config": "purple",
            "retention": "grey",
        }

        def _action_color(action: str) -> str:
            for prefix, color in _action_colors.items():
                if action.startswith(prefix):
                    return color
            return "grey"

        logs_col.clear()
        with logs_col:
            ui.label(f"{len(logs)} most recent entries (up to 200)").classes(
                "text-sm text-gray-500 pb-2"
            )
            table = ui.table(
                columns=[
                    {
                        "name": "time",
                        "label": "Time",
                        "field": "time",
                        "sortable": True,
                        "align": "left",
                    },
                    {"name": "actor", "label": "Actor", "field": "actor", "align": "left"},
                    {"name": "action", "label": "Action", "field": "action", "align": "left"},
                    {"name": "subject", "label": "Subject", "field": "subject", "align": "left"},
                    {"name": "notes", "label": "Notes", "field": "notes", "align": "left"},
                ],
                rows=[
                    {
                        "id": log.id,
                        "time": log.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                        "actor": (
                            user_map.get(log.actor_id, f"#{log.actor_id}")
                            if log.actor_id
                            else "system"
                        ),
                        "action": log.action.value,
                        "action_color": _action_color(log.action.value),
                        "subject": log.plate_number
                        or (f"recognition #{log.recognition_id}" if log.recognition_id else ""),
                        "notes": log.notes or "",
                    }
                    for log in logs
                ],
                row_key="id",
            ).classes("w-full text-sm")
            table.add_slot(
                "body-cell-action",
                r"""
                <q-td key="action" :props="props">
                  <q-badge :color="props.row.action_color" class="text-xs">
                    {{ props.row.action }}
                  </q-badge>
                </q-td>
                """,
            )

    await _load()

    with ui.row().classes("mt-2"):
        ui.button("Refresh", on_click=_load).props("flat color=primary size=sm")


# ---------------------------------------------------------------------------
# Page registration
# ---------------------------------------------------------------------------


def register_settings_page(layout_fn: Callable[[str, User], None]) -> None:
    @ui.page("/settings")
    async def settings_page() -> None:
        user = await _admin_guard()
        if user is None:
            return
        layout_fn("Settings", user)
        container = _get_container()

        with ui.tabs().classes("w-full") as tabs:
            tab_mqtt = ui.tab("MQTT")
            tab_frigate = ui.tab("Frigate")
            tab_esphome = ui.tab("ESPHome")
            tab_users = ui.tab("Users")
            tab_audit = ui.tab("Audit Log")

        with ui.tab_panels(tabs, value=tab_mqtt).classes("w-full"):
            with ui.tab_panel(tab_mqtt):
                await _mqtt_panel(container, user)
            with ui.tab_panel(tab_frigate):
                await _frigate_panel(container, user)
            with ui.tab_panel(tab_esphome):
                await _esphome_panel(container, user)
            with ui.tab_panel(tab_users):
                await _users_panel(container, user)
            with ui.tab_panel(tab_audit):
                await _audit_panel(container, user)
