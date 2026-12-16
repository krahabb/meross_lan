from random import randint
from typing import TYPE_CHECKING

from . import Emulator, mc, mn

if TYPE_CHECKING:
    from . import EmulatorDescriptor


class FanMixin(Emulator if TYPE_CHECKING else object):

    NAMESPACES_DEFAULT: "Emulator.NSDefault" = {
        mn.Appliance_Control_Fan_Config: (
            Emulator.NSDefaultMode.MixOut,
            {mc.KEY_CHANNEL: 2, mc.KEY_MAXSPEED: 3},
        ),
        mn.Appliance_Control_FilterMaintenance: (
            Emulator.NSDefaultMode.MixOut,
            {mc.KEY_CHANNEL: 0, mc.KEY_LIFE: 100, mc.KEY_LMTIME: 0},
        ),
    }

    def __init__(self, descriptor: "EmulatorDescriptor", **kwargs):
        super().__init__(descriptor, **kwargs)

        if mc.KEY_FAN not in descriptor.digest:
            # map100
            self.init_namespace_state(
                mn.Appliance_Control_Fan,
                Emulator.NSDefaultMode.MixOut,
                {mc.KEY_CHANNEL: 0, mc.KEY_SPEED: 0, mc.KEY_MAXSPEED: 4},
            )

    def _scheduler(self):
        super()._scheduler()
        ns_name = mn.Appliance_Control_FilterMaintenance
        if ns_name in self.descriptor.ability:
            if lifedec := randint(0, 1):
                p_payload = self.namespaces[ns_name]
                p_payload_channel = p_payload[mc.KEY_FILTER][0]
                life = p_payload_channel[mc.KEY_LIFE]
                p_payload_channel[mc.KEY_LIFE] = life - lifedec
                p_payload_channel[mc.KEY_LMTIME] = self.epoch
                if self.mqtt_connected:
                    self.mqtt_publish_push(ns_name, p_payload)

    def _SET_Appliance_Control_Fan(self, header, payload):
        # We need to override default behavior since any valid update
        # on this ns should auto toggle on the corresponding channel
        for p_channel_request in payload[mc.KEY_FAN]:
            # Ensure we're mapping to the fan channel (2 on mfc100)
            channel = p_channel_request[mc.KEY_CHANNEL]
            if p_channel_request[mc.KEY_SPEED] < 1:
                p_channel_request[mc.KEY_SPEED] = 1
            self.update_namespace_state(mn.Appliance_Control_Fan, p_channel_request)
            # Auto toggle on
            self.update_namespace_state(
                mn.Appliance_Control_ToggleX,
                {
                    mc.KEY_CHANNEL: channel,
                    mc.KEY_ONOFF: 1,
                },
            )
            if channel != 0:
                # Update also main toggle state in mfc100 (TODO: install an automation to manage ToggleXes)
                self.update_namespace_state(
                    mn.Appliance_Control_ToggleX,
                    {
                        mc.KEY_CHANNEL: 0,
                        mc.KEY_ONOFF: 1,
                    },
                )

            return mc.METHOD_SETACK, {}

        raise Exception("Malformed request")

    def _SET_Appliance_Control_Fan_Config(self, header, payload):

        for p_channel_request in payload[mc.KEY_CONFIG]:
            max_speed = p_channel_request[mc.KEY_MAXSPEED]
            if max_speed in (3, 4):
                _, p_changed = self.update_namespace_state(
                    mn.Appliance_Control_Fan_Config, p_channel_request
                )
                if p_changed:
                    # This would (or should actually) just merge 'maxSpeed'
                    self.update_namespace_state(
                        mn.Appliance_Control_Fan, p_channel_request
                    )
                return mc.METHOD_SETACK, {}
            break

        raise Exception("Malformed request")
