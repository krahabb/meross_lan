"""
A collection of typing definitions for payloads in Appliance.Control.Fan.*
"""

from typing import Literal

from . import NotRequired, TypedDict
from .. import types as mt


class Fan(mt.ChannelPayload):
    """Appliance.Control.Fan channel payload."""

    speed: int
    maxSpeed: Literal[3, 4]


class Fan_BtnConfig_controlBtn(TypedDict):
    onoffType: Literal[1, 2, 3]
    levelType: Literal[1, 2, 3]


class Fan_BtnConfig_powerBtn(TypedDict):
    type: Literal[1, 2]


class Fan_BtnConfig(mt.ChannelPayload):
    """Appliance.Control.Fan.BtnConfig channel payload.
    Configures physical switches behavior (on mfc100).
    Typical payload:
    {
      "config": [
        { "channel": 0, "powerBtn": { "type": 1 } },
        { "channel": 1, "controlBtn": { "onoffType": 1, "levelType": 2 } },
        { "channel": 2, "controlBtn": { "onoffType": 1, "levelType": 2 } }
      ]
    }
    Where
    - channel 0: configures main switch behavior:
        - "type": 1 -> turn-on fan and light when turned on
        - "type": 2 -> restores light/fan as they where when turned off
    - channel 1: configures light control
    - channel 2: configures fan control

    onoffType and levelType shares the same content semantics representing touch gestures:
    1: single press
    2: double press
    3: long press (> 800 ms)

    "onoffType": configures the gesture used to turn on/off the channel
    "levelType": configures the gesture to change the level (luminance or fan speed)
    """

    controlBtn: NotRequired[Fan_BtnConfig_powerBtn]
    powerBtn: NotRequired[Fan_BtnConfig_powerBtn]


class Fan_Config(mt.ChannelPayload):
    """Appliance.Control.Fan.Config channel payload.
    Configures maxSpeed (either 3 or 4) for the Fan device."""

    maxSpeed: Literal[3, 4]
