"""Todo Flow - todo lists plus a grocery area that learns your categories.

The integration does three things: serves the Lovelace card, persists what the
household has taught the grocery categorizer, and exposes that over websocket
so every device shares it.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components import frontend, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CARD_URL,
    DOMAIN,
    EVENT_UPDATED,
    STORAGE_KEY,
    STORAGE_VERSION,
    VERSION,
)

_LOGGER = logging.getLogger(__name__)


def _empty() -> dict[str, Any]:
    return {
        "overrides": {},
        "tok": {},
        "stores": {},
        "pantry": {},
        "thaw": {},
        "settings": {"cat_order": []},
    }


class TodoFlowStore:
    """Learned grocery data + settings, persisted in .storage."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, Any] = _empty()

    async def async_load(self) -> None:
        loaded = await self._store.async_load()
        if isinstance(loaded, dict):
            base = _empty()
            base.update({k: loaded[k] for k in base if k in loaded})
            self.data = base

    def _save(self) -> None:
        self._store.async_delay_save(lambda: self.data, 1)
        self.hass.bus.async_fire(EVENT_UPDATED)

    def _bump(self, feats: list[str], cat: str, delta: int) -> None:
        tok = self.data["tok"]
        for f in feats:
            entry = tok.setdefault(f, {})
            n = entry.get(cat, 0) + delta
            if n <= 0:
                entry.pop(cat, None)
                if not entry:
                    tok.pop(f, None)
            else:
                entry[cat] = n

    def learn(self, norm: str, feats: list[str], cat: str) -> None:
        old = self.data["overrides"].get(norm)
        if old and old != cat:
            self._bump(feats, old, -1)
        self.data["overrides"][norm] = cat
        if old != cat:
            self._bump(feats, cat, 1)
        self._save()

    def forget(self, norm: str, feats: list[str]) -> None:
        old = self.data["overrides"].pop(norm, None)
        if old:
            self._bump(feats, old, -1)
            self._save()

    def set_settings(self, settings: dict[str, Any]) -> None:
        order = settings.get("cat_order", [])
        if isinstance(order, list):
            self.data["settings"]["cat_order"] = [str(k) for k in order][:32]
            self._save()

    def learn_store(self, norm: str, store: str) -> None:
        stores = self.data["stores"]
        if store == "any":
            stores.pop(norm, None)
        else:
            stores[norm] = store
        self._save()

    def set_pantry(self, norm: str, value: int | None) -> None:
        pantry = self.data["pantry"]
        if value is None:
            pantry.pop(norm, None)
        else:
            pantry[norm] = 1 if value else 0
        self._save()

    def set_thaw(self, key: str, value: bool) -> None:
        """Remember that a frozen item is thawing. Keys start with the meal date."""
        thaw = self.data["thaw"]
        cutoff = (dt_util.now().date() - timedelta(days=2)).isoformat()
        for old in [k for k in thaw if k[:10] < cutoff]:
            thaw.pop(old, None)
        if value:
            thaw[key] = 1
        else:
            thaw.pop(key, None)
        self._save()

    def reset_learning(self) -> None:
        self.data["overrides"] = {}
        self.data["tok"] = {}
        self.data["stores"] = {}
        self._save()


def _store(hass: HomeAssistant) -> TodoFlowStore:
    return hass.data[DOMAIN]


@websocket_api.websocket_command({vol.Required("type"): "todo_flow/get_data"})
@websocket_api.async_response
async def ws_get_data(hass: HomeAssistant, connection, msg) -> None:
    connection.send_result(msg["id"], _store(hass).data)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "todo_flow/learn",
        vol.Required("norm"): vol.All(str, vol.Length(min=1, max=120)),
        vol.Required("tokens"): [vol.All(str, vol.Length(max=120))],
        vol.Required("category"): vol.All(str, vol.Length(min=1, max=32)),
    }
)
@websocket_api.async_response
async def ws_learn(hass: HomeAssistant, connection, msg) -> None:
    _store(hass).learn(msg["norm"], msg["tokens"][:32], msg["category"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "todo_flow/forget",
        vol.Required("norm"): vol.All(str, vol.Length(min=1, max=120)),
        vol.Required("tokens"): [vol.All(str, vol.Length(max=120))],
    }
)
@websocket_api.async_response
async def ws_forget(hass: HomeAssistant, connection, msg) -> None:
    _store(hass).forget(msg["norm"], msg["tokens"][:32])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "todo_flow/set_settings",
        vol.Required("settings"): dict,
    }
)
@websocket_api.async_response
async def ws_set_settings(hass: HomeAssistant, connection, msg) -> None:
    _store(hass).set_settings(msg["settings"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "todo_flow/learn_store",
        vol.Required("norm"): vol.All(str, vol.Length(min=1, max=120)),
        vol.Required("store"): vol.In(["any", "costco", "walmart", "ht", "local"]),
    }
)
@websocket_api.async_response
async def ws_learn_store(hass: HomeAssistant, connection, msg) -> None:
    _store(hass).learn_store(msg["norm"], msg["store"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "todo_flow/set_pantry",
        vol.Required("norm"): vol.All(str, vol.Length(min=1, max=120)),
        vol.Required("value"): vol.Any(None, int),
    }
)
@websocket_api.async_response
async def ws_set_pantry(hass: HomeAssistant, connection, msg) -> None:
    _store(hass).set_pantry(msg["norm"], msg["value"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "todo_flow/set_thaw",
        vol.Required("key"): vol.All(str, vol.Length(min=11, max=200)),
        vol.Required("value"): bool,
    }
)
@websocket_api.async_response
async def ws_set_thaw(hass: HomeAssistant, connection, msg) -> None:
    _store(hass).set_thaw(msg["key"], msg["value"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "todo_flow/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection, msg) -> None:
    """Live updates for every user. Home Assistant only lets admins subscribe to custom events."""

    @callback
    def forward(_event) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], {"updated": True}))

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(EVENT_UPDATED, forward)
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "todo_flow/mealie_entry"})
@websocket_api.async_response
async def ws_mealie_entry(hass: HomeAssistant, connection, msg) -> None:
    """Tell the card which Mealie config entry to call, if Mealie is set up."""
    entries = hass.config_entries.async_entries("mealie")
    connection.send_result(msg["id"], {"entry_id": entries[0].entry_id if entries else None})


@websocket_api.websocket_command({vol.Required("type"): "todo_flow/reset_learning"})
@websocket_api.async_response
async def ws_reset(hass: HomeAssistant, connection, msg) -> None:
    _store(hass).reset_learning()
    connection.send_result(msg["id"])


async def _async_register_resource(hass: HomeAssistant) -> bool:
    """Register the card as a dashboard resource.

    Dashboard resources are loaded before the dashboard draws its cards, so the
    card is always defined in time. The older "extra JS" route can finish after
    the dashboard has already drawn, which shows a red "Configuration error" on
    slow screens. Returns False when resources are not editable (YAML mode) so
    the caller can fall back.
    """
    try:
        from homeassistant.components.lovelace.const import LOVELACE_DATA
    except ImportError:
        return False
    data = hass.data.get(LOVELACE_DATA)
    resources = getattr(data, "resources", None)
    if resources is None or not hasattr(resources, "async_create_item"):
        return False
    url = f"{CARD_URL}?v={VERSION}"
    try:
        if not getattr(resources, "loaded", True):
            await resources.async_load()
            resources.loaded = True
        mine = [i for i in resources.async_items() if str(i.get("url", "")).split("?")[0] == CARD_URL]
        if not mine:
            await resources.async_create_item({"res_type": "module", "url": url})
        else:
            if mine[0].get("url") != url:
                await resources.async_update_item(mine[0]["id"], {"res_type": "module", "url": url})
            for extra in mine[1:]:
                await resources.async_delete_item(extra["id"])
    except Exception:  # noqa: BLE001 - never block setup over a resource entry
        _LOGGER.warning("Todo Flow could not register its dashboard resource", exc_info=True)
        return False
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    store = TodoFlowStore(hass)
    await store.async_load()
    hass.data[DOMAIN] = store

    www = Path(__file__).parent / "www" / "todo-flow.js"
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(www), cache_headers=True)]
    )
    if not await _async_register_resource(hass):
        frontend.add_extra_js_url(hass, f"{CARD_URL}?v={VERSION}")

    for cmd in (
        ws_get_data,
        ws_learn,
        ws_forget,
        ws_set_settings,
        ws_learn_store,
        ws_set_pantry,
        ws_set_thaw,
        ws_subscribe,
        ws_mealie_entry,
        ws_reset,
    ):
        websocket_api.async_register_command(hass, cmd)

    _LOGGER.info("Todo Flow %s loaded", VERSION)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.pop(DOMAIN, None)
    return True
