"""freedomCam: camera snapshots on motion, stored in your own S3-compatible bucket."""
from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change, async_track_time_interval
from homeassistant.util import dt as dt_util

from . import motion
from .const import (
    AI_NONE,
    CONF_AI_ACCOUNT_ID,
    CONF_AI_MIN_SCORE,
    CONF_AI_PROVIDER,
    CONF_AI_TOKEN,
    CONF_CAMERA_ENTITY,
    CONF_CAMERA_ID,
    CONF_INTERVAL,
    CONF_KIND,
    CONF_MANAGE_LIFECYCLE,
    CONF_MAX_PER_HOUR,
    CONF_MODE,
    CONF_MOTION_ENTITY,
    CONF_NAME,
    CONF_ONLY_WHEN_AWAY,
    CONF_PAUSE,
    CONF_PRESENCE_ENTITY,
    CONF_RETENTION_DAYS,
    CONF_SENSITIVITY,
    CONF_THUMBNAILS,
    DEFAULT_AI_MIN_SCORE,
    DEFAULT_INTERVAL,
    DEFAULT_MAX_PER_HOUR,
    DEFAULT_PAUSE,
    DEFAULT_SENSITIVITY,
    DOMAIN,
    INDEX_FLUSH_SECONDS,
    ISSUE_UNREACHABLE,
    KIND_OUTDOOR,
    MODE_IMAGE,
    QUEUE_FOLDER,
    QUEUE_MAX_BYTES,
    QUEUE_MAX_HOURS,
    SENSITIVITIES,
    SUBENTRY_CAMERA,
)
from .offline import OfflineQueue
from .s3 import S3Client, S3Error
from .storage import client_from_config
from .store import PhotoStore
from .watcher import CameraConfig, CameraWatcher, Settings

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.IMAGE, Platform.SENSOR]


@dataclass
class FreedomCamData:
    client: S3Client
    store: PhotoStore
    queue: OfflineQueue | None = None
    watchers: dict[str, CameraWatcher] = field(default_factory=dict)   # by subentry id
    manifest: list | None = None          # still to write (the storage was unreachable at startup)
    unreachable: bool = False


type FreedomCamConfigEntry = ConfigEntry[FreedomCamData]


def retention(entry: ConfigEntry) -> tuple[int, bool]:
    """(days, freedomCam manages the bucket rule). Options since 0.1.2; before, only in the setup data."""
    days = entry.options.get(CONF_RETENTION_DAYS, entry.data.get(CONF_RETENTION_DAYS, 0))
    manage = entry.options.get(CONF_MANAGE_LIFECYCLE, entry.data.get(CONF_MANAGE_LIFECYCLE, False))
    return int(days), bool(manage)


def queue_folder(hass: HomeAssistant, entry: ConfigEntry) -> Path:
    return Path(hass.config.path(QUEUE_FOLDER, entry.entry_id))


def _settings(entry: ConfigEntry) -> Settings:
    o = entry.options
    return Settings(
        pause=timedelta(seconds=max(1, int(o.get(CONF_PAUSE, DEFAULT_PAUSE)))),
        max_per_hour=int(o.get(CONF_MAX_PER_HOUR, DEFAULT_MAX_PER_HOUR)),
        presence_entity=o.get(CONF_PRESENCE_ENTITY) or None,
        thumbnails=bool(o.get(CONF_THUMBNAILS, True)),
        detection=motion.Settings(threshold_fraction=SENSITIVITIES[o.get(CONF_SENSITIVITY, DEFAULT_SENSITIVITY)]),
        ai_provider=o.get(CONF_AI_PROVIDER, AI_NONE),
        ai_account=o.get(CONF_AI_ACCOUNT_ID),
        ai_token=o.get(CONF_AI_TOKEN),
        ai_min_score=float(o.get(CONF_AI_MIN_SCORE, DEFAULT_AI_MIN_SCORE)),
    )


async def async_setup_entry(hass: HomeAssistant, entry: FreedomCamConfigEntry) -> bool:
    session = async_get_clientsession(hass)
    client = client_from_config(session, entry.data)
    store = PhotoStore(client, retention(entry)[0])
    queue = OfflineQueue(queue_folder(hass, entry), QUEUE_MAX_BYTES, QUEUE_MAX_HOURS)
    cameras = [s for s in entry.subentries.values() if s.subentry_type == SUBENTRY_CAMERA]
    manifest = [{"id": s.data[CONF_CAMERA_ID], "name": s.data[CONF_NAME], "kind": s.data.get(CONF_KIND, KIND_OUTDOOR)}
                for s in cameras]
    data = FreedomCamData(client, store, queue)
    await hass.async_add_executor_job(queue.check)
    try:
        await store.write_manifest(manifest, str(hass.config.time_zone), dt_util.now())
    except S3Error as err:
        if err.is_auth_error:
            raise ConfigEntryAuthFailed(str(err)) from err
        if not err.is_connection_error:
            raise ConfigEntryNotReady(str(err)) from err
        # Unreachable (network, blocked IPs…): run anyway, queue the photos and retry every minute
        _LOGGER.warning("Storage %s unreachable (%s): photos are queued until it is back", client.host, err)
        data.manifest = manifest
        await _set_unreachable(hass, entry, data, True)

    settings = _settings(entry)
    for sub in cameras:
        d = sub.data
        data.watchers[sub.subentry_id] = CameraWatcher(
            hass,
            CameraConfig(camera_id=d[CONF_CAMERA_ID], name=d[CONF_NAME], entity_id=d[CONF_CAMERA_ENTITY],
                         kind=d.get(CONF_KIND, KIND_OUTDOOR), mode=d.get(CONF_MODE, MODE_IMAGE),
                         motion_entity=d.get(CONF_MOTION_ENTITY) or None,
                         interval=int(d.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                         only_when_away=bool(d.get(CONF_ONLY_WHEN_AWAY, False))),
            settings, store, session, queue)
    entry.runtime_data = data

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    for watcher in data.watchers.values():
        watcher.start()
        entry.async_on_unload(watcher.stop)

    async def _flush(_now=None) -> None:
        await _catch_up(hass, entry, data)
        if not data.unreachable:            # the indexes wait in memory instead of a warning a minute
            await store.flush(dt_util.now().date())

    def _midnight(_now) -> None:            # "photos today" goes back to 0
        for watcher in data.watchers.values():
            watcher.notify()

    entry.async_on_unload(async_track_time_interval(hass, _flush, timedelta(seconds=INDEX_FLUSH_SECONDS)))
    entry.async_on_unload(async_track_time_change(hass, _midnight, hour=0, minute=0, second=1))
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def _reload(hass: HomeAssistant, entry: FreedomCamConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def _catch_up(hass: HomeAssistant, entry: FreedomCamConfigEntry, data: FreedomCamData) -> None:
    """Every minute: write the pending manifest and upload the queued photos, while the storage answers."""
    if data.manifest is not None:
        try:
            await data.store.write_manifest(data.manifest, str(hass.config.time_zone), dt_util.now())
            data.manifest = None
        except S3Error as err:
            if err.is_connection_error:
                await _set_unreachable(hass, entry, data, True)
                return
            _LOGGER.warning("Manifest not written: %s", err)
    sent = 0
    if data.queue and data.queue.has_photos:
        data.queue.has_photos = False          # before listing: a photo queued meanwhile sets it again
        for meta in await hass.async_add_executor_job(data.queue.pending):
            photo = await hass.async_add_executor_job(data.queue.load, meta)
            if photo is None:
                continue
            try:
                await data.store.save(photo.camera, photo.when, photo.jpeg, photo.labels, photo.thumb)
            except S3Error as err:
                if err.is_connection_error:
                    data.queue.has_photos = True
                    await _set_unreachable(hass, entry, data, True)
                    return
                _LOGGER.warning("Queued photo %s not uploaded, dropped: %s", meta.name, err)
            await hass.async_add_executor_job(data.queue.remove, meta)
            sent += 1
    if sent:
        _LOGGER.info("Storage reachable again: %d queued photo(s) uploaded", sent)
    if data.unreachable and data.manifest is None:
        await _set_unreachable(hass, entry, data, False)


async def _set_unreachable(hass: HomeAssistant, entry: ConfigEntry, data: FreedomCamData, down: bool) -> None:
    """A repair issue while the storage cannot be reached (it explains the Spanish football blocks)."""
    issue_id = f"{ISSUE_UNREACHABLE}_{entry.entry_id}"
    if not down:
        data.unreachable = False
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        for watcher in data.watchers.values():
            if watcher.status.error and watcher.status.error.startswith("storage unreachable"):
                watcher.status.error = None
            watcher.notify()        # always: a new snapshot may have cleared the error without telling the sensor
        return
    queued = (await hass.async_add_executor_job(data.queue.size))[0] if data.queue else 0
    data.unreachable = True
    ir.async_create_issue(
        hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_UNREACHABLE,
        translation_placeholders={"host": data.client.host, "bucket": entry.title, "queued": str(queued)})


async def async_unload_entry(hass: HomeAssistant, entry: FreedomCamConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        for watcher in entry.runtime_data.watchers.values():
            watcher.stop()
        await entry.runtime_data.store.flush(dt_util.now().date())   # do not lose the last index updates
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Removing the integration also removes the photos still waiting on disk."""
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_UNREACHABLE}_{entry.entry_id}")
    await hass.async_add_executor_job(shutil.rmtree, queue_folder(hass, entry), True)
