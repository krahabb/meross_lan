from homeassistant.components import sensor as haec

from custom_components.meross_lan.devices import misc, ms600, mss, system_debug
from custom_components.meross_lan.devices.hub import ms
from custom_components.meross_lan.merossclient.protocol import (
    const as mc,
    namespaces as mn,
)
from custom_components.meross_lan.merossclient.protocol.namespaces import (
    hub as mn_h,
    thermostat as mn_t,
)
from custom_components.meross_lan.helpers.schedule import ScheduleSyncSensor
from custom_components.meross_lan.sensor import (
    EnumParser,
    FilterMaintenanceSensor,
    ProtocolSensor,
    SensorEntity,
    SensorParser,
    SignalStrengthSensor,
)

from tests.entities import EntityComponentTest


class EntityTest(EntityComponentTest):

    ENTITY_TYPE = haec.SensorEntity

    DEVICE_ENTITIES = [ProtocolSensor]

    DIGEST_ENTITIES = {
        mc.KEY_THERMOSTAT: {
            mc.KEY_MODE: [
                SensorParser,  # additional (disabled) current temperature sensor
                ScheduleSyncSensor,  # schedule helper sync
            ],
            mc.KEY_MODEB: [
                SensorParser,  # additional (disabled) current temperature sensor
                ScheduleSyncSensor,  # schedule helper sync
            ],
        },
    }

    NAMESPACES_ENTITIES = {
        mn.Appliance_Control_ConsumptionH: [mss.ConsumptionHSensor],
        mn.Appliance_Control_ConsumptionX: [mss.ConsumptionXSensor],
        mn.Appliance_Control_Diffuser_Sensor: [
            SensorParser,
            SensorParser,
        ],
        mn.Appliance_Control_Electricity: [
            mss.ElectricitySensor,
            *(
                _entity_def.type  # type: ignore
                for _entity_def in mss.ElectricitySensor.ENTITY_DEFS.values()
            ),
        ],
        mn.Appliance_Control_ElectricityX: [
            *(
                _entity_def.type  # type: ignore
                for _entity_def in mss.ElectricityXParser._INIT_parser_defs.values()
            ),
        ],
        mn.Appliance_Control_FilterMaintenance: [FilterMaintenanceSensor],
        mn.Appliance_Control_Presence_Config: [
            # These are entities installed by mn.Appliance_Control_Sensor_LatestX
            # but we use this namespace to detect presence capability (ms600)
            ms600.PresenceSensor,
            ms600.SensorParser,
            ms600.SensorParser,
            SensorParser,  # Light
        ],
        mn_t.Appliance_Control_Thermostat_ModeC: [  # mts300
            EnumParser,  # output status sensors
            EnumParser,
            EnumParser,
            EnumParser,
            EnumParser,
            SensorParser,  # additional (disabled) current temperature sensor
            SensorParser,  # additional (disabled) current humidity sensor
            ScheduleSyncSensor,  # schedule helper sync
        ],
        mn_t.Appliance_Control_Thermostat_Frost: [EnumParser],  # warning sensor
        mn_t.Appliance_Control_Thermostat_Overheat: [
            EnumParser,  # warning sensor,
            SensorParser,  # external temperature sensor
        ],
        mn.Appliance_Control_Sensor_Latest: [
            misc.Mts200HumiSensor
        ],  # mts200 (some models)
        mn.Appliance_System_Debug: [
            system_debug.UptimeSensor,
            system_debug.SystemDebugSensor,  # network.rssi
            system_debug.SystemDebugSensor,  # network.channel
            system_debug.SystemDebugSensor,  # network.wifiDisconnectCount
            system_debug.SystemDebugSensor,  # cloud.sysDisconnectCount
            system_debug.SystemDebugSensor,  # system.memFree
        ],
        mn.Appliance_System_Runtime: [SignalStrengthSensor],
    }

    HUB_SUBDEVICES_ENTITIES = {
        None: {
            mn_h.Appliance_Hub_Battery: [SensorParser]
        },  # actual implementation of battery sensor
        mc.TYPE_MS100: {None: [SensorParser, SensorParser]},  # temp/humi sensors
        mc.KEY_TEMPHUMI: {
            mn.Appliance_Control_Sensor_LatestX: [
                SensorParser,  # temp
                SensorParser,  # humi
                SensorParser,  # light
            ]
        },
        mc.TYPE_MTS100: {
            None: [
                SensorParser,  # additional (disabled) current temperature sensor
                ScheduleSyncSensor,  # schedule helper sync
            ]
        },
        mc.TYPE_MTS150: {
            None: [
                SensorParser,  # additional (disabled) current temperature sensor
                ScheduleSyncSensor,  # schedule helper sync
                SensorParser,  # motor position
                SensorParser,  # motor start count
                SensorParser,  # motor total path
            ]
        },
        mc.KEY_SMOKEALARM: {
            None: [
                ms.smokeAlarm.StatusEnumParser,  # status
                EnumParser,  # interConn
            ]
        },
    }

    async def async_test_enabled_callback(self, entity: EnumParser | SensorParser):
        pass

    async def async_test_disabled_callback(self, entity: EnumParser | SensorParser):
        pass
