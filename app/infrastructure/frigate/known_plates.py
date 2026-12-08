"""Frigate ``lpr.known_plates`` adapter — reads/writes the *raw* config over HTTP.

Uses ``GET /api/config/raw`` and ``POST /api/config/save``. The YAML is edited
with a round-trip parser so comments, ordering, quoting and every other section
survive; only missing plates are appended. If ``lpr`` / ``known_plates`` are
absent (or null) they are created. A structural self-check refuses to save when
anything outside ``lpr.known_plates`` would differ from what Frigate gave us.
"""

from __future__ import annotations

import io
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

import httpx
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError

from app.core.observability import get_logger
from app.domain.policies.known_plates import missing_known_plates
from app.domain.values.results import FrigateSyncError

_log = get_logger("frigate_config")

SaveOption = Literal["saveonly", "restart"]
_MAX_CONFIG_BYTES = 2 * 1024 * 1024


def _yaml() -> YAML:
    yml = YAML(typ="rt")
    yml.preserve_quotes = True
    yml.width = 4096  # never re-wrap long lines (e.g. rtsp URLs)
    yml.default_flow_style = False
    yml.indent(mapping=2, sequence=4, offset=2)  # Frigate's documented style
    return yml


def _plain(node: Any) -> Any:
    """Comment-free, tag-free structural view used for the equality self-check."""
    if isinstance(node, Mapping):
        return {str(k): _plain(v) for k, v in node.items()}
    if isinstance(node, list | tuple):
        return [_plain(v) for v in node]
    return node


def _without_known_plates(plain: Any) -> Any:
    if isinstance(plain, dict) and isinstance(plain.get("lpr"), dict):
        lpr = {k: v for k, v in plain["lpr"].items() if k != "known_plates"}
        rest = {k: v for k, v in plain.items() if k != "lpr"}
        return {**rest, "lpr": lpr} if lpr else rest
    if isinstance(plain, dict) and plain.get("lpr") is None:
        return {k: v for k, v in plain.items() if k != "lpr"}
    return plain


def _entries(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str | int | float):
        return (str(value),)
    if isinstance(value, list):
        return tuple(str(v) for v in value if isinstance(v, str | int | float))
    return ()


def read_known_plates(data: Any) -> dict[str, tuple[str, ...]]:
    lpr = data.get("lpr") if isinstance(data, Mapping) else None
    known = lpr.get("known_plates") if isinstance(lpr, Mapping) else None
    if not isinstance(known, Mapping):
        return {}
    return {str(k): _entries(v) for k, v in known.items()}


def add_known_plates(
    data: CommentedMap, wanted: Mapping[str, Sequence[str]]
) -> tuple[int, dict[str, list[str]]]:
    """Append what's missing into the parsed document (in place); return (count, added)."""
    missing = missing_known_plates(read_known_plates(data), wanted)
    if not missing:
        return 0, {}
    lpr = data.get("lpr")
    if lpr is None:
        lpr = data["lpr"] = CommentedMap()
    elif not isinstance(lpr, CommentedMap):
        raise FrigateSyncError("Frigate config: 'lpr' is not a mapping; refusing to modify it")
    known = lpr.get("known_plates")
    if known is None:
        known = lpr["known_plates"] = CommentedMap()
    elif not isinstance(known, CommentedMap):
        raise FrigateSyncError("Frigate config: 'lpr.known_plates' is not a mapping")

    for label, plates in missing.items():
        # Compare as str: YAML may have parsed an unquoted numeric name as int.
        key = next((k for k in known if str(k) == label), None)
        current = known.get(key) if key is not None else None
        if isinstance(current, CommentedSeq):
            current.extend(plates)
        elif current is None:
            known[label if key is None else key] = CommentedSeq(plates)
        elif isinstance(current, str | int | float):
            known[key] = CommentedSeq([str(current), *plates])
        else:
            raise FrigateSyncError(
                f"Frigate config: known_plates[{label!r}] has an unexpected type"
            )
    return sum(len(v) for v in missing.values()), missing


class FrigateKnownPlatesClient:
    def __init__(
        self,
        *,
        base_url_source: Callable[[], str | None],
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._transport = transport
        self._base_url_source = base_url_source
        self._timeout = timeout_s

    @property
    def is_configured(self) -> bool:
        return bool(self._base_url_source())

    # -- port ---------------------------------------------------------------
    async def read(self) -> dict[str, tuple[str, ...]]:
        _, data = self._parse(await self._fetch_raw())
        return read_known_plates(data)

    async def add(self, wanted: Mapping[str, Sequence[str]], *, restart: bool = False) -> int:
        original = await self._fetch_raw()
        yml, data = self._parse(original)
        before = _without_known_plates(_plain(data))
        count, added = add_known_plates(data, wanted)
        if count == 0:
            return 0
        buf = io.StringIO()
        yml.dump(data, buf)
        updated = buf.getvalue()

        # Self-check: re-parse our own output; nothing outside known_plates may differ,
        # and every plate we meant to add must be present.
        _, reparsed = self._parse(updated)
        if _without_known_plates(_plain(reparsed)) != before:
            raise FrigateSyncError("refusing to save: edit would alter unrelated Frigate config")
        got = missing_known_plates(read_known_plates(reparsed), added)
        if got:
            raise FrigateSyncError("refusing to save: self-check could not find added plates")

        option: SaveOption = "restart" if restart else "saveonly"
        await self._save(updated, option)
        _log.info("frigate_known_plates_written", added=count, option=option)
        return count

    async def restart(self) -> None:
        url = f"{self._base()}/api/restart"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                resp = await client.post(url)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise FrigateSyncError(f"cannot restart Frigate: {type(exc).__name__}") from exc
        if resp.status_code >= 400:
            raise FrigateSyncError(
                f"Frigate refused to restart (HTTP {resp.status_code}): {resp.text[:200]}"
            )
        _log.info("frigate_restart_requested")

    # -- internals ----------------------------------------------------------
    def _base(self) -> str:
        base = self._base_url_source()
        if not base:
            raise FrigateSyncError("Frigate base URL is not configured")
        return base.rstrip("/")

    async def _fetch_raw(self) -> str:
        url = f"{self._base()}/api/config/raw"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                resp = await client.get(url)
                resp.raise_for_status()
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise FrigateSyncError(f"cannot read Frigate config: {type(exc).__name__}") from exc
        if len(resp.content) > _MAX_CONFIG_BYTES:
            raise FrigateSyncError("Frigate config is unexpectedly large")
        return self._unwrap(resp.text, resp.headers.get("content-type", ""))

    @staticmethod
    def _unwrap(text: str, content_type: str) -> str:
        """Frigate returns the YAML either as plain text or JSON-encoded as one string
        (``"mqtt:\\n  host: …"``), and the Content-Type does not reliably tell which — so decide
        from the body: a document that starts with a double quote is a JSON string, never a
        Frigate config (a top-level scalar is not a mapping)."""
        declared_json = "json" in content_type
        if not declared_json and not text.lstrip().startswith('"'):
            return text
        try:
            decoded = json.loads(text)
        except ValueError as exc:
            if declared_json:
                raise FrigateSyncError("Frigate returned malformed JSON for the config") from exc
            return text  # starts with a quote but is not JSON: let the YAML parser judge it
        if isinstance(decoded, str):
            return decoded
        if declared_json:
            raise FrigateSyncError("Frigate /api/config/raw returned an unexpected shape")
        return text

    @staticmethod
    def _parse(text: str) -> tuple[YAML, CommentedMap]:
        yml = _yaml()
        try:
            data = yml.load(text)
        except YAMLError as exc:
            raise FrigateSyncError("Frigate config is not valid YAML") from exc
        if not isinstance(data, CommentedMap):
            # Name the shape we got (never the content: configs hold credentials).
            raise FrigateSyncError(
                f"Frigate config is not a YAML mapping (parsed as {type(data).__name__}, "
                f"{len(text)} characters)"
            )
        return yml, data

    async def _save(self, text: str, option: SaveOption) -> None:
        url = f"{self._base()}/api/config/save"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                resp = await client.post(
                    url,
                    params={"save_option": option},
                    content=text.encode(),
                    headers={"Content-Type": "text/plain"},
                )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise FrigateSyncError(f"cannot save Frigate config: {type(exc).__name__}") from exc
        if resp.status_code >= 400:
            raise FrigateSyncError(
                f"Frigate rejected the config (HTTP {resp.status_code}): {resp.text[:200]}"
            )
