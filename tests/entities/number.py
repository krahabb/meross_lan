from homeassistant.components import number as haec

from custom_components.meross_lan.devices import (
    garagedoor as gd,
    ms600,
)
from custom_components.meross_lan.devices.hub import ms
from custom_components.meross_lan.devices.hub.mts import mn_h, mts100
from custom_components.meross_lan.devices.thermostat import (
    MtsClimate,
    MtsCommonTemperatureExtNumber,
    MtsDeadZoneNumber,
    MtsFrostNumber,
    MtsOverheatNumber,
    ScreenBrightnessNumber,
    mn_t,
)
from custom_components.meross_lan.devices.thermostat.mts200 import Mts200Climate
from custom_components.meross_lan.devices.thermostat.mts300 import Mts300Climate
from custom_components.meross_lan.devices.thermostat.mts960 import Mts960Climate
from custom_components.meross_lan.fan import Fan_Config
from custom_components.meross_lan.helpers.entity import Entity
from custom_components.meross_lan.merossclient.protocol import (
    const as mc,
    namespaces as mn,
)
from custom_components.meross_lan.number import NumberEntity, NumberParser

from tests.entities import EntityComponentTest


def _climate_number_entities(climate_class: type[MtsClimate]) -> list[type[Entity]]:
    # TODO: redefine EntityComponentTest base container types to allow Sequence instead of list for defining
    # entity types
    return [climate_class.AdjustNumber] + [climate_class.SetPointNumber] * 3  # type: ignore


_MTS100_ENTITES = _climate_number_entities(mts100)


class EntityTest(EntityComponentTest):

    ENTITY_TYPE = haec.NumberEntity

    DIGEST_ENTITIES = {
        mc.KEY_THERMOSTAT: {
            mc.KEY_MODE: _climate_number_entities(Mts200Climate),
            mc.KEY_MODEB: [
                Mts960Climate.AdjustNumber,
                Mts960Climate.TimerConfigNumber,
                Mts960Climate.TimerConfigNumber,
                Mts960Climate.TimerConfigNumber,
            ],
        },
    }
    NAMESPACES_ENTITIES = {
        mn.Appliance_Config_Calibration: [NumberParser] * 3,
        mn.Appliance_Config_Alarm: [NumberParser],
        mn.Appliance_Control_Fan_Config: [Fan_Config],
        mn.Appliance_Control_Presence_Config: [
            ms600.NumberParser,  # nobodytime
            ms600.NumberParser,  # distance
            ms600.NumberParser,  # mth1
            ms600.NumberParser,  # mth2
            ms600.NumberParser,  # mth3
        ],
        mn.Appliance_Control_Screen_Brightness: [ScreenBrightnessNumber] * 2,
        mn_t.Appliance_Control_Thermostat_DeadZone: [MtsDeadZoneNumber],
        mn_t.Appliance_Control_Thermostat_Frost: [MtsFrostNumber],
        mn_t.Appliance_Control_Thermostat_HoldAction: [NumberParser],
        mn_t.Appliance_Control_Thermostat_ModeC: [
            Mts300Climate.AdjustNumber,
            Mts300Climate.AdjustNumber.AdjustHumidityNumber,  # humidity_calibration
            NumberParser,  # fan_hold_time
        ],
        mn_t.Appliance_Control_Thermostat_Overheat: [MtsOverheatNumber],
        mn.Appliance_GarageDoor_Config: [
            gd.GarageConfigNumber,
            gd.GarageConfigNumber,  # doorOpenDuration
            gd.GarageConfigNumber,  # doorCloseDuration
        ],
        mn.Appliance_GarageDoor_MultipleConfig: [
            gd.GarageConfigNumber,
            gd.GarageConfigNumber,
        ],
        mn.Appliance_RollerShutter_Config: [NumberParser] * 2,
    }
    HUB_SUBDEVICES_ENTITIES = {
        mc.TYPE_MS100: {
            mn_h.Appliance_Hub_Sensor_Adjust: [
                ms.ms100.SensorAdjustNumber,  # config_adjust_humidity
                ms.ms100.SensorAdjustNumber,  # config_adjust_temperature
            ]
        },
        mc.TYPE_MTS100: {None: _MTS100_ENTITES},
        mc.TYPE_MTS150: {
            None: _MTS100_ENTITES,
            mn_h.Appliance_Hub_Mts100_Config: [
                NumberParser,
                NumberParser,
            ],  # pid_p, pid_i
        },
        mc.KEY_MST: {
            mn.Appliance_Config_DeviceCfg: [
                NumberParser,  # mstCfg_dura
                NumberParser,  # mstCfg_calibration_waCon
            ]
        },
        mc.KEY_TEMPHUMI: {
            mn.Appliance_Config_DeviceCfg: [
                NumberParser,  # calibrateCfg_temp
                NumberParser,  # calibrateCfg_humi
                NumberParser,  # ms130Cfg_bl_lv
                NumberParser,  # ms130Cfg_bl_sleep
            ]
        },
    }

    async def async_test_each_callback(self, entity: NumberEntity):
        if type(entity) is gd.EmulatedNumber and type(entity.parent) is gd.GarageDoor:
            EntityComponentTest.expected_entity_types.remove(gd.GarageConfigNumber)

        if isinstance(entity, MtsCommonTemperatureExtNumber):
            # rich temperatures are set to 'unavailable' when
            # the corresponding function is 'off'. We'll so use
            # the associated switch to turn it on in case.
            _switch = entity.switch
            ison = _switch.is_on
            assert ison is entity.available  # either both True or False
            if not ison:
                await _switch.async_turn_on()
        elif entity.id == "0_fan_hold_time":
            # This entity too (mts300) might be unavailable if
            # the device is configured to disable 'fan hold'.
            # Again we can control this function through a dedicated switch.
            device = self.device_context.device
            climate: Mts300Climate = device.ns_handlers[mn_t.Appliance_Control_Thermostat_ModeC].parsers[0]  # type: ignore
            # Here we cannot check for availability consistence
            # since at start it is a bit messed up.
            if not climate.switch_fan_hold.is_on:
                await climate.switch_fan_hold.async_turn_on()
        await super().async_test_each_callback(entity)

    async def async_test_enabled_callback(self, entity: NumberEntity):
        is_config_number = isinstance(entity, NumberParser)
        get_hass_state = EntityComponentTest.get_hass_state
        time_mocker = self.device_context.time_mock
        await self.async_service_call(
            haec.SERVICE_SET_VALUE, {haec.ATTR_VALUE: entity.max_value}
        )
        if is_config_number:
            await time_mocker.async_tick(entity.DEBOUNCE_DELAY)
        assert (state := get_hass_state(self.entity_id))
        assert float(state.state) == entity.max_value, "max_value"
        await self.async_service_call(
            haec.SERVICE_SET_VALUE, {haec.ATTR_VALUE: entity.min_value}
        )
        if is_config_number:
            await time_mocker.async_tick(entity.DEBOUNCE_DELAY)
        assert (state := get_hass_state(self.entity_id))
        assert float(state.state) == entity.min_value, "min_value"

    async def async_test_disabled_callback(self, entity: NumberEntity):
        is_config_number = isinstance(entity, NumberParser)
        time_mocker = self.device_context.time_mock
        await entity.async_set_native_value(entity.native_max_value)
        if is_config_number:
            await time_mocker.async_tick(entity.DEBOUNCE_DELAY)
        assert entity.state == entity.max_value
        await entity.async_set_native_value(entity.native_min_value)
        if is_config_number:
            await time_mocker.async_tick(entity.DEBOUNCE_DELAY)
        assert entity.state == entity.min_value
