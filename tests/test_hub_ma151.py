"""
Test the mts150 valve motor sensors parsed from the hub digest (#688)
"""

from typing import TYPE_CHECKING

from custom_components.meross_lan import const as mlc
from custom_components.meross_lan.devices.hub.ms import gs559
from custom_components.meross_lan.event import EventParser
from custom_components.meross_lan.merossclient.client import Transport
from custom_components.meross_lan.merossclient.protocol import (
    const as mc,
    namespaces as mn,
)
from custom_components.meross_lan.merossclient.protocol.message import MerossMessage

from tests import const as tc, helpers

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def test_ma151_smokeAlarm_event(
    request,
    hass: "HomeAssistant",
    hamqtt_mock: helpers.HAMQTTMocker,
):

    async with (
        # helpers.MQTTHubEntryMocker(request, hass),
        helpers.DeviceContext(
            request,
            hass,
            "ma151",
            auto_poll=True,
            data={
                mlc.CONF_PROTOCOL: Transport.AUTO.value,
            },
        ) as context,
    ):
        device = context.device

        for ma151_subid in device.subdevices:
            # We're now detecting subdevs type by matching the 'id' prefix as per OMS explanation.
            if ma151_subid.startswith("1800"):
                break
        else:
            raise AssertionError("ma151 subdevice not available in provided trace")

        key = device.key
        topic_publish = mc.TOPIC_RESPONSE.format(device.id)
        topic_subscribe = mc.TOPIC_REQUEST.format(device.id)

        ns = mn.hub.Appliance_Hub_Sensor_Smoke
        message_smakealarm_event = MerossMessage.build(
            ns,
            mc.METHOD_PUSH,
            {
                ns.key: [
                    {
                        "event": {
                            "test": {"timestamp": context.emulator.epoch, "type": 1}
                        },
                        "id": ma151_subid,
                    }
                ]
            },  # actual payload actually doesn't care
            key,
            from_=topic_subscribe,
        )
        # since nothing is (yet) built at the moment, we expect this message
        # will go through all of the initialization process of ComponentApi
        # and then manage the message
        helpers.async_fire_mqtt_message(
            hass, topic_publish, message_smakealarm_event.json
        )
        # TODO: wrap this in an asynccontextmanager of its own so that it is
        # well behaving together with async_stopwarp
        context.time_mock.warp(tick=0.1)
        try:
            await hass.async_block_till_done()
        finally:
            await context.time_mock.async_stopwarp()

        entity_event = device.entities[f"{ma151_subid}_{ns.slug}__event"]
        assert isinstance(entity_event, EventParser)
