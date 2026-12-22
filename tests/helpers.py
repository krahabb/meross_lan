import asyncio
import base64
from collections import namedtuple
import contextlib
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import re
import time
from typing import TYPE_CHECKING
from unittest.mock import ANY, MagicMock, patch

import aiohttp
from freezegun.api import freeze_time
from homeassistant import config_entries as ce, const as hac
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.meross_lan import const as mlc
from custom_components.meross_lan.config_flow import ConfigFlow
from custom_components.meross_lan.diagnostics import async_get_config_entry_diagnostics
from custom_components.meross_lan.helpers import (
    device as mld,
    manager as mlm,
    meross_profile as mlp,
    mqtt_profile as mlq,
)
from custom_components.meross_lan.merossclient import cloudapi, logging
from custom_components.meross_lan.merossclient.client import Transport
from custom_components.meross_lan.merossclient.protocol import (
    const as mc,
    md5hexdigest,
    namespaces as mn,
)
from custom_components.meross_lan.merossclient.protocol.message import json_loads
import emulator

from . import const as tc

if mlc.HA_VERSION >= (2026, 11):
    # start using 'official' pytest_homeassistant
    PYTEST_HOMEASSISTANT_PLUGIN = "pytest_homeassistant"
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_mqtt_message,
        async_fire_time_changed_exact,
        flush_store,
    )
    from pytest_homeassistant.components.recorder.common import (
        async_wait_recording_done,
    )
    from pytest_homeassistant.test_util.aiohttp import (
        AiohttpClientMocker,
        AiohttpClientMockResponse,
        mock_aiohttp_client,
    )

else:
    PYTEST_HOMEASSISTANT_PLUGIN = "pytest_homeassistant_custom_component"

    from pytest_homeassistant_custom_component.common import (  # type: ignore
        MockConfigEntry,
        async_fire_mqtt_message,
        async_fire_time_changed_exact,
        flush_store,
    )
    from pytest_homeassistant_custom_component.components.recorder.common import (  # type: ignore
        async_wait_recording_done,
    )
    from pytest_homeassistant_custom_component.test_util.aiohttp import (  # type: ignore
        AiohttpClientMocker,
        AiohttpClientMockResponse,
        mock_aiohttp_client,
    )

if TYPE_CHECKING:
    from typing import (
        Any,
        Callable,
        ClassVar,
        Coroutine,
        Final,
        Iterable,
        Mapping,
        NotRequired,
        TypedDict,
        Unpack,
    )

    from freezegun.api import (
        FrozenDateTimeFactory,
        StepTickTimeFactory,
        TickingDateTimeFactory,
        _Freezable,
    )

    _TimeFactory = FrozenDateTimeFactory | StepTickTimeFactory | TickingDateTimeFactory

    from homeassistant.config_entries import (
        ConfigEntriesFlowManager,
        ConfigEntry,
        ConfigFlowResult,
        OptionsFlowManager,
    )
    from homeassistant.core import HomeAssistant, State

    MqttMockPahoClient = MagicMock
    """MagicMock for `paho.mqtt.client.Client`"""
    MqttMockHAClient = MagicMock
    """MagicMock for `homeassistant.components.mqtt.MQTT`."""
    MqttMockHAClientGenerator = Callable[..., Coroutine[Any, Any, MqttMockHAClient]]

    from pytest import CaptureFixture, FixtureRequest, LogCaptureFixture

    from custom_components.meross_lan.helpers.component_api import ComponentApi
    from custom_components.meross_lan.helpers.device import Device
    from custom_components.meross_lan.merossclient.logging import LoggerArgs
    from custom_components.meross_lan.merossclient.protocol.message import (
        MerossMessage,
        MerossResponse,
    )
    from emulator import Emulator, build_emulator_kwargs, build_emulators_kwargs

LOGGER = logging.getLogger("meross_lan.tests")


async def async_assert_flow_menu_to_step(
    flow: "ConfigEntriesFlowManager | OptionsFlowManager",
    result: "ConfigFlowResult",
    menu_step_id: str,
    next_step_id: str,
    next_step_type: FlowResultType = FlowResultType.FORM,
):
    """
    Checks we've entered the menu 'menu_step_id' and chooses 'next_step_id' asserting it works
    Returns the FlowResult at the start of 'next_step_id'.
    """
    assert result["type"] == FlowResultType.MENU  # type: ignore
    assert result["step_id"] == menu_step_id  # type: ignore
    result = await flow.async_configure(
        result["flow_id"],
        user_input={"next_step_id": next_step_id},
    )
    assert result["type"] == next_step_type  # type: ignore
    if next_step_type == FlowResultType.FORM:
        assert result["step_id"] == next_step_id  # type: ignore
    return result


class DictMatcher(dict):
    """
    customize dictionary matching by checking if
    only the keys defined in this object are matched in the
    compared one. It works following the same assumptions as for the ANY
    symbol in the mock library
    """

    def __eq__(self, other):
        for key, value in self.items():
            if value != other.get(key):
                return False
        return True


class MessageMatcher:
    """
    Helper useful when checking the meross messages.
    This is expecially helpful when asserting mock calls where the argument(s)
    is a Meross message dict. Most of the times we cannot execute a perfect match
    nor it is desirable but we just want to be sure some dict key:value pairs are
    set correctly
    """

    def __init__(self, *, header=ANY, payload=ANY):
        self.header = header
        self.payload = payload

    def __eq__(self, reply):
        reply = json_loads(reply)
        # here self.header and self.payload are likely DictMatcher objects
        # in order to chek against some required and stable keys in the message
        return (self.header == reply[mc.KEY_HEADER]) and (
            self.payload == reply[mc.KEY_PAYLOAD]
        )


class LoggableMocker(contextlib.AbstractContextManager):

    raise_on_log_exception: bool

    __slots__ = (
        "raise_on_log_exception",
        "_patch",
        "_mock",
        "_log_exception_old",
    )

    def __init__(self, raise_on_log_exception=False):
        self.raise_on_log_exception = raise_on_log_exception
        self._log_exception_old = logging.Loggable.log_exception
        self._patch = patch.object(
            logging.Loggable,
            "log_exception",
            autospec=True,
            side_effect=self._patch_log_exception,
        )

    def __enter__(self):
        self._mock = self._patch.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._patch.stop()

    def _patch_log_exception(
        self,
        loggable: logging.Loggable,
        level: int,
        exception: Exception,
        msg: str,
        *args,
        **kwargs,
    ):
        self._log_exception_old(loggable, level, exception, msg, *args, **kwargs)
        # pretty useless right now and it is just a working collector
        # of every call made to log_exception.
        # In order to intercept spcific classes/instances we have another approach
        # see config_entry_manager, config_entry_device fixtures.
        if self.raise_on_log_exception:
            raise BaseException() from exception


class TimeMocker(contextlib.AbstractContextManager):
    """
    time mocker helper using freeztime and providing some helpers
    to integrate time changes with HA core mechanics.
    At the time, don't use it together with DeviceContext which
    mocks its own time
    """

    time: "_TimeFactory"

    __slots__ = (
        "hass",
        "time",
        "_freeze_time",
        "_warp_task",
        "_warp_run",
    )

    def __init__(
        self, hass: "HomeAssistant", time_to_freeze: "_Freezable | None" = None
    ):
        super().__init__()
        self.hass = hass
        self._freeze_time = freeze_time(time_to_freeze)
        self._warp_task: asyncio.Future | None = None
        self._warp_run = False
        hass.loop.slow_callback_duration = 2.1

    def __enter__(self):
        self.time = self._freeze_time.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._freeze_time.stop()

    def __call__(self):
        return self.time()

    def tick(self, tick: timedelta | float | int):
        """Advances the time mocker by 'tick' and fires the time changed event in HA
        so that all the asyncio loop TimerHandles scheduled in range are fired accordingly.
        """
        dt_now = self.time.tick(
            tick if isinstance(tick, timedelta) else timedelta(seconds=tick)
        )
        async_fire_time_changed_exact(self.hass, dt_now.replace(tzinfo=UTC))
        return dt_now

    async def async_tick(self, tick: timedelta | float | int):
        """Advances the time mocker by 'tick' and fires the time changed event in HA
        so that all the asyncio loop TimerHandles scheduled in range are fired accordingly
        and waits for all the resulting tasks to be completed."""
        dt_now = self.time.tick(
            tick if isinstance(tick, timedelta) else timedelta(seconds=tick)
        )
        async_fire_time_changed_exact(self.hass, dt_now.replace(tzinfo=UTC))
        await self.hass.async_block_till_done()
        return dt_now

    async def async_move_to(self, target_datetime: datetime):
        """
        Moves the time mocker to the target_datetime.
        It is preferable tu use the 'tick' version since that's in the end the underlying freezeapi engine called.
        """
        return await self.async_tick(target_datetime - self.time())

    async def async_move_to_timer(self, timer: asyncio.TimerHandle):
        """
        Moves the time mocker to the target_datetime.
        It is preferable tu use the 'tick' version since that's in the end the underlying freezeapi engine called.
        """
        return await self.async_tick(timer.when() - self.hass.loop.time())

    async def async_warp(
        self,
        timeout: float | int | timedelta | datetime,
        tick: float | int | timedelta = 1,
    ):
        dt_now = self.time()
        if not isinstance(timeout, datetime):
            timeout = dt_now + (
                timeout
                if isinstance(timeout, timedelta)
                else timedelta(seconds=timeout)
            )
        if not isinstance(tick, timedelta):
            tick = timedelta(seconds=tick)

        """
        This basic time ticking doesn't produce fixed time steps increase
        since the time mocker might also be externally manipulated
        (for example our HTTP mocker introduces a delay)
        This introduces a sort of 'drift' in our time sampling
        while we'd better prefer having stable fixed time steps

        while self.time() < timeout:
            await self.async_tick(tick)

        The following solution instead creates it's own time ramp
        and forces the time mocker to follow our prefixed sampling
        even if it was 'ticked' in other parts of the code

        beware though that the additional ticks don't overflow
        our sampling step tick...as the time could then jump back
        according to this algorithm and might be undesirable
        (to say the least - dunno if freezegun allows this)
        """
        dt_next = dt_now + tick
        while dt_now < timeout:
            dt_now = await self.async_tick(dt_next - dt_now)
            dt_next = dt_next + tick

    async def async_warp_iterator(
        self,
        timeout: float | int | timedelta | datetime,
        tick: float | int | timedelta = 1,
    ):
        """generator version of async time warping (async_warp)"""
        dt_now = self.time()
        if not isinstance(timeout, datetime):
            timeout = dt_now + (
                timeout
                if isinstance(timeout, timedelta)
                else timedelta(seconds=timeout)
            )
        if not isinstance(tick, timedelta):
            tick = timedelta(seconds=tick)

        dt_next = dt_now + tick
        while dt_now < timeout:
            dt_now = await self.async_tick(dt_next - dt_now)
            dt_next = dt_next + tick
            yield dt_now

    @contextlib.asynccontextmanager
    async def async_warp_ex(self, tick: float | int | timedelta = 0.5):
        """
        starts an asynchronous task in an executor which manipulates our
        freze_time so the time passes and get advanced to
        time.time() + timeout.
        While passing it tries to perform HA events rollout
        every tick seconds
        """
        assert self._warp_task is None

        if not isinstance(tick, timedelta):
            tick = timedelta(seconds=tick)

        def _warp():
            count = 0
            while self._warp_run:
                _time = self.time()
                asyncio.run_coroutine_threadsafe(self.async_tick(tick), self.hass.loop)
                while _time == self.time():
                    time.sleep(0.01)
                count += 1

        self._warp_run = True
        self._warp_task = self.hass.async_add_executor_job(_warp)
        try:
            yield
        finally:
            self._warp_run = False
            await self._warp_task
            self._warp_task = None


class LogManager:

    MEROSS_LAN_LOGGER: "Final" = r"custom_components\.meross_lan.*"

    if TYPE_CHECKING:

        class Args(TypedDict):
            pass

        request: Final[FixtureRequest]
        capsys: Final[CaptureFixture | None]  # type: ignore
        caplog: Final[LogCaptureFixture | None]  # type: ignore
        time_mock: Final[TimeMocker | None]  # type: ignore
        aioclient_mock: Final[AiohttpClientMocker | None]  # type: ignore

        class LogMatchArgs(TypedDict):
            level: NotRequired[int]
            name: NotRequired[str]
            message: NotRequired[str]

    LogMatchTuple = namedtuple(
        "LogMatchArgsTuple",
        "message, level, name",
        defaults=(logging.WARNING, MEROSS_LAN_LOGGER),
    )

    IGNORED_LOGS: "ClassVar[Iterable[LogMatchTuple]]" = ()
    """List of logs to be automatically ignored when dumping
     the WARNINGS in flush_logs."""

    OPTIONAL_FIXTURES: "ClassVar[tuple[str, ...]]" = (
        "capsys",
        "caplog",
        "time_mock",
        "aioclient_mock",
    )
    REQUESTED_FIXTURES: "ClassVar[tuple[str, ...]]" = ()

    __slots__ = ("request",) + OPTIONAL_FIXTURES

    def __init__(self, request: "FixtureRequest"):
        self.request = request
        for fixture in self.REQUESTED_FIXTURES:
            setattr(
                self,
                fixture,
                request.getfixturevalue(fixture),
            )
        for fixture in self.OPTIONAL_FIXTURES:
            setattr(
                self,
                fixture,
                (
                    (
                        request.getfixturevalue(fixture)
                        if fixture in request.fixturenames
                        else None
                    )
                ),
            )

    def pop_logs(self, **kwargs: "Unpack[LogMatchArgs]"):
        if caplog := self.caplog:
            level = kwargs.get("level")
            p_name = re.compile(kwargs.get("name", LogManager.MEROSS_LAN_LOGGER))
            p_message = re.compile(kwargs.get("message", r".*"))
            records = caplog.records
            if level:
                pop = tuple(
                    record
                    for record in records
                    if record.levelno == level
                    and p_name.match(record.name)
                    and p_message.match(record.message)
                )
            else:
                pop = tuple(
                    record
                    for record in records
                    if p_name.match(record.name) and p_message.match(record.message)
                )

            for record in pop:
                records.remove(record)
            return pop
        else:
            return ()

    def assert_logs(self, count: int, **kwargs: "Unpack[LogMatchArgs]"):
        """Allows the test case to ensure some logs were capturedor not. This is useful
        when we expect some error/warning to be logged during the test execution.
        - count: expected number of logs matching the criteria
        - kwargs: filtering criteria for the logs to be matched
        This also effectively removes the matched logs from the captured log list."""
        logs = self.pop_logs(**kwargs)
        assert logs and len(logs) == count, f"Inconsistent logging output {logs}"

    def flush_logs(self, context_tag: str):
        if (capsys := self.capsys) and (caplog := self.caplog):
            for ignored in self.IGNORED_LOGS:
                self.pop_logs(**ignored._asdict())
            # this might be overkill since this code only runs in 'call' phase
            phases = ("setup", "call", "teardown")
            phase_records = {phase: caplog.get_records(phase) for phase in phases}
            messages = []
            for phase, records in phase_records.items():
                meross_lan_records = [
                    record
                    for record in records
                    if record.levelno >= logging.WARNING
                    and record.name.startswith("custom_components.meross_lan")
                ]

                def _pop_record(record):
                    # eat up from caplog context (only) the records we're going
                    # to print out so that other managers can inspect the remaining.
                    records.remove(record)
                    return record.message

                messages += [
                    (phase, _pop_record(record)) for record in meross_lan_records
                ]
                phase_records[phase] = meross_lan_records

            if messages:
                with capsys.disabled():
                    print(f"\n{self.request.node.name}: WARNINGS in {context_tag}")
                    print(*messages, sep="\n")


class ConfigEntryMocker(contextlib.AbstractAsyncContextManager, LogManager):

    class ManagerMock(mlm.ConfigEntryManager):
        """this is an easy place to override manager behavior if needed.
        This class can be extended in subclasses of ConfigEntryMocker"""

        if TYPE_CHECKING:
            RAISE_MESSAGES: ClassVar[
                list[tuple[type[Exception] | None, re.Pattern | None]]
            ]

        RAISE_MESSAGES = [
            # (AssertionError, None),
            (AttributeError, None),
            (KeyError, None),
            (ModuleNotFoundError, None),
            (TypeError, None),
        ]

        def log_exception(
            self, level, exception, msg, *args, **kwargs: "Unpack[LoggerArgs]"
        ):
            _msg = msg % (
                args + logging.extract_obfuscated_kwargs(self.obfuscate, kwargs)
            )
            for exc, pattern in self.RAISE_MESSAGES:
                if (exc is None or isinstance(exception, exc)) and (
                    pattern is None or pattern.match(_msg)
                ):
                    raise BaseException(_msg) from exception
            return super().log_exception(level, exception, msg, *args, **kwargs)

    if TYPE_CHECKING:

        class Args(TypedDict):
            data: NotRequired[Mapping[str, Any]]
            auto_setup: NotRequired[bool]

        hass: Final[HomeAssistant]
        config_entry: Final[ConfigEntry[mlm.ConfigEntryManager]]
        config_entry_id: Final
        auto_setup: Final

        @staticmethod
        def get_hass_state(entity_id: str) -> State | None: ...

    __slots__ = (
        "hass",
        "get_hass_state",
        "config_entry",
        "config_entry_id",
        "auto_setup",
    )

    def __init__(
        self,
        request: "FixtureRequest",
        hass: "HomeAssistant",
        unique_id: str,
        title: str,
        **kwargs: "Unpack[Args]",
    ) -> None:
        super().__init__(request)
        self.hass = hass
        self.get_hass_state = hass.states.get
        config_entry_kwargs = {
            "domain": mlc.DOMAIN,
            "data": kwargs.get("data"),
            "version": ConfigFlow.VERSION,
            "unique_id": unique_id,
            "title": title,
        }
        if hac.MAJOR_VERSION >= 2024:
            config_entry_kwargs["minor_version"] = ConfigFlow.MINOR_VERSION
        self.config_entry = MockConfigEntry(**config_entry_kwargs)
        self.config_entry_id = self.config_entry.entry_id
        self.auto_setup = kwargs.get("auto_setup", True)
        self.config_entry.add_to_hass(hass)

    @property
    def api_loaded(self):
        return mlc.DOMAIN in self.hass.data

    @property
    def api(self) -> "ComponentApi":
        """Beware unsafe access: ensure the component is currently loaded"""
        return self.hass.data[mlc.DOMAIN]

    @property
    def manager(self):
        return self.config_entry.runtime_data

    @property
    def config_entry_loaded(self):
        return self.config_entry.state is ce.ConfigEntryState.LOADED

    @property
    def logtag(self):
        return f"{self.config_entry.title}({self.config_entry.unique_id})"

    async def async_setup(self):
        result = await self.hass.config_entries.async_setup(self.config_entry_id)
        await self.hass.async_block_till_done()
        return result

    async def async_unload(self):
        result = await self.hass.config_entries.async_unload(self.config_entry_id)
        await self.hass.async_block_till_done()
        return result

    async def async_test_config_entry_diagnostics(self):
        assert self.config_entry_loaded
        diagnostic = await async_get_config_entry_diagnostics(
            self.hass, self.config_entry
        )
        assert diagnostic["version"] == mlc.CONF_TRACE_VERSION
        assert diagnostic["config"].keys() == self.config_entry.data.keys()
        return diagnostic

    async def __aenter__(self):
        if self.auto_setup:
            assert await self.async_setup()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        if self.config_entry.state is ce.ConfigEntryState.LOADED:
            assert await self.async_unload()
        self.flush_logs(self.logtag)
        return None


class MQTTHubEntryMocker(ConfigEntryMocker):

    if TYPE_CHECKING:

        class Args(ConfigEntryMocker.Args):
            pass

    def __init__(
        self, request: "FixtureRequest", hass: "HomeAssistant", **kwargs: "Unpack[Args]"
    ):
        if not "data" in kwargs:
            kwargs["data"] = tc.MOCK_HUB_CONFIG
        super().__init__(request, hass, mlc.DOMAIN, "MQTTHub", **kwargs)


class ProfileEntryMocker(ConfigEntryMocker):

    if TYPE_CHECKING:

        class Args(ConfigEntryMocker.Args):
            pass

        time_mock: Final[TimeMocker]  # type: ignore
        aioclient_mock: Final[AiohttpClientMocker]  # type: ignore
        cloudapi_mock: Final["CloudApiMocker"]  # type: ignore
        merossmqtt_mock: Final["MerossMQTTMocker"]  # type: ignore

    REQUESTED_FIXTURES = (
        "time_mock",
        "aioclient_mock",
        "cloudapi_mock",
        "merossmqtt_mock",
    ) + ConfigEntryMocker.REQUESTED_FIXTURES

    __slots__ = (
        "cloudapi_mock",
        "merossmqtt_mock",
    )

    def __init__(
        self, request: "FixtureRequest", hass: "HomeAssistant", **kwargs: "Unpack[Args]"
    ):
        data = kwargs.setdefault("data", tc.MOCK_PROFILE_CONFIG)
        super().__init__(
            request,
            hass,
            f"profile.{data[mc.KEY_USERID_]}",
            f"CloudProfile({data[mc.KEY_EMAIL]})",
            **kwargs,
        )


def build_emulator(model: str, **kwargs: Unpack[build_emulator_kwargs]) -> "Emulator":
    # Watchout: this call will not use the uuid and key set
    # in the filename, just DEFAULT_UUID and DEFAULT_KEY
    kwargs.setdefault("key", tc.MOCK_KEY)
    kwargs.setdefault("uuid", tc.MOCK_DEVICE_UUID)
    return emulator.build_emulator(
        tc.EMULATOR_TRACES_PATH + tc.EMULATOR_TRACES_MAP[model], **kwargs
    )


def build_emulator_for_profile(
    profile_config: mlc.ProfileConfigType,
    *,
    model: str | None = None,
    device_id=tc.MOCK_DEVICE_UUID,
) -> "Emulator":
    """
    This call will setup the emulator patching its configuration
    in order to be 'binded' to the provided cloud profile data.
    Specifying a 'model' will try to match a suitable deviceType
    in the stored profile else it will just default
    """

    emulator_kwargs: build_emulator_kwargs = {
        "key": profile_config[mc.KEY_KEY],
        "uuid": device_id,
        "userId": int(profile_config[mc.KEY_USERID_]),
        "broker": profile_config.get(mc.KEY_MQTTDOMAIN, tc.MOCK_PROFILE_MQTTDOMAIN_1),
    }

    cloudprofiledata = tc.MOCK_PROFILE_STORAGE.get(
        f"{mlc.DOMAIN}.profile.{profile_config[mc.KEY_USERID_]}"
    )
    if cloudprofiledata:
        cloudprofiledata = cloudprofiledata["data"]
        device_info_dict = cloudprofiledata.get("deviceInfo")
        if device_info_dict:
            for device_info in cloudprofiledata["deviceInfo"].values():
                device_type = device_info[mc.KEY_DEVICETYPE]  # type: ignore
                if model and (model != device_type):
                    # we asked for a specific model
                    continue
                model = device_type
                emulator_kwargs["uuid"] = device_info[mc.KEY_UUID]  # type: ignore
                if mc.KEY_DOMAIN in device_info:
                    emulator_kwargs["broker"] = device_info[mc.KEY_DOMAIN]
                break
            else:
                # no matching device found in profile
                pass

    if model is None:
        # no error if we can't match a device in the profile
        # just provide a default
        model = mc.TYPE_MSS310

    return build_emulator(model, **emulator_kwargs)


def build_emulator_config_entry(
    emulator: "Emulator", config_data: "Mapping | None" = None
):
    """
    Builds a consistent config_entry for an emulated device with HTTP communication.
    Use config_data to override/add the defaults
    """
    if config_data:
        if mlc.CONF_KEY in config_data:
            emulator.key = config_data[mlc.CONF_KEY]

    data: mlc.DeviceConfigType = {
        mlc.CONF_DEVICE_ID: emulator.descriptor.id,
        mlc.CONF_HOST: emulator.descriptor.macAddress_fmt,
        mlc.CONF_KEY: emulator.key,
        mlc.CONF_PAYLOAD: {
            mc.KEY_ALL: deepcopy(emulator.descriptor.all),
            mc.KEY_ABILITY: deepcopy(emulator.descriptor.ability),
        },
        mlc.CONF_PROTOCOL: Transport.HTTP.value,
        mlc.CONF_POLLING_PERIOD: tc.MOCK_POLLING_PERIOD,
        mlc.CONF_TRACE_TIMEOUT: tc.MOCK_TRACE_TIMEOUT,
        mlc.CONF_OBFUSCATE: False,
    }

    if config_data:
        data.update(config_data)

    return data


def scan_emulators(**kwargs: Unpack[build_emulators_kwargs]):
    kwargs.setdefault("key", tc.MOCK_KEY)
    kwargs.setdefault("uuid", tc.MOCK_DEVICE_UUID)
    return emulator.scan_emulators(tc.EMULATOR_TRACES_PATH, **kwargs)


def build_emulators(**kwargs: Unpack[build_emulators_kwargs]):
    kwargs.setdefault("key", tc.MOCK_KEY)
    kwargs.setdefault("uuid", tc.MOCK_DEVICE_UUID)
    return emulator.build_emulators(tc.EMULATOR_TRACES_PATH, **kwargs)


class EmulatorContext(contextlib.AbstractAsyncContextManager):
    def __init__(
        self,
        emulator: "Emulator | str",
        aioclient_mock: "AiohttpClientMocker",
        *,
        frozen_time: "_TimeFactory | None" = None,
        host: str | None = None,
    ) -> None:
        if isinstance(emulator, str):
            emulator = build_emulator(emulator)
        self.emulator = emulator
        self.host = host or emulator.descriptor.macAddress_fmt
        self.aioclient_mock = aioclient_mock
        if frozen_time:
            self.frozen_time = frozen_time
            emulator.update_epoch()
        else:
            self.frozen_time = None

    async def __aenter__(self):
        self.aioclient_mock.post(
            f"http://{self.host}/config",
            side_effect=self._handle_http_request,
        )
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        self.aioclient_mock.clear_requests()
        await self.emulator.async_shutdown()
        return None

    async def _handle_http_request(self, method, url, data):
        response = self.emulator.handle(data)
        if self.frozen_time:
            # emulate http roundtrip time
            self.frozen_time.tick(timedelta(seconds=tc.MOCK_HTTP_RESPONSE_DELAY))
        return AiohttpClientMockResponse(method, url, text=response)


class DeviceContext(ConfigEntryMocker):
    """
    This is a 'full featured' context providing an emulator and setting it
    up as a configured device in HA
    It also provides timefreezing
    """

    class ManagerMock(ConfigEntryMocker.ManagerMock, mld.Device):
        """this is an easy place to override manager behavior if needed.
        This class can be extended in subclasses of ConfigEntryMocker"""

        RAISE_MESSAGES = ConfigEntryMocker.ManagerMock.RAISE_MESSAGES + [
            (None, re.compile(r".*initializing namespace.*")),
            (None, re.compile(r".*hub digest scan.*")),
            (None, re.compile(r".*detecting subdevice model.*")),
        ]

    if TYPE_CHECKING:

        class Args(ConfigEntryMocker.Args):
            time: NotRequired[datetime]
            auto_poll: NotRequired[bool]
            """Performs a full initialization with polling"""

        time_mock: Final[TimeMocker]  # type: ignore
        aioclient_mock: Final[AiohttpClientMocker]  # type: ignore

    IGNORED_LOGS = (
        LogManager.LogMatchTuple(
            r"Protocol error: namespace:.*not supported in emulator",
        ),
    )

    REQUESTED_FIXTURES = (
        "time_mock",
        "aioclient_mock",
    ) + ConfigEntryMocker.REQUESTED_FIXTURES

    __slots__ = (
        "emulator",
        "emulator_context",
        "auto_poll",
        "device_id",
    )

    def __init__(
        self,
        request: "FixtureRequest",
        hass: "HomeAssistant",
        emulator: "Emulator | str",
        **kwargs: "Unpack[Args]",
    ):
        if isinstance(emulator, str):
            emulator = build_emulator(emulator)
        self.emulator = emulator
        self.device_id = emulator.uuid
        self.auto_poll = kwargs.pop("auto_poll", False)
        kwargs["data"] = build_emulator_config_entry(
            emulator, config_data=kwargs.get("data")
        )
        kwargs.setdefault("auto_setup", False)
        super().__init__(
            request,
            hass,
            emulator.uuid,
            f"{emulator.descriptor.productname}-{emulator.descriptor.fqtype}",
            **kwargs,
        )
        try:
            self.time_mock.time.move_to(kwargs.pop("time"))
        except KeyError:
            pass

    @property
    def device(self) -> "Device":
        return self.api.devices[self.device_id]  # type: ignore

    async def __aenter__(self):
        self.emulator_context = EmulatorContext(
            self.emulator, self.aioclient_mock, frozen_time=self.time_mock.time
        )
        await self.emulator_context.__aenter__()
        await super().__aenter__()
        if self.auto_poll:
            await self.async_coldstart()
        return self

    async def __aexit__(self, exc_type, exc_value: BaseException | None, traceback):
        try:
            return await super().__aexit__(exc_type, exc_value, traceback)
        finally:
            await self.emulator_context.__aexit__(exc_type, exc_value, traceback)
            if exc_value:
                exc_value.args = (*exc_value.args, self.emulator.uuid)

    async def async_coldstart(self):
        """
        to be called after setting up a device (context) to actually
        execute the cold-start polling sequence.
        After this the device should be online and all the polling
        namespaces done
        """
        if not self.config_entry_loaded:
            await self.async_setup()
        assert (device := self.device)
        if not device.is_connected:
            await self.time_mock.async_tick(
                timedelta(seconds=mlc.PARAM_COLDSTARTPOLL_DELAY)
            )
            assert device.is_connected
        for nh in device.ns_handlers.values():
            if not nh.last_poll_epoch:
                assert not nh.polling_strategy, f"{nh} was not polled"
        if device.added_entities:
            # let dynamically created entities (during the cold start polling)
            # be registered in HA
            await self.time_mock.async_tick(device.ADD_ENTITIES_DELAY)
        return device

    async def async_setup(self):
        assert not self.config_entry_loaded
        assert not (self.api_loaded and self.api.devices.get(self.device_id))
        result = await super().async_setup()
        assert self.device
        return result

    async def async_unload(self):
        """
        Robust finalizer, asserts the config_entry will be correctly unloaded
        and the device cleanup done, whatever the config_entry.state
        """
        result = await super().async_unload()
        assert not (self.api_loaded and self.api.devices.get(self.device_id))
        return result

    async def async_enable_entity(self, entity_id):
        # entity enable will reload the config_entry
        # by firing a trigger event which will the be collected by
        # config_entries
        # so we have to recover the right instances
        ent_reg = er.async_get(self.hass)
        ent_reg.async_update_entity(entity_id, disabled_by=None)
        # fire the entity registry changed
        await self.hass.async_block_till_done()
        # perform the reload task after RELOAD_AFTER_UPDATE_DELAY
        await self.time_mock.async_tick(timedelta(seconds=ce.RELOAD_AFTER_UPDATE_DELAY))
        # (re)online the device
        return await self.async_coldstart()

    async def async_poll_single(self):
        """Advances the time mocker up to the next polling cycle and executes it."""
        device = self.device
        _polling_timer = device._timers[device._async_polling_schedule]
        self.time_mock.tick(_polling_timer.when() - self.hass.loop.time())
        assert device._polling_task
        await device._polling_task

    async def async_poll_timeout(
        self,
        timeout: float | int | timedelta | datetime,
    ):
        """Advances the time mocker up to the timeout (delta or absolute)
        stepping exactly through each single polling loop."""
        dt_now = self.time_mock()
        if not isinstance(timeout, datetime):
            timeout = dt_now + (
                timeout
                if isinstance(timeout, timedelta)
                else timedelta(seconds=timeout)
            )

        while dt_now < timeout:
            await self.async_poll_single()
            dt_now = self.time_mock()

    async def async_assert_reloaded(self, device: "Device"):
        """Checks an 'old' instance is not valid anymore and a new device has been created
        following a config_entry reload (for example after an entity enable/disable)."""
        await self.hass.async_block_till_done()
        assert self.config_entry_loaded
        newdevice = await self.async_coldstart()
        assert newdevice is not device, f"Device {device} was not reloaded"
        return newdevice

    async def async_assert_not_reloaded(self, device: "Device"):
        """Checks an 'old' instance is not valid anymore and a new device has been created
        following a config_entry reload (for example after an entity enable/disable)."""
        await self.hass.async_block_till_done()
        assert (
            self.config_entry_loaded
        ), f"Config entry {self.config_entry_id} is not loaded"
        assert self.device is device, f"Device {device} was reloaded"

    def dump_ns_handlers(self):
        return
        # TODO: Conditionally enable/disable this feature or develop a proper test (maybe using snapshots).
        # This code is a nice tool to manually inspect the layout of ns handlers in a specific context
        # but is useless and a waste of time while bulk testing and it pollutes the output
        if capsys := self.capsys:

            def _print_row(*values):
                widths = [30, 12, 5, 5, 20, 5, 3, 3, 20, 40]
                row = ""
                i = 0
                for value in values:
                    width = widths[i]
                    row += f"| {str(value):<{width}.{width}} "
                    i += 1
                print(row)

            device = self.device
            with capsys.disabled():
                print(f"\nTesting {self.logtag}")
                _print_row(
                    "Ability",
                    "Content",
                    "R/W",
                    "Indexed",
                    "InitFunc",
                    "Auto",
                    "Trace",
                    "Diagnostic",
                    "Handler",
                    "Strategy",
                )
                for _ability in device.descriptor.ability:
                    _ns = mn.NAMESPACES.get(_ability)
                    _rw = ""
                    _indexed = ""
                    _init_func = None
                    _auto = None
                    _trace = "No" if _ability in device.TRACE_ABILITY_EXCLUDE else ""
                    _diagnostic = ""
                    _nh_class = None
                    _polling_strategy = None
                    if _ns:
                        if _ns.can_query:
                            _rw += "R"
                        if _ns.has_set:
                            _rw += "W"
                        _indexed = _ns.index_type
                        if nh_factory := device.NAMESPACE_INIT.get(_ns):
                            if nh_factory is device.FACTORY_DEFAULT:
                                _init_func = "DEFAULT"
                            elif nh_factory is device.FACTORY_IGNORE:
                                _init_func = "IGNORE"
                            elif nh_factory is device.FACTORY_DEFAULT_LAZY:
                                _init_func = "LAZY"
                            elif nh_factory is device.FACTORY_DEFAULT_NOPOLL:
                                _init_func = "NOPOLL"
                            else:
                                _init_func = nh_factory.initializer
                            _auto = nh_factory.auto
                        if nh := device.ns_handlers.get(_ns):
                            _nh_class = type(nh).__name__
                            _polling_strategy = (
                                nh.polling_strategy and nh.polling_strategy.__name__
                            )
                            if nh.handler == device._handle_diagnostic_handler:
                                _diagnostic = "Yes"

                    _print_row(
                        _ability.removeprefix("Appliance"),
                        _ns and _ns.content,
                        _rw,
                        _indexed,
                        _init_func,
                        _auto,
                        _trace,
                        _diagnostic,
                        _nh_class,
                        _polling_strategy,
                    )


class CloudApiMocker(contextlib.AbstractContextManager):
    """
    Emulates the Meross server side api by leveraging aioclient_mock
    """

    def __init__(self, aioclient_mock: "AiohttpClientMocker", online: bool = True):
        self.aioclient_mock = aioclient_mock
        self.online = online
        self.api_calls: dict[str, int] = {}
        aioclient_mock.post(
            re.compile(r"https://iot\.meross\.com"),
            side_effect=self._async_handle,
        )

    def __exit__(self, exc_type, exc_value, traceback):
        self.aioclient_mock.clear_requests()
        return None

    @staticmethod
    def _validate_request_payload(data) -> dict:
        if not isinstance(data, dict):
            data = json_loads(data)
        assert mc.KEY_TIMESTAMP in data
        timestamp: int = data[mc.KEY_TIMESTAMP]
        assert mc.KEY_NONCE in data
        nonce: str = data[mc.KEY_NONCE]
        assert mc.KEY_PARAMS in data
        params: str = data[mc.KEY_PARAMS]
        assert mc.KEY_SIGN in data
        sign: str = data[mc.KEY_SIGN]
        assert sign == md5hexdigest(cloudapi.SECRET, str(timestamp), nonce, params)
        params = base64.b64decode(params.encode("utf-8")).decode("utf-8")
        return json_loads(params)

    async def _async_handle(self, method, url, data):
        path: str = url.path
        self.api_calls[path] = self.api_calls.get(path, 0) + 1
        if self.online:
            try:
                result = getattr(self, path.replace("/", "_").lower())(
                    self._validate_request_payload(data)
                )
                return AiohttpClientMockResponse(method, url, json=result)
            except Exception:
                return AiohttpClientMockResponse(
                    method, url, exc=aiohttp.ServerTimeoutError()
                )

        return AiohttpClientMockResponse(method, url, exc=aiohttp.ServerTimeoutError())

    def _v1_auth_login(self, request: dict):
        response = {}
        if mc.KEY_EMAIL not in request:
            response[mc.KEY_APISTATUS] = cloudapi.APISTATUS_INVALID_EMAIL
        elif request[mc.KEY_EMAIL] != tc.MOCK_PROFILE_EMAIL:
            response[mc.KEY_APISTATUS] = cloudapi.APISTATUS_UNEXISTING_ACCOUNT
        elif mc.KEY_PASSWORD not in request:
            response[mc.KEY_APISTATUS] = cloudapi.APISTATUS_MISSING_PASSWORD
        elif request[mc.KEY_PASSWORD] != tc.MOCK_PROFILE_PASSWORD:
            response[mc.KEY_APISTATUS] = cloudapi.APISTATUS_WRONG_CREDENTIALS
        else:
            response[mc.KEY_APISTATUS] = cloudapi.APISTATUS_NO_ERROR
            response[mc.KEY_DATA] = tc.MOCK_PROFILE_CREDENTIALS_LOGIN
        return response

    def _v1_auth_signin(self, request: dict):

        if mc.KEY_EMAIL not in request:
            return {mc.KEY_APISTATUS: cloudapi.APISTATUS_INVALID_EMAIL}
        elif request[mc.KEY_EMAIL] != tc.MOCK_PROFILE_EMAIL:
            return {mc.KEY_APISTATUS: cloudapi.APISTATUS_UNEXISTING_ACCOUNT}
        elif mc.KEY_PASSWORD not in request:
            return {mc.KEY_APISTATUS: cloudapi.APISTATUS_MISSING_PASSWORD}
        elif request[mc.KEY_PASSWORD] != md5hexdigest(tc.MOCK_PROFILE_PASSWORD):
            return {mc.KEY_APISTATUS: cloudapi.APISTATUS_WRONG_CREDENTIALS}
        else:
            return {
                mc.KEY_APISTATUS: cloudapi.APISTATUS_NO_ERROR,
                mc.KEY_DATA: tc.MOCK_PROFILE_CREDENTIALS_SIGNIN.copy(),
            }

    def _v1_device_devlist(self, request: dict):
        assert len(request) == 0
        return {
            mc.KEY_APISTATUS: cloudapi.APISTATUS_NO_ERROR,
            mc.KEY_DATA: [
                item.copy() for item in tc.MOCK_CLOUDAPI_DEVICE_DEVLIST.values()
            ],
        }

    def _v1_device_latestversion(self, request: dict):
        assert len(request) == 0
        return {
            mc.KEY_APISTATUS: cloudapi.APISTATUS_NO_ERROR,
            mc.KEY_DATA: [
                item.copy() for item in tc.MOCK_CLOUDAPI_DEVICE_LATESTVERSION
            ],
        }

    def _v1_hub_getsubdevices(self, request: dict):
        if mc.KEY_UUID not in request:
            return {mc.KEY_APISTATUS: -1, mc.KEY_INFO: "Missing uuid in request"}
        else:
            uuid = request[mc.KEY_UUID]
            if uuid not in tc.MOCK_CLOUDAPI_HUB_GETSUBDEVICES:
                return {mc.KEY_APISTATUS: -1, mc.KEY_INFO: "uuid not registered"}
            else:
                return {
                    mc.KEY_APISTATUS: cloudapi.APISTATUS_NO_ERROR,
                    mc.KEY_DATA: [
                        item.copy() for item in tc.MOCK_CLOUDAPI_HUB_GETSUBDEVICES[uuid]
                    ],
                }

    def _v1_profile_logout(self, request: dict):
        assert len(request) == 0
        return {mc.KEY_APISTATUS: cloudapi.APISTATUS_NO_ERROR, mc.KEY_DATA: {}}


class MQTTConnectionMocker(contextlib.AbstractContextManager):
    def __init__(self, hass: "HomeAssistant"):

        self.async_publish_raw_patcher = patch.object(
            mlq.MQTTConnection,
            "async_publish_raw",
            autospec=True,
            side_effect=self.async_publish_raw,
        )

        self.async_request_raw_patcher = patch.object(
            mlq.MQTTConnection,
            "async_request_raw",
            autospec=True,
            side_effect=self.async_request_raw,
        )

        self.async_identify_device_patcher = patch.object(
            mlq.MQTTConnection,
            "async_identify_device",
            autospec=True,
            side_effect=self.async_identify_device,
        )

    async def async_request_raw(
        self, mqttconnection: mlq.MQTTConnection, request: "MerossMessage", /, **kwargs
    ):
        raise TimeoutError()

    async def async_publish_raw(
        self, mqttconnection: mlq.MQTTConnection, request: "MerossMessage", /, **kwargs
    ):
        return None

    async def async_identify_device(
        self, mqttconnection: mlq.MQTTConnection, device_id: str, key: str
    ):
        try:
            device_info = tc.MOCK_CLOUDAPI_DEVICE_DEVLIST[device_id]
            emulator = build_emulator_for_profile(
                tc.MOCK_PROFILE_CONFIG,
                model=device_info[mc.KEY_DEVICETYPE],
                device_id=device_id,
            )
            device_config = build_emulator_config_entry(emulator)
            return device_config, emulator.descriptor
        except KeyError as e:
            raise Exception(
                f"MQTTConnectionMocker: unknown device (uuid:{device_id})"
            ) from e

    def __enter__(self):
        self.async_publish_raw_mock = self.async_publish_raw_patcher.start()
        self.async_request_raw_mock = self.async_request_raw_patcher.start()
        self.async_identify_device_mock = self.async_identify_device_patcher.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.async_identify_device_patcher.stop()
        self.async_request_raw_patcher.stop()
        self.async_publish_raw_patcher.stop()
        return None


class HAMQTTMocker(contextlib.AbstractAsyncContextManager):
    def __init__(self, hass: "HomeAssistant", haclient_mock: MqttMockHAClient):
        self.hass = hass
        self.haclient_mock = haclient_mock
        self.async_publish_patcher = patch(
            "homeassistant.components.mqtt.async_publish"
        )

    async def __aenter__(self):
        self.async_publish_mock = self.async_publish_patcher.start()
        self.async_publish_mock.side_effect = self._async_publish
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        self.async_publish_patcher.stop()
        api: "ComponentApi" = self.hass.data[mlc.DOMAIN]
        if api and api._mqttconnection:
            from homeassistant.components.mqtt.client import UNSUBSCRIBE_COOLDOWN

            await api._mqttconnection.async_disconnect()
            await asyncio.sleep(UNSUBSCRIBE_COOLDOWN)

        # patch the buggy behavior of the HA mqtt client mock which leaves a dangling timer
        if self.haclient_mock._misc_timer:
            self.haclient_mock._misc_timer.cancel()
            self.haclient_mock._misc_timer = None
        return None

    async def _async_publish(
        self, hass: "HomeAssistant", topic: str, payload: str, *args, **kwargs
    ):
        pass


class MerossMQTTMocker(MQTTConnectionMocker):

    class SocketLike:  # from paho.mqtt.client.SocketLike
        def recv(self, buffer_size: int) -> bytes:
            return b""

        def send(self, buffer: bytes) -> int:
            return len(buffer)

        def close(self) -> None:
            pass

        def fileno(self) -> int:
            return 1

        def setblocking(self, flag: bool) -> None:
            pass

    def __init__(self, hass: "HomeAssistant"):
        super().__init__(hass)

        async def _async_loop(_self: mlp.MerossMQTTConnection, /):
            try:
                _self.on_connect()
                while True:
                    await asyncio.sleep(1)
            except asyncio.CancelledError:
                pass
            finally:
                _self._mqtt_loop_task = None
                _self.on_disconnect()

        self.async_loop_patcher = patch.object(
            mlp.MerossMQTTConnection,
            "_async_loop",
            autospec=True,
            side_effect=_async_loop,
        )

        self.start_patcher = patch.object(
            mlp.MerossMQTTConnection,
            "start",
            autospec=True,
            side_effect=mlp.MerossMQTTConnection.start,
        )

        self.stop_patcher = patch.object(
            mlp.MerossMQTTConnection,
            "stop",
            autospec=True,
            side_effect=mlp.MerossMQTTConnection.stop,
        )

        self.async_disconnect_patcher = patch.object(
            mlp.MerossMQTTConnection,
            "async_disconnect",
            autospec=True,
            side_effect=mlp.MerossMQTTConnection.async_disconnect,
        )

    def __enter__(self):
        self.async_loop_patcher.start()
        self.start_mock = self.start_patcher.start()
        self.stop_mock = self.stop_patcher.start()
        self.async_disconnect_mock = self.async_disconnect_patcher.start()
        return super().__enter__()

    def __exit__(self, exc_type, exc_value, traceback):
        self.async_disconnect_patcher.stop()
        self.stop_patcher.stop()
        self.start_patcher.stop()
        self.async_loop_patcher.stop()
        return super().__exit__(exc_type, exc_value, traceback)
