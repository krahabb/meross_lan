from functools import cached_property
from typing import TYPE_CHECKING, override

from homeassistant import const as hac
from homeassistant.components import sensor

from .helpers import entity as mle
from .merossclient.client import Transport
from .merossclient.protocol import const as mc
from .merossclient.protocol.message import json_dumps

if TYPE_CHECKING:
    from typing import (
        Any,
        ClassVar,
        Final,
        Never,
        NotRequired,
        Self,
        Unpack,
    )

    from homeassistant.helpers.typing import StateType

    from .helpers.device import Device
    from .helpers.mqtt_profile import MQTTConnection
    from .merossclient.client import AbstractClient
    from .merossclient.protocol.types import JsonMapping


class SensorEntity(mle.NumericEntity, sensor.SensorEntity):
    """Base wrapper around HA core SensorEntity."""

    if TYPE_CHECKING:

        DEVICE_CLASS_TEMPERATURE_DELTA: Final[sensor.SensorDeviceClass]
        # HA core entity attributes:
        _attr_device_class: ClassVar[sensor.SensorDeviceClass | None]
        _attr_suggested_display_precision: ClassVar[int | None]
        device_class: sensor.SensorDeviceClass | None

        type InitArgs = mle.NumericEntity.InitArgs

        class Args(mle.NumericEntity.Args):
            device_class: NotRequired[sensor.SensorDeviceClass | None]  # Override
            state_class: NotRequired[sensor.SensorStateClass | None]
            suggested_display_precision: NotRequired[int]

        def __init__(self, *args: *InitArgs, **kwargs: Unpack[Args]): ...

    PLATFORM = sensor.DOMAIN
    HA_ENTITY_ATTRIBUTES = (
        *mle.NumericEntity.HA_ENTITY_ATTRIBUTES,
        "state_class",
        "suggested_display_precision",
    )
    DeviceClass = sensor.SensorDeviceClass
    StateClass = sensor.SensorStateClass

    # HA core compatibility layer for NumberDeviceClass.TEMPERATURE_DELTA (HA core 2025.10 misses that)
    DEVICE_CLASS_TEMPERATURE_DELTA = getattr(
        DeviceClass, "TEMPERATURE_DELTA", DeviceClass.TEMPERATURE
    )

    mle.NumericEntity.DEVICECLASS_TO_UNIT_MAP = {
        None: None,
        DeviceClass.POWER: hac.UnitOfPower.WATT,
        DeviceClass.CURRENT: hac.UnitOfElectricCurrent.AMPERE,
        DeviceClass.VOLTAGE: hac.UnitOfElectricPotential.VOLT,
        DeviceClass.ENERGY: hac.UnitOfEnergy.WATT_HOUR,
        DeviceClass.TEMPERATURE: hac.UnitOfTemperature.CELSIUS,
        DEVICE_CLASS_TEMPERATURE_DELTA: hac.UnitOfTemperature.CELSIUS,
        DeviceClass.HUMIDITY: hac.PERCENTAGE,
        DeviceClass.BATTERY: hac.PERCENTAGE,
        DeviceClass.ILLUMINANCE: hac.LIGHT_LUX,
        DeviceClass.DURATION: hac.UnitOfTime.SECONDS,
        DeviceClass.ENUM: None,
    }

    # we basically default Sensor.state_class to SensorStateClass.MEASUREMENT
    # except these device classes
    DEVICECLASS_TO_STATECLASS_MAP: dict[DeviceClass | None, StateClass | None] = {
        DeviceClass.ENERGY: StateClass.TOTAL_INCREASING,
        DeviceClass.ENUM: None,
    }

    @cached_property
    def state_class(self):
        try:
            return self._attr_state_class
        except AttributeError:
            pass
        try:
            return self.DEVICECLASS_TO_STATECLASS_MAP[self.device_class]
        except KeyError:
            return (
                sensor.SensorStateClass.MEASUREMENT
                if self.native_unit_of_measurement
                else None
            )


class EnumSensorEntity(SensorEntity):
    """Base wrapper around HA core SensorEntity with enum device class."""

    if TYPE_CHECKING:

        _attr_device_class: Final
        _attr_state_class: Final
        _attr_suggested_display_precision: Final
        native_value: StateType

        type InitArgs = SensorEntity.InitArgs

        class Args(SensorEntity.Args):
            native_value: NotRequired[StateType]  # Override
            device_class: NotRequired[Never]  # Override
            options: NotRequired[list[str]]
            state_class: NotRequired[Never]  # Override
            suggested_display_precision: NotRequired[Never]  # Override

        def __init__(self, *args: *InitArgs, **kwargs: Unpack[Args]): ...

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

        def update_native_value(self, native_value: StateType, /) -> bool | None: ...

    HA_ENTITY_ATTRIBUTES = (
        *SensorEntity.HA_ENTITY_ATTRIBUTES,
        "options",
    )

    # HA core entity attributes:
    _attr_device_class = sensor.SensorDeviceClass.ENUM
    _attr_state_class = None
    _attr_suggested_display_precision = None


class EnumParser(mle.ValueParser, EnumSensorEntity):
    """Specialized class for enum sensors bound to a namespace parser."""

    if TYPE_CHECKING:

        _INIT_options_map: ClassVar[dict[Any, str]] | None
        options_map: dict[Any, str] | None

        type InitArgs = mle.ValueParser.InitArgs

        class Args(EnumSensorEntity.Args, mle.ValueParser.Args):
            ns_value: NotRequired[StateType]  # Override
            options_map: NotRequired[dict[Any, str]]

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

    # Unlike SelectParser, we don't implicitly define a default empty map
    # meaning, when no options/options_map is defined, the underlying HA Enum Entity
    # behaves exactly the legacy way (i.e. no requirement for native_value to be contained in 'options')
    # and we don't mantain any mapping (the entity native_value is the raw parsed state)
    _INIT_options_map = None

    __slots__ = ("options_map",)

    def __init__(self, *args: "*InitArgs", **kwargs: "Unpack[Args]"):
        self.options_map = kwargs.pop("options_map", self._INIT_options_map)
        if self.options_map is None:
            if "ns_value" in kwargs:
                kwargs["native_value"] = kwargs["ns_value"]
        else:
            if "ns_value" in kwargs:
                try:
                    kwargs["native_value"] = self.options_map[kwargs["ns_value"]]
                except KeyError:
                    ns_value = kwargs["ns_value"]
                    kwargs["native_value"] = native_value = str(ns_value)
                    self.options_map = {**self.options_map, ns_value: native_value}
            kwargs["options"] = list(self.options_map.values())
        super().__init__(*args, **kwargs)

    @override
    def set_unavailable(self):
        self.native_value = None
        super().set_unavailable()

    @override
    def update_device_value(self, device_value, /):
        if self.ns_value != device_value:
            if self.options_map is None:
                self.native_value = device_value
            else:
                try:
                    self.native_value = self.options_map[device_value]
                except KeyError:
                    self.native_value = str(device_value)
                    self.options_map = {
                        **self.options_map,
                        device_value: self.native_value,
                    }
                    assert self.options is not None
                    self.options.append(self.native_value)
            self.ns_value = device_value
            self.flush_state()
            return True


class SensorParser(mle.NumericParser, SensorEntity):
    """Specialized class for numeric sensors bound to a namespace parser."""

    if TYPE_CHECKING:

        type InitArgs = mle.NumericParser.InitArgs

        class Args(SensorEntity.Args, mle.NumericParser.Args):
            pass

        def __init__(self, *args: *InitArgs, **kwargs: Unpack[Args]): ...

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

        HUMIDITY_ARGS: Final[Args]
        LIGHT_ARGS: Final[Args]
        TEMPERATURE_ARGS: Final[Args]

    HUMIDITY_ARGS = {
        "entity_key": mc.KEY_HUMIDITY,
        "device_scale": 10,  # almost always valid
        "device_class": SensorEntity.DeviceClass.HUMIDITY,
        "suggested_display_precision": 1,
    }

    LIGHT_ARGS = {
        "entity_key": mc.KEY_LIGHT,
        "device_class": SensorEntity.DeviceClass.ILLUMINANCE,
        "suggested_display_precision": 0,
    }

    TEMPERATURE_ARGS = {
        "entity_key": mc.KEY_TEMPERATURE,
        "device_scale": 100,  # almost always valid
        "device_class": SensorEntity.DeviceClass.TEMPERATURE,
        "suggested_display_precision": 1,
    }

    __slots__ = mle.NumericParser._calc_slots()


class DiagnosticSensor(SensorEntity):
    """These are entities always added later (when config entry is already setup) on demand
    to provide diagnostic/debug informations when the entry is configured so.
    They're typically installed while parsing unknown namespaces to expose the raw payload values
    as simple sensors.
    """

    if TYPE_CHECKING:
        native_value: StateType

        type InitArgs = SensorEntity.InitArgs

        class Args(SensorEntity.Args):
            native_value: NotRequired[StateType]

        def __init__(self, *args: "*InitArgs", **kwargs: "Unpack[Args]"): ...
        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

        def update_native_value(self, native_value: StateType, /) -> bool | None: ...

    is_diagnostic = True

    # HA core entity attributes:
    _attr_entity_category = SensorParser.EntityCategory.DIAGNOSTIC
    _attr_state_class = None


class DiagnosticParser(mle.ValueParser, DiagnosticSensor):
    """
    This is a specialization of DiagnosticSensor which is also a ParserEntity, so that it can be
    easily registered in NamespaceHandler to parse the whole payload of an unexpected namespace and
    store it as-is in the state of this sensor.
    """

    @override
    def __call__(self, payload: "JsonMapping", /):
        """
        This implementation aims at diagnostic sensors installed in 'well-known'
        namespace handlers to manage 'unexpected' channels when they eventually
        pop-up and we (still) have no clue why these channels are pushed (See #428)
        """
        self.update_device_value(json_dumps(payload))


class ProtocolSensor(EnumSensorEntity):

    if TYPE_CHECKING:
        parent: Final[Device]  # type: ignore[override]
        native_value: str

    STATE_DISCONNECTED = "disconnected"
    STATE_ACTIVE = "active"
    STATE_INACTIVE = "inactive"
    ATTR_MQTT_BROKER = "mqtt_broker"
    ATTR_NAMESPACES = "namespaces"

    _INIT_entity_key = "sensor_protocol"
    _INIT_native_value = STATE_DISCONNECTED
    _INIT_extra_state_attributes = dict

    # HA core entity attributes:
    _unrecorded_attributes = frozenset((ATTR_NAMESPACES,))
    _attr_available = True
    _attr_entity_category = SensorEntity.EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_name = "Protocol"
    _attr_options: list[str] = [
        STATE_DISCONNECTED,
        Transport.BLUETOOTH,
        Transport.HTTP,
        Transport.MQTT,
    ]

    _AUTO_INIT = ("extra_state_attributes",)
    __slots__ = _AUTO_INIT

    @override
    def set_available(self):
        # This will not be called automatically on device connection (because of
        # _attr_available == True) so we have to manually invoke this
        # when we want to update connection status.
        self.native_value = self.parent.transport
        self.schedule_flush_state()

    @override
    def set_unavailable(self):
        self.native_value = self.STATE_DISCONNECTED
        self.schedule_flush_state()

    def report_full_state(self, /):
        self.extra_state_attributes[self.ATTR_NAMESPACES] = {
            str(nh.id): nh.payload for nh in self.parent.ns_handlers.values()
        }
        self.schedule_flush_state()

    # callbacks from Device._clients connect/disconnect events
    def on_client_add(self, client: "AbstractClient", /):
        client.connect_broadcast.add(self.on_client_connect)
        client.disconnect_broadcast.add(self.on_client_disconnect)
        self.extra_state_attributes[client.TRANSPORT] = (
            ProtocolSensor.STATE_ACTIVE
            if client and client.is_connected
            else ProtocolSensor.STATE_INACTIVE
        )

        if client.TRANSPORT is Transport.MQTT:
            connection: "MQTTConnection" = client.connection  # type: ignore
            connection.connect_broadcast.add(self.on_broker_connect)
            connection.disconnect_broadcast.add(self.on_broker_disconnect)
            self.extra_state_attributes[self.ATTR_MQTT_BROKER] = (
                ProtocolSensor.STATE_ACTIVE
                if connection and connection.is_connected
                else ProtocolSensor.STATE_INACTIVE
            )
            if sensor := connection.sensor_connection:
                sensor.update_devices()
        self.schedule_flush_state()

    def on_client_remove(self, client: "AbstractClient", /):
        client.connect_broadcast.remove(self.on_client_connect)
        client.disconnect_broadcast.remove(self.on_client_disconnect)
        self.extra_state_attributes.pop(client.TRANSPORT)
        if client.TRANSPORT is Transport.MQTT:
            connection: "MQTTConnection" = client.connection  # type: ignore
            connection.connect_broadcast.remove(self.on_broker_connect)
            connection.disconnect_broadcast.remove(self.on_broker_disconnect)
            self.extra_state_attributes.pop(self.ATTR_MQTT_BROKER)
            if sensor := connection.sensor_connection:
                sensor.update_devices()
        self.schedule_flush_state()

    def on_client_connect(self, client: "AbstractClient", /):
        self.extra_state_attributes[client.TRANSPORT] = self.STATE_ACTIVE
        self.schedule_flush_state()

    def on_client_disconnect(self, client: "AbstractClient", /):
        self.extra_state_attributes[client.TRANSPORT] = self.STATE_INACTIVE
        self.schedule_flush_state()

    def on_broker_connect(self, connection: "MQTTConnection", /):
        self.extra_state_attributes[self.ATTR_MQTT_BROKER] = self.STATE_ACTIVE
        self.schedule_flush_state()

    def on_broker_disconnect(self, connection: "MQTTConnection", /):
        self.extra_state_attributes[self.ATTR_MQTT_BROKER] = self.STATE_INACTIVE
        self.schedule_flush_state()


class SignalStrengthSensor(SensorParser):

    _INIT_entity_key = "signal_strength"
    _INIT_key_value = SensorParser.KeyValue(mc.KEY_SIGNAL)
    # HA core entity attributes:
    _attr_entity_category = SensorParser.EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:wifi"
    _attr_name = "Signal strength"
    _attr_native_unit_of_measurement = hac.PERCENTAGE


class FilterMaintenanceSensor(SensorParser):

    _INIT_entity_key = mc.KEY_FILTER
    _INIT_key_value = SensorParser.KeyValue(mc.KEY_LIFE)

    # HA core entity attributes:
    _attr_entity_category = SensorParser.EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = hac.PERCENTAGE


async_setup_entry = SensorEntity.platform_setup_entry
