from typing import TYPE_CHECKING

from homeassistant.components import update
from homeassistant.exceptions import HomeAssistantError

from .helpers.entity import Entity
from .merossclient.protocol import namespaces as mn

if TYPE_CHECKING:
    from typing import ClassVar, Final, NotRequired, Unpack

    from .helpers.device import BaseDevice, Device
    from .merossclient.cloudapi import LatestVersionType


class UpdateEntity(Entity, update.UpdateEntity):
    if TYPE_CHECKING:
        parent: Final[Device]  # type: ignore[override]
        device: Final[BaseDevice]  # type: ignore
        """The PhysicalDevice associated with this entity. Could be either a subdevice or a plain device."""
        latest_version_info: (
            LatestVersionType | None
        )  # latest firmware version available for the device (if any).
        # HA core entity attributes:
        installed_version: str | None
        latest_version: str | None
        release_summary: str | None

    PLATFORM = update.DOMAIN
    DeviceClass = update.UpdateDeviceClass
    EntityFeature = update.UpdateEntityFeature

    _INIT_entity_key = "firmware_update"

    _attr_device_class = update.UpdateDeviceClass.FIRMWARE
    _attr_entity_category = Entity.EntityCategory.DIAGNOSTIC

    __slots__ = (
        "device",
        "latest_version_info",
        "installed_version",
        "latest_version",
        "release_summary",
        "supported_features",
        "title",
    )

    def __init__(
        self, device: "BaseDevice", parent: "Device", supports_install: bool, /
    ):
        # We're now totally disabling UpdateEntity features agreeing with Meross Support
        # until a new cloud api is released (actually under development - likely due in 2027Q1-Q2).
        # Current meross_lan code is left almost untouched with this class behaving much like a 'mock'
        # so that we don't need to patch existing code (or just patch it the less)
        # Related code patches are marked UPDATEENTITY_PATCH
        raise NotImplementedError("UpdateEntity has been disabled in meross_lan")
        self.device = device
        self.latest_version_info = None
        self.title = device.display_name
        self.installed_version = device.descriptor.fw_version
        self.latest_version = None
        self.release_summary = None
        self.supported_features = (
            update.UpdateEntityFeature.INSTALL
            if supports_install
            else update.UpdateEntity._attr_supported_features
        )
        Entity.__init__(
            self,
            device.id if device is not parent else None,
            parent,
            device_info=None,
            name=device.display_name,  # Useful when not linking to a device (#782)
        )

    def supports_install(self, enable: bool, /):
        _feature_install = update.UpdateEntityFeature.INSTALL
        if enable:
            if _feature_install not in self.supported_features:
                self.supported_features |= _feature_install
                self.flush_state()
        else:
            if _feature_install in self.supported_features:
                self.supported_features &= ~_feature_install
                self.flush_state()

    def update_latest_version(self, latest_version_info: "LatestVersionType | None"):
        self.latest_version_info = latest_version_info
        self.refresh_state()

    def refresh_state(self):
        """Called when the descriptor changes (like hw/fw fixes/refreshes)"""
        if self.latest_version_info:
            self.installed_version, self.latest_version, self.release_summary = (
                self.device.descriptor.get_upgrade_info(self.latest_version_info)
            )
        else:
            self.installed_version = self.latest_version = (
                self.device.descriptor.fw_version
            )
        self.flush_state()

    async def async_install(self, *args, **kwargs):
        device = self.device
        if not device.is_connected:
            raise HomeAssistantError("Device is offline")
        if not self.latest_version_info:
            raise HomeAssistantError("No upgrade available")
        upgrade_payload = device.descriptor.get_upgrade_payload(
            self.latest_version_info
        )
        if not upgrade_payload:
            raise HomeAssistantError("No upgrade available")
        await device.async_request(
            *mn.Appliance_Control_Upgrade.request_set(upgrade_payload),
        )


async_setup_entry = UpdateEntity.platform_setup_entry
