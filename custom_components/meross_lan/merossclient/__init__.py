"""
A collection of utilities to help managing the Meross device protocol
"""

import asyncio
from datetime import UTC, datetime
import importlib
import re
from time import gmtime, time
from typing import TYPE_CHECKING, Callable, NamedTuple, override
import zoneinfo

from .library import DEVICES_LIBRARY
from .protocol import const as mc, namespaces as mn

if TYPE_CHECKING:
    from datetime import tzinfo
    from types import ModuleType
    from typing import (
        Any,
        Callable,
        ClassVar,
        Collection,
        Final,
        Iterable,
        Mapping,
        NamedTuple,
        NotRequired,
        Protocol,
        Self,
        Sequence,
        TypedDict,
        Unpack,
    )

    from cloudapi import DeviceInfoType, LatestVersionType

    from .library import DeviceParameters
    from .protocol import types as mt

    _ASYNC_LOCK: Final[asyncio.Lock]
    _AVAILABLE_TIMEZONES: Final[list[str]]
    _ZONEINFO: Final[dict[str, zoneinfo.ZoneInfo]]
    _IMPORT_MODULE_CACHE: Final[dict[str, ModuleType]]

try:
    import json
    from random import randint

    class MEROSSDEBUG:
        # this will raise an OSError on non-dev machines missing the
        # debug configuration so the MEROSSDEBUG symbol will be invalidated
        data: dict = json.load(
            open(
                file="./custom_components/meross_lan/merossclient/debug.secret.json",
                mode="r",
                encoding="utf-8",
            )
        )

        cloudapi_login = data.get("login")
        cloudapi_device_devlist = data.get("Device_devList")
        cloudapi_device_latestversion = data.get("Device_latestVersion")

        mqtt_connect_probability = 50

        @staticmethod
        def mqtt_random_connect():
            return randint(0, 99) < MEROSSDEBUG.mqtt_connect_probability

        mqtt_disconnect_probability = 0

        @staticmethod
        def mqtt_random_disconnect():
            return randint(0, 99) < MEROSSDEBUG.mqtt_disconnect_probability

        # MerossHTTPClient debug patching
        http_disc_end = 0
        http_disc_duration = 25
        http_disc_probability = 0

        @staticmethod
        def http_random_timeout():
            if MEROSSDEBUG.http_disc_end:
                if time() < MEROSSDEBUG.http_disc_end:
                    raise TimeoutError()
                MEROSSDEBUG.http_disc_end = 0
                return

            if randint(0, 99) < MEROSSDEBUG.http_disc_probability:
                MEROSSDEBUG.http_disc_end = time() + MEROSSDEBUG.http_disc_duration
                raise TimeoutError()

except Exception:
    MEROSSDEBUG = None  # type: ignore


#
# General purpose utilities for payload handling
#
def _meross_payload_merge_hasher(item):
    """
    This is a default hasher function used to identify items in lists
    representing indexed payloads like channel dicts, effects, triggers.
    It is used in combination with merge_lists (and merge_dicts) to recursively
    merge lists of dicts where each dict is identified by some 'indexing' key
    like 'channel' or 'id'.
    """
    # _hasher is used to check for list items equality in order to merge 2 lists
    item_type = type(item)
    if item_type is dict:
        # we're interested in merging dicts representing channels/indexed payloads
        # so we just brute-force use the 'channel' key if present
        try:
            # most commonly used key
            channel = item[mc.KEY_CHANNEL]
            # there might also be a 'subId' key used for indexing
            try:
                return (item[mc.KEY_SUBID], channel)
            except KeyError:
                return channel
        except KeyError:
            pass
        try:
            # hub subdevices payloads (or triggers/timers which also include channel though)
            return item[mc.KEY_ID]
        except KeyError:
            pass

        try:
            # other indexed payloads like effects
            return item[mc.KEY_ID_]
        except KeyError:
            pass

        try:
            sub_item: tuple[str, "Any"] = next(iter(item.items()))
            return ":".join(
                (sub_item[0], str(_meross_payload_merge_hasher(sub_item[1])))
            )
        except:
            pass
        return id(mn.EMPTY_DICT)

    elif item_type is list:
        # might be whatever list of items.
        # This happens when a list is embedded in a list.
        # we assume this to be a very rare case not useful anyway.
        # but we need to be careful since the merging could 'explode' our
        # data structure if we don't handle this properly.
        # Also, the concept of the hasher function prevents us from
        # merging list of dicts embedded in lists anyway.
        try:
            return _meross_payload_merge_hasher(item[0])
        except IndexError:
            return id(mn.EMPTY_LIST)

    else:
        return item


def merge_dicts[_T: dict](
    original: _T, update: "Mapping", hasher: "Callable" = _meross_payload_merge_hasher
) -> _T:
    """
    Recursively merge two dictionaries with keys from 'update'
    overwriting those in 'original'. The original dict is modified
    in place and returned for convenience.
    """
    for update_key, update_value in update.items():
        try:
            original_value = original[update_key]
            original_type = type(original_value)
            if original_type == type(update_value):
                if original_type is dict:
                    original[update_key] = merge_dicts(
                        original_value, update_value, hasher
                    )
                    continue
                elif original_type is list:
                    original[update_key] = merge_lists(
                        original_value, update_value, hasher
                    )
                    continue
        except KeyError:
            pass

        original[update_key] = update_value
    return original


def merge_lists(
    original: "Iterable",
    update: "Iterable",
    hasher: "Callable" = _meross_payload_merge_hasher,
) -> list:
    """
    Recursively merge two lists based on a hasher function used to identify which
    items in the lists are to be considered the same and thus merged. The original list is not modified.
    This is mainly intended to merge list of dicts where each dict is also recursively merged based on
    some generic key matching as defined in hasher.
    Typical example is a list of channel payloads where each dict in the list has a 'channel' key.
    """
    try:
        return [
            value
            for value in merge_dicts(
                {hasher(item): item for item in original},
                {hasher(item): item for item in update},
                hasher,
            ).values()
        ]
    except TypeError:
        return list(update)


def get_element_by_key[_T: "Mapping"](
    src: list[_T], key_value: "mt.JsonType", key=mc.KEY_CHANNEL
) -> _T:
    """
    scans the payload(list) looking for the first item matching
    the key value. Usually looking for the matching channel payload
    inside list payloads
    """
    if type(key_value) is dict:
        key_value = key_value[key]

    for p in src:
        if p.get(key) == key_value:
            return p

    raise KeyError(f"No match for key '{key}' on value:'{key_value}' in {src}")


def delete_element_by_key(payload: list, key: str, value):
    """
    Scans the payload(list) removing (dict) elements whose 'key' matches value.
    """
    for p in tuple(payload):
        try:
            if p[key] == value:
                payload.remove(p)
        except KeyError:
            pass


def get_element_by_index[_T: "Mapping"](src: list[_T], index: "mn.IndexValue") -> _T:
    """
    scans the payload(list) looking for the first item matching
    the index. Usually looking for the matching channel payload
    inside list payloads
    """
    for p in src:
        if index.matches(p):
            return p

    raise KeyError(f"No match for index '{index}' in {src}")


def get_element_by_index_safe[_T: "Mapping"](
    src: list[_T], index: "mn.IndexValue"
) -> _T | None:
    """
    scans the payload(list) looking for the first item matching
    the index. Usually looking for the matching channel payload
    inside list payloads
    """
    for p in src:
        if index.matches(p):
            return p


def update_dict_strict[_T: "mt.JsonDict"](
    dst_dict: _T, src_dict: "mt.JsonMapping"
) -> _T:
    """Updates (merge) the dst_dict with values from src_dict checking
    their existence in dst_dict before applying. Used in emulators to update
    current state when receiving a SET payload. This is needed for testing so
    that we're sure the meross_lan client doesn't pollute the emulator device
    state with wrong or unexpected keys. TODO: we should also add a semantic
    value check to ensure it is valid.
    Returns a dict with the old key values in dst_dict if changed (empty means no update).
    """
    changed: _T = {}  # type: ignore
    for key in src_dict.keys() & dst_dict.keys():
        src_value = src_dict[key]
        dst_value = dst_dict[key]
        dst_type = type(dst_value)
        if dst_type is type(src_value):
            if dst_type is dict:
                if _inner_changed := update_dict_strict(dst_value, src_value):
                    changed[key] = _inner_changed
            elif dst_value != src_value:
                changed[key] = dst_value
                dst_dict[key] = src_value
    return changed


def update_dict_strict_by_index[_T: "mt.JsonDict"](
    dst: "_T | list[_T]", src_dict: _T, index_type=mn.IndexType.channel
) -> tuple[_T, _T]:
    """
    Much like 'get_element_by_key' matches the indexed dict inside dst (or dst itself).
    Usually looking for the matching channel dict inside a dicts list. Before returning,
    merges the src_dict into the matched dst_dict.
    Returns both the updated dst dict and the 'changed' dict with
    previous key values (see 'update_dict_strict').
    """
    index = index_type.index(src_dict)
    for dst_dict in extract_dict_payloads(dst):
        if index.matches(dst_dict):
            return dst_dict, update_dict_strict(dst_dict, src_dict)
    raise KeyError(f"No match for index '{index_type}' on '{src_dict}' in {dst}")


def extract_dict_payloads[_T](payload: "_T | Sequence[_T]") -> "Iterable[_T]":
    """
    Helper generator to manage payloads which might carry list of payloads:
    payload = { "channel": 0, "onoff": 1}
    or
    payload = [{ "channel": 0, "onoff": 1}]
    """
    if type(payload) is list:
        for p in payload:
            yield p
    elif payload:  # assert isinstance(payload, dict)
        yield payload  # type: ignore


def datetime_from_epoch(epoch, tz: "tzinfo | None"):
    """
    converts an epoch (UTC seconds) in a datetime.
    Faster than datetime.fromtimestamp with less checks
    and no care for milliseconds.
    If tz is None it'll return a naive datetime in UTC coordinates
    """
    y, m, d, hh, mm, ss, weekday, jday, dst = gmtime(epoch)
    if tz is UTC:
        return datetime(y, m, d, hh, mm, min(ss, 59), 0, tz)
    elif tz is None:
        return datetime(y, m, d, hh, mm, min(ss, 59), 0, UTC).replace(tzinfo=None)
    else:
        return datetime(y, m, d, hh, mm, min(ss, 59), 0, UTC).astimezone(tz)


def simple_slug(value: str):
    """A very simple slugify implementation to avoid the overhead of a full slugify library.
    This is intended to work on slugification of meross symbols appearing in protocol payloads.
    """
    return value.lower().replace(".", "_")


def versiontuple(version: str | None) -> "mt.VersionTupleType":
    """
    Splits a version string like "1.2.3" into a tuple of integers (1,2,3)
    """
    return tuple(map(int, version.split("."))) if version else ()


_ASYNC_LOCK = asyncio.Lock()
_AVAILABLE_TIMEZONES = []


async def async_available_timezones():
    """
    Returns a sorted list of tznames as found on the system.
    This is an async friendly version of zoneinfo.available_timezones
    which also removes 'pathological' tznames which are likely no use for the scope.
    The main purpose for this api is to have a list of tznames to be used for Meross
    devices time zone configuration.
    """
    if _AVAILABLE_TIMEZONES:
        return _AVAILABLE_TIMEZONES

    def _load():
        """
        These functions will use low levels imports and HA core 2024.5
        complains about executing it in the main loop thread. We'll
        so run these in an executor.
        The remove pattern here has been suggested by Gemini as a comprehensive rule to
        filter out unwanted zone names
        """
        # Comprehensive regex to catch:
        # 1. Single-word legacy/placeholders (e.g., 'localtime', 'Factory', 'GMT', 'Cuba')
        # 2. Administrative zones (e.g., 'Etc/GMT+5')
        # 3. Legacy fixed-offset zones (e.g., 'EST5EDT', 'W-SU')
        UNWANTED_TZ_PATTERN = re.compile(
            r"^[^/]+$|"  # No slash (e.g., Factory, localtime, GMT, Egypt)
            r"^Etc/|"  # Starts with Etc/
            r"^[A-Z]{3,4}\d[A-Z]{3,4}$"  # Legacy standard/daylight patterns (e.g., EST5EDT)
        )

        return sorted(
            [
                tzname
                for tzname in zoneinfo.available_timezones()
                if not UNWANTED_TZ_PATTERN.match(tzname)
            ]
        )

    async with _ASYNC_LOCK:
        if not _AVAILABLE_TIMEZONES:
            _AVAILABLE_TIMEZONES.extend(
                await asyncio.get_event_loop().run_in_executor(None, _load)
            )

    return _AVAILABLE_TIMEZONES


_ZONEINFO = {}


async def async_load_zoneinfo(key: str, /):
    """
    Creates a ZoneInfo instance from an executor.
    HA core 2024.5 might complain if ZoneInfo needs to load files (no cache hit)
    so we have to always demand this to an executor because the 'decision' to
    load is embedded inside the ZoneInfo initialization.
    A bit cumbersome though..
    """
    try:
        return _ZONEINFO[key]
    except KeyError:
        _ZONEINFO[key] = tz = await asyncio.get_event_loop().run_in_executor(
            None,
            zoneinfo.ZoneInfo,
            key,
        )
        return tz


_IMPORT_MODULE_CACHE = {}


async def async_import_module(name: str, package="merossclient", /):
    f_name = f"{package}.{name}"
    try:
        return _IMPORT_MODULE_CACHE[f_name]
    except KeyError:
        async with _ASYNC_LOCK:
            # check (again) the module was not asyncronously loaded when waiting the lock
            try:
                return _IMPORT_MODULE_CACHE[f_name]
            except KeyError:
                module = await asyncio.get_event_loop().run_in_executor(
                    None, importlib.import_module, name, package
                )
                _IMPORT_MODULE_CACHE[f_name] = module
                return module


class HostAddress:
    """Helper class to build an host:port representation for broker addresses
    carried in Meross payloads."""

    host: str
    port: int

    __slots__ = (
        "host",
        "port",
    )

    @staticmethod
    def build(address: str, default_port=mc.MQTT_DEFAULT_PORT):
        """Splits the eventual :port suffix from domain and return (host, port)"""
        # TODO: maybe use a regex to enforce some syntax and raise error when explicitly wrong
        if (colon_index := address.find(":")) != -1:
            return HostAddress(address[0:colon_index], int(address[colon_index + 1 :]))
        else:
            return HostAddress(address, default_port)

    @staticmethod
    def from_device_info(device_info: "DeviceInfoType"):
        """Returns an iterator for (unique) host addresses extracted from a DeviceInfoType cloudapi struct."""
        try:
            domain = HostAddress.build(device_info[mc.KEY_DOMAIN])
        except Exception:
            pass
        else:
            yield domain

        try:
            reserved_domain = HostAddress.build(device_info[mc.KEY_RESERVEDDOMAIN])
        except Exception:
            pass
        else:
            if reserved_domain != domain:
                yield reserved_domain

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port

    def __hash__(self):
        return hash((self.host, self.port))

    def __eq__(self, value):
        return (
            isinstance(value, HostAddress)
            and (self.host == value.host)
            and (self.port == value.port)
        )

    def __str__(self) -> str:
        return f"{self.host}:{self.port}"


def get_macaddress_from_uuid(uuid: str):
    """Infers the device mac address from the UUID"""
    return ":".join(re.findall("..", uuid[-12:].lower()))


def fmt_macaddress(macaddress: str):
    """internal component macaddress representation (lowercase without dots/colons)"""
    return macaddress.replace(":", "").lower()


def is_device_online(payload: "mt.JsonMapping") -> bool:
    try:
        return payload[mc.KEY_ONLINE][mc.KEY_STATUS] == mc.STATUS_ONLINE
    except Exception:
        return False


def get_port_safe(p_dict: "mt.JsonMapping", key: str) -> int:
    """
    Parses the "firmware" dict in device descriptor (coming from NS_ALL)
    or the "debug" dict and returns the broker port value or what we know
    is the default for Meross.
    """
    try:
        return int(p_dict[key]) or mc.MQTT_DEFAULT_PORT
    except Exception:
        return mc.MQTT_DEFAULT_PORT


def get_active_broker(p_debug: "mt.JsonMapping"):
    """
    Parses the "debug" dict coming from NS_SYSTEM_DEBUG and returns
    current MQTT active broker
    """
    p_cloud = p_debug[mc.KEY_CLOUD]
    active_server: str = p_cloud[mc.KEY_ACTIVESERVER]
    if active_server == p_cloud[mc.KEY_MAINSERVER]:
        return HostAddress(active_server, get_port_safe(p_cloud, mc.KEY_MAINPORT))
    elif active_server == p_cloud[mc.KEY_SECONDSERVER]:
        return HostAddress(active_server, get_port_safe(p_cloud, mc.KEY_SECONDPORT))
    else:
        raise Exception(
            "Unable to detect active MQTT broker from current device debug info"
        )


class Descriptor:
    """
    Base class for device descriptors. This works much like a 'wrapper' to help extract rather static informations from the
    device description exposed in some dedicated payloads. See the descendants for more clues about information extraction.
    In terms of 'data stability' this is meant to be associated with a physical device or subdevice instance and updated, eventually
    with payloads from the same device. There is no check in place to avoid this but the class is designed so.
    """

    class _Attr(NamedTuple):
        func: Callable[[Descriptor], Any]
        reset_on_attr: tuple[str, ...] = ()
        """Collection of depending fields (attributes names) for which a change (setattr) should invalidate the attribute itself
        so that it is recomputed at next access."""

    # re-usable presets for _Attr definitions
    _ATTR_RESET_TYPE = (mc.KEY_TYPE,)
    _ATTR_RESET_TYPE_SUBTYPE = (
        mc.KEY_TYPE,
        mc.KEY_SUBTYPE,
    )

    if TYPE_CHECKING:
        _DYNAMIC_ATTRS: ClassVar[Mapping[str, _Attr]]
        id: Final[str]  # type: ignore
        type: str
        subType: str
        fqtype: str
        parameters: DeviceParameters
        hw_version: str | None
        fw_version: str | None
        productname: str
        productnametype: str
        type_class: str  # The 'prefix' of the device type
        is_refoss: bool

    # _DYNAMIC_ATTRS describes attributes behaving more or less like cached_properties
    # with the trick they got reset (conditionally) every time we update the descriptor
    # with a fresh payload so they would be recalculated.
    _DYNAMIC_ATTRS = {
        mc.KEY_ID: _Attr(lambda _self: mc.TYPE_UNKNOWN),
        mc.KEY_TYPE: _Attr(lambda _self: mc.TYPE_UNKNOWN),
        mc.KEY_SUBTYPE: _Attr(lambda _self: mc.TYPE_UNKNOWN),
        "fqtype": _Attr(
            lambda _self: f"{_self.type}:{_self.subType}", _ATTR_RESET_TYPE_SUBTYPE
        ),
        "parameters": _Attr(
            lambda _self: DEVICES_LIBRARY[_self.type], _ATTR_RESET_TYPE
        ),
        "hw_version": _Attr(lambda _self: None),
        "fw_version": _Attr(lambda _self: None),
        "productname": _Attr(lambda _self: _self.parameters["name"], _ATTR_RESET_TYPE),
        "productnametype": _Attr(
            lambda _self: (
                f"{_self.productname} ({_self.type})"
                if _self.productname != _self.type
                else _self.type
            ),
            _ATTR_RESET_TYPE,
        ),
        "type_class": _Attr(
            lambda _self: (
                re.match(r"^[a-z]*", _self.type).group(0)  # type: ignore # This will always match
            ),
            _ATTR_RESET_TYPE,
        ),
        "is_refoss": _Attr(
            lambda _self: _self.parameters.get("is_refoss"), _ATTR_RESET_TYPE
        ),
    }

    __slots__ = (*_DYNAMIC_ATTRS.keys(),)

    def __getattr__(self, name):
        cls: Descriptor
        for cls in type(self).mro():  # type: ignore
            try:
                value = cls._DYNAMIC_ATTRS[name].func(self)
                setattr(self, name, value)
                return value
            except KeyError:
                if cls is Descriptor:
                    break
                else:
                    continue
        raise AttributeError(
            f"'{type(self).__name__}' object has no attribute '{name}'"
        )

    def reset(self, attr_name: str):
        cls: Descriptor
        for cls in type(self).mro():  # type: ignore
            for name in (
                _name
                for _name, _attr in cls._DYNAMIC_ATTRS.items()
                if attr_name in _attr.reset_on_attr
            ):
                try:
                    delattr(self, name)
                except AttributeError:
                    pass
            if cls is Descriptor:
                break

    def update_type(self, type: str, subtype: str):
        """Used to update the original type/subType pair from cloud info.
        In general we extract type/subType from device querying but cloudapi might
        report a 'refined' pair. This is true for both devices and subdevices.
        We have notes of device subType 'override' in #774 and this is sensible in order
        to correctly match firmware versions availability.
        Also, and more important, subdevice type/subtype is not always clearly inferred
        from hub querying (#773) thus the need to have a reliable and consistent way to fix this.
        """
        if self.type != type:
            self.type = type
            self.reset(mc.KEY_TYPE)
        if self.subType != subtype:
            self.subType = subtype
            self.reset(mc.KEY_SUBTYPE)

    @property
    def fw_version_t(self):
        return versiontuple(self.fw_version)

    def get_upgrade_info(
        self, latest_version: "LatestVersionType", /
    ) -> tuple[str | None, ...]:
        """If an update is available returns a tuple of (installed_version, latest_version, release_summary)."""
        try:
            return (
                self.fw_version,
                latest_version.get(mc.KEY_VERSION),
                latest_version.get(mc.KEY_DESCRIPTION),
            )
        except Exception:
            return self.fw_version, None, None

    def get_upgrade_payload(
        self, latest_version: "LatestVersionType", /
    ) -> "mt.control.Upgrade":
        """Builds and returns the correct upgrade payload if an upgrade is available, otherwise returns empty mutable dict."""
        raise NotImplementedError("get_upgrade_payload")


class SubDeviceDescriptor(Descriptor):
    """
    Utility class to extract various info from Hub subdevice descriptors
    coming from the hub digest payload
    """

    _Attr = Descriptor._Attr

    if TYPE_CHECKING:
        parent: Final["DeviceDescriptor"]
        digest: mt.hub.Digest_SubDevice

        key_digest: str
        """Parses the subdevice dict from the hub digest to identify it's 'type'.
        Raises StopIteration if unable to find a valid digest key."""

    DIGEST_TYPE_MAP = {
        mc.KEY_SMOKEALARM: mc.TYPE_GS559,
        mc.KEY_TEMPHUM: mc.TYPE_MS100F,
        mc.KEY_TEMPHUMI: mc.TYPE_MS130,
        mc.KEY_DOORWINDOW: mc.TYPE_MS200,
        mc.KEY_WATERLEAK: mc.TYPE_MS400,
    }

    @staticmethod
    def get_key_digest(digest: "mt.JsonMapping") -> str:
        """Parses the subdevice dict from the hub digest to identify it's 'type'.
        Raises StopIteration if unable to find a valid digest key."""
        return (
            p_key for p_key, p_value in digest.items() if type(p_value) is dict
        ).__next__()

    @staticmethod
    def _infer_type_from_digest(_self: "SubDeviceDescriptor", /) -> str:
        """Infers the subdevice type from the digest keys. This is needed since some subdevices
        don't include a 'type' key in their digest and we need to infer it from the keys present in the digest.
        """
        try:
            return SubDeviceDescriptor.DIGEST_TYPE_MAP[_self.key_digest]
        except KeyError:
            if mc.KEY_MST in _self.digest:
                return (
                    mc.TYPE_MST200
                    if "waDet" in _self.digest[mc.KEY_MST]
                    else mc.TYPE_MST100
                )
            return _self.key_digest

    _DYNAMIC_ATTRS = {
        mc.KEY_ID: _Attr(lambda _self: _self.digest[mc.KEY_ID]),
        mc.KEY_TYPE: _Attr(
            lambda _self: SubDeviceDescriptor._infer_type_from_digest(_self),
        ),
        "key_digest": _Attr(
            lambda _self: SubDeviceDescriptor.get_key_digest(_self.digest),
        ),
    }

    __slots__ = (
        "parent",
        "digest",
        *(set(_DYNAMIC_ATTRS.keys()) - set(Descriptor.__slots__)),
    )

    def __init__(self, parent: "DeviceDescriptor", digest: "mt.hub.Digest_SubDevice"):
        self.parent = parent
        self.digest = digest

    def update(self, digest: "mt.hub.Digest_SubDevice"):
        self.digest = digest

    @override
    def get_upgrade_payload(
        self, latest_version: "LatestVersionType", /
    ) -> "mt.control.Upgrade":
        if (self.type != latest_version[mc.KEY_TYPE]) or (
            self.subType != latest_version[mc.KEY_SUBTYPE]
        ):
            raise ValueError(
                f"Latest version info {latest_version} does not match device type/subtype {self.type}/{self.subType}"
            )
        fw_version = self.fw_version
        if not fw_version:
            return {}
        upgrade_payload: "mt.control.Upgrade" = {}
        if versiontuple(latest_version[mc.KEY_VERSION]) > versiontuple(fw_version):
            upgrade_payload["subdev"] = [
                {
                    "devid": self.id,
                    mc.KEY_URL: latest_version[mc.KEY_URL],
                    mc.KEY_MD5: latest_version[mc.KEY_MD5],
                }
            ]
        return upgrade_payload


class DeviceDescriptor(Descriptor):
    """
    Describes general device properties/configuration as extracted from Appliance.System.All/Ability.
    """

    _Attr = Descriptor._Attr

    if TYPE_CHECKING:

        # _DYNAMIC_ATTRS: ClassVar[Mapping[str, tuple[bool, Callable[[Self], Any]]]]

        payload: mt.JsonDict
        channels: Final[Collection[int]]
        # cached accessors to native keys in Appliance.System.All payload
        all: mt.system.All
        ability: mt.JsonMapping
        digest: mt.system.All_Digest
        control: mt.system.All_Control
        system: mt.system.All_System
        hardware: mt.system.Hardware
        firmware: mt.system.Firmware
        online: mt.system.Online
        type: str
        subType: str
        macAddress: str
        macAddress_fmt: str
        innerIp: str | None
        userId: str
        time: mt.system.Time
        timezone: str | None
        is_hub: bool
        subdevices: list[
            SubDeviceDescriptor
        ]  # raises exception if the device is not a hub
        server: Final[HostAddress]  # type: ignore
        secondServer: Final[HostAddress]  # type: ignore
        # devices with additional mcu firmware
        mcu: mt.mcu.Firmware | mt.JsonDict | None

    _ATTR_RESET_PAYLOAD = (mc.KEY_PAYLOAD,)
    _DYNAMIC_ATTRS = {
        mc.KEY_ID: _Attr(lambda _self: _self.hardware[mc.KEY_UUID]),
        mc.KEY_ALL: _Attr(
            lambda _self: _self.payload.get(mc.KEY_ALL, mn.EMPTY_DICT),
            _ATTR_RESET_PAYLOAD,
        ),
        mc.KEY_ABILITY: _Attr(
            lambda _self: _self.payload.get(mc.KEY_ABILITY, mn.EMPTY_DICT),
            _ATTR_RESET_PAYLOAD,
        ),
        mc.KEY_DIGEST: _Attr(
            lambda _self: _self.all.get(mc.KEY_DIGEST, mn.EMPTY_DICT),
            _ATTR_RESET_PAYLOAD,
        ),
        mc.KEY_CONTROL: _Attr(
            lambda _self: _self.all.get(mc.KEY_CONTROL, mn.EMPTY_DICT),
            _ATTR_RESET_PAYLOAD,
        ),
        mc.KEY_SYSTEM: _Attr(
            lambda _self: _self.all.get(mc.KEY_SYSTEM, mn.EMPTY_DICT),
            _ATTR_RESET_PAYLOAD,
        ),
        mc.KEY_HARDWARE: _Attr(
            lambda _self: _self.system.get(mc.KEY_HARDWARE, mn.EMPTY_DICT),
            _ATTR_RESET_PAYLOAD,
        ),
        mc.KEY_FIRMWARE: _Attr(
            lambda _self: _self.system.get(mc.KEY_FIRMWARE, mn.EMPTY_DICT),
            _ATTR_RESET_PAYLOAD,
        ),
        mc.KEY_ONLINE: _Attr(
            lambda _self: _self.system.get(mc.KEY_ONLINE, mn.EMPTY_DICT),
            _ATTR_RESET_PAYLOAD,
        ),
        mc.KEY_TYPE: _Attr(
            lambda _self: _self.hardware.get(mc.KEY_TYPE, mc.MANUFACTURER)
        ),
        mc.KEY_SUBTYPE: _Attr(
            lambda _self: _self.hardware.get(mc.KEY_SUBTYPE, mc.KEY_)
        ),
        "hw_version": _Attr(
            lambda _self: _self.hardware.get(mc.KEY_VERSION), _ATTR_RESET_PAYLOAD
        ),
        "fw_version": _Attr(
            lambda _self: _self.firmware.get(mc.KEY_VERSION), _ATTR_RESET_PAYLOAD
        ),
        mc.KEY_MACADDRESS: _Attr(
            lambda _self: _self.hardware.get(mc.KEY_MACADDRESS, mc.KEY_)
        ),
        "macAddress_fmt": _Attr(lambda _self: fmt_macaddress(_self.macAddress)),
        mc.KEY_INNERIP: _Attr(
            lambda _self: _self.firmware.get(mc.KEY_INNERIP), _ATTR_RESET_PAYLOAD
        ),
        mc.KEY_USERID: _Attr(
            lambda _self: str(_self.firmware.get(mc.KEY_USERID)), _ATTR_RESET_PAYLOAD
        ),
        mc.KEY_TIME: _Attr(
            lambda _self: _self.system.get(mc.KEY_TIME, mn.EMPTY_DICT),
            _ATTR_RESET_PAYLOAD,
        ),
        mc.KEY_TIMEZONE: _Attr(
            lambda _self: _self.time.get(mc.KEY_TIMEZONE), _ATTR_RESET_PAYLOAD
        ),
        "is_hub": _Attr(lambda _self: mc.KEY_HUB in _self.digest),
        "subdevices": _Attr(
            lambda _self: (
                [
                    SubDeviceDescriptor(_self, sd)
                    for sd in _self.digest[mc.KEY_HUB][mc.KEY_SUBDEVICE]
                ]
            ),
            _ATTR_RESET_PAYLOAD,
        ),
        "server": _Attr(
            lambda _self: HostAddress(
                _self.firmware[mc.KEY_SERVER],
                get_port_safe(_self.firmware, mc.KEY_PORT),
            ),
            _ATTR_RESET_PAYLOAD,
        ),
        "secondServer": _Attr(
            lambda _self: HostAddress(
                _self.firmware[mc.KEY_SECONDSERVER],
                get_port_safe(_self.firmware, mc.KEY_SECONDPORT),
            ),
            _ATTR_RESET_PAYLOAD,
        ),
    }

    __slots__ = (
        mc.KEY_PAYLOAD,
        "channels",
        "mcu",
        *(set(_DYNAMIC_ATTRS.keys()) - set(Descriptor.__slots__)),
    )

    def __init__(self, payload: "mt.JsonDict"):
        self.payload = payload
        try:
            self.channels = self.parameters["channels"]
        except KeyError:
            # infer from digest payload
            self.channels = _channels = set[int]()

            def _search_channels(d: "mt.JsonMapping"):
                channel = d.get(mc.KEY_CHANNEL)
                if type(channel) is int:
                    _channels.add(channel)
                else:
                    for _value in d.values():
                        _value_type = type(_value)
                        if _value_type is dict:
                            _search_channels(_value)
                        elif _value_type is list:
                            for item in _value:
                                if type(item) is dict:
                                    _search_channels(item)

            _search_channels(self.digest)

        # mcu firmware info need to be filled at runtime when/if needed by querying
        # firmware namespaces. When 'None' it means we have no mcu upgrade needs while
        # an empty dict means the device has mcu firmware but we don't know its version yet.
        if (mn.Appliance_Mcu_Firmware in self.ability) or (
            mn.Appliance_Mcu_Hp110_Firmware in self.ability
        ):
            self.mcu = mn.EMPTY_DICT
        else:
            self.mcu = None

    def update(self, payload: "mt.JsonMapping"):
        self.payload.update(payload)
        self.reset(mc.KEY_PAYLOAD)

    def update_time(self, time: "mt.system.Time"):
        self.system[mc.KEY_TIME] = time
        self.time = time
        self.timezone = time.get(mc.KEY_TIMEZONE)

    @property
    def servers(self):
        """list of configured brokers in the device"""
        _servers: list[HostAddress] = []
        try:
            _servers.append(self.server)
            if self.secondServer != _servers[0]:
                _servers.append(self.secondServer)
        except KeyError:
            pass
        return _servers

    def get_subdevice(self, subid: str) -> SubDeviceDescriptor:
        """Returns the SubDeviceDescriptor matching the sub_id"""
        return next((sd for sd in self.subdevices if sd.id == subid))

    @override
    def get_upgrade_info(
        self, latest_version: "LatestVersionType", /
    ) -> tuple[str | None, ...]:
        try:
            upgrade_payload = self.get_upgrade_payload(latest_version)
            if mc.KEY_MCU in upgrade_payload:
                assert self.mcu
                return (
                    self.mcu[mc.KEY_VERSION],
                    latest_version[mc.KEY_MCU][0][mc.KEY_VERSION],
                    latest_version.get(mc.KEY_DESCRIPTION),
                )
            else:
                return (
                    self.fw_version,
                    latest_version[mc.KEY_VERSION],
                    latest_version.get(mc.KEY_DESCRIPTION),
                )
        except Exception as e:
            return self.fw_version, None, None

    @override
    def get_upgrade_payload(
        self, latest_version: "LatestVersionType", /
    ) -> "mt.control.Upgrade":
        if (self.type != latest_version[mc.KEY_TYPE]) or (
            self.subType != latest_version[mc.KEY_SUBTYPE]
        ):
            raise ValueError(
                f"Latest version info {latest_version} does not match device type/subtype {self.type}/{self.subType}"
            )
        upgrade_payload: "mt.control.Upgrade" = {}
        if versiontuple(latest_version[mc.KEY_VERSION]) > versiontuple(self.fw_version):
            upgrade_payload[mc.KEY_URL] = latest_version[mc.KEY_URL]
            upgrade_payload[mc.KEY_MD5] = latest_version[mc.KEY_MD5]
        if self.mcu is not None:
            mcu_latest_version = latest_version[mc.KEY_MCU][0]
            if versiontuple(mcu_latest_version[mc.KEY_VERSION]) > versiontuple(self.mcu[mc.KEY_VERSION]):  # type: ignore
                upgrade_payload[mc.KEY_MCU] = [
                    {
                        mc.KEY_TYPE: mcu_latest_version[mc.KEY_TYPE],
                        mc.KEY_URL: mcu_latest_version[mc.KEY_URL],
                        mc.KEY_MD5: mcu_latest_version[mc.KEY_MD5],
                    }
                ]
        return upgrade_payload
