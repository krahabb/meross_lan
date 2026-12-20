"""
Base-Common behaviour for all Meross-LAN entities
We also try to 'commonize' HA core symbols import in order to better manage
versioning
"""

from functools import cached_property
from typing import TYPE_CHECKING, final, overload, override

from homeassistant.helpers import entity, restore_state
from homeassistant.helpers.entity_platform import async_get_current_platform

try:
    # HA 2026.12+: 'Undefined' sentinel (UNDEFINED/UndefinedType deprecated, removal in 2027.12)
    from homeassistant.helpers.typing import Undefined as UNDEFINED
except ImportError:
    from homeassistant.helpers.typing import UNDEFINED

from .. import const as mlc
from ..merossclient.device import handler
from ..merossclient.logging import Loggable
from ..merossclient.protocol import const as mc, namespaces as mn

if TYPE_CHECKING:
    from typing import (
        Any,
        Callable,
        ClassVar,
        Final,
        Iterable,
        Literal,
        Mapping,
        NotRequired,
        Protocol,
        Self,
        TypedDict,
        Unpack,
    )

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from ..merossclient.protocol.types import JsonDict
    from .device import Device
    from .manager import ConfigEntryManager


class Entity(Loggable, entity.Entity if TYPE_CHECKING else object):
    """
    Mixin style base class for all of the entity platform(s)
    This class must prepend the HA entity class in our custom
    entity class definitions.
    """

    if TYPE_CHECKING:

        class Sibling(Protocol):
            """Protocol for building sibling entities. This is used when we want to create multiple entities
            for the same channel/subid (i.e. entities with a common device_info/entry) so that they share the
            same HA device_entry. The 'sibling' is used as a source reference for index/device_info/parent(device)
            settings in the created entity. The sibling itself is likely another entity acting as a kind of 'root'
            entity for the same channel. This leads to similarities with SubDevice classes which also acts as reference
            for the same kind of settings but in that case we have a real 'device' instead ofan entity.
            """

            index: Final[mn.IndexValue]
            device_info: Final[DeviceInfo | None]
            parent: Final[Device]

        type InitArgs = tuple[Sibling | Any, *tuple[ConfigEntryManager, ...]]

        class Args(Loggable.Args):
            entity_key: NotRequired[str | None]
            index: NotRequired[mn.IndexValue]
            # HA core entity attributes:
            device_class: NotRequired[str | None]
            device_info: NotRequired[DeviceInfo | None]
            entity_category: NotRequired[entity.EntityCategory | None]
            entity_registry_enabled_default: NotRequired[bool]
            name: NotRequired[str | None]
            translation_key: NotRequired[str | None]
            icon: NotRequired[str]
            unique_id: NotRequired[str | None]

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

        EntityCategory: Final

        PLATFORM: ClassVar[str]
        HA_ENTITY_ATTRIBUTES: ClassVar[tuple[str, ...]]
        """Provides a list of HA core entity attributes (i.e. 'standard' attributes like 'name')
        which are actually used in meross_lan and so can be set through kwargs in the constructor.
        this class initializer will scan the actual class definition in order to correctly extract
        the eventually provided attributes in kwargs."""
        is_diagnostic: bool
        """Tells if this entity has been created as part of the 'create_diagnostic_entities' config"""

        id: Final[str | int]  # type: ignore[override]
        parent: Final[ConfigEntryManager]  # type: ignore[override]
        _INIT_entity_key: ClassVar[str | None]
        entity_key: Final[str | None]
        # used to speed-up checks if entity is enabled and loaded
        hass_connected: Final[bool]  # public ReadOnly attribute

        # HA core entity attributes:
        # Annotated here are those which are actually used in meross_lan.
        # Their management is a mixture of HA core Entity initialization or
        # explicit initialization in our constructor(s) where needed.
        # For example, when any of these is passed in as kwarg we explicitly set it else
        # we'll let the default HA mechanics handle it (i.e. _attr_... class attributes or HA defaults).
        _attr_assumed_state: ClassVar[bool]
        _attr_available: ClassVar[bool]
        _attr_device_class: ClassVar[str | None]
        device_info: Final[DeviceInfo | None]
        _attr_entity_category: ClassVar[entity.EntityCategory | None]
        _attr_entity_registry_enabled_default: ClassVar[bool]
        force_update: Final[Literal[False]]
        has_entity_name: Final[Literal[True]]
        _attr_name: ClassVar[str | None]
        _attr_icon: ClassVar[str]
        should_poll: Final[Literal[False]]
        _attr_supported_features: ClassVar[int | None]
        _attr_translation_key: ClassVar[str | None]

        extra_state_attributes: dict[str, Any]

    EntityCategory = entity.EntityCategory
    RestoreEntity = restore_state.RestoreEntity

    HA_ENTITY_ATTRIBUTES = (
        "device_class",
        "entity_category",
        "entity_registry_enabled_default",
        "name",
        "icon",
        "unique_id",
    )

    # This works as a default for all the entities which are not NamespaceParsers.
    index = mn.IndexType.none.get()

    is_diagnostic = False

    # HA core entity attributes:
    _attr_available = False  # TODO: review the availability mechanics

    _INIT_entity_key = None
    __slots__ = (
        "entity_key",
        "hass_connected",
    )

    @overload
    def __init__(self, sibling: "Sibling", /, **kwargs: "Unpack[Args]"): ...

    @overload
    def __init__(
        self, id, manager: "ConfigEntryManager", /, **kwargs: "Unpack[Args]"
    ): ...

    def __init__(self, *args: "*InitArgs", **kwargs: "Unpack[Args]"):
        """
        - id (formerly 'channel'): historically used to create an unique id for this entity inside the device
        and also related to the physical channel used in various api for some kind of entities.
        For entities in subdevices (hub paired devices) the channel is usually the Id of the
        subdevice itself since 'HA wise' and 'meross_lan wise' we still group the entities under
        the same (hub) device
        - entity_key: is added to provide additional 'uniqueness' should the device have multiple
        entities for the same channel and usually equal to device_class (but might not be)
        """
        # FIXME: generalize automatic entity_key generation for this pattern:
        # entity_key=f"{ns.slug}__{key_value}",
        # TODO: reconsider this 'polimorphic' initializer. The concept of 'sibling' initialization
        # was introduced in order to reduce the kwargs overhead but this looks messy
        entity_key = kwargs.pop("entity_key", self._INIT_entity_key)
        if len(args) == 1:
            # assert entity_key
            sibling: "Entity.Sibling" = args[0]
            parent = sibling.parent
            self.device_info = sibling.device_info
            # intercept 'index' kwarg used by NamespaceParser mixin
            # eventually provide that by forwarding the sibling one
            index = kwargs.setdefault("index", sibling.index)
            id = f"{index.slug}_{entity_key}" if index else entity_key
        else:
            id, parent = args
            # We're receiving either the channel or the subdevice id in this 'id' variable and
            # we use it to get the correct device entry for this entity.
            try:
                self.device_info = kwargs.pop("device_info")
            except KeyError:
                self.device_info = parent.get_device_entry_info(id)
            # don't pop "index": NamespaceParser (when mixed-in) will use it
            index = kwargs.get("index", Entity.index)
            if index:
                id = f"{index.slug}_{entity_key}" if entity_key else index.slug
            elif id:
                if entity_key:
                    id = f"{id}_{entity_key}"
            else:
                id = entity_key

        assert (
            id not in parent.entities
        ), f"id:{id} is not unique inside parent.entities"

        self.entity_key = entity_key
        self.hass_connected = False
        # HA core: rather constant
        self.available = self._attr_available or parent.is_connected
        self.force_update = False
        self.has_entity_name = True
        self.should_poll = False
        # TODO: try to enforce using entity_key as translation_key removing usage of kwarg and _attr_translation_key.
        # Also, since translation_key needs to be lowercase and without double underscore/hyphens
        # we should enforce this at entity_key level. The double underscore by convention is used to separate
        # the namespace slug from the key_value in entity_key. Right now we just patch the translation_key identifier until we come up with a 'definitive'
        # entity_key naming scheme which is consistent with translation_key and unique_id semantics (We'll then need to migrate existing unique_ids).
        self.translation_key = (
            kwargs.pop("translation_key")
            if "translation_key" in kwargs
            else (
                getattr(self, "_attr_translation_key", None)
                or (entity_key and entity_key.lower().replace("__", "-"))
            )
        )
        # simple setting of HA core attributes if provided in kwargs
        # else fallback to HA core mechanics
        for _attr in tuple(
            _attr for _attr in kwargs if _attr in self.HA_ENTITY_ATTRIBUTES
        ):
            setattr(self, _attr, kwargs.pop(_attr))
        super().__init__(id, parent, **kwargs)
        parent.entities[id] = self
        if parent.added_entities is not None:
            # this entity is being created after entry setup
            parent.add_entity(self)

    # interface: entity.Entity
    @cached_property
    def unique_id(self) -> str | None:
        # unique_id is by default computed internally so to have a consistent layout.
        # Not all entities should or will adhere to this but since
        # they should be rare we're using local overrides here and there in descendants
        # or initialization of unique_id in the constructor when needed.
        # Considerations about unique_id migration:
        # The unique_id should follow this format (at least for parsers):
        # "{uuid}_{ns.slug}_{key_value}_{channel}" where channel is optional ofc
        # but is always related to the KEY_CHANNEL in the payload and not to the subdevice id
        # For subdevices we should move to a format where we get rid of the parent hub.id
        # and use instead the subdev id in the unique_id since it is already unique.
        # "{subdev_id}_{ns.slug}_{key_value}_{channel}" where channel is optional ofc
        # This way we could maybe get rid of entity_key
        return f"{self.parent.id}_{self.id}"

    @cached_property
    def name(self):
        name = entity.Entity.name.func(self)
        if (name is UNDEFINED) and (entity_key := self.entity_key):
            entity_key_split = entity_key.split("_")
            if len(entity_key_split) > 2:
                # For 'new style' entity_key(s) in the order of 'ns_slug__key_value' we want to use
                # only the (last split) key_value part as name.
                return entity_key_split[-1].capitalize()
            else:
                return entity_key.replace("_", " ").capitalize()
        return name

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.log(self.VERBOSE, "Added to HomeAssistant")
        self.hass_connected = True  # type: ignore

    async def async_will_remove_from_hass(self):
        await super().async_will_remove_from_hass()
        self.log(self.VERBOSE, "Removed from HomeAssistant")
        self.hass_connected = False  # type: ignore

    # interface: self
    @final
    def register_state_callback(self, state_callback: "Callable[[], Any]", /):
        """Registers a callback to be called when flush_state is called."""

        old_flush = self.flush_state

        def _wrapper():
            old_flush()
            state_callback()

        self.flush_state = _wrapper

        def _cleanup():
            del self.flush_state

        self.shutdown_broadcast.add(_cleanup)

    def flush_state(self):
        """Actually commits a state change to HA."""
        if self.hass_connected:
            self.async_write_ha_state()

    def schedule_flush_state(self, delay: float = 0):
        """Schedules a state change to HA after a delay."""
        if self.hass_connected:
            self.schedule_callback(delay, self.flush_state)
        else:
            self.cancel_callback(self.flush_state)

    def set_available(self):
        """Expected to be called by device/subdevice on_connect."""
        self.available = True
        self.flush_state()

    def set_unavailable(self):
        """Expected to be called by device/subdevice on_disconnect."""
        if not self._attr_available:
            self.available = False
            self.flush_state()

    def update_device_value(self, device_value, /) -> bool | None:
        raise NotImplementedError(
            "update_device_value must be implemented by subclasses if used in parsing scheme"
        )

    @classmethod
    async def platform_setup_entry(
        cls,
        hass,
        config_entry: "ConfigEntry[ConfigEntryManager]",
        async_add_entities: "AddConfigEntryEntitiesCallback",
    ):
        platform = cls.PLATFORM
        manager = config_entry.runtime_data
        manager.log(manager.DEBUG, "platform_setup_entry { platform: %s }", platform)
        manager.platforms[platform] = async_get_current_platform()
        async_add_entities(
            [
                entity
                for entity in manager.entities_iterable
                if (entity.PLATFORM is platform) and not entity.platform
            ]
        )


class ParserEntity(handler.NamespaceParser, Entity):
    """Base class for entities where the state is a function of a specific Namespace i.e. these entities
    represent state from a device 'data point' (or more data points when the entity is more complex
    than representing a single value).
    Plain 'Entity' and their child classes (not mixed-in with any Parser-like descendant)
    are generally used to implement entities where the state is not directly sourced
    from a Namespace. For example the 'ProtocolSensor' or other utility features of meross_lan.
    The main difference between ParserEntity and plain Entity is the behavior at device disconnection:
    Since the value of the 'ParserEntity' is strictly dependant on data from the device, on disconnection
    the entity is set as 'unavailable' and internal state is 'fully' cleaned.
    For 'Entity' instead, availability could be conditional (some entities are always available even
    if device disconnected) but also, the state is not being cleared since in general, these entities
    carry a state which is not stored in the device (might be an 'EmulatedNumber') and we don't want to
    loose it on disconnection.
    On re-connection 'ParserEntity' is internally marked as available but the effective HA state machine
    flushing is done only when the relevant payload is received/parsed. 'Entity' only implementation will
    instead flush the current (old) state as soon as the device reconnects (if they were disconnected)
    """

    if TYPE_CHECKING:
        parent: Final[Device]  # type: ignore[override]
        device_info: Final[DeviceInfo]  # type: ignore[override]
        handler_ns: handler.NamespaceHandler  # override

        _parse_togglex: Callable[[JsonDict], Any]

        type Sibling = Entity.Sibling
        type InitArgs = tuple[Sibling | Any, *tuple[Device, ...]]

        class Args(Entity.Args, handler.NamespaceParser.Args):
            pass

        def __init__(self, *args: *InitArgs, **kwargs: Unpack[Args]): ...

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

    @override
    def set_available(self):
        self.available = True
        # we don't flush here since we'll wait for actual device readings

    @override
    def set_unavailable(self):
        self.available = False
        self.ns_value = self._INIT_ns_value
        self.flush_state()


class ValueParser(handler.ValueParser, ParserEntity):
    """Specialization for 'simple' parser entities where the HA entity state is a function
    of a single data point in the json ns payload. This provides a common implementation
    for setting the value (using handler.ValueParser.async_request_value) and for parsing the
    value from the payload (using handler.ValueParser.update_device_value).
    Examples of such entities are sensors/numbers, binary_sensors/switches."""

    if TYPE_CHECKING:

        ENTITY_KEY_DEFAULT: Final[str]

        type InitArgs = ParserEntity.InitArgs

        class Args(ParserEntity.Args, handler.ValueParser.Args):
            pass

    ENTITY_KEY_DEFAULT = "__default"
    _INIT_entity_key = ENTITY_KEY_DEFAULT

    def __init__(self, *args: *InitArgs, **kwargs: Unpack[Args]):
        if ("entity_key" not in kwargs) and (
            self._INIT_entity_key is self.ENTITY_KEY_DEFAULT
        ):
            # provide a 'regular' rule-based entity_key
            ns = kwargs.get("ns") or self._INIT_ns
            key_value = kwargs.get("key_value") or self._INIT_key_value
            kwargs["entity_key"] = f"{ns.slug}__{key_value}"
        super().__init__(*args, **kwargs)

    @override
    def update_device_value(self, device_value, /) -> bool | None:
        if self.ns_value != device_value:
            self.ns_value = device_value
            self.flush_state()
            return True


class NumericEntity(Entity):
    """Common base class for sensors and numbers."""

    if TYPE_CHECKING:

        DEVICECLASS_TO_UNIT_MAP: ClassVar[dict[str | None, str | None]]

        # HA core entity attributes:
        _attr_native_unit_of_measurement: ClassVar[str | None]
        native_value: int | float | None

        type InitArgs = Entity.InitArgs

        class Args(Entity.Args):
            native_value: NotRequired[int | float]
            native_unit_of_measurement: NotRequired[str | None]

        def __init__(self, *args: InitArgs, **kwargs: Unpack[Args]): ...

    # We rely on our sensor entity to be initialized for sure since it's going to provide the symbols for
    # device classes which are nevertheless shared between sensor and number entities. Tha mapping should
    # be done by str value despite the fact numbers and sensors each defines their own enums.
    HA_ENTITY_ATTRIBUTES = (
        *Entity.HA_ENTITY_ATTRIBUTES,
        "native_unit_of_measurement",
    )
    _AUTO_INIT = ("native_value",)
    __slots__ = _AUTO_INIT

    def update_native_value(self, native_value: int | float | None, /):
        if self.native_value != native_value:
            self.native_value = native_value
            self.flush_state()
            return True

    @cached_property
    def native_unit_of_measurement(self):
        try:
            return self._attr_native_unit_of_measurement
        except AttributeError:
            try:
                return self.DEVICECLASS_TO_UNIT_MAP[self.device_class]
            except KeyError:
                return None


class NumericParser(ValueParser, NumericEntity):
    """Specialized parser for numeric entities like Number and Sensor."""

    if TYPE_CHECKING:

        _INIT_device_scale: ClassVar[int | float]
        device_scale: int | float
        """device_scale type need to follow the type supported for ns_value.
        This is used in Number entity to do the correct roundings when converting between
        native_value and ns_value."""
        ns_value: int | float | None

        type InitArgs = ValueParser.InitArgs

        class Args(ValueParser.Args, NumericEntity.Args):
            ns_value: NotRequired[int | float]  # Override
            device_scale: NotRequired[int | float]

    _INIT_device_scale = 1
    _AUTO_INIT = ("device_scale",)

    def __init__(self, *args: "*InitArgs", **kwargs: "Unpack[Args]"):
        if "ns_value" in kwargs:
            try:
                kwargs["native_value"] = kwargs["ns_value"] / kwargs.get(
                    "device_scale", self._INIT_device_scale
                )
            except TypeError:
                # at init time we might prefer discard any 'contaminated' ns_value since it usually
                # comes from device payloads and we'd better not trust that...better an unitialized entity
                # than a crash at load time.
                pass
        super().__init__(*args, **kwargs)

    @override
    def set_unavailable(self):
        self.native_value = None
        super().set_unavailable()

    @override
    def update_device_value(self, device_value: int | float, /):
        if self.ns_value != device_value:
            self.ns_value = device_value
            self.native_value = device_value / self.device_scale
            self.flush_state()
            return True


class BinaryEntity(Entity):
    """Base class for HA ToggleEntity."""

    if TYPE_CHECKING:

        is_on: Any

        type InitArgs = Entity.InitArgs

        class Args(Entity.Args):
            is_on: NotRequired[Any]

        def __init__(self, *args: *InitArgs, **kwargs: Unpack[Args]): ...

    _AUTO_INIT = ("is_on",)
    __slots__ = _AUTO_INIT

    def update_boolean_value(self, is_on: "Any", /) -> bool | None:
        if self.is_on != is_on:
            self.is_on = is_on
            self.flush_state()
            return True


class BinaryParser(handler.BooleanParser, ValueParser, BinaryEntity):
    """Base parsing class for HA core ToggleEntity linked to a namespace."""

    if TYPE_CHECKING:

        type InitArgs = ValueParser.InitArgs

        class Args(handler.BooleanParser.Args, ValueParser.Args, BinaryEntity.Args):
            pass

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

    __slots__ = handler.BooleanParser._calc_slots(bases=(ValueParser, BinaryEntity))

    def __init__(self, *args: "*InitArgs", **kwargs: "Unpack[Args]"):
        # This is due for entities which are created after entry setup when device is already loaded
        # and we want to flush the initial state during HA entry adding (which happens in Entity constructor)
        # without having to flush twice (UNKNOWN -> device state).
        if "ns_value" in kwargs:
            ns_value = kwargs["ns_value"]
            if ns_value == kwargs.get("value_on", self._INIT_value_on):
                kwargs["is_on"] = True
            elif ns_value == kwargs.get("value_off", self._INIT_value_off):
                kwargs["is_on"] = False
        super().__init__(*args, **kwargs)

    def set_unavailable(self):
        self.is_on = None
        super().set_unavailable()

    @override
    def update_device_value(self, device_value, /) -> bool | None:
        if super().update_device_value(device_value):
            self.flush_state()
            return True


class ToggleXParser(BinaryEntity, ParserEntity):
    """Special parser entity which is also linked to Appliance.Control.ToggleX namespace.
    This is intended to add Appliance.Control.ToggleX namespace handling/parsing
    to entities which are represented in HA as more sophisticated entities than simple toggles
    (like Fan-Light).
    Since this entity is linked to multiple ns it would be better to use schedule_flush_state
    to avoid multiple flush in case both ns are present in the same payload."""

    if TYPE_CHECKING:

        parent: Final[Device]  # type: ignore[override]
        handler_togglex: Final[handler.NamespaceHandler | None]

        type InitArgs = ParserEntity.InitArgs

        class Args(BinaryEntity.Args, ParserEntity.Args):
            pass

    __slots__ = ParserEntity._calc_slots("handler_togglex", bases=(BinaryEntity,))

    def __init__(self, *args: "*InitArgs", **kwargs: "Unpack[Args]"):
        super().__init__(*args, **kwargs)
        try:
            for togglex_digest in self.parent.descriptor.digest[mc.KEY_TOGGLEX]:
                if togglex_digest[mc.KEY_CHANNEL] == self.index.value:
                    self.handler_togglex = self.parent.get_handler(
                        mn.Appliance_Control_ToggleX
                    )
                    self.handler_togglex.register_parser(self)
                    break
            else:
                self.handler_togglex = None
        except KeyError:
            # no "togglex" in digest ?
            self.handler_togglex = None

    def _parse_togglex(self, payload: dict, /):
        is_on = bool(payload[mc.KEY_ONOFF])
        if self.is_on != is_on:
            self.is_on = is_on
            self.flush_state()
