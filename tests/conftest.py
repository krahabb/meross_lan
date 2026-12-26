"""Global fixtures for integration_blueprint integration."""

# Fixtures allow you to replace functions with a Mock object. You can perform
# many options via the Mock to reflect a particular behavior from the original
# function that you want to see without going through the function's actual logic.
# Fixtures can either be passed into tests as parameters, or if autouse=True, they
# will automatically be used across all tests.
#
# Fixtures that are defined in conftest.py are available across all tests. You can also
# define fixtures within a particular test file to scope them locally.
#
# pytest_homeassistant_custom_component provides some fixtures that are provided by
# Home Assistant core. You can find those fixture definitions here:
# https://github.com/MatthewFlamm/pytest-homeassistant-custom-component/blob/master/pytest_homeassistant_custom_component/common.py
#
# See here for more info: https://docs.pytest.org/en/latest/fixture.html (note that
# pytest includes fixtures OOB which you can use as defined on this page)
import gc
import inspect
from types import CoroutineType
from unittest.mock import patch

import pytest

from . import helpers

pytest_plugins = helpers.PYTEST_HOMEASSISTANT_PLUGIN


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown():
    """
    Fails any test leaving behind a coroutine which was never awaited.
    Python only warns about it when the coroutine is destroyed (see filterwarnings in
    pyproject.toml) and that could happen while running a later test if something
    (a fixture, a log record, a reference cycle) is still holding it. So, once all of
    the fixtures are done, we look for them and close them to not affect other tests.
    """
    try:
        return (yield)
    finally:
        unawaited = [
            obj
            for obj in gc.get_objects()
            if type(obj) is CoroutineType
            and inspect.getcoroutinestate(obj) == inspect.CORO_CREATED
        ]
        for coro in unawaited:
            coro.close()
        # cr_origin (where it was created) is only available when asyncio debug is on
        assert not unawaited, "Coroutines never awaited:\n" + "\n".join(
            f"{coro.__qualname__} created at {coro.cr_origin and coro.cr_origin[0]}"
            for coro in unawaited
        )


# Test initialization must ensure custom_components are enabled
# but we can't autouse a simple fixture for that since the recorder
# need to be initialized first
@pytest.fixture(autouse=True)
def auto_enable(request: pytest.FixtureRequest, disable_debug):
    """
    Special initialization fixture managing recorder mocking.
    For some tests we need a working recorder but recorder_mock
    needs to be init before hass.
    """

    if "hass" in request.fixturenames:
        request.getfixturevalue("capsys")
        request.getfixturevalue("caplog")
        has_recorder = "recorder_mock" in request.fixturenames
        if has_recorder:
            request.getfixturevalue("recorder_mock")

        if helpers.mlc.HA_VERSION < (2026, 11):
            # required for pytest_homeassistant_custom_component
            hass = request.getfixturevalue("hass")
            hass.data.pop("custom_components")
    yield


# This fixture is used to prevent HomeAssistant from attempting to create and dismiss persistent
# notifications. These calls would fail without this fixture since the persistent_notification
# integration is never loaded during a test.
@pytest.fixture(autouse=True)
def skip_notifications():
    """Skip notification calls."""
    with (
        patch("homeassistant.components.persistent_notification.async_create"),
        patch("homeassistant.components.persistent_notification.async_dismiss"),
    ):
        yield


@pytest.fixture()
def disable_debug():
    """Disable development debug code so to test in a production env."""
    with (
        patch("custom_components.meross_lan.merossclient.MEROSSDEBUG", None),
        patch("custom_components.meross_lan.merossclient.cloudapi.MEROSSDEBUG", None),
        patch(
            "custom_components.meross_lan.merossclient.client.http.MEROSSDEBUG",
            None,
        ),
        patch(
            "custom_components.meross_lan.merossclient.client.mqtt.MEROSSDEBUG",
            None,
        ),
    ):
        yield


@pytest.fixture()
def disable_entity_registry_update():
    """This fixture comes at hand when we want to disable the 'automatic entity
    disable feature provided by our GarageDoor code. It would be too difficult
    in our tests to cover this scenario so we totally disable calling into
    the entity registry."""

    from custom_components.meross_lan.devices.garagedoor import (
        GarageEnableSwitch,
    )

    saved = GarageEnableSwitch._check_channel_enable
    GarageEnableSwitch._check_channel_enable = lambda self: None
    yield
    GarageEnableSwitch._check_channel_enable = saved


@pytest.fixture(autouse=True, scope="function")
def log_exception(request: "pytest.FixtureRequest", capsys: "pytest.CaptureFixture"):
    """Intercepts any code managed exception sent to logging."""

    with helpers.LoggableMocker() as loggable_mock:
        yield loggable_mock
        calls = loggable_mock._mock.mock_calls
        if calls:
            with capsys.disabled():
                print(f"\n{request.node.name}: Loggable.log_exception calls:")
                print(*calls, sep="\n")


@pytest.fixture(autouse=True, scope="session")
def config_entry_manager():
    """Intercepts any code managed exception sent to logging."""

    with patch(
        "custom_components.meross_lan.helpers.manager.ConfigEntryManager",
        new=helpers.ConfigEntryMocker.ManagerMock,
    ):
        yield


@pytest.fixture(autouse=True, scope="session")
def config_entry_device():
    """Allows a 'global' mock of Device class. Mock layout is defined in helpers.DeviceContext.ManagerMock."""

    import unittest.mock

    with patch(
        "custom_components.meross_lan.helpers.device.Device",
        new=helpers.DeviceContext.ManagerMock,
    ):
        yield


@pytest.fixture()
def aioclient_mock(hass):
    """This fixture overrides the test library 'aioclient_mock' in order to
    (also) add patching for the dedicated aiohttp.ClientSession in our http client
    because the default HA api is not able to provide the needed features."""

    with helpers.mock_aiohttp_client() as aioclient_mocker:

        from custom_components.meross_lan.merossclient.client.http import (
            HttpClient,
        )

        def create_session():
            if not HttpClient._SESSION:
                HttpClient._SESSION = aioclient_mocker.create_session(hass.loop)
            return HttpClient._SESSION

        with patch(
            "custom_components.meross_lan.merossclient.client.http.HttpClient._get_or_create_client_session",
            side_effect=create_session,
        ):
            yield aioclient_mocker


@pytest.fixture()
def cloudapi_mock(aioclient_mock: helpers.AiohttpClientMocker):
    with helpers.CloudApiMocker(aioclient_mock) as _cloudapi_mock:
        yield _cloudapi_mock


@pytest.fixture()
async def hamqtt_mock(hass, mqtt_mock):
    async with helpers.HAMQTTMocker(hass, mqtt_mock) as _hamqtt_mock:
        yield _hamqtt_mock


@pytest.fixture()
def merossmqtt_mock(hass):
    with helpers.MerossMQTTMocker(hass) as _merossmqtt_mock:
        yield _merossmqtt_mock


@pytest.fixture()
def time_mock(hass):
    with helpers.TimeMocker(hass) as _time_mock:
        yield _time_mock


@pytest.fixture(autouse=True)
def fail_on_entity_platform_errors():
    """
    Fails any test where Home Assistant could not add one of our entities.
    HA catches exceptions raised while adding an entity (e.g. in the 'name'
    property) and only logs 'Error adding entity ...': the entity just never
    shows up, so without this check such a regression goes unnoticed
    (see #760: broken naming on HA 2026.12 while all tests still passed).
    """
    import logging

    class _Collector(logging.Handler):
        def __init__(self):
            super().__init__(logging.ERROR)
            self.records: list[logging.LogRecord] = []

        def emit(self, record: logging.LogRecord):
            # HA logs this through the logger of the entity component
            # (e.g. homeassistant.components.switch) so we listen on root
            if (
                isinstance(record.msg, str)
                and record.msg.startswith("Error adding entit")
                and "meross_lan" in record.getMessage()
            ):
                self.records.append(record)

    collector = _Collector()
    logger = logging.getLogger()
    logger.addHandler(collector)
    try:
        yield
    finally:
        logger.removeHandler(collector)
    assert not collector.records, "HA failed to add meross_lan entities:\n" + "\n".join(
        record.getMessage() for record in collector.records
    )
