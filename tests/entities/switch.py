from homeassistant.components import switch as haec

from custom_components.meross_lan import fan, switch
from custom_components.meross_lan.devices import (
    garagedoor as gd,
    rollershutter as rs,
    thermostat as mts,
)
from custom_components.meross_lan.devices.hub import mst
from custom_components.meross_lan.merossclient.protocol import (
    const as mc,
    namespaces as mn,
)
from custom_components.meross_lan.merossclient.protocol.namespaces import (
    hub as mn_h,
    thermostat as mn_t,
)

from tests.entities import ToggleEntityComponentTest


class EntityTest(ToggleEntityComponentTest):

    ENTITY_TYPE = haec.SwitchEntity

    # special care here since light and cover entity could manage the togglex
    # namespace
    DIGEST_ENTITIES = {
        mc.KEY_TOGGLEX: [switch.ToggleX],
        mc.KEY_GARAGEDOOR: [gd.GarageStopSwitch],
    }
    NAMESPACES_ENTITIES = {
        mn.Appliance_Config_Alarm: [switch.SwitchParser],
        mn.Appliance_Config_OverTemp: [switch.SwitchParser],
        mn.Appliance_Control_PhysicalLock: [switch.PhysicalLockSwitch],
        mn.Appliance_Control_PowerRetention: [fan.PowerRetention],
        mn_t.Appliance_Control_Thermostat_ModeC: [
            switch.EmulatedSwitch,  # fan_hold_enable
        ],
        mn_t.Appliance_Control_Thermostat_Frost: [
            switch.SwitchParser
        ],  # optional enabler
        mn_t.Appliance_Control_Thermostat_Sensor: [mts.MtsExternalSensorSwitch],
        mn_t.Appliance_Control_Thermostat_Overheat: [
            switch.SwitchParser
        ],  # optional enabler
        mn_t.Appliance_Control_Thermostat_SummerMode: [mts.MtsSummerMode],
        mn_t.Appliance_Control_Thermostat_WindowOpened: [switch.SwitchParser],  # detect
        mn.Appliance_Control_Toggle: [switch.Toggle],
        mn.Appliance_GarageDoor_Config: [
            gd.GarageConfigSwitch,  # buzzerEnable
        ],
        mn.Appliance_GarageDoor_MultipleConfig: [
            gd.GarageEnableSwitch,
            gd.GarageConfigSwitch,
        ],
        mn.Appliance_RollerShutter_Adjust: [rs.RollerShutterAdjustSwitch],
    }
    HUB_SUBDEVICES_ENTITIES = {
        mc.TYPE_MTS100: {None: [switch.EmulatedSwitch]},  # patch_hvacaction
        mc.TYPE_MTS150: {
            None: [switch.EmulatedSwitch],  # patch_hvacaction
            mn_h.Appliance_Hub_SubDevice_Beep: [switch.SwitchParser],
        },
        mc.KEY_DOORWINDOW: {mn_h.Appliance_Hub_SubDevice_Beep: [switch.SwitchParser]},
        mc.KEY_MST: {
            mn_h.Appliance_Control_Water: [mst.mst.Switch],  # main watering control
            mn.Appliance_Config_DeviceCfg: [
                switch.SwitchParser,  # mstCfg_wfm
                switch.SwitchParser,  # mstCfg_calibration_onoff
            ],
        },
        mc.KEY_WATERLEAK: {mn_h.Appliance_Hub_SubDevice_Beep: [switch.SwitchParser]},
    }
