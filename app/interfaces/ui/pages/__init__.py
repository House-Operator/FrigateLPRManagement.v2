"""NiceGUI UI — Python-only pages mounted on the FastAPI app.

Auth state is an opaque server-side session id in the signed httpOnly session cookie
(see ``app.interfaces.ui.auth``) — no credential is stored in the browser. Pages call
domain services from the Container; they never import infrastructure.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from nicegui import app, ui
from nicegui.events import UploadEventArguments

from app.container import Container
from app.domain.models.plate import PlateUpdate
from app.domain.models.recognition import PlateRecognition
from app.domain.models.user import User
from app.domain.values.enums import Role
from app.domain.values.plate_transfer import MAX_IMPORT_BYTES, FrigateSyncReport, SyncStatus
from app.domain.values.results import AuthenticationError, DomainError
from app.domain.values.session import AuthMethod
from app.interfaces.ui.auth import (
    LOGOUT_URL,
    begin_session,
    client_ip,
    current_session,
    end_session,
)
from app.interfaces.ui.pages.settings import register_settings_page

# ---------------------------------------------------------------------------
# Self-contained WebAuthn IIFEs — split around the options JSON so callers
# do:  _PASSKEY_REG_JS_BEFORE + options_json + _PASSKEY_REG_JS_AFTER
# Using string concat (not f-strings) to avoid escaping every { and } in JS.
# Using /[-]/ /[_]/ /[+]/ etc. in regexes to avoid Python backslash issues.
# ---------------------------------------------------------------------------
_PASSKEY_REG_JS_BEFORE = (
    "(async function(){"
    "var dec=function(s){var b=s.replace(/[-]/g,'+').replace(/[_]/g,'/');"
    "var pad=b.length%4;"
    "return Uint8Array.from(atob(pad?b+'===='.slice(0,4-pad):b),function(c){return c.charCodeAt(0);});};"
    "var enc=function(buf){return btoa(String.fromCharCode.apply(null,new Uint8Array(buf)))"
    ".replace(/[+]/g,'-').replace(/[/]/g,'_').replace(/[=]/g,'');};"
    "try{var opts="
)
_PASSKEY_REG_JS_AFTER = (
    ";opts.challenge=dec(opts.challenge);"
    "opts.user.id=dec(opts.user.id);"
    "if(opts.excludeCredentials)opts.excludeCredentials=opts.excludeCredentials.map("
    "function(c){return Object.assign({},c,{id:dec(c.id)});});"
    "var cred=await navigator.credentials.create({publicKey:opts});"
    "return JSON.stringify({id:cred.id,rawId:enc(cred.rawId),type:cred.type,"
    "response:{attestationObject:enc(cred.response.attestationObject),"
    "clientDataJSON:enc(cred.response.clientDataJSON)}});"
    "}catch(e){return JSON.stringify({error:e.message||String(e)});}"
    "})()"
)

_PASSKEY_AUTH_JS_BEFORE = (
    "(async function(){"
    "var dec=function(s){var b=s.replace(/[-]/g,'+').replace(/[_]/g,'/');"
    "var pad=b.length%4;"
    "return Uint8Array.from(atob(pad?b+'===='.slice(0,4-pad):b),function(c){return c.charCodeAt(0);});};"
    "var enc=function(buf){return btoa(String.fromCharCode.apply(null,new Uint8Array(buf)))"
    ".replace(/[+]/g,'-').replace(/[/]/g,'_').replace(/[=]/g,'');};"
    "try{var opts="
)
_PASSKEY_AUTH_JS_AFTER = (
    ";opts.challenge=dec(opts.challenge);"
    "if(opts.allowCredentials)opts.allowCredentials=opts.allowCredentials.map("
    "function(c){return Object.assign({},c,{id:dec(c.id)});});"
    "var cred=await navigator.credentials.get({publicKey:opts});"
    "var uh=cred.response.userHandle;"
    "return JSON.stringify({id:cred.id,rawId:enc(cred.rawId),type:cred.type,"
    "response:{authenticatorData:enc(cred.response.authenticatorData),"
    "clientDataJSON:enc(cred.response.clientDataJSON),"
    "signature:enc(cred.response.signature),"
    "userHandle:uh?enc(uh):null}});"
    "}catch(e){return JSON.stringify({error:e.message||String(e)});}"
    "})()"
)


def _container() -> Container:
    # nicegui.app is NiceGUI's own internal App, not the FastAPI app whose lifespan
    # sets state.container.  Import the module lazily — by call-time it is fully
    # initialised in sys.modules, so there is no circular-import issue.
    import app.main as _main  # noqa: PLC0415

    return _main.app.state.container  # type: ignore[no-any-return]


async def _current_user() -> User | None:
    resolved = await current_session()
    return resolved.user if resolved else None


async def _guard(required: Role = Role.VIEWER) -> User | None:
    user = await _current_user()
    if user is None:
        ui.navigate.to("/login")
        return None
    if user.must_change_password:
        ui.navigate.to("/change-password")
        return None
    if not user.role.satisfies(required):
        ui.notify("Not authorized", type="negative")
        ui.navigate.to("/")
        return None
    return user


def _layout(title: str, user: User) -> None:
    if app.storage.client.get("restricted"):
        with ui.row().classes(
            "w-full bg-amber-100 text-amber-900 dark:bg-amber-900 dark:text-amber-100 "
            "px-4 py-2 items-center gap-2"
        ):
            ui.icon("lock")
            ui.label(
                "Password-only session: read-only. Sign in with a passkey for garage control "
                "and administration — add one on the Account page."
            )
    with ui.header().classes("items-center justify-between"):
        ui.label(f"Frigate LPR — {title}").classes("text-lg font-bold")
        with ui.row().classes("items-center gap-2"):
            ui.button("Dashboard", on_click=lambda: ui.navigate.to("/")).props("flat color=white")
            ui.button("Plates", on_click=lambda: ui.navigate.to("/plates")).props(
                "flat color=white"
            )
            ui.button("History", on_click=lambda: ui.navigate.to("/history")).props(
                "flat color=white"
            )
            ui.button("Garage", on_click=lambda: ui.navigate.to("/garage")).props(
                "flat color=white"
            )
            if user.role is Role.ADMIN:
                ui.button("Settings", on_click=lambda: ui.navigate.to("/settings")).props(
                    "flat color=white"
                )
            ui.button("Account", on_click=lambda: ui.navigate.to("/account")).props(
                "flat color=white"
            )
            ui.button("Logout", on_click=_logout).props("flat color=white")


async def _logout() -> None:
    uid = await end_session()
    if uid:
        await _container().auth.record_logout(uid)
    ui.navigate.to(LOGOUT_URL)


class _LabelEditor:
    """Inline chip tag-input: chips and text field share one bordered container."""

    def __init__(self, initial: tuple[str, ...]) -> None:
        self._labels: list[str] = list(initial)
        with ui.element("div").classes(
            "flex flex-wrap items-center gap-1 px-3 py-2 rounded border border-gray-400 "
            "min-h-12 w-full cursor-text transition-all "
            "focus-within:ring-2 focus-within:ring-[var(--q-primary)] "
            "focus-within:border-[var(--q-primary)]"
        ):
            # display:contents makes chips direct flex children so they wrap inline
            self._chips_row = ui.element("div").classes("contents")
            self._rebuild()
            self._inp = (
                ui.input(placeholder="Add label…")
                .props("dense borderless hide-bottom-space")
                .classes("flex-1 min-w-28")
            )
            self._inp.on("keydown.enter", lambda _: self._add())
            with self._inp.add_slot("append"):
                ui.button(icon="add", on_click=self._add).props(
                    "round dense flat color=primary size=xs"
                )

    def _rebuild(self) -> None:
        self._chips_row.clear()
        with self._chips_row:
            for lbl in list(self._labels):
                chip = ui.chip(lbl, icon="label").props("color=primary outline removable")
                chip.on("remove", lambda _e, label=lbl: self._remove(label))

    def _add(self) -> None:
        val = (self._inp.value or "").strip()
        if val and val not in self._labels:
            self._labels.append(val)
            self._rebuild()
        self._inp.value = ""

    def _remove(self, label: str) -> None:
        if label in self._labels:
            self._labels.remove(label)
            self._rebuild()

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(self._labels)


def _unavailable(label: str, *, small: bool) -> None:
    """Centered "no image" panel; used as Quasar's ``error`` slot and for rows with no snapshot."""
    with ui.column().classes(
        "absolute-full items-center justify-center gap-0 text-center "
        "bg-gray-200 text-gray-600 dark:bg-gray-700 dark:text-gray-300"
    ):
        ui.icon("broken_image", size="sm" if small else "xl")
        ui.label(label).classes("text-[10px] leading-tight" if small else "text-sm")


def snapshot_thumbnail(rec: PlateRecognition) -> ui.element:
    """Thumbnail that falls back to a "snapshot unavailable" panel when the image can't load.

    Quasar's QImg swaps in its ``error`` slot when the request fails (e.g. the file was removed by
    the retention / disk-space cleanup or lost with the volume) so no broken-image icon shows.
    """
    if rec.snapshot_id is None:
        box = ui.element("div").classes("relative w-24 h-16 rounded overflow-hidden")
        with box:
            _unavailable("no snapshot", small=True)
        return box
    img = ui.image(f"/api/v1/recognitions/{rec.id}/snapshot").classes(
        "w-24 h-16 cursor-pointer rounded"
    )
    with img.add_slot("error"):
        _unavailable("snapshot unavailable", small=True)
    return img


class SnapshotViewer:
    """One shared full-size snapshot popup for a whole page (not one dialog per thumbnail).

    Quasar closes a dialog on Escape and on a click outside it by default, so it is deliberately
    NOT ``persistent``; the X button is there for touch screens.
    """

    def __init__(self) -> None:
        with (
            ui.dialog().props("transition-show=fade transition-hide=fade") as self.dialog,
            ui.card().classes("p-0 gap-0 overflow-hidden max-w-[95vw]"),
        ):
            with ui.row().classes("w-full items-center justify-between px-4 py-2"):
                self.title = ui.label().classes("text-base font-medium")
                ui.button(icon="close", on_click=self.dialog.close).props(
                    "flat round dense aria-label=Close"
                )
            self.image = ui.image().props("fit=contain").classes("w-[min(92vw,1280px)]")
            with self.image.add_slot("error"):
                _unavailable("This snapshot is no longer available", small=False)

    def show(self, rec: PlateRecognition) -> None:
        self.title.text = (
            f"{rec.plate_number} · {rec.camera} · {rec.recognized_at:%Y-%m-%d %H:%M:%S}"
        )
        self.image.set_source(f"/api/v1/recognitions/{rec.id}/snapshot")
        self.dialog.open()


def register_pages() -> None:
    ui.add_head_html(
        '<link rel="shortcut icon" href="/favicon.ico" type="image/x-icon">'
        '<link rel="icon" href="/favicon.ico" type="image/x-icon">'
        '<link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png">'
        '<link rel="icon" type="image/png" sizes="512x512" href="/static/icon-512.png">'
        '<link rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png">'
    )

    @ui.page("/login")
    async def login_page() -> None:
        if await _current_user() is not None:
            ui.navigate.to("/")
            return
        container = _container()

        with ui.card().classes("absolute-center w-96"):
            ui.label("Sign in").classes("text-xl font-bold")

            # Shown while the passkey prompt is active; hidden once we know the outcome.
            with ui.column().classes("items-center gap-3 w-full py-6") as _passkey_hint:
                ui.spinner(size="lg")
                ui.label("Checking for passkey…").classes("text-sm text-gray-400")

            # Password form — hidden initially, revealed when passkey is unavailable.
            with ui.column().classes("w-full gap-2") as _pw_form:
                _pw_form.set_visibility(False)

                email = ui.input("Email").classes("w-full")
                password = ui.input("Password", password=True, password_toggle_button=True).classes(
                    "w-full"
                )

                async def do_login() -> None:
                    ip = client_ip()
                    if not await container.login_throttle.allow_password_attempt(
                        ip, email.value or ""
                    ):
                        ui.notify("Too many login attempts — try again later", type="negative")
                        return
                    try:
                        user = await container.auth.authenticate(
                            email.value or "", password.value or "", client_ip=ip
                        )
                        target = await begin_session(
                            user,
                            AuthMethod.PASSWORD,
                            next_path="/change-password" if user.must_change_password else "/",
                        )
                    except AuthenticationError:
                        ui.notify("Invalid credentials", type="negative")
                        return
                    except DomainError:
                        ui.notify("Sign-in is temporarily unavailable", type="negative")
                        return
                    ui.navigate.to(target)

                email.on("keydown.enter", do_login)
                password.on("keydown.enter", do_login)
                ui.button("Sign in", on_click=do_login).classes("w-full")

                with ui.row().classes("items-center w-full my-1"):
                    ui.separator().classes("flex-1")
                    ui.label("or").classes("mx-2 text-xs text-gray-400")
                    ui.separator().classes("flex-1")

                async def _retry_passkey() -> None:
                    _pw_form.set_visibility(False)
                    _passkey_hint.set_visibility(True)
                    await _run_passkey_auth()

                ui.button(
                    "Sign in with Passkey",
                    icon="fingerprint",
                    on_click=_retry_passkey,
                ).classes("w-full").props("outline color=primary")

        def _show_pw_form() -> None:
            _passkey_hint.set_visibility(False)
            _pw_form.set_visibility(True)

        async def _run_passkey_auth() -> None:
            if not await container.login_throttle.allow_passkey_begin(
                client_ip(), container.settings.rate_limit_passkey_begin_per_minute
            ):
                _show_pw_form()
                return
            try:
                options_json, session_key = await container.passkeys.begin_authentication()
            except Exception:
                _show_pw_form()
                return
            try:
                raw = await ui.run_javascript(
                    _PASSKEY_AUTH_JS_BEFORE + options_json + _PASSKEY_AUTH_JS_AFTER,
                    timeout=60.0,
                )
            except TimeoutError:
                _show_pw_form()
                return
            if raw is None:
                _show_pw_form()
                return
            data = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(data, dict) or "error" in data:
                # Cancelled or no credential — silent fallback, no error toast
                _show_pw_form()
                return
            try:
                user = await container.passkeys.complete_authentication(
                    session_key, json.dumps(data)
                )
                target = await begin_session(
                    user,
                    AuthMethod.PASSKEY,
                    next_path="/change-password" if user.must_change_password else "/",
                )
            except DomainError:
                ui.notify("Passkey authentication failed", type="negative")
                _show_pw_form()
                return
            ui.navigate.to(target)

        # Auto-attempt passkey on every page load.
        await _run_passkey_auth()

    @ui.page("/change-password")
    async def change_password_page() -> None:
        user = await _current_user()
        if user is None:
            ui.navigate.to("/login")
            return
        with ui.card().classes("absolute-center w-96"):
            ui.label("Set a new password").classes("text-xl font-bold")
            pw = ui.input("New password", password=True).classes("w-full")

            async def do_change() -> None:
                container = _container()
                try:
                    resolved = await current_session()
                    method = resolved.method if resolved else AuthMethod.PASSWORD
                    await container.auth.change_password(user.id, pw.value)
                    # Revoke every session of this user (a stolen one included), then
                    # re-issue this browser's session under a fresh id.
                    await container.sessions.end_all(user.id)
                    target = await begin_session(user, method)
                except DomainError as exc:
                    ui.notify(str(exc), type="negative")
                    return
                ui.notify("Password updated", type="positive")
                ui.navigate.to(target)

            pw.on("keydown.enter", do_change)
            ui.button("Update", on_click=do_change).classes("w-full")

    @ui.page("/")
    async def dashboard_page() -> None:
        user = await _guard()
        if user is None:
            return
        _layout("Dashboard", user)
        container = _container()
        with ui.row().classes("w-full gap-4"):
            with ui.card():
                ui.label("Garage").classes("font-bold")
                status = ui.label("…")

                async def refresh_status() -> None:
                    s = await container.garage.get_status()  # type: ignore[union-attr]
                    if not s.configured:
                        status.text = "not configured"
                    elif not s.connected:
                        err = f": {s.connect_error}" if s.connect_error else ""
                        status.text = f"disconnected{err}"
                    else:
                        pos = f" ({s.position}%)" if s.position is not None else ""
                        status.text = f"{s.state.value}{pos}"

                if user.role.satisfies(Role.OPERATOR):
                    ui.button("Open", on_click=lambda: _garage_open(container, user)).props(
                        "color=positive"
                    )
                    ui.button("Close", on_click=lambda: _garage_close(container, user)).props(
                        "color=negative"
                    )
                ui.timer(3.0, refresh_status)

            with ui.card():
                ui.label("Services").classes("font-bold")
                _status_colors = {"ok": "positive", "error": "negative", "disabled": "grey"}
                _service_labels = {
                    "db": "DB",
                    "redis": "Redis",
                    "mqtt": "MQTT",
                    "frigate": "Frigate API",  # direct HTTP link (MQTT above carries the events)
                    "esphome": "ESPHome",
                }
                chips: dict[str, ui.badge] = {}
                with ui.column().classes("gap-1"):
                    for key, label in _service_labels.items():
                        with ui.row().classes("items-center gap-2"):
                            ui.label(label).classes("w-20 text-sm")
                            chips[key] = ui.badge("…").props("color=grey")

                async def refresh_health() -> None:
                    h = await container.health_status()
                    for svc, chip in chips.items():
                        st = h.get(svc, "disabled")
                        chip.text = st
                        chip.props(f"color={_status_colors.get(st, 'grey')}")

                ui.timer(30.0, refresh_health)
                ui.button("Refresh", on_click=refresh_health).props("flat dense size=sm")

            with ui.card().classes("grow"):
                ui.label("Recent recognitions").classes("font-bold")
                recent = ui.column()

                async def refresh_recent() -> None:
                    rows = await container.recognitions.list(user, limit=10)
                    recent.clear()
                    with recent:
                        for r in rows:
                            ui.label(
                                f"{r.recognized_at:%H:%M:%S} · {r.plate_number} · {r.camera}"
                                f" · {r.garage_action_status or '—'}"
                            )

                ui.timer(5.0, refresh_recent)

    @ui.page("/plates")
    async def plates_page() -> None:
        user = await _guard()
        if user is None:
            return
        _layout("Plates", user)
        container = _container()
        table = ui.table(
            columns=[
                {
                    "name": "plate_number",
                    "label": "Plate",
                    "field": "plate_number",
                    "sortable": True,
                },
                {"name": "owner_name", "label": "Owner", "field": "owner_name", "sortable": True},
                {"name": "enabled", "label": "Enabled", "field": "enabled", "sortable": True},
                {"name": "actions", "label": "", "field": "actions", "align": "right"},
            ],
            rows=[],
            row_key="id",
        ).classes("w-full")

        # Render edit/delete buttons in each row via a Quasar slot.
        if user.role.satisfies(Role.OPERATOR):
            table.add_slot(
                "body-cell-actions",
                r"""
                <q-td key="actions" :props="props">
                  <q-btn icon="edit" flat dense size="sm"
                         @click="$parent.$emit('edit', props.row)" />
                  <q-btn icon="delete" flat dense size="sm" color="negative"
                         @click="$parent.$emit('delete', props.row)" />
                </q-td>
                """,
            )

        async def refresh() -> None:
            plates = await container.plates.list(user, limit=200)
            table.rows = [
                {
                    "id": p.id,
                    "plate_number": p.plate_number,
                    "owner_name": p.owner_name,
                    "apartment": p.apartment or "",
                    "building": p.building or "",
                    "enabled": p.enabled,
                    "allowed_labels": ", ".join(p.allowed_labels),
                }
                for p in plates
            ]
            table.update()

        async def add_plate() -> None:
            with ui.dialog() as dialog, ui.card().classes("w-96 gap-4"):
                ui.label("Add Plate").classes("text-lg font-bold")
                number = ui.input("Plate number").classes("w-full")
                owner = ui.input("Owner name").classes("w-full")
                apartment = ui.input("Apartment").classes("w-full")
                building = ui.input("Building").classes("w-full")
                new_enabled = ui.switch("Enabled", value=True)
                ui.label("Allowed Labels").classes("text-sm text-gray-500")
                add_label_editor = _LabelEditor(())

                async def save() -> None:
                    try:
                        await container.plates.create(
                            user,
                            plate_number=number.value,
                            owner_name=owner.value,
                            apartment=apartment.value.strip() or None,
                            building=building.value.strip() or None,
                            enabled=bool(new_enabled.value),
                            allowed_labels=add_label_editor.labels,
                        )
                    except DomainError as exc:
                        ui.notify(str(exc), type="negative")
                        return
                    dialog.close()
                    await refresh()

                with ui.row().classes("justify-end w-full"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button("Save", on_click=save).props("color=primary")
            dialog.open()

        async def handle_edit(e: object) -> None:
            row: dict[str, object] = getattr(e, "args", {})
            plate_id = int(str(row.get("id", 0)))
            with ui.dialog() as dialog, ui.card().classes("w-96 gap-4"):
                ui.label("Edit Plate").classes("text-lg font-bold")
                edit_number = ui.input(
                    "Plate number", value=str(row.get("plate_number", ""))
                ).classes("w-full")
                edit_owner = ui.input("Owner name", value=str(row.get("owner_name", ""))).classes(
                    "w-full"
                )
                edit_apt = ui.input("Apartment", value=str(row.get("apartment", ""))).classes(
                    "w-full"
                )
                edit_bldg = ui.input("Building", value=str(row.get("building", ""))).classes(
                    "w-full"
                )
                edit_enabled = ui.switch("Enabled", value=bool(row.get("enabled", True)))
                ui.label("Allowed Labels").classes("text-sm text-gray-500")
                _existing_labels = tuple(
                    x.strip() for x in str(row.get("allowed_labels", "")).split(",") if x.strip()
                )
                edit_label_editor = _LabelEditor(_existing_labels)

                async def save_edit(pid: int = plate_id) -> None:
                    try:
                        await container.plates.update(
                            user,
                            pid,
                            PlateUpdate(
                                plate_number=edit_number.value.strip() or None,
                                owner_name=edit_owner.value.strip(),
                                apartment=edit_apt.value.strip() or None,
                                building=edit_bldg.value.strip() or None,
                                enabled=bool(edit_enabled.value),
                                allowed_labels=edit_label_editor.labels,
                            ),
                        )
                    except DomainError as exc:
                        ui.notify(str(exc), type="negative")
                        return
                    dialog.close()
                    await refresh()

                with ui.row().classes("justify-end w-full"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button("Save", on_click=save_edit).props("color=primary")
            dialog.open()

        async def handle_delete(e: object) -> None:
            row: dict[str, object] = getattr(e, "args", {})
            plate_id = int(str(row.get("id", 0)))
            plate_number = str(row.get("plate_number", ""))
            with ui.dialog() as dialog, ui.card().classes("gap-4"):
                ui.label(f'Delete "{plate_number}"?').classes("font-bold")
                ui.label("This cannot be undone.").classes("text-sm text-gray-500")

                async def confirm_delete(pid: int = plate_id) -> None:
                    try:
                        await container.plates.delete(user, pid)
                    except DomainError as exc:
                        ui.notify(str(exc), type="negative")
                        dialog.close()
                        return
                    dialog.close()
                    await refresh()

                with ui.row().classes("justify-end w-full"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button("Delete", on_click=confirm_delete).props("color=negative")
            dialog.open()

        async def export_json() -> None:
            try:
                document = await container.plate_transfer.export_document(user)
            except DomainError as exc:
                ui.notify(str(exc), type="negative")
                return
            ui.download.content(
                document.model_dump_json(indent=2), "plates.json", "application/json"
            )

        def import_json_dialog() -> None:
            with ui.dialog() as dialog, ui.card().classes("w-96 gap-4"):
                ui.label("Import plates (JSON)").classes("text-lg font-bold")
                ui.label(
                    "Existing plates are matched by normalized number — never duplicated. "
                    "The file is validated first; if anything is invalid nothing is imported."
                ).classes("text-sm text-gray-500")
                overwrite = ui.switch("Overwrite fields of existing plates", value=False)
                reconcile = ui.switch("Also reconcile with Frigate (deduplicated)", value=True)
                result = ui.label("").classes("text-sm")

                async def on_upload(e: UploadEventArguments) -> None:
                    try:
                        outcome = await container.frigate_sync.import_json(
                            user,
                            await e.file.read(),
                            overwrite=bool(overwrite.value),
                            sync_frigate=bool(reconcile.value),
                        )
                    except DomainError as exc:
                        result.set_text(str(exc))
                        ui.notify("Import failed — nothing was imported", type="negative")
                        return
                    report = outcome.report
                    text = (
                        f"Created {report.created}, updated {report.updated}, "
                        f"unchanged {report.unchanged}, duplicates merged "
                        f"{report.duplicates_merged}."
                    )
                    if outcome.frigate is not None:
                        text += f" Frigate: {outcome.frigate.summary()}"
                    result.set_text(text)
                    ui.notify("Import complete", type="positive")
                    await refresh()

                ui.upload(
                    on_upload=on_upload,
                    max_file_size=MAX_IMPORT_BYTES,
                    auto_upload=True,
                    label="Choose plates.json",
                ).props("accept=.json,application/json flat").classes("w-full")
                with ui.row().classes("justify-end w-full"):
                    ui.button("Close", on_click=dialog.close).props("flat")
            dialog.open()

        async def run_frigate(action: Callable[..., Awaitable[FrigateSyncReport]]) -> None:
            ui.notify("Talking to Frigate…", type="ongoing", timeout=3000)
            report = await action(actor_id=user.id)
            ok = report.status is SyncStatus.OK
            ui.notify(report.summary(), type="positive" if ok else "negative", timeout=10000)
            if ok:
                await refresh()

        def confirm_restart() -> None:
            with ui.dialog() as dialog, ui.card():
                ui.label("Restart Frigate now?").classes("font-semibold")
                ui.label(
                    "Detection and recording are interrupted while it restarts. Use this to "
                    "load plates that were saved to Frigate's config without a restart."
                ).classes("text-sm")

                async def do_restart() -> None:
                    dialog.close()
                    await run_frigate(container.frigate_sync.restart_frigate)

                with ui.row().classes("justify-end w-full"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button("Restart", on_click=do_restart).props("color=negative")
            dialog.open()

        if user.role.satisfies(Role.ADMIN):
            with ui.row().classes("gap-2 items-center"):
                ui.button("Export JSON", icon="download", on_click=export_json).props("flat")
                ui.button("Import JSON", icon="upload", on_click=import_json_dialog).props("flat")
                with ui.dropdown_button("Frigate", icon="sync").props("flat"):
                    ui.item(
                        "Sync both ways", on_click=lambda: run_frigate(container.frigate_sync.sync)
                    )
                    ui.item(
                        "Import from Frigate",
                        on_click=lambda: run_frigate(container.frigate_sync.import_from_frigate),
                    )
                    ui.item(
                        "Export to Frigate",
                        on_click=lambda: run_frigate(container.frigate_sync.export_to_frigate),
                    )
                    ui.item("Restart Frigate…", on_click=confirm_restart)
        if user.role.satisfies(Role.OPERATOR):
            table.on("edit", handle_edit)
            table.on("delete", handle_delete)
            ui.button("Add plate", on_click=add_plate).props("color=primary")
        await refresh()

    @ui.page("/history")
    async def history_page() -> None:
        user = await _guard()
        if user is None:
            return
        _layout("History", user)
        container = _container()
        is_admin = user.role.satisfies(Role.ADMIN)
        viewer = SnapshotViewer()

        def confirm(message: str, action: Callable[[], Awaitable[None]], *, label: str) -> None:
            with ui.dialog() as dialog, ui.card():
                ui.label(message)
                ui.label("This also deletes the snapshot files and cannot be undone.").classes(
                    "text-sm text-gray-500"
                )

                async def run() -> None:
                    dialog.close()
                    await action()

                with ui.row().classes("justify-end w-full"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button(label, on_click=run).props("color=negative")
            dialog.open()

        async def delete_one(recognition_id: int) -> None:
            try:
                await container.recognitions.delete(user, recognition_id)
            except DomainError as exc:
                ui.notify(str(exc), type="negative")
                return
            ui.notify(f"Deleted recognition #{recognition_id}", type="positive")
            await render.refresh()

        async def delete_everything() -> None:
            try:
                n = await container.recognitions.delete_all(user)
            except DomainError as exc:
                ui.notify(str(exc), type="negative")
                return
            ui.notify(f"Deleted {n} recognitions and their snapshots", type="positive")
            await render.refresh()

        @ui.refreshable
        async def render() -> None:
            total = await container.recognitions.count(user)
            rows = await container.recognitions.list(user, limit=100)
            with ui.row().classes("items-center gap-4"):
                ui.label(f"{total} recognitions")
                if is_admin and total:
                    ui.button(
                        "Delete all",
                        icon="delete_sweep",
                        on_click=lambda: confirm(
                            f"Delete all {total} recognitions from the history?",
                            delete_everything,
                            label="Delete all",
                        ),
                    ).props("flat color=negative size=sm")
            with ui.column().classes("w-full"):
                for r in rows:
                    with ui.row().classes("items-center gap-4"):
                        thumb = snapshot_thumbnail(r)
                        if r.snapshot_id is not None:
                            thumb.tooltip("Click to enlarge")
                            thumb.on("click", lambda _e, rec=r: viewer.show(rec))
                        ui.label(
                            f"{r.recognized_at:%Y-%m-%d %H:%M:%S} · {r.plate_number} · {r.camera}"
                            f" · {r.garage_action_status or '—'}"
                        )
                        if is_admin:
                            ui.button(
                                icon="delete",
                                on_click=lambda _e=None, rid=r.id: confirm(
                                    f"Delete recognition #{rid}?",
                                    lambda: delete_one(rid),
                                    label="Delete",
                                ),
                            ).props("flat round dense color=negative aria-label=Delete")

        await render()

    @ui.page("/garage")
    async def garage_page() -> None:
        user = await _guard()
        if user is None:
            return
        _layout("Garage", user)
        container = _container()
        state = ui.label("…").classes("text-2xl")

        async def refresh() -> None:
            s = await container.garage.get_status()  # type: ignore[union-attr]
            if not s.configured:
                state.text = "device not configured"
            elif not s.connected:
                err = f": {s.connect_error}" if s.connect_error else ""
                state.text = f"disconnected{err}"
            else:
                pos = f" · {s.position}%" if s.position is not None else ""
                state.text = f"{s.state.value}{pos}"

        if user.role.satisfies(Role.OPERATOR):
            with ui.row():
                ui.button("Open", on_click=lambda: _garage_open(container, user)).props(
                    "color=positive"
                )
                ui.button("Close", on_click=lambda: _garage_close(container, user)).props(
                    "color=negative"
                )
        ui.timer(2.0, refresh)

    register_settings_page(_layout)

    @ui.page("/account")
    async def account_page() -> None:
        user = await _guard()
        if user is None:
            return
        _layout("Account", user)
        container = _container()

        ui.label("Passkeys").classes("text-xl font-bold mt-4")
        ui.label(
            "Passkeys let you sign in without a password using Face ID, fingerprint, or a security key."
        ).classes("text-sm text-gray-500 mb-2")

        passkeys_col = ui.column().classes("w-full max-w-lg gap-2")

        async def refresh_passkeys() -> None:
            passkeys_col.clear()
            keys = await container.passkeys.list_passkeys(user)
            with passkeys_col:
                if not keys:
                    ui.label("No passkeys registered yet.").classes("text-sm text-gray-400 italic")
                for pk in keys:
                    with ui.card().classes("w-full"):  # noqa: SIM117
                        with ui.row().classes("items-center justify-between w-full"):
                            with ui.column().classes("gap-0"):
                                ui.label(pk.device_name or "Unnamed device").classes("font-medium")
                                ui.label(f"Added {pk.created_at:%Y-%m-%d}").classes(
                                    "text-xs text-gray-400"
                                )

                            async def _delete(pid: int = pk.id) -> None:
                                try:
                                    await container.passkeys.delete_passkey(user, pid)
                                except Exception as exc:
                                    ui.notify(str(exc), type="negative")
                                    return
                                ui.notify("Passkey removed", type="positive")
                                await refresh_passkeys()

                            ui.button(icon="delete", on_click=_delete).props(
                                "flat dense color=negative size=sm"
                            )

        await refresh_passkeys()

        ui.separator().classes("my-4 max-w-lg")

        device_name_inp = ui.input(
            "Device name (optional)", placeholder="e.g. MacBook Touch ID"
        ).classes("w-full max-w-lg")
        confirm_pw = ui.input(
            "Current password (required to add a passkey)",
            password=True,
            password_toggle_button=True,
        ).classes("w-full max-w-lg")

        async def do_register() -> None:
            ip = client_ip()
            # Re-authenticate: a hijacked session alone must not be able to plant a passkey.
            if not await container.login_throttle.allow_password_attempt(ip, user.email):
                ui.notify("Too many attempts — try again later", type="negative")
                return
            try:
                await container.auth.reauthenticate(user.id, confirm_pw.value or "", client_ip=ip)
            except AuthenticationError:
                ui.notify("Current password is incorrect", type="negative")
                return
            confirm_pw.value = ""
            ui.notify("Starting passkey registration…", type="info", timeout=3000)
            try:
                options_json = await container.passkeys.begin_registration(user)
            except Exception:
                ui.notify("Could not start registration", type="negative", timeout=10000)
                return
            ui.notify(
                "Waiting for authenticator (Touch ID / Face ID / key)…",
                type="ongoing",
                timeout=60000,
            )
            try:
                raw = await ui.run_javascript(
                    _PASSKEY_REG_JS_BEFORE + options_json + _PASSKEY_REG_JS_AFTER,
                    timeout=60.0,
                )
            except TimeoutError:
                ui.notify("Authenticator timed out — try again", type="negative")
                return
            if raw is None:
                ui.notify(
                    "No response from browser — passkeys may not be supported here",
                    type="negative",
                    timeout=8000,
                )
                return
            data = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(data, dict):
                ui.notify(f"Unexpected response: {raw}", type="negative", timeout=8000)
                return
            if "error" in data:
                ui.notify(data["error"], type="negative", timeout=8000)
                return
            response_json = json.dumps(data)
            try:
                await container.passkeys.complete_registration(
                    user, response_json, device_name=device_name_inp.value.strip()
                )
            except DomainError:
                ui.notify("Passkey could not be verified", type="negative", timeout=8000)
                return
            device_name_inp.value = ""
            ui.notify("Passkey registered!", type="positive")
            await refresh_passkeys()

        ui.button("Register new passkey", icon="fingerprint", on_click=do_register).props(
            "color=primary"
        ).classes("max-w-lg")


async def _garage_open(container: Container, user: User) -> None:
    result = await container.garage.manual_open(actor_id=user.id)  # type: ignore[union-attr]
    ui.notify(f"Open: {result.status.value}", type="info")


async def _garage_close(container: Container, user: User) -> None:
    result = await container.garage.manual_close(actor_id=user.id)  # type: ignore[union-attr]
    ui.notify(f"Close: {result.status.value}", type="info")
