from functools import cached_property
from typing import TYPE_CHECKING, override

from homeassistant.components import switch

from . import const as mlc
from .helpers import entity as mle
from .merossclient import extract_dict_payloads
from .merossclient.device.handler import NamespaceHandler
from .merossclient.protocol import const as mc, namespaces as mn

if TYPE_CHECKING:
    from typing import ClassVar, NotRequired, Unpack

    from .helpers.device import Device


class SwitchEntity(mle.BinaryEntity, switch.SwitchEntity):
    """ """

    if TYPE_CHECKING:

        # HA core entity attributes:
        _attr_device_class: ClassVar[switch.SwitchDeviceClass | None]

        class Args(mle.BinaryEntity.Args):
            device_class: NotRequired[switch.SwitchDeviceClass | None]

    PLATFORM = switch.DOMAIN
    DeviceClass = switch.SwitchDeviceClass

    # HA core entity attributes:
    _attr_device_class = switch.SwitchDeviceClass.SWITCH
    _attr_entity_category = mle.BinaryEntity.EntityCategory.CONFIG


class EmulatedSwitch(SwitchEntity.RestoreEntity, SwitchEntity):
    """
    Switch entity not related to any device feature but used to configure
    behaviors for meross_lan entities.
    """

    async def async_added_to_hass(self):
        with self.exception_warning("restoring previous state"):
            if restored_state := self._async_get_restored_data():
                self.is_on = restored_state.state.state == mlc.hac.STATE_ON
        await SwitchEntity.async_added_to_hass(self)

    @override
    async def async_turn_on(self, **kwargs):
        self.update_boolean_value(True)

    @override
    async def async_turn_off(self, **kwargs):
        self.update_boolean_value(False)


class SwitchParser(mle.BinaryParser, SwitchEntity):
    """Generic switch entity for meross_lan devices.
    This class is 'ready to use' for most of the devices toggleable features.
    It just need to be configured and linked to a proper ns/channel/key_value in order to work.
    """

    pass


class PhysicalLockSwitch(SwitchParser):

    _attr_name = "Lock"

    @cached_property
    def unique_id(self) -> str | None:
        return f"{self.parent.id}_{self.index.slug}_lock"  # LEGACY


class Toggle(SwitchParser):

    # HA core entity attributes:
    _attr_device_class = SwitchEntity.DeviceClass.OUTLET
    _attr_name = None  # primary entity for the device (HA core semantic)
    _attr_entity_category = None

    @cached_property
    def unique_id(self) -> str | None:
        return f"{self.parent.id}_0"  # LEGACY


class ToggleX(SwitchParser):

    # HA core entity attributes:
    _attr_device_class = SwitchEntity.DeviceClass.OUTLET
    _attr_name = None  # primary entity for the device (HA core semantic)
    _attr_entity_category = None

    @cached_property
    def unique_id(self) -> str | None:
        return f"{self.parent.id}_{self.index.slug}"  # LEGACY

    @classmethod
    @override
    def namespace_init(
        cls,
        ns: mn.Namespace,
        device: "Device",
        /,
        **kwargs: "Unpack[NamespaceHandler.Args]",
    ):
        # We don't initialize every channel here since the digest reported channels
        # might be mapped to more specialized entities:
        # this is true for lights, garageDoor and fan though.
        # When this happens we link the ToggleX ns to that more specialized parser entity
        # and we shouldnt build a ToggleX.
        # BEWARE: this ns registration must be done before those others in order to properly
        # link the channels and/or setup the correct entities.
        # Also, some device classes have unknown behavior for the ToggleX feature and having a
        # somewhat standard handling is just useless and prone to 'unsolicited' warnings (for example
        # some mrs100 reports namespace in abilities but the payload format is pretty 'out of standard'
        # being reported as a plain {"channel": 0} without the 'togglex' root key).
        ability = device.descriptor.ability
        if (mn.Appliance_GarageDoor_State in ability) or (
            mn.Appliance_RollerShutter_State in ability
        ):
            return device.FACTORY_IGNORE.build(ns, device)

        digest = device.descriptor.digest
        ns_digest = ns.get_digest(digest)
        channels = {togglex[mc.KEY_CHANNEL] for togglex in ns_digest}
        for _key in (mc.KEY_FAN, mc.KEY_LIGHT):
            if _key in digest:
                for _key_digest in extract_dict_payloads(digest[_key]):
                    try:
                        channels.remove(_key_digest[mc.KEY_CHANNEL])
                    except KeyError:
                        pass
        # the fan controller 'map100' doesn't expose a fan in digest but it has one at channel 0
        if (mn.Appliance_Control_Fan in ability) and (mc.KEY_FAN not in digest):
            try:
                channels.remove(0)
            except KeyError:
                pass

        kwargs["parser_class"] = ToggleX
        kwargs["channels"] = channels
        nh = NamespaceHandler(ns, device, **kwargs)
        if device.descriptor.is_refoss:
            nh.polling_request = mn.PayloadType.DICT_IDX_65535.build_get(nh.id)
        return nh


async_setup_entry = SwitchEntity.platform_setup_entry
