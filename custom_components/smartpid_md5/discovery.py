"""Build and (un)publish MQTT discovery messages for a SmartPID M5 PRO device.

This integration does not create entities itself. Instead it publishes Home
Assistant MQTT *discovery* configs (retained) to the broker; HA's built-in MQTT
integration then creates the entities and binds them to the SmartPID's own
topics. Because every topic is deterministic from the device id, the exact same
message list is used to publish (retained payload) and to clear (empty payload).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from homeassistant.components import mqtt
from homeassistant.components.mqtt.models import ReceiveMessage
from homeassistant.core import HomeAssistant, callback

from .const import (
    CHANNELS,
    DEFAULT_CH1_MAX,
    DEFAULT_CH1_MIN,
    DEFAULT_CH2_MAX,
    DEFAULT_CH2_MIN,
    DISCOVERY_PREFIX,
    MANUFACTURER,
    MODEL,
    OBJECT_ID_PREFIX,
    SETPOINT_STEP,
    TOPIC_BASE,
)

_LOGGER = logging.getLogger(__name__)

ORIGIN = {"name": "smartpid_md5"}

# How long to listen on the discovery tree when sweeping for orphaned configs.
# Retained messages arrive right after SUBSCRIBE, so a short window is enough.
ORPHAN_SCAN_SECONDS = 2.0

# Default per-channel setpoint limits, used when the caller passes none.
DEFAULT_LIMITS: dict[str, tuple[float, float]] = {
    "CH1": (DEFAULT_CH1_MIN, DEFAULT_CH1_MAX),
    "CH2": (DEFAULT_CH2_MIN, DEFAULT_CH2_MAX),
}


def _device_block(device_id: str, name: str) -> dict[str, Any]:
    return {
        "identifiers": [f"smartpidM5_pro_{device_id}"],
        "name": name,
        "manufacturer": MANUFACTURER,
        "model": MODEL,
    }


def build_discovery_messages(
    device_id: str,
    name: str,
    limits: dict[str, tuple[float, float]] | None = None,
) -> list[dict[str, Any]]:
    """Return a list of ``{"topic", "payload"}`` discovery messages.

    ``limits`` maps a channel ("CH1"/"CH2") to its ``(min, max)`` setpoint range;
    it bounds the setpoint number entity (and thus the dashboard slider + box).
    When omitted the documented per-channel maxima are used.

    Note on ``value_template`` guards: the PRO ``dynamic/CHx`` payload has two
    shapes. In *monitor* mode only ``temp``/``unit``/``runmode`` are present; the
    fields ``SP``/``mode``/``pwm``/``countdown``/``countup`` appear only in *run*
    mode. Numeric entities (``device_class``/``state_class``) resolve an absent
    field to ``none`` — ``{{ value_json.x if value_json.x is defined else none }}``
    — which HA reads as *unknown*; an empty string would be an invalid numeric
    state and get logged and rejected. Text-only fields keep ``default('')``.

    Every entity also carries a deterministic ``default_entity_id``
    (``<component>.smartpid_<slug>``) so the bundled dashboard can reference
    stable entity_ids. (Current HA ignores the older ``object_id`` discovery key.)
    """
    limits = limits or DEFAULT_LIMITS
    base = f"{TOPIC_BASE}/{device_id}"
    dev_ident = f"smartpidM5_pro_{device_id}"
    device = _device_block(device_id, name)
    status_topic = f"{base}/status"
    cmd_topic = f"{base}/commands"
    messages: list[dict[str, Any]] = []

    def add(component: str, slug: str, payload: dict[str, Any]) -> None:
        # ``default_entity_id`` pins the entity_id deterministically (so the
        # bundled dashboard can reference stable ids). It must be the *full*
        # dotted entity_id — HA does ``default_entity_id.partition(".")`` and uses
        # the part after the dot, so a bare object id would yield an empty
        # object_id and silently break every entity. The legacy ``object_id`` key
        # this replaced is ignored by current HA MQTT discovery.
        full = {
            **payload,
            "unique_id": f"{dev_ident}_{slug}",
            "default_entity_id": f"{component}.{OBJECT_ID_PREFIX}_{slug}",
            "device": device,
            "origin": ORIGIN,
        }
        topic = f"{DISCOVERY_PREFIX}/{component}/{dev_ident}/{slug}/config"
        messages.append({"topic": topic, "payload": full})

    # ---- per-channel entities (CH1 / CH2) --------------------------------
    for ch in CHANNELS:
        cl = ch.lower()
        dyn = f"{base}/dynamic/{ch}"
        ch_min, ch_max = limits.get(ch, DEFAULT_LIMITS[ch])

        add("sensor", f"{cl}_temp", {
            "name": f"{ch} Temperature",
            "state_topic": dyn,
            "value_template": "{{ value_json.temp if value_json.temp is defined else none }}",
            "unit_of_measurement": "°C",
            "device_class": "temperature",
            "state_class": "measurement",
        })
        add("sensor", f"{cl}_setpoint_state", {
            "name": f"{ch} Setpoint (readback)",
            "state_topic": dyn,
            "value_template": "{{ value_json.SP if value_json.SP is defined else none }}",
            "unit_of_measurement": "°C",
            "device_class": "temperature",
        })
        add("sensor", f"{cl}_pwm", {
            "name": f"{ch} Power",
            "state_topic": dyn,
            "value_template": "{{ value_json.pwm if value_json.pwm is defined else none }}",
            "unit_of_measurement": "%",
            "state_class": "measurement",
            "icon": "mdi:fire",
        })
        add("sensor", f"{cl}_mode", {
            "name": f"{ch} Mode",
            "state_topic": dyn,
            "value_template": "{{ value_json.mode | default('') }}",
            "icon": "mdi:thermostat",
        })
        add("sensor", f"{cl}_runmode", {
            "name": f"{ch} Run Mode",
            "state_topic": dyn,
            "value_template": "{{ value_json.runmode | default('') }}",
            "icon": "mdi:play-circle-outline",
        })
        add("sensor", f"{cl}_countdown", {
            "name": f"{ch} Countdown",
            "state_topic": dyn,
            "value_template": "{{ value_json.countdown if value_json.countdown is defined else none }}",
            "unit_of_measurement": "s",
            "device_class": "duration",
        })
        add("sensor", f"{cl}_countup", {
            "name": f"{ch} Countup",
            "state_topic": dyn,
            "value_template": "{{ value_json.countup if value_json.countup is defined else none }}",
            "unit_of_measurement": "s",
            "device_class": "duration",
        })
        add("number", f"{cl}_setpoint", {
            "name": f"{ch} Setpoint",
            "state_topic": dyn,
            "value_template": "{{ value_json.SP if value_json.SP is defined else none }}",
            "command_topic": cmd_topic,
            "command_template": '{"' + ch + ' SP": {{ value }} }',
            "min": ch_min,
            "max": ch_max,
            "step": SETPOINT_STEP,
            "mode": "box",
            "unit_of_measurement": "°C",
            "device_class": "temperature",
        })
        add("select", f"{cl}_profile", {
            "name": f"{ch} Profile",
            "command_topic": cmd_topic,
            "command_template": '{"' + ch + ' profile": {{ value }} }',
            "options": [str(i) for i in range(1, 11)],
            "icon": "mdi:format-list-numbered",
        })
        add("switch", f"{cl}_run", {
            "name": f"{ch} Run",
            "state_topic": dyn,
            "value_template": (
                "{{ 'OFF' if value_json.runmode | default('monitor') == 'monitor' "
                "else 'ON' }}"
            ),
            "state_on": "ON",
            "state_off": "OFF",
            "command_topic": cmd_topic,
            "payload_on": json.dumps({f"{ch} profile": 1, "start": "standard"}),
            "payload_off": json.dumps({"stop": True}),
            "icon": "mdi:power",
        })

    # ---- device-level diagnostic + event entities (once) -----------------
    add("sensor", "ip", {
        "name": "IP Address",
        "state_topic": status_topic,
        "value_template": "{{ value_json.client | default('') }}",
        "entity_category": "diagnostic",
        "icon": "mdi:ip-network",
    })
    add("sensor", "ssid", {
        "name": "Wi-Fi SSID",
        "state_topic": status_topic,
        "value_template": "{{ value_json.SSID | default('') }}",
        "entity_category": "diagnostic",
        "icon": "mdi:wifi",
    })
    add("sensor", "serial", {
        "name": "Serial",
        "state_topic": status_topic,
        "value_template": "{{ value_json.serial | default('') }}",
        "entity_category": "diagnostic",
        "icon": "mdi:identifier",
    })
    add("sensor", "event_standard", {
        "name": "Last Event (standard)",
        "state_topic": f"{base}/events/standard",
        "value_template": "{{ value_json.event | default('') }}",
        "icon": "mdi:message-alert-outline",
    })
    add("sensor", "event_advanced", {
        "name": "Last Event (advanced)",
        "state_topic": f"{base}/events/advanced",
        "value_template": "{{ value_json.event | default('') }}",
        "icon": "mdi:message-alert-outline",
    })

    return messages


async def async_publish_discovery(
    hass: HomeAssistant, messages: list[dict[str, Any]]
) -> None:
    """Publish each discovery config retained so HA (re)discovers it on restart."""
    for msg in messages:
        await mqtt.async_publish(
            hass, msg["topic"], json.dumps(msg["payload"]), qos=0, retain=True
        )


async def async_clear_discovery(
    hass: HomeAssistant, messages: list[dict[str, Any]]
) -> None:
    """Remove the discovery configs from the broker.

    A zero-byte payload published with ``retain=True`` clears the broker's
    retained message (per the MQTT spec) and makes HA drop the entity. Publishing
    empty *without* retain would only remove it live, leaving the old retained
    config to be replayed on the next restart.
    """
    for msg in messages:
        await mqtt.async_publish(hass, msg["topic"], "", qos=0, retain=True)


async def async_clean_orphan_discovery(
    hass: HomeAssistant,
    device_id: str,
    keep_topics: set[str],
    scan_seconds: float = ORPHAN_SCAN_SECONDS,
) -> list[str]:
    """Clear retained discovery configs for this device that we no longer own.

    Self-healing cleanup. Earlier integration attempts — the old init script, this
    integration's own earlier layouts — may have left retained
    ``homeassistant/.../config`` topics for the *same* device under a different
    shape, e.g. the flat ``homeassistant/sensor/smartpidM5_pro_<id>_ch1_temp/config``.
    Those are never touched by the deterministic publish/clear path, so they linger
    as ghost entities that a reinstall cannot remove.

    This briefly subscribes to the discovery tree, collects every retained config
    topic that references this device's identifier, and clears (empty retained
    payload) any that is not in ``keep_topics`` — the exact set this version
    currently publishes. Only topics carrying ``smartpidM5_pro_<device_id>`` are
    ever cleared, so no other integration's discovery is affected. Best-effort: any
    broker error is logged, never raised. Returns the list of cleared topics.
    """
    dev_ident = f"smartpidM5_pro_{device_id}"
    found: set[str] = set()

    @callback
    def _collect(msg: ReceiveMessage) -> None:
        # Only retained, non-empty configs count: an empty retained payload is
        # already a tombstone, and non-retained traffic is not a stored config.
        if (
            msg.retain
            and msg.payload
            and dev_ident in msg.topic
            and msg.topic.endswith("/config")
        ):
            found.add(msg.topic)

    try:
        unsubscribe = await mqtt.async_subscribe(
            hass, f"{DISCOVERY_PREFIX}/#", _collect, qos=0
        )
    except Exception:  # noqa: BLE001 - cleanup is best-effort, never break setup
        _LOGGER.warning(
            "Self-heal: could not subscribe to discovery tree; skipping orphan sweep",
            exc_info=True,
        )
        return []

    try:
        await asyncio.sleep(scan_seconds)
    finally:
        unsubscribe()

    orphans = sorted(found - keep_topics)
    for topic in orphans:
        try:
            await mqtt.async_publish(hass, topic, "", qos=0, retain=True)
        except Exception:  # noqa: BLE001 - keep clearing the rest
            _LOGGER.warning(
                "Self-heal: failed to clear orphan topic %s", topic, exc_info=True
            )

    if orphans:
        _LOGGER.info(
            "Self-heal: cleared %d orphaned SmartPID discovery topic(s) for %s: %s",
            len(orphans),
            device_id,
            ", ".join(orphans),
        )
    return orphans
