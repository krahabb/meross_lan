from typing import TYPE_CHECKING, override

from homeassistant.components import event

from .helpers import entity as mle

if TYPE_CHECKING:
    from typing import ClassVar, NotRequired, Self, Unpack

    from merossclient.protocol import types as mt


class EventEntity(mle.Entity, event.EventEntity):

    if TYPE_CHECKING:

        # HA core entity attributes:
        _attr_device_class: ClassVar[event.EventDeviceClass | None]

        class Args(mle.Entity.Args):
            device_class: NotRequired[event.EventDeviceClass]
            event_types: NotRequired[list[str]]

        def __init__(self, *args: *mle.Entity.InitArgs, **kwargs: Unpack[Args]): ...

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

    PLATFORM = event.DOMAIN
    HA_ENTITY_ATTRIBUTES = (*mle.Entity.HA_ENTITY_ATTRIBUTES, "event_types")
    DeviceClass = event.EventDeviceClass

    _attr_available = True

    def update_event(self, type: str, attributes: "mt.JsonDict"):
        """Set the new event (type) auto updating event_types if needed."""
        if type not in self.event_types:
            self.event_types.append(type)
        self._trigger_event(type, attributes)
        self.flush_state()


class EventParser(mle.ValueParser, EventEntity):

    if TYPE_CHECKING:

        class Args(EventEntity.Args, mle.ValueParser.Args):
            pass

        def __init__(self, *args: *EventEntity.InitArgs, **kwargs: Unpack[Args]): ...

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

    @override
    def set_available(self):
        # EventEntities state is 'transient' and managed through RestoreEntity in HA core
        # so we're not toggling availability
        pass

    @override
    def set_unavailable(self):
        pass

    @override
    def update_device_value(self, device_value: "mt.JsonDict", /) -> bool | None:
        # EventParser always flushes: it is meant for PUSH messages so no point in
        # gating against last value.
        self.ns_value = device_value
        # Right now this is only applied for Appliance.Hub.Sensor.Smoke where
        # we're expecting a well-formed dict:
        # {"test": {"type": 1, "timestamp": 1771072443}}.
        # This will maybe need further generalization or customization once
        # we get to use it in other parsing scenarios.
        try:
            for key, value in device_value.items():
                self.update_event(key, value)
                return True
        except (TypeError, AttributeError):
            pass


async_setup_entry = EventEntity.platform_setup_entry
