from random import randint
from typing import TYPE_CHECKING

from custom_components.meross_lan.merossclient import (
    extract_dict_payloads,
)

from . import Emulator, mc, mn

if TYPE_CHECKING:
    from typing import Final

    from custom_components.meross_lan.merossclient.protocol import (
        types as mt,
    )

    from . import EmulatorDescriptor


class FanMixin(Emulator if TYPE_CHECKING else object):

    if TYPE_CHECKING:
        _togglex_restore_channels: Final[set[int]]
        """Set of channels to be restored when turning on master togglex."""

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

        if descriptor.type.startswith("mfc"):
            self._togglex_restore_channels = set()
            self.register_state_callback(
                mn.Appliance_Control_ToggleX, self._togglex_state_callback
            )

    def _scheduler(self):
        super()._scheduler()
        ns = mn.Appliance_Control_FilterMaintenance
        if ns in self.descriptor.ability:
            for p_state in self.namespaces[ns][ns.key]:
                if randint(0, 10) == 0:
                    self.update_namespace_state(
                        ns,
                        {
                            mc.KEY_CHANNEL: p_state[mc.KEY_CHANNEL],
                            mc.KEY_LIFE: p_state[mc.KEY_LIFE] - 1,
                            mc.KEY_LMTIME: self.epoch,
                        },
                    )

    def _togglex_state_callback(
        self,
        ns: mn.Namespace,
        new_state: "mt.control.ToggleX",
        changed: "mt.JsonMapping",
    ):
        # To prevent recursion and stale data in _togglex_restore_channels, the set is
        # always cleared whenever any child toggles. The idea is to have _togglex_restore_channels
        # always empty unless master toggle is being switched off while some other is still on.
        channel = new_state[mc.KEY_CHANNEL]
        onoff = new_state[mc.KEY_ONOFF]
        if channel == 0:
            # Toggled master channel
            if onoff:
                # Restore channels. Make a copy since the set will be eventually cleared
                # while turning on child toggles
                for _channel in tuple(self._togglex_restore_channels):
                    self.update_namespace_state(
                        ns, {mc.KEY_CHANNEL: _channel, mc.KEY_ONOFF: 1}
                    )
            else:
                # Save state and turn off channels
                self._togglex_restore_channels.clear()
                for _channel_state in extract_dict_payloads(
                    self.namespaces[ns][ns.key]
                ):
                    _channel = _channel_state[mc.KEY_CHANNEL]
                    if _channel == 0:
                        continue
                    if _channel_state[mc.KEY_ONOFF]:
                        self._togglex_restore_channels.add(_channel)
                        self.update_namespace_state(
                            ns,
                            {
                                mc.KEY_CHANNEL: _channel,
                                mc.KEY_ONOFF: 0,
                            },
                        )
        else:
            # Toggled any child channel
            if onoff:
                self._togglex_restore_channels.clear()  # Prevent recursion
                self.update_namespace_state(
                    ns,
                    {
                        mc.KEY_CHANNEL: 0,
                        mc.KEY_ONOFF: 1,
                    },
                )
            else:
                master_on = False
                child_off = True
                for _channel_state in extract_dict_payloads(
                    self.namespaces[ns][ns.key]
                ):
                    _channel = _channel_state[mc.KEY_CHANNEL]
                    if _channel == 0:
                        master_on = _channel_state[mc.KEY_ONOFF]
                        continue
                    if _channel_state[mc.KEY_ONOFF]:
                        child_off = False
                        break
                if child_off and master_on:
                    self._togglex_restore_channels.clear()  # Prevent recursion
                    self.update_namespace_state(
                        ns,
                        {
                            mc.KEY_CHANNEL: 0,
                            mc.KEY_ONOFF: 0,
                        },
                    )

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
                p_state, p_changed = self.update_namespace_state(
                    mn.Appliance_Control_Fan_Config, p_channel_request
                )
                if p_changed:
                    # This would (or should actually) just merge 'maxSpeed'
                    self.update_namespace_state(
                        mn.Appliance_Control_Fan, p_channel_request
                    )
                return mc.METHOD_SETACK, {mc.KEY_CONFIG: [p_state]}
            break

        raise Exception("Malformed request")
