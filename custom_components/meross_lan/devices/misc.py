"""
Miscellaneous namespace handlers and devices/entities.
This unit is a collection of rarely used small components where having
a dedicated unit for each of them would increase the number of small modules.
"""

from typing import TYPE_CHECKING, override

from .. import const as mlc
from ..merossclient.device.handler import MappingParser
from ..merossclient.protocol import const as mc, namespaces as mn
from ..merossclient.protocol.namespaces import thermostat as mn_t
from ..number import NumberParser
from ..select import SelectParser
from ..sensor import SensorParser
from ..switch import SwitchParser

if TYPE_CHECKING:
    from typing import ClassVar, Final, Mapping, NotRequired, Unpack

    from ..helpers.device import Device
    from ..merossclient.device.handler import ValueParser
    from ..merossclient.protocol import types as mt
    from .thermostat.mts200 import Mts200Climate


class ConfigOverTemp(MappingParser):

    _INIT_parser_defs = {
        mc.KEY_ENABLE: SwitchParser.DEF(
            entity_key="config_overtemp_enable", value_on=1, value_off=2
        ),
        mc.KEY_TYPE: SelectParser.DEF(
            entity_key="config_overtemp_type",
            options_map={-1: mlc.hac.STATE_UNKNOWN, 1: "alert", 2: "turn_off"},
        ),
    }


class DeviceCfgParser(MappingParser):
    # This ns is actually globally configured by Device.async_init with
    # this 'generic' parser config but specialized devices will likely
    # install their own instances of parsers/configs. This is especially needed because
    # this ns requires polling with actual indexes and this might vary.
    # The default here is just a 'placeholder' (still it could provide some
    # basic entities for some devices)

    # prevent auto-creation of parsers since this ns is pretty peculiar being
    # sometimes indexed by subId (for hub subdevices)
    HANDLER_CHANNELS = ()

    _INIT_ns = mn.Appliance_Config_DeviceCfg

    # These are extracted from ms130 payload but they look like generic enough
    # to be available through a wide set of devices.
    _INIT_parser_defs = {
        mc.KEY_CALIBRATECFG: {
            mc.KEY_HUMI: NumberParser.DEF(
                entity_key=f"{mn.Appliance_Config_DeviceCfg.slug}__{mc.KEY_CALIBRATECFG}_{mc.KEY_HUMI}",
                device_scale=10,
                device_class=NumberParser.DeviceClass.HUMIDITY,
                translation_key="calibration_humidity",
                native_min_value=-20,
                native_max_value=20,
                native_step=1,
            ),
            mc.KEY_TEMP: NumberParser.DEF(
                entity_key=f"{mn.Appliance_Config_DeviceCfg.slug}__{mc.KEY_CALIBRATECFG}_{mc.KEY_TEMP}",
                device_scale=100,
                device_class=NumberParser.DeviceClass.TEMPERATURE,
                translation_key="calibration_temperature",
                native_min_value=-5,
                native_max_value=5,
                native_step=0.1,
            ),
        },
        mc.KEY_TIMECFG: {
            mc.KEY_AM: SelectParser.DEF(
                entity_key=f"{mn.Appliance_Config_DeviceCfg.slug}__{mc.KEY_TIMECFG}_{mc.KEY_AM}",
                options_map={1: "12_hours", 2: "24_hours"},
            )
        },
        mc.KEY_UNITCFG: {
            mc.KEY_TEMPUNIT: SelectParser.DEF(
                entity_key=f"{mn.Appliance_Config_DeviceCfg.slug}__{mc.KEY_UNITCFG}_{mc.KEY_TEMPUNIT}",
                options_map={
                    mc.TEMPUNIT_CELSIUS: mlc.hac.UnitOfTemperature.CELSIUS,
                    mc.TEMPUNIT_FAHRENHEIT: mlc.hac.UnitOfTemperature.FAHRENHEIT,
                },
            ),
            # This doesn't appear in ms130 but it seems to be available in mst devices
            mc.KEY_UNITTYPE: SelectParser.DEF(
                entity_key=f"{mn.Appliance_Config_DeviceCfg.slug}__{mc.KEY_UNITCFG}_{mc.KEY_UNITTYPE}",
                options_map={1: "us_customary", 2: "metric"},
            ),
        },
    }


class Mts200HumiSensor(SensorParser):

    def __init__(self, *args, **kwargs):
        SensorParser.__init__(self, *args, **kwargs)
        try:
            # This is almost 100% sure since key 'humi' in Sensor.Latest
            # is likely just the mts200 reporting the current humidity, but we can never be sure
            climate: "Mts200Climate" = self.parent.ns_handlers[  # type: ignore
                mn_t.Appliance_Control_Thermostat_Mode
            ].parsers[self.index]

            def _flush_climate_state():
                climate.current_humidity = self.native_value
                climate.schedule_flush_state()

            self.register_state_callback(_flush_climate_state)
            # on self construction we're already parsing an update so
            # we need to forward to climate because self.flush_state() is not being called
            _flush_climate_state()
        except KeyError:
            # not an mts200?
            pass


class LedMode(SelectParser):
    """
    SelectEntity class for Appliance.System.LedMode namespace.
    """

    _INIT_ns = mn.Appliance_System_LedMode
    _INIT_key_value = SelectParser.KeyValue(mc.KEY_MODE)
    _INIT_entity_key = f"{_INIT_ns.slug}__{_INIT_key_value}"

    _INIT_options_map = {
        0: "off",
        1: "power",
        2: "night",
    }


class SensorLatestParser(MappingParser):

    if TYPE_CHECKING:
        parent: Final[Device]  # type: ignore[override]
        _INIT_parser_defs: ClassVar[Mapping[str, type[SensorParser]]]
        parser_defs: Mapping[str, type[SensorParser]]

    _INIT_parser_defs = {
        mc.KEY_HUMI: Mts200HumiSensor.DEF(
            **SensorParser.HUMIDITY_ARGS
            | {
                "entity_key": f"sensor_{mc.KEY_HUMI}",
            }
        ),
        mc.KEY_TEMP: SensorParser.DEF(
            **SensorParser.TEMPERATURE_ARGS
            | {
                "entity_key": f"sensor_{mc.KEY_TEMP}",
            }
        ),
    }

    @override
    def __call__(self, payload: "mt.sensor.Latest", /):
        MappingParser.__call__(self, payload[mc.KEY_VALUE][0])


class SensorLatestXParser(MappingParser):
    """Generalized structured parsing for Appliance.Control.Sensor.LatestX.
    This ns requires to be polled by the correct key list in the request payload
    and this striclty depends on the device type.
    The approach here is to just initialize the handler and configure it with
    a MappingParser (SensorLatestXParser) as parser_class so that any channel
    indexed payload is then forwarded to an isntance of this class.
    The instance itself is able to automatically setup some common types of entities/parsers
    but we need anyway to configure the correct request payload. The inizialization is then done in 2 steps:
    1) the handler is initialized with SensorLatestXParser as parser_class
    2) later specific device initialization will refine polling configuration and parsers config/layout
    """

    if TYPE_CHECKING:
        parent: Final[Device]  # type: ignore[override]
        _INIT_parser_defs: ClassVar[Mapping[str, type[SensorParser]]]
        parser_defs: Mapping[str, type[SensorParser]]
        parsers: Final[dict[str, ValueParser]]  # type: ignore[override]

        class Args(MappingParser.Args):
            parsers: NotRequired[dict[str, ValueParser]]

        def __init__(self, *args, **kwargs: Unpack[Args]): ...  # pragma: no cover

    HANDLER_CHANNELS = ()

    _INIT_ns = mn.Appliance_Control_Sensor_LatestX

    # many of these defs are guesses and the actual composition
    # of parsers is explicitly preset when constructing a 'known' device SensorLatestXParser
    # See ms130 and ms600.
    _INIT_parser_defs = {
        mc.KEY_HUMI: SensorParser.DEF(**SensorParser.HUMIDITY_ARGS),
        mc.KEY_LIGHT: SensorParser.DEF(**SensorParser.LIGHT_ARGS),
        mc.KEY_TEMP: SensorParser.DEF(**SensorParser.TEMPERATURE_ARGS),
    }

    @override
    def _namespace_registered(self, handler_registration):
        super()._namespace_registered(handler_registration)
        self.handler_ns.polling_request_payload.append(
            self.handler_ns.polling_request_payload.pop()
            | {mc.KEY_DATA: [*self.parsers.keys()]}
        )

    @override
    def __call__(self, payload: "mt.sensor.LatestX", /):
        for key, value in payload[mc.KEY_DATA].items():
            try:
                self.parsers[key](value[0])
            except KeyError:
                if key in self.parsers:
                    raise
                self.parsers[key] = parser = self.parser_defs.get(key, SensorParser)(
                    self.index.value,  # FIXME: use a 'sibling' construction semantic
                    self.parent,
                    entity_key=f"sensor_{key}",
                    index=self.index,
                )
                parser(value[0])
                """
                # TODO: add the data key to out polling request
                for channel_payload in self.polling_request_payload:
                    if channel_payload[mc.KEY_CHANNEL] == channel:
                        channel_payload[mc.KEY_DATA].append(data_key)
                        break
                """
