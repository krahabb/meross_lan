from typing import TYPE_CHECKING, override

from homeassistant.components import binary_sensor

from .helpers import entity as mle

if TYPE_CHECKING:
    from typing import ClassVar, Collection, NotRequired, Self, Unpack

    from merossclient.protocol import types as mt


class BinarySensorEntity(mle.BinaryEntity, binary_sensor.BinarySensorEntity):
    """Simple 'passive' binary sensor entity."""

    if TYPE_CHECKING:

        # HA core entity attributes:
        _attr_device_class: ClassVar[binary_sensor.BinarySensorDeviceClass | None]

        class Args(mle.BinaryEntity.Args):
            device_class: NotRequired[binary_sensor.BinarySensorDeviceClass | None]

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

    PLATFORM = binary_sensor.DOMAIN
    DeviceClass = binary_sensor.BinarySensorDeviceClass


class BinarySensorParser(mle.BinaryParser, BinarySensorEntity):
    """Binary sensor entity automatically linked to namespace handling/parsing."""

    if TYPE_CHECKING:

        class Args(BinarySensorEntity.Args, mle.BinaryParser.Args):
            pass

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...


class BinarySensorSetParser(mle.ValueParser, BinarySensorEntity):
    """Binary sensor entity automatically linked to namespace handling/parsing.
    This binary sensor will compute its state by checking if the raw device value
    is contained in a predefined collection (setting False otherwise)."""

    if TYPE_CHECKING:
        _INIT_values_on: ClassVar[Collection[mt.JsonType]]
        values_on: Collection[mt.JsonType]

        class Args(BinarySensorEntity.Args, mle.ValueParser.Args):
            values_on: NotRequired[Collection[mt.JsonType]]

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

    _INIT_values_on = ()
    _AUTO_INIT = ("values_on",)

    __slots__ = mle.ValueParser._calc_slots(*_AUTO_INIT, bases=(BinarySensorEntity,))

    @override
    def set_unavailable(self):
        self.is_on = None
        super().set_unavailable()

    @override
    def update_device_value(self, device_value: "mt.JsonType", /) -> bool | None:
        if self.ns_value != device_value:
            self.ns_value = device_value
            self.is_on = device_value in self.values_on
            self.flush_state()
            return True


async_setup_entry = BinarySensorEntity.platform_setup_entry
