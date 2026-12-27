""""""

import asyncio
from random import randint
from typing import TYPE_CHECKING

from custom_components.meross_lan.merossclient import (
    get_element_by_key,
)
from custom_components.meross_lan.merossclient.protocol import (
    const as mc,
    namespaces as mn,
)

if TYPE_CHECKING:
    from custom_components.meross_lan.merossclient.protocol import types as mt

    from . import Emulator, EmulatorDescriptor


class GarageDoorMixin(Emulator if TYPE_CHECKING else object):

    OPENDURATION = 2
    CLOSEDURATION = 10
    # full travel time when opening: a 'close' received in the meantime just
    # stops the door midway (as many openers do when the button is pressed again)
    OPENTRAVEL = 20

    def __init__(self, descriptor: "EmulatorDescriptor", /, **kwargs):
        # channel -> time at which the door will be fully open
        self._opening_until: dict[int, float] = {}
        super().__init__(descriptor, **kwargs)

    def _scheduler(self):
        super()._scheduler()
        if self.mqtt_connected:
            # emulate the 'glitch' caused by msg200 pushing state for channel 0
            # see #428
            p_garageDoor: list = self.descriptor.digest[mc.KEY_GARAGEDOOR]
            if len(p_garageDoor) == 3:
                self.mqtt_publish_push(
                    mn.Appliance_GarageDoor_State,
                    {
                        "state": [{"channel": 0, "open": 1, "lmTime": 0}],
                        "reason": {"online": {"timestamp": self.epoch}},
                    },
                )

    def _SET_Appliance_GarageDoor_MultipleConfig(self, header, payload):
        p_channel_payload = payload[mc.KEY_CONFIG]
        p_channel_payload[mc.KEY_TIMESTAMP] = self.epoch
        p_state, p_changed = self.update_namespace_state(
            mn.Appliance_GarageDoor_MultipleConfig, p_channel_payload
        )
        if mc.KEY_DOORENABLE in p_changed:
            self.update_namespace_state(
                mn.Appliance_GarageDoor_State,
                {
                    mc.KEY_CHANNEL: p_state[mc.KEY_CHANNEL],
                    mc.KEY_DOORENABLE: p_state[mc.KEY_DOORENABLE],
                },
            )
        return mc.METHOD_SETACK, {}

    def _GET_Appliance_GarageDoor_State(self, header, payload):
        # return everything...at the moment we always query all
        p_garageDoor = self.descriptor.digest[mc.KEY_GARAGEDOOR]
        if len(p_garageDoor) == 1:
            # for msg100 we had, historically, just dict payloads
            # in this ns but now it appears as though some devices/queries
            # might return a list (#439). We'll introduce this randomness
            # here to test if meross_lan is able to manage both.
            if randint(0, 1) == 0:
                return mc.METHOD_GETACK, {mc.KEY_STATE: p_garageDoor[0]}
            else:
                return mc.METHOD_GETACK, {mc.KEY_STATE: p_garageDoor}
        else:
            return mc.METHOD_GETACK, {mc.KEY_STATE: p_garageDoor}

    def _SET_Appliance_GarageDoor_State(self, header, payload):
        p_channel_payload: "mt.garagedoor.State" = payload[mc.KEY_STATE]
        p_garageDoor = self.descriptor.digest[mc.KEY_GARAGEDOOR]
        p_channel_state = get_element_by_key(p_garageDoor, p_channel_payload)
        if (len(p_garageDoor) > 1) and (
            self.descriptor.firmware.get(mc.KEY_VERSION) == "4.2.8"
        ):
            # msg200 fw 4.2.8 acks with the state of all the channels
            # followed by a scalar 'execute' flag
            p_response = [*(dict(p) for p in p_garageDoor), 1]
        else:
            p_response = dict(p_channel_state)
            p_response[mc.KEY_EXECUTE] = 1
        request_open = p_channel_payload[mc.KEY_OPEN]
        loop = asyncio.get_event_loop()
        channel = p_channel_state[mc.KEY_CHANNEL]
        if request_open != p_channel_state[mc.KEY_OPEN]:
            if request_open:
                self._opening_until[channel] = loop.time() + self.OPENTRAVEL
            elif loop.time() < self._opening_until.pop(channel, 0):
                # stopped midway: the contact keeps reading 'open'
                return mc.METHOD_SETACK, {mc.KEY_STATE: p_response}

            def _state_update_callback():
                p_channel_state[mc.KEY_OPEN] = request_open
                if self.mqtt_connected:
                    self.mqtt_publish_push_ns(
                        mn.Appliance_GarageDoor_State, p_channel_state
                    )

            loop.call_later(
                self.OPENDURATION if request_open else self.CLOSEDURATION,
                _state_update_callback,
            )
        return mc.METHOD_SETACK, {mc.KEY_STATE: p_response}
