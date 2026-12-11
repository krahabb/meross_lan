"""Test the (delayed) registration of entities created dynamically while the
config entry is being set up (ConfigEntryManager.add_entity)."""

import asyncio
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntries
import pytest

from custom_components.meross_lan import sensor as ml_sensor
from custom_components.meross_lan.merossclient.protocol import const as mc
from custom_components.meross_lan.sensor import SensorEntity

from tests import helpers

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def test_entity_created_before_platform_setup(
    request, hass: "HomeAssistant", monkeypatch: pytest.MonkeyPatch
):
    """
    An entity created while the initial platforms forward is starting (i.e. before
    its platform is set up) is added by platform_setup_entry. The delayed registration
    must not add it a second time ('Error adding entity ... cannot be added a second
    time' which fails the test through fail_on_entity_platform_errors).
    """
    entities: list[SensorEntity] = []
    _async_forward_entry_setups = ConfigEntries.async_forward_entry_setups

    async def _patched_async_forward_entry_setups(self, entry, platforms):
        if not entities:
            # the test needs the platform to be part of the initial forward
            assert SensorEntity.PLATFORM in platforms
            entities.append(SensorEntity(0, entry.runtime_data, entity_key="test"))
        return await _async_forward_entry_setups(self, entry, platforms)

    monkeypatch.setattr(
        ConfigEntries,
        "async_forward_entry_setups",
        _patched_async_forward_entry_setups,
    )

    async with helpers.DeviceContext(
        request, hass, mc.TYPE_MTS215B, auto_poll=True
    ) as context:
        await context.time_mock.async_tick(context.device.ADD_ENTITIES_DELAY)
        assert entities[0].entity_id


async def test_entity_created_after_platform_setup(
    request, hass: "HomeAssistant", monkeypatch: pytest.MonkeyPatch
):
    """
    An entity created while the initial platforms forward is still running but after
    its platform has already been set up must be registered by the delayed registration.
    """
    entities: list[SensorEntity] = []
    _async_setup_entry = ml_sensor.async_setup_entry

    async def _patched_async_setup_entry(hass, config_entry, async_add_entities):
        await _async_setup_entry(hass, config_entry, async_add_entities)
        entities.append(SensorEntity(0, config_entry.runtime_data, entity_key="test"))

    monkeypatch.setattr(ml_sensor, "async_setup_entry", _patched_async_setup_entry)

    async with helpers.DeviceContext(
        request, hass, mc.TYPE_MTS215B, auto_poll=True
    ) as context:
        await context.time_mock.async_tick(context.device.ADD_ENTITIES_DELAY)
        assert entities[0].entity_id


async def test_entity_registration_during_platform_setup(
    request,
    hass: "HomeAssistant",
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """
    The delayed registration might trigger while the initial platforms forward is
    still running (e.g. slow platform setup). It must wait for it and not forward
    a platform which is being set up a second time.
    """
    entities: list[SensorEntity] = []
    _async_setup_entry = ml_sensor.async_setup_entry

    async def _patched_async_setup_entry(hass, config_entry, async_add_entities):
        manager = config_entry.runtime_data
        entities.append(SensorEntity(0, manager, entity_key="test"))
        # let the delayed registration trigger before the platform is set up
        context.time_mock.tick(manager.ADD_ENTITIES_DELAY)
        for _ in range(10):
            await asyncio.sleep(0)
        await _async_setup_entry(hass, config_entry, async_add_entities)

    monkeypatch.setattr(ml_sensor, "async_setup_entry", _patched_async_setup_entry)

    async with helpers.DeviceContext(request, hass, mc.TYPE_MTS215B) as context:
        await context.async_coldstart()
        await context.time_mock.async_tick(context.device.ADD_ENTITIES_DELAY)
        assert entities[0].entity_id
        assert "has already been setup" not in caplog.text
