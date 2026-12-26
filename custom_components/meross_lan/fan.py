from typing import TYPE_CHECKING, override

from homeassistant.components import fan

from .helpers.entity import ToggleXParser
from .merossclient.device.handler import MappingParser
from .merossclient.protocol import const as mc
from .number import NumberParser
from .select import SelectParser
from .switch import SwitchParser

if TYPE_CHECKING:
    from typing import Final

    from .merossclient.protocol import types as mt


class Fan(ToggleXParser, fan.FanEntity):
    """
    Fan entity for any device implementing Appliance.Control.Fan
    Currently:
    - map100
    - mfc100
    """

    if TYPE_CHECKING:
        REFRESH_DELAY: Final
        ns_value: mt.fan.Fan
        _saved_speed: int
        """For Fan entities not backed by togglex (unseen tbh) this saves the
        last 'active' speed value before turning off the fan."""
        # HA core entity attributes:
        percentage: int | None
        speed_count: int
        _attr_supported_features: fan.FanEntityFeature

    PLATFORM = fan.DOMAIN

    # After issuing any request idle a bit and then perform a state poll
    # since, as reported in #694, overlapped requests, even tho ack'd, are silently discarded while
    # the device is performing its 'long' transaction(s). This in turn would lead
    # to HA believing in a state which was not performed (thus desync).
    # Give (at least) 5 seconds since that's the time (worst case) the device
    # needs to actually complete its own 'correct' transaction
    REFRESH_DELAY = 5

    # HA core entity attributes:
    try:
        # HA core 2024.8.0 new flags
        _attr_supported_features = (
            fan.FanEntityFeature.SET_SPEED
            | fan.FanEntityFeature.TURN_OFF
            | fan.FanEntityFeature.TURN_ON
        )
    except:
        _attr_supported_features = fan.FanEntityFeature.SET_SPEED

    _enable_turn_on_off_backwards_compatibility = False

    _INIT_speed_count = 3  # This will be anyway extracted from Fan payload
    _INIT__saved_speed = 1
    _AUTO_INIT = ("percentage", "speed_count", "_saved_speed")
    __slots__ = _AUTO_INIT

    @override
    def set_unavailable(self):
        self.cancel_callback(self.__async_refresh)
        ToggleXParser.set_unavailable(self)

    # interface: fan.FanEntity
    @override
    async def async_set_percentage(self, percentage: int):
        if self.handler_togglex:
            if percentage:
                speed = round(percentage * self.speed_count / 100)
                await self.async_request_payload({mc.KEY_SPEED: speed})
                self.is_on = True
                self.ns_value[mc.KEY_SPEED] = speed
            else:
                await self.handler_togglex.async_set(self.index | {mc.KEY_ONOFF: 0})
                self.is_on = False
                # When applying 'percentage == 0' on mfc100 and the likes this state would be transient and
                # updated as soon as a new Fan payload gets parsed since 'speed == 0' should
                # never be advertised. We need nevertheless to force 'percentage' to 0 here since
                # our test framework generally expect this and it would be 'strange' to catch the exception.
                self.ns_value[mc.KEY_SPEED] = 0
            self.percentage = percentage
            self.flush_state()
            self.schedule_callback(self.REFRESH_DELAY, self.__async_refresh)
        else:
            await self.async_request_parse_ex(
                {mc.KEY_SPEED: (round(percentage * self.speed_count / 100))}
            )

    @override
    async def async_turn_on(
        self, percentage: int | None = None, preset_mode: str | None = None, **kwargs
    ):
        if self.handler_togglex:
            if percentage:
                # We'll manually handle flush_state since we eventually have to
                # take care of auto turn on
                speed = round(percentage * self.speed_count / 100)
                await self.async_request_payload({mc.KEY_SPEED: speed})
                self.percentage = percentage
                self.ns_value[mc.KEY_SPEED] = speed
                self.is_on = True
                self.flush_state()
            else:
                await self.handler_togglex.async_set_parse({mc.KEY_ONOFF: 1}, self)
            self.schedule_callback(self.REFRESH_DELAY, self.__async_refresh)
        else:
            await self.async_request_parse_ex(
                {
                    mc.KEY_SPEED: (
                        round(percentage * self.speed_count / 100)
                        if percentage
                        else self._saved_speed
                    )
                }
            )

    @override
    async def async_turn_off(self, **kwargs):
        if self.handler_togglex:
            await self.handler_togglex.async_set_parse({mc.KEY_ONOFF: 0}, self)
            self.schedule_callback(self.REFRESH_DELAY, self.__async_refresh)
        else:
            await self.async_request_parse_ex({mc.KEY_SPEED: 0})

    @override
    def __call__(self, payload: "mt.fan.Fan", /):
        """payload = {"channel": 0, "speed": 3, "maxSpeed": 4}"""
        if self.ns_value != payload:
            self.ns_value = payload
            try:
                max_speed = payload[mc.KEY_MAXSPEED]
                # Filter out expected -1 in some circumstances
                if max_speed > 0:
                    self.speed_count = max_speed
            except KeyError:
                pass
            speed: int = payload[mc.KEY_SPEED]
            if speed:
                self._saved_speed = speed
                if speed > self.speed_count:
                    self.speed_count = speed
                self.percentage = round(speed * 100 / self.speed_count)
                if not self.handler_togglex:
                    self.is_on = True
            else:
                self.percentage = 0
                if not self.handler_togglex:
                    self.is_on = False
            self.flush_state()

    async def __async_refresh(self, /):
        # Temporary state re-query until we understand what's up with #694
        await self.handler_ns.async_get(self.index)
        if self.handler_togglex:
            # Query all channels
            await self.handler_togglex.async_get()


class Fan_Config(NumberParser):

    _INIT_key_value = NumberParser.SimpleKeyValue(mc.KEY_MAXSPEED)

    _attr_native_max_value = 4
    _attr_native_min_value = 3
    _attr_native_step = 1

    _attr_name = "Speed count"  # TODO: move to strings.json


class Fan_BtnConfig(MappingParser):
    """
    Parser for Appliance.Control.Fan.BtnConfig.
    Expected payload:
    {
      "config": [
        { "channel": 0, "powerBtn": { "type": 1 } },
        { "channel": 1, "controlBtn": { "onoffType": 1, "levelType": 2 } },
        { "channel": 2, "controlBtn": { "onoffType": 1, "levelType": 2 } }
      ]
    }
    The entities 'layout' will be (unique_id: type(channel)):
    0_appliance_control_fan_btnconfig__powerBtn_type: SelectParser(index=0)
    1_appliance_control_fan_btnconfig__controlBtn_onoffType: SelectParser(index=1)
    1_appliance_control_fan_btnconfig__controlBtn_levelType: SelectParser(index=1)
    2_appliance_control_fan_btnconfig__controlBtn_onoffType: SelectParser(index=2)
    2_appliance_control_fan_btnconfig__controlBtn_levelType: SelectParser(index=2)
    """

    HANDLER_CHANNELS = (0, 1, 2)

    # TODO: setup translations for states/names
    __CONTROLBTN_DEF = SelectParser.DEF(
        options_map={
            1: "single_press",
            2: "double_press",
            3: "long_press",
        }
    )

    _INIT_optional_parser_defs = {
        mc.KEY_POWERBTN: MappingParser.DEF(
            parser_defs={
                mc.KEY_TYPE: SelectParser.DEF(options_map={1: "all", 2: "restore"}),
            }
        ),
        mc.KEY_CONTROLBTN: MappingParser.DEF(
            parser_defs={
                mc.KEY_ONOFFTYPE: __CONTROLBTN_DEF,
                mc.KEY_LEVELTYPE: __CONTROLBTN_DEF,
            }
        ),
    }


class PowerRetention(SwitchParser):
    """Power retention setting carried in Appliance.Control.PowerRetention.
    This is actually only ever seen on mfc100."""

    HANDLER_CHANNELS = (0,)

    _INIT_key_value = NumberParser.SimpleKeyValue(mc.KEY_STATE)

    _INIT_value_on = 1
    _INIT_value_off = 2

    _attr_name = "Power loss restore"  # TODO: move to strings.json


async_setup_entry = Fan.platform_setup_entry
