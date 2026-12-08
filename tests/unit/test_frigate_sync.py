"""Frigate known_plates: pure mapping, YAML-preserving writer, and the sync service."""

from __future__ import annotations

import io
import json
from collections.abc import Mapping, Sequence
from types import SimpleNamespace

import httpx
import pytest
from ruamel.yaml import YAML
from tests.fakes import FakeCache, FakeClock, FakeUnitOfWorkFactory

from app.container import Container
from app.domain.models.config import FrigateConfig
from app.domain.policies.known_plates import (
    is_plain_entry,
    missing_known_plates,
    records_from_known_plates,
)
from app.domain.services.frigate_sync_service import FrigateSyncService
from app.domain.services.plate_service import PlateService
from app.domain.services.plate_transfer_service import PlateTransferService
from app.domain.values.plate_transfer import SyncStatus
from app.domain.values.results import ConfigError, FrigateSyncError
from app.infrastructure.frigate.known_plates import FrigateKnownPlatesClient

CONFIG = """\
# my frigate
mqtt:
  host: 10.0.0.1   # broker
  password: "{FRIGATE_MQTT_PASSWORD}"
cameras:
  front:
    ffmpeg:
      inputs:
        - path: rtsp://user:pw@cam/stream
          roles:
            - detect
lpr:
  enabled: true
  known_plates:
    Wife'sCar:
      - ABC-1234  # keep me
      - "^REGEX[0-9]+$"
"""


# -- pure policy -------------------------------------------------------------
def test_plain_entry_detection() -> None:
    assert is_plain_entry("ABC-1234") and is_plain_entry("ab 12")
    assert not is_plain_entry("^ABC[0-9]+$")
    assert not is_plain_entry("A.C")
    assert not is_plain_entry("")


def test_records_from_known_plates_merges_labels_and_skips_regex() -> None:
    records, skipped = records_from_known_plates(
        {"Wife'sCar": ["ABC-1234", "^X.*$"], "Neighbors": ["abc 1234", "ZZ99"]}
    )
    by_norm = {r.normalized: r for r in records}
    assert set(by_norm) == {"ABC1234", "ZZ99"}
    assert by_norm["ABC1234"].allowed_labels == ("wife'scar", "neighbors")
    assert skipped == ("Wife'sCar: ^X.*$",)


def test_missing_known_plates_is_case_insensitive_and_deduped() -> None:
    existing = {"Wife'sCar": ("ABC-1234",)}
    wanted = {"wife'scar": ["ABC1234", "NEW1"], "other": ["ABC1234"]}
    assert missing_known_plates(existing, wanted) == {"Wife'sCar": ["NEW1"], "other": ["ABC1234"]}


# -- YAML-preserving client --------------------------------------------------
class _FakeFrigate:
    def __init__(
        self,
        text: str,
        *,
        as_json: bool = False,
        json_as_plain: bool = False,
        save_status: int = 200,
    ) -> None:
        self.text = text
        self.as_json = as_json
        self.json_as_plain = json_as_plain  # JSON-encoded string, but Content-Type: text/plain
        self.save_status = save_status
        self.saves: list[tuple[str, str]] = []
        self.restarts = 0
        self.restart_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/config/raw":
            if self.json_as_plain:
                return httpx.Response(
                    200, content=json.dumps(self.text), headers={"content-type": "text/plain"}
                )
            if self.as_json:
                return httpx.Response(200, json=self.text)
            return httpx.Response(200, text=self.text)
        if request.url.path == "/api/config/save":
            self.saves.append((request.url.params["save_option"], request.content.decode()))
            if self.save_status == 200:
                self.text = request.content.decode()
            return httpx.Response(self.save_status, text="bad config")
        if request.url.path == "/api/restart" and request.method == "POST":
            self.restarts += 1
            return httpx.Response(self.restart_status, text="no")
        return httpx.Response(404)


def _client(frigate: _FakeFrigate, **kw: object) -> FrigateKnownPlatesClient:
    return FrigateKnownPlatesClient(
        base_url_source=lambda: "http://frigate:5000",
        transport=httpx.MockTransport(frigate.handler),
        **kw,  # type: ignore[arg-type]
    )


def _load(text: str) -> dict[str, object]:
    return YAML(typ="safe").load(io.StringIO(text))  # type: ignore[no-any-return]


@pytest.mark.parametrize("mode", ["plain", "json", "json_as_plain"])
async def test_add_preserves_everything_else(mode: str) -> None:
    fr = _FakeFrigate(CONFIG, as_json=mode == "json", json_as_plain=mode == "json_as_plain")
    n = await _client(fr).add(
        {"wife'scar": ["ABC1234", "NEW1"], "bmwx1": ["CB8789PE"]}, restart=True
    )
    assert n == 2  # ABC1234 already present (as "ABC-1234"), deduped
    option, saved = fr.saves[0]
    assert option == "restart"
    # comments, quoting and the rtsp URL are untouched; original lines still present
    assert "# my frigate" in saved and "# broker" in saved and "# keep me" in saved
    assert 'password: "{FRIGATE_MQTT_PASSWORD}"' in saved
    assert "rtsp://user:pw@cam/stream" in saved
    new, old = _load(saved), _load(CONFIG)
    assert new["mqtt"] == old["mqtt"] and new["cameras"] == old["cameras"]
    kp = new["lpr"]["known_plates"]  # type: ignore[index]
    assert kp["Wife'sCar"] == ["ABC-1234", "^REGEX[0-9]+$", "NEW1"]
    assert kp["bmwx1"] == ["CB8789PE"]


@pytest.mark.parametrize(
    "text",
    [
        "cameras: {}\n",  # no lpr at all
        "cameras: {}\nlpr:\n",  # lpr: null
        "cameras: {}\nlpr:\n  enabled: true\n",  # no known_plates
        "cameras: {}\nlpr:\n  enabled: true\n  known_plates:\n",  # known_plates: null
        "cameras: {}\nlpr:\n  known_plates: {}\n",
    ],
)
async def test_add_creates_missing_sections(text: str) -> None:
    fr = _FakeFrigate(text)
    assert await _client(fr).add({"neighbors": ["EA8919AE"]}) == 1
    new = _load(fr.saves[0][1])
    assert new["cameras"] == {}
    assert new["lpr"]["known_plates"] == {"neighbors": ["EA8919AE"]}  # type: ignore[index]
    if "enabled" in text:
        assert new["lpr"]["enabled"] is True  # type: ignore[index]


async def test_add_saves_without_restart_by_default() -> None:
    fr = _FakeFrigate(CONFIG)
    await _client(fr).add({"n": ["AB1"]})
    assert fr.saves[0][0] == "saveonly"


async def test_restart_posts_to_the_restart_endpoint() -> None:
    fr = _FakeFrigate(CONFIG)
    await _client(fr).restart()
    assert fr.restarts == 1 and fr.saves == []


async def test_restart_refused_or_unreachable_is_a_sync_error() -> None:
    fr = _FakeFrigate(CONFIG)
    fr.restart_status = 500
    with pytest.raises(FrigateSyncError, match="refused to restart"):
        await _client(fr).restart()

    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    down = FrigateKnownPlatesClient(
        base_url_source=lambda: "http://frigate:5000", transport=httpx.MockTransport(boom)
    )
    with pytest.raises(FrigateSyncError, match="cannot restart"):
        await down.restart()


async def test_add_is_noop_when_nothing_missing() -> None:
    fr = _FakeFrigate(CONFIG)
    assert await _client(fr).add({"wife'scar": ["abc 1234"]}) == 0
    assert fr.saves == []  # no write => no Frigate restart


async def test_numeric_plate_is_written_as_string() -> None:
    fr = _FakeFrigate("lpr:\n  known_plates: {}\n")
    await _client(fr).add({"n": ["123456"]})
    assert _load(fr.saves[0][1])["lpr"]["known_plates"] == {"n": ["123456"]}  # type: ignore[index]


@pytest.mark.parametrize(
    "text",
    ["lpr: [1, 2]\n", "lpr:\n  known_plates: [a]\n", "- a\n- b\n", ":\n  - [", "a: 1\na: 2\n"],
)
async def test_unexpected_config_shapes_are_refused(text: str) -> None:
    fr = _FakeFrigate(text)
    with pytest.raises(FrigateSyncError):
        await _client(fr).add({"n": ["AB1"]})
    assert fr.saves == []


async def test_frigate_rejecting_the_save_surfaces_an_error() -> None:
    fr = _FakeFrigate(CONFIG, save_status=400)
    with pytest.raises(FrigateSyncError, match="HTTP 400"):
        await _client(fr).add({"n": ["AB1"]})


async def test_read_returns_known_plates_or_empty() -> None:
    assert (await _client(_FakeFrigate(CONFIG)).read())["Wife'sCar"][0] == "ABC-1234"
    assert await _client(_FakeFrigate("cameras: {}\n")).read() == {}


async def test_unreachable_frigate_is_a_sync_error() -> None:
    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    client = FrigateKnownPlatesClient(
        base_url_source=lambda: "http://frigate:5000", transport=httpx.MockTransport(boom)
    )
    with pytest.raises(FrigateSyncError):
        await client.read()


# -- sync service ------------------------------------------------------------
class _MemoryFrigate:
    """Port double that reuses the real merge logic on plain dicts."""

    def __init__(self, known: dict[str, tuple[str, ...]] | None, *, configured: bool = True):
        self.known = dict(known or {})
        self._configured = configured
        self.fail = False
        self.writes = 0
        self.restart_flags: list[bool] = []  # the ``restart`` argument of each add()
        self.restarts = 0

    @property
    def is_configured(self) -> bool:
        return self._configured

    async def read(self) -> dict[str, tuple[str, ...]]:
        if self.fail:
            raise FrigateSyncError("down")
        return dict(self.known)

    async def restart(self) -> None:
        if self.fail:
            raise FrigateSyncError("down")
        self.restarts += 1

    async def add(self, wanted: Mapping[str, Sequence[str]], *, restart: bool = False) -> int:
        self.restart_flags.append(restart)
        missing = missing_known_plates(self.known, wanted)
        for label, plates in missing.items():
            self.known[label] = (*self.known.get(label, ()), *plates)
        self.writes += bool(missing)
        return sum(len(v) for v in missing.values())


@pytest.fixture
def uow_factory() -> FakeUnitOfWorkFactory:
    return FakeUnitOfWorkFactory()


def _sync(uow_factory: FakeUnitOfWorkFactory, frigate: _MemoryFrigate) -> FrigateSyncService:
    plates = PlateService(uow_factory=uow_factory, cache=FakeCache())
    transfer = PlateTransferService(uow_factory=uow_factory, plates=plates, clock=FakeClock())
    return FrigateSyncService(uow_factory=uow_factory, transfer=transfer, frigate=frigate)


async def test_sync_is_a_union_and_converges(uow_factory: FakeUnitOfWorkFactory) -> None:
    fr = _MemoryFrigate({"Wife'sCar": ("ABC-1234", "^X.*$")})
    svc = _sync(uow_factory, fr)
    # DB-only plate with a label, a disabled one, and an unlabelled one
    await svc._transfer.apply_records(
        [
            *records_from_known_plates({"bmwx1": ["CB8789PE"]})[0],
        ],
        actor_id=None,
        overwrite=False,
        source="test",
    )
    report = await svc.sync()
    assert report.status is SyncStatus.OK
    assert report.imported is not None and report.imported.created == 1  # ABC-1234 -> DB
    assert report.exported == 1  # CB8789PE -> Frigate under "bmwx1"
    assert fr.known["Wife'sCar"] == ("ABC-1234", "^X.*$")  # untouched, regex preserved
    assert fr.known["bmwx1"] == ("CB8789PE",)
    assert report.skipped_entries == ("Wife'sCar: ^X.*$",)
    names = {p.normalized_plate_number for p in uow_factory.db.plates.values()}
    assert names == {"ABC1234", "CB8789PE"}

    writes = fr.writes
    again = await svc.sync()  # second run: nothing to do, no Frigate write
    assert again.exported == 0 and again.imported is not None and again.imported.changed == 0
    assert fr.writes == writes


async def test_sync_skips_when_not_configured_and_fails_soft(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    assert (await _sync(uow_factory, _MemoryFrigate(None, configured=False)).sync()).status is (
        SyncStatus.SKIPPED
    )
    fr = _MemoryFrigate(None)
    fr.fail = True
    report = await _sync(uow_factory, fr).sync()
    assert report.status is SyncStatus.FAILED and "down" in report.detail


async def test_disabled_and_unlabelled_plates_are_not_exported(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    fr = _MemoryFrigate(None)
    svc = _sync(uow_factory, fr)
    from app.domain.values.plate_transfer import PlateRecord  # noqa: PLC0415

    await svc._transfer.apply_records(
        [
            PlateRecord(plate_number="OFF1", enabled=False, allowed_labels=("a",)),
            PlateRecord(plate_number="NOLABEL1"),
            PlateRecord(plate_number="ON1", allowed_labels=("a",)),
        ],
        actor_id=None,
        overwrite=False,
        source="test",
    )
    report = await svc.export_to_frigate()
    assert fr.known == {"a": ("ON1",)}
    assert report.unlabeled == 1


# -- saving the Frigate settings validates the connection --------------------
async def test_saving_frigate_config_fails_when_connection_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.infrastructure.connectivity import ConnectionTestResult  # noqa: PLC0415

    async def fake_test(_cfg: FrigateConfig) -> ConnectionTestResult:
        return ConnectionTestResult(False, "refused")

    stub = SimpleNamespace(test_frigate_connection=fake_test)
    with pytest.raises(ConfigError, match="refused"):
        await Container.validate_frigate_config(
            stub, FrigateConfig(frigate_base_url="http://x:5000")
        )  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="http"):
        await Container.validate_frigate_config(stub, FrigateConfig(frigate_base_url="ftp://x"))  # type: ignore[arg-type]
    # empty URL = integration off; nothing to validate
    await Container.validate_frigate_config(stub, FrigateConfig())  # type: ignore[arg-type]

    async def ok_test(_cfg: FrigateConfig) -> ConnectionTestResult:
        return ConnectionTestResult(True, "ok")

    await Container.validate_frigate_config(
        SimpleNamespace(test_frigate_connection=ok_test),  # type: ignore[arg-type]
        FrigateConfig(frigate_base_url="http://x:5000"),
    )


# -- deduplication between DB and Frigate ------------------------------------
async def test_overlap_between_db_and_frigate_is_deduplicated(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    """Same plate written differently on each side (separators, case, label case)."""
    from app.domain.values.plate_transfer import PlateRecord  # noqa: PLC0415

    fr = _MemoryFrigate({"Neighbors": ("ea 8919-ae", "CB2691PB"), "BMWX1": ("cb8789pe",)})
    svc = _sync(uow_factory, fr)
    await svc._transfer.apply_records(
        [
            PlateRecord(plate_number="EA8919AE", owner_name="admin", allowed_labels=("neighbors",)),
            PlateRecord(plate_number="CB-8789-PE", owner_name="Ann", allowed_labels=("bmwx1",)),
            PlateRecord(plate_number="CB1676TB", allowed_labels=("neighbors",)),  # DB-only
        ],
        actor_id=None,
        overwrite=False,
        source="test",
    )

    report = await svc.sync()

    # DB: no duplicates; the existing rows (and their owner data) are untouched.
    plates = {p.normalized_plate_number: p for p in uow_factory.db.plates.values()}
    assert set(plates) == {"EA8919AE", "CB8789PE", "CB1676TB", "CB2691PB"}
    assert len(uow_factory.db.plates) == 4
    assert plates["CB8789PE"].owner_name == "Ann"
    assert report.imported is not None
    assert (report.imported.created, report.imported.unchanged) == (1, 2)  # only CB2691PB is new
    # Frigate: only the DB-only plate is written; its existing spellings are kept.
    assert fr.known["Neighbors"] == ("ea 8919-ae", "CB2691PB", "CB1676TB")
    assert fr.known["BMWX1"] == ("cb8789pe",) and "bmwx1" not in fr.known
    assert report.exported == 1
    assert report.already_in_frigate == 3  # EA8919AE, CB2691PB, CB8789PE
    assert "already in DB" in report.summary() and "already in Frigate" in report.summary()


async def test_same_plate_under_two_frigate_names_is_one_db_plate(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    fr = _MemoryFrigate({"a": ("AB-123",), "b": ("ab123", "AB 123")})
    await _sync(uow_factory, fr).import_from_frigate()
    (plate,) = uow_factory.db.plates.values()
    assert plate.normalized_plate_number == "AB123"
    assert set(plate.allowed_labels) == {"a", "b"}


# -- JSON import reconciles with Frigate -------------------------------------
def _json(*plates: dict[str, object]) -> bytes:
    import json  # noqa: PLC0415

    return json.dumps({"version": 1, "plates": list(plates)}).encode()


async def test_json_import_is_deduplicated_against_frigate(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    from tests.unit.test_plate_transfer import _user  # noqa: PLC0415

    from app.domain.values.enums import Role  # noqa: PLC0415

    fr = _MemoryFrigate({"Neighbors": ("ea 8919-ae",)})
    svc = _sync(uow_factory, fr)
    result = await svc.import_json(
        _user(1, Role.ADMIN),
        _json(
            {"plate_number": "EA8919AE", "allowed_labels": ["neighbors"]},  # already in Frigate
            {"plate_number": "CB1676TB", "allowed_labels": ["neighbors"]},  # new to Frigate
        ),
    )
    assert result.report.created == 2
    assert result.frigate is not None and result.frigate.status is SyncStatus.OK
    assert result.frigate.exported == 1 and result.frigate.already_in_frigate == 1
    assert fr.known["Neighbors"] == ("ea 8919-ae", "CB1676TB")
    assert len(uow_factory.db.plates) == 2  # Frigate's copy of EA8919AE was not re-created


async def test_json_import_survives_frigate_failure_and_can_skip_it(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    from tests.unit.test_plate_transfer import _user  # noqa: PLC0415

    from app.domain.values.enums import Role  # noqa: PLC0415

    admin = _user(1, Role.ADMIN)
    fr = _MemoryFrigate(None)
    fr.fail = True
    svc = _sync(uow_factory, fr)
    result = await svc.import_json(admin, _json({"plate_number": "AB1", "allowed_labels": ["a"]}))
    assert result.report.created == 1  # import committed regardless
    assert result.frigate is not None and result.frigate.status is SyncStatus.FAILED

    skipped = await svc.import_json(admin, _json({"plate_number": "AB2"}), sync_frigate=False)
    assert skipped.frigate is None

    unconfigured = await _sync(uow_factory, _MemoryFrigate(None, configured=False)).import_json(
        admin, _json({"plate_number": "AB3"})
    )
    assert unconfigured.frigate is not None and unconfigured.frigate.status is SyncStatus.SKIPPED


async def test_read_decodes_a_json_encoded_body_served_as_text_plain() -> None:
    """Regression: Frigate served the YAML JSON-encoded with a non-JSON Content-Type, which
    parsed as one big string and failed with 'not a YAML mapping' on every sync."""
    fr = _FakeFrigate(CONFIG, json_as_plain=True)
    assert (await _client(fr).read())["Wife'sCar"] == ("ABC-1234", "^REGEX[0-9]+$")


@pytest.mark.parametrize(
    ("body", "expect"),
    [
        ("", "NoneType"),  # empty body
        ("just some words", "str"),  # not a mapping
        ("- a\n- b\n", "CommentedSeq"),  # a list
    ],
)
async def test_non_mapping_config_error_names_the_shape_but_not_the_content(
    body: str, expect: str
) -> None:
    fr = _FakeFrigate(body)
    with pytest.raises(FrigateSyncError) as exc:
        await _client(fr).read()
    msg = str(exc.value)
    assert "not a YAML mapping" in msg and expect in msg
    assert body.strip() not in msg or body == ""  # never echoes config content


async def test_quote_prefixed_non_json_is_left_to_the_yaml_parser() -> None:
    fr = _FakeFrigate('"unterminated: [')
    with pytest.raises(FrigateSyncError):
        await _client(fr).read()
