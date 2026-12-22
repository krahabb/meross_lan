from homeassistant.components import binary_sensor as haec

from custom_components.meross_lan.binary_sensor import BinarySensorEntity
from custom_components.meross_lan.devices import garagedoor as gd, system_debug
from custom_components.meross_lan.devices.hub import ms, mst
from custom_components.meross_lan.devices.thermostat import (
    MtsWindowOpened,
)
from custom_components.meross_lan.devices.thermostat.mts960 import Mts960Climate
from custom_components.meross_lan.merossclient.protocol import (
    const as mc,
    namespaces as mn,
)
from custom_components.meross_lan.merossclient.protocol.namespaces import (
    thermostat as mn_t,
)

from tests.entities import EntityComponentTest


class EntityTest(EntityComponentTest):

    ENTITY_TYPE = haec.BinarySensorEntity

    DIGEST_ENTITIES = {
        mc.KEY_GARAGEDOOR: [gd.GarageTimeoutBinarySensor],
        mc.KEY_THERMOSTAT: {
            mc.KEY_MODEB: [
                Mts960Climate.PlugState,
            ],
        },
    }

    NAMESPACES_ENTITIES = {
        mn.Appliance_Control_Presence_Config: [
            # These are entities installed by mn.Appliance_Control_Sensor_LatestX
            # but we use this namespace to detect presence capability (ms600)
            BinarySensorEntity,
        ],
        mn_t.Appliance_Control_Thermostat_WindowOpened: [
            MtsWindowOpened.StatusBinarySensor
        ],
        mn.Appliance_System_Debug: [
            system_debug.SystemDebugCloudConnection,  # cloud.linkStatus
        ],
    }

    HUB_SUBDEVICES_ENTITIES = {
        mc.TYPE_MTS100: {None: [BinarySensorEntity]},  # window opened
        mc.TYPE_MTS150: {None: [BinarySensorEntity]},  # window opened
        mc.KEY_DOORWINDOW: {None: [ms.doorWindow]},
        mc.KEY_MST: {
            None: [mst.mst.WaterFlowSensor],
        },
        mc.KEY_SMOKEALARM: {
            None: [
                BinarySensorEntity,  # alarm
                BinarySensorEntity,  # error
                BinarySensorEntity,  # muted
            ]
        },
        mc.KEY_WATERLEAK: {None: [ms.waterLeak]},
    }

    async def async_test_enabled_callback(self, entity):
        pass

    async def async_test_disabled_callback(self, entity):
        pass
