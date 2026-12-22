import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing import Any, Final, NotRequired, TypedDict

    class DeviceParametersDictType(TypedDict):
        type: str
        """List of Meross device type prefixes to apply this parameter set to."""
        parent: NotRequired[str]
        """Reference to a parent DeviceParameters to fallback looking for missing keys.
        This could establish an hierarchy where different types share common data in order to
        not duplicate those definitions."""
        name: str
        """Friendly name of the appliance type, e.g. "Smart Plug" or "Smart Bulb"."""
        channels: NotRequired[list[int]]
        """Channel indexes for the device. If not available it means we should infer the channels layout from 'digest'."""
        is_refoss: NotRequired[bool]
        """Indicates wether this device is from Refoss brand."""

    class SubDeviceParametersDictType(DeviceParametersDictType):
        subid_prefix: NotRequired[str]
        """Should be required for hub subdevices type: As explained by OMS (Official Meross Support) the first 4 digits in
        subdevice id maps to its type (commercial name). We'll use this to reliably infer the subdevice type when
        scanning hub payloads."""
        key_digest: NotRequired[str]
        """The key generally used to carry device info in Hub subdevices digest list. Subdevice descriptor has a mechanic
        to infer the 'key_digest' from the digest payload itself. This info is still 'fragile' because some subdevs have fragile
        definitions: An example is mts100 vs mts100v3 which, beside being virtually identical, report themselves with different
        'key_digest' but have no distinction in terms of 'subid_prefix' (0100)."""

    DEVICES_LIBRARY: Final


_json_dict = dict[str, Any]


class DeviceParameters(_json_dict):
    def __init__(self, data: _json_dict):
        _json_dict.__init__(self, data)

    def __missing__(self, key: str) -> "Any":
        if "parent" in self:
            return DEVICES_LIBRARY[self["parent"]][key]
        raise KeyError(
            f"Device parameter '{key}' not found in device parameters dictionary."
        )

    def get(self, key, default=None):
        # Override dict.get since it skips calling __missing__
        try:
            return self[key]
        except KeyError:
            return default


class DevicesDict(dict[str, DeviceParameters]):
    def __init__(self):
        devices: list["DeviceParametersDictType | SubDeviceParametersDictType"] = (
            json.load(
                open(
                    file=Path(__file__).with_name("devices.json"),
                    mode="r",
                    encoding="utf-8",
                )
            )
        )
        # Generate (global) dict entries for each type specified in the parameter set
        dict.__init__(
            self,
            (
                (content["type"], DeviceParameters(content))  # type: ignore
                for content in devices
            ),
        )
        # Post-processing
        for type, parameters in self.items():

            if "parent" not in parameters:
                # Setup 'intrinsic' parent-child based on type prefix i.e.
                # 'mtsXXX' is a child type of 'mts'
                # 'mts1XX' is a child type of 'mts1' (which is a child of 'mts')
                # and so on.
                # This is computed on prefixes appearing as 'type' key in the json schema
                if parent := self._lookup_prefix(type):
                    parameters["parent"] = parent

            if "subid_prefix" in parameters:
                subid_prefix = parameters["subid_prefix"]
                assert subid_prefix not in SUBID_MAP_TYPE
                SUBID_MAP_TYPE[subid_prefix] = parameters["type"]

    def __missing__(self, type: str) -> DeviceParameters:
        """
        When a device type is missing from the configuration we'll lookup the closest prefix matching
        and create a new entry with the same parameters reference.
        """
        if parent := self._lookup_prefix(type):
            _parameters = DeviceParameters(
                {
                    "type": type,
                    "parent": parent,
                }
            )
        else:
            _parameters = DeviceParameters(
                {
                    "type": type,
                    "name": type,
                }
            )
        self[type] = _parameters
        return _parameters

    def _lookup_prefix(self, type: str) -> str | None:
        """Search among current device parameters the best-matching type (startswith)
        excluding the type itself."""
        bestmatch = ""
        for prefix in (
            _prefix
            for _prefix in self.keys()
            if type.startswith(_prefix) and (type != _prefix)
        ):
            if len(prefix) > len(bestmatch):
                bestmatch = prefix
        return bestmatch


SUBID_MAP_TYPE = {}
DEVICES_LIBRARY = DevicesDict()
