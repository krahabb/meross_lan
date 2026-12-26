from bisect import insort_right
from functools import cached_property
from typing import TYPE_CHECKING, Any, final, override

from .. import async_import_module, extract_dict_payloads, logging, merge_dicts
from ..protocol import const as mc, namespaces as mn

if TYPE_CHECKING:
    from typing import (
        Any,
        Callable,
        ClassVar,
        Container,
        Coroutine,
        Final,
        Iterable,
        Mapping,
        NotRequired,
        Protocol,
        Self,
        Unpack,
    )

    from . import Device
    from ..protocol import types as mt
    from ..protocol.message import MerossMessage

    type HandlerFunc = Callable[[MerossMessage], None]
    type ParserFunc = Callable[[mt.JsonMapping], None]
    type ParsersMap = dict[mn.IndexValue, ParserFunc | NamespaceParser]
    # need to use Any because of covariance issues with NamespaceHandler
    type PollingStrategyFunc = Callable[[Any], Coroutine]
    type PollingConfigType = tuple[int, int, PollingStrategyFunc | None]

KEY_CHANNEL = mc.KEY_CHANNEL
KEY_CHANNELS = mc.KEY_CHANNELS
KEY_ID = mc.KEY_ID
KEY_SUBID = mc.KEY_SUBID


class NamespaceHandler(logging.Loggable):
    """
    This is the root class for somewhat dynamic namespace handlers.
    Every device keeps its own list of method handlers indexed through
    the message namespace in order to speed up parsing/routing when receiving
    a message from the device see Device.ns_handlers and
    Device._handle to get the basic behavior.

    - handler: specify a custom handler method for this namespace. By default
    it will be looked-up in the device definition (looking for _handle_xxxxxx)

    """

    if TYPE_CHECKING:
        """PollingConfigType is a tuple of (polling_period, polling_period_cloud, polling_strategy).
        This is used to configure the handler polling policy setting polling periods and strategy processor.
        """

        HEADER_AVG_SIZE: Final[int]
        """(rough) estimate of the header part of any response"""
        POLLING_CONFIG_DEFAULT: ClassVar[PollingConfigType]
        """Default polling configuration. This is used if no config is being passed
        at NamespaceHandler initialization time and no entry is found in POLLING_CONFIG_MAP."""
        POLLING_CONFIG_NONE: Final[PollingConfigType]
        """Polling configuration representing no polling. This is used to disable polling for a namespace."""

        id: Final[mn.Namespace]  # type: ignore[override]
        parent: Final[Device]  # type: ignore[override]
        index_type: Final[mn.IndexType]  # shortcut to id.index

        handler: HandlerFunc
        parsers: Final[ParsersMap]
        parser_class: type[NamespaceParser] | None
        digest: mt.JsonMapping | mt.JsonArray | None
        payload: mt.JsonType | None
        last_rx_epoch: float
        """Timestamp of last received message (either async/pushed or explicitly requested)."""
        last_poll_epoch: float
        """Timestamp of last succesfull poll."""
        next_poll_epoch: float
        """Timestamp of next scheduled poll."""
        polling_strategy: PollingStrategyFunc | None
        polling_period: int
        polling_period_cloud: int
        polling_response_size: int

        polling_request: mt.MerossRequestType
        polling_request_payload: mt.JsonList  # on demand instance

        last_rx_push: mt.JsonMapping | None

        class Args(logging.Loggable.Args):
            handler: NotRequired[HandlerFunc]
            config: NotRequired[PollingConfigType]
            parser_class: NotRequired[type[NamespaceParser]]
            channels: NotRequired[Iterable[int]]

    __slots__ = (
        "index_type",
        "handler",
        "parsers",
        "parser_class",
        "digest",
        "payload",
        "last_rx_epoch",
        "last_poll_epoch",
        "next_poll_epoch",
        "polling_strategy",
        "polling_period",
        "polling_period_cloud",
        "polling_response_size",
        "polling_request",
        "polling_request_payload",
        "last_rx_push",
    )

    def __init__(
        self,
        id: "mn.Namespace",
        parent: "Device",
        /,
        **kwargs: "Unpack[NamespaceHandler.Args]",
    ):
        # Some namespaces (Appliance.Hub.Bind on my old msh300) are not reported in device abilities,
        # still they're appearing on the wire and need to be handled.
        # assert id in parent.descriptor.ability, (
        #    "Namespace not supported by device",
        #    id,
        # )
        assert id not in parent.ns_handlers, ("Namespace already registered", id)
        self.parsers = {}
        if id.index_type is mn.IndexType.subId and not parent.descriptor.is_hub:
            # These namespaces, might be indexed by both 'subId' and/or 'channel'
            # but when used on non hub devices they're definitely using 'channel' index.
            # Our grammar doesn't cover this semantic but we can easily adapt to it
            # here by switching the index to channel for this case.
            self.index_type = mn.IndexType.channel
        else:
            self.index_type = id.index_type

        if id.key_digest:
            try:
                # probe existence of digest for this namespace to speed up later checks when parsing messages
                self.digest = id.get_digest(
                    parent.descriptor.digest or parent.descriptor.control
                )
            except (KeyError, NotImplementedError) as e:
                self.digest = None
        else:
            self.digest = None

        try:
            self.parser_class = parser_class = kwargs.pop("parser_class")
        except KeyError:
            assert (
                "channels" not in kwargs
            ), "Cannot specify channels without parser_class"
            self.parser_class = None
            # by default we calculate 1 item/channel per payload but we should
            # refine this whenever needed
            self.polling_response_size = (
                NamespaceHandler.HEADER_AVG_SIZE + id.payload_item_size
            )
            try:
                self.handler = kwargs.pop("handler")
            except KeyError:
                match self.index_type:
                    case mn.IndexType.id:
                        self.handler = self._handle_index_id
                    case mn.IndexType.subId:
                        self.handler = self._handle_index_subid
                    case mn.IndexType.channel:
                        self.handler = self._handle_index_channel
                    case _:
                        self.handler = getattr(
                            parent, f"_handle_{id.replace('.', '_')}", self._handle
                        )
        else:
            assert (
                "handler" not in kwargs
            ), "Cannot specify both handler and parser_class"
            # optimized register_parser_class and register_parser
            match self.index_type:
                case mn.IndexType.channel:
                    self.handler = self._handle_index_channel
                    indexes = (
                        mn.IndexType.channel.get(channel)
                        for channel in kwargs.pop(
                            "channels", parent.descriptor.channels
                        )
                    )
                case mn.IndexType.subId:
                    self.handler = self._handle_index_subid
                    indexes = (
                        mn.IndexType.channel.get(channel)
                        for channel in kwargs.pop(
                            "channels", parent.descriptor.channels
                        )
                    )
                case mn.IndexType.none:
                    self.handler = self._handle_index_none
                    indexes = (mn.IndexType.none.get(),)
                case _:
                    assert (
                        False
                    ), f"parser_class only supported for {self.index_type} index types"

            for index in indexes:
                self.parsers[index] = parser = parser_class(
                    index.value, parent, ns=id, index=index
                )
                parser._namespace_registered((self, index))
                # polling_request_payload will be eventually setup
                # by polling_request_configure later on
            self.polling_response_size = (
                NamespaceHandler.HEADER_AVG_SIZE
                + len(self.parsers) * id.payload_item_size
            )

        (
            self.polling_period,
            self.polling_period_cloud,
            self.polling_strategy,
        ) = (
            kwargs.pop("config", None) or self.NS_CONTENT_POLLING_CONFIG_MAP[id.content]
        )
        self.payload = None
        self.last_rx_epoch = self.last_poll_epoch = self.next_poll_epoch = 0.0
        self.last_rx_push = None
        super().__init__(id, parent, **kwargs)
        self.polling_request_configure(
            mn.PayloadType.LIST_IDX_STRICT
            if self.polling_strategy is NamespaceHandler.async_polling_strategy_chunked
            else None
        )
        parent.ns_handlers[id] = self

    def shutdown(self):
        super().shutdown()
        del self.handler  # especially this one
        for index in tuple(self.parsers):
            self.log(self.DEBUG, "Cleaning up dangling parser for index %s", index)
            del self.parsers[index]

    def reset_state(self, /):
        self.payload = None
        self.last_rx_epoch = self.last_poll_epoch = self.next_poll_epoch = 0.0

    def register_parser(self, parser: "NamespaceParser", /):
        # TODO: add an index to the call to make it more flexible
        """Installs a dedicated parser for the given channel payload.
        Calling this multiple times for the same channel is prohibited
        by design even though the dispatching model allows (_DispatcherParser)
        multiple recipients. Use register_parsers instead."""
        index = parser.index
        if index.type is not self.index_type:
            if self.index_type is mn.IndexType.subId:
                # Temporary fix until better normalization:
                # This is the case of a subdevice registering to a 'subId' indexed namespace
                # We provide here a 'quick' workaround to automatically bind to channel == 0
                # since this seems pretty common.
                if index.type is mn.IndexType.id:
                    index = mn.IndexType.subId.get(index.value, 0, None)
                elif index.type is mn.IndexType.channel:
                    pass
                else:
                    assert False, "Invalid index type for subId indexed namespace"
            else:
                assert False, "Index type mismatch"
        assert index not in self.parsers, "Parser already registered for index"
        self.parsers[index] = getattr(parser, f"_parse_{self.id.slug_end}", parser)
        self.polling_request_add_index(index)
        parser._namespace_registered((self, index))

    def register_parsers(self, *parsers: "NamespaceParser"):
        """Registers a whole set of parsers at once for the same channel payload.
        This will automatically install a dispatcher. This feature is useful to avoid having
        to define a dedicated parser class just to dispatch data to multiple entities.
        This will in turn remove the need for references that need to be maintained."""
        index = parsers[0].index
        assert index not in self.parsers, "Parser already registered for index"
        handler_registration = (self, index)
        self.parsers[index] = _dispatcher = NamespaceParser.Dispatcher()
        self.polling_request_add_index(index)
        _parser_method_name = f"_parse_{self.id.slug_end}"
        for parser in parsers:
            assert parser.index is index, "All parsers must have the same index"
            _dispatcher.parsers.append(getattr(parser, _parser_method_name, parser))
            parser._namespace_registered(handler_registration)

    def swap_parsers(
        self, old: "NamespaceParser", new: "NamespaceParser", *extra: "NamespaceParser"
    ):
        index = old.index
        assert index is new.index, "index mismatch"
        handler_registration = (self, index)
        old._handler_registrations.remove(handler_registration)
        if extra:
            # install a dispatcher
            _parse_method_name = f"_parse_{self.id.slug_end}"
            self.parsers[index] = _dispatcher = NamespaceParser.Dispatcher(
                getattr(new, _parse_method_name, new)
            )
            new._namespace_registered(handler_registration)
            for parser in extra:
                assert parser.index is index, "All parsers must have the same index"
                _dispatcher.parsers.append(getattr(parser, _parse_method_name, parser))
                parser._namespace_registered(handler_registration)
        else:
            self.parsers[index] = getattr(new, f"_parse_{self.id.slug_end}", new)
            new._namespace_registered(handler_registration)

    def parse_digest(self, digest: "mt.JsonMapping", /):
        """Used when parsing digest(s) in Appliance.System.All."""
        if self.index_type is mn.IndexType.none:
            self.parsers[None](digest)  # type: ignore
        else:
            for payload in extract_dict_payloads(digest):
                self._parse_channel(payload)

    def log_handler_exception(self, exception: Exception, payload, /):
        """Logs an error raised inside a handler function. This is typically due
        to malformed payloads with respect to our expectancy. Typical example
        is missing the 'channel' key in a namespace with indexed payloads."""
        self.log_exception(
            self.WARNING,
            exception,
            "handler function '%s': payload=%s",
            self.handler.__name__,
            _any=payload,
            timeout=14400,
        )

    def log_parser_exception(self, exception: Exception, payload, /):
        """Logs an error raised inside a parser function (and not handled there ofc)."""
        self.log_exception(
            self.WARNING,
            exception,
            "parser '%r': payload=%s",
            self.parsers[self.index_type.index(payload)],
            _any=payload,
            timeout=14400,
        )

    def handle(self, message: "MerossMessage", is_poll: bool = True, /):
        """Entry point for handling a received message for this namespace.
        This is invoked by Device whenever a message for this ns is received.
        This method acts as a wrapper for the actual handler to catch and
        log any exception that might occur and to do some house-keeping.
        """
        # TODO: save all of the last sent/received payloads for a ns_handler
        # for diagnostics (GET/ACK/SET/PUSH/DEL)
        self.last_rx_epoch = self.parent.last_rx_epoch
        if is_poll:
            self.last_poll_epoch = self.last_rx_epoch
            self.next_poll_epoch = self.last_rx_epoch + self.polling_period
        self.payload = message.payload
        try:
            self.handler(message)
        except Exception as exception:
            self.log_exception(
                self.WARNING,
                exception,
                "handle_response (payload: %s)",
                _payload=message.payload,
                timeout=86400,
            )

    def _handle_index_none(self, message: "MerossMessage", /):
        """
        Handler for 'None' index types i.e. namespaces not indexed. In this scenario this
        is just a forwarding to the default single parser registered.
        """
        self.parsers[None](message.payload[self.id.key])  # type: ignore

    def _handle_index_id(self, message: "MerossMessage", /):
        """Generalized Hub namespace dispatcher to subdevices."""
        parsers = dict(self.parsers)
        for payload in message.payload[self.id.key]:
            try:
                parsers.pop(payload[KEY_ID])(payload)
            except KeyError as ke:
                if KEY_ID not in payload:
                    self.log_handler_exception(ke, payload)
                    continue
                self._handle_missing_subdevice(ke, payload, payload[KEY_ID])
            except Exception as e:
                self.log_parser_exception(e, payload)

    def _handle_index_subid(self, message: "MerossMessage", /):
        """Handler for those ns which might either refer to a subdevice channel or
        to a device channel depending on the payload. These are typically based on the 'subId' key
        establishing a relationship with an hub subdevice or might skip the subid altogether and
        just refer to the device channel.
        Examples are Appliance.Config.DeviceCfg or Appliance.Control.Sensor.LatestX but there are many more.
        Here, self.parsers keys could be either (subdevice ids, channel) tuples or simple channels.
        """
        for payload in message.payload[self.id.key]:
            # maybe we should just use ns.index_type.index(payload) instead of this subid/channel
            # logic but for now this is seems more efficient.
            if KEY_SUBID in payload:
                subid = payload[KEY_SUBID]
                if KEY_CHANNEL in payload:
                    channel = payload[KEY_CHANNEL]
                elif KEY_CHANNELS in payload:
                    channel = payload[KEY_CHANNELS][0]
                else:
                    channel = 0
                try:
                    self.parsers[(subid, channel)](payload)  # type: ignore
                except KeyError as ke:
                    self._handle_missing_subdevice(ke, payload, subid)
                except Exception as e:
                    self.log_parser_exception(e, payload)
            else:
                # message not related to a subdevice. Parse with plain 'channel' mechanics
                self._parse_channel(payload)

    def _handle_index_channel(self, message: "MerossMessage", /):
        """
        This handler can manage both lists or dicts of 'channel' payloads.
        """
        for payload in extract_dict_payloads(message.payload[self.id.key]):
            self._parse_channel(payload)

    def _parse_channel(self, payload: "mt.JsonMapping", /):
        try:
            # Straigth to the point (no intermediate checks or variables) since
            # this should almost always work for well-formed payloads.
            self.parsers[payload[KEY_CHANNEL]](payload)
        except KeyError as ke:
            # KeyError here might have been raised because:
            # - key "channel" not in payload -> possibly critical
            # - no parser registered for this channel -> create parser if possible
            # - KeyError in parser function
            if KEY_CHANNEL not in payload:
                if len(self.parsers) == 1:
                    # try to default on single channel devices (#675)
                    try:
                        next(iter(self.parsers.values()))(payload)
                    except Exception as e:
                        self.log_parser_exception(e, payload)
                else:
                    # multiple parsers registered and no channel in payload -> critical
                    self.log_handler_exception(ke, payload)
                return

            index = mn.IndexType.channel.get(payload[KEY_CHANNEL])
            if index not in self.parsers:
                self._handle_missing_parser(index, payload)
                return

            self.log_parser_exception(ke, payload)

        except Exception as e:
            self.log_parser_exception(e, payload)

    def _handle(self, message: "MerossMessage", /):
        """Default handler for a namespace message. This implementation works as a stub and is being invoked if no
        better handler has been installed. Handler functions can be installed per instance at construction or
        by overriding this method definition in custom NamespaceHandlers."""
        self.log(
            self.DEBUG,
            "Handler undefined (message:%s)",
            _message=message,
            timeout=14400,
        )

    @staticmethod
    def _handle_void(message: "MerossMessage", /):
        """Utility handler to be used when we want to completely skip namespace handling/parsing."""
        return

    def _handle_missing_parser(
        self, index: mn.IndexValue, payload: "mt.JsonMapping", /
    ):
        if self.parser_class:
            parser = self.parser_class(
                index.value,
                self.parent,
                ns=self.id,
                index=index,
            )
            self.register_parser(parser)
            try:
                parser(payload)
            except Exception as e:
                self.log_parser_exception(e, payload)
            return

        if self.parent._handle_missing_parser(self, index, payload):
            return

        self.log(
            self.DEBUG,
            "Parser undefined (index: %s, payload: %s)",
            index,
            _payload=payload,
            timeout=14400,
        )

    def _handle_missing_subdevice(
        self, ke: KeyError, payload: "mt.JsonMapping", subdevice_id: str, /
    ):
        """Handler for KeyError raised when dispatching a payload to an hub subdevice parser."""
        index = self.index_type.index(payload)
        if index in self.parsers:
            # index for the received payload is present so this is likely an error
            # in the parser method.
            if ke.args[0] == subdevice_id:
                # This could only come when this method is being called by _handle_subdevice_id
                # since that handler is checking for duplicates by eating up indexes from parsers copy.
                self.parent.subdevices[subdevice_id].log_duplicated()
            else:
                self.log_parser_exception(ke, payload)
            return

        if subdevice_id in self.parent.subdevices:
            self._handle_missing_parser(index, payload)
        else:  # New subdevice: force a 'digest rescan' in the hub
            self.parent.handler_all.next_poll_epoch = 0.0

    async def async_get(self, *indexes: mn.IndexValue):
        """Helper to request method GET. This will also process
        the response and dispatch it to the appropriate handler."""
        self.handle(
            # TODO: (maybe) migrate class Namespace to implement a request_get much like request_set
            await self.parent.async_request(
                *(self.id.payload_get.build_get(self.id, *indexes))
            ),
            False,
        )

    def schedule_get(
        self,
        *indexes: mn.IndexValue,
        task_name: str = "",
    ):
        """Helper to schedule a GET request."""
        self.create_task(
            self.async_get(*indexes), task_name or self.id, eager_start=True
        )

    async def async_set(self, payload: "mt.JsonMapping", /):
        """Helper to request method SET."""
        return await self.parent.async_request(*self.id.request_set(payload))

    async def async_set_parse(
        self,
        payload: "mt.JsonDict",
        parser: "NamespaceParser",
        state: "mt.JsonMapping" = mn.EMPTY_DICT,
        /,
    ):
        """
        Helper to request method SET and eventually dispatch the response to the parser
        bypassing the Device and the NamespaceHandler message routing.
        the payload will be wrapped according to the namespace grammar.
        The parser will be called back on its _parse_xxx method (or __call__ as fallback) and
        the SET command payload will be automatically set to the parser's channel.
        """
        response = await self.parent.async_request(
            *self.id.request_set(parser.index | payload)
        )
        getattr(parser, f"_parse_{self.id.slug_end}", parser)(
            merge_dicts(dict(state), payload) if state else payload
        )
        return response

    async def async_set_parse_ex(
        self,
        payload: "mt.JsonMapping",
        parser: "NamespaceParser",
        state: "mt.JsonMapping" = mn.EMPTY_DICT,
        /,
    ):
        """
        Helper to request method SET (only for LIST_C payload types)and eventually dispatch the response to the parser
        bypassing the Device and the NamespaceHandler message routing.
        Thsi is an extended version of async_set which allows to pass a 'state' dict
        which will be merged into the payload before sending.
        TODO: this is a temporary workaround for some namespaces.
        Examples are the Thermostat namespaces (see module devices.thermostat).
        But we could reorganize all together through implementation of a NamespaceHandler
        cache of the device state received through queries. This cache should be the ns_value attribute.
        """
        ns = self.id
        response = await self.parent.async_request(
            *ns.request_set(parser.index | payload)  # type: ignore
        )
        try:
            payload = response.payload[ns.key][0]
        except (KeyError, IndexError):
            # optimistic update
            if state:
                payload = merge_dicts(dict(state), payload)
        getattr(parser, f"_parse_{ns.slug_end}", parser)(payload)
        return response

    def polling_request_configure(self, payload_type: mn.PayloadType | None, /):
        """The structure of the polling payload is usually 'fixed' in the namespace
        grammar (see merossclient.namespaces.Namespace) but we have some exceptions
        here and there (one example is Refoss EM06) where the 'standard' is not valid.
        This method allows to refine this namespace parser behavior based off current
        device configuration/type at runtime. Needs to be called early on before
        registering any parser.
        Passing None as payload_type configures the default for the namespace.
        """
        ns = self.id
        _payload_type = payload_type or ns.payload_get
        if (_payload_type is mn.PayloadType.LIST_IDX_STRICT) or (
            _payload_type is mn.PayloadType.LIST_IDX_DATA_STRICT
        ):
            self.polling_request_payload = [*self.parsers]
            self.polling_request = (
                ns,
                mc.METHOD_GET,
                {ns.key: self.polling_request_payload},
            )
            return
        if _payload_type is ns.payload_get:
            # we'll reuse the default in the ns definition
            if ns.can_query:
                self.polling_request = ns.request_default
            else:
                self.polling_strategy = (
                    None  # disable polling since we dont have a request to send
                )
            return
        match _payload_type:
            case mn.PayloadType.PUSH | mn.PayloadType.PUSH_QUERY:
                self.polling_request = (
                    ns,
                    mc.METHOD_PUSH,
                    mn.EMPTY_DICT,
                )
            case mn.PayloadType.UNSUPPORTED:
                self.polling_strategy = None
            case _:
                self.polling_request = _payload_type.build_get(ns)

    def polling_request_add_index(self, index: mn.IndexValue, /):
        """Ensures the channel/index is set in polling request payload should the ns need it.
        Also adjusts the estimated polling_response_size.
        """
        try:
            polling_request_payload = self.polling_request_payload
            for payload in polling_request_payload:
                if index.matches(payload):
                    return
            polling_request_payload.append(index)
            self.polling_response_size = (
                NamespaceHandler.HEADER_AVG_SIZE
                + len(polling_request_payload) * self.id.payload_item_size
            )
        except AttributeError:
            # polling_request_payload not used for this ns
            self.polling_response_size = (
                NamespaceHandler.HEADER_AVG_SIZE
                + len(self.parsers) * self.id.payload_item_size
            )

    def polling_response_size_adj(self, item_count: int, /):
        self.polling_response_size = (
            NamespaceHandler.HEADER_AVG_SIZE + item_count * self.id.payload_item_size
        )

    # Polling Strategies:
    # These are configured at initialization time by setting the 'polling_strategy' attribute
    # and invoked by the polling cycle. These methods work in close cooperation with the device
    # internal polling state and might be regarded as both Handler and Device internal features.
    async def async_polling_strategy_default(self, /):
        """
        This is a basic 'default' policy:
        - avoid the request when MQTT available (this is for general 'state/config' namespaces like ToggleX) and
        we expect this namespace to be updated by PUSH(es)
        - unless 'last_poll_epoch' is 0 which means we still need to poll after onlining
        """
        if (
            ((mqtt := self.parent.mqtt) and mqtt.is_connected)
            and self.last_poll_epoch
            and (self.id.has_psh or self.last_rx_push)
        ):
            return
        await self.async_polling_strategy_smart()

    async def async_polling_strategy_smart(self, /):
        """This is a policy for those ns which need to be queried at a regular interval even on MQTT."""
        device = self.parent
        epoch = device.polling_epoch
        if epoch >= self.next_poll_epoch:
            if (not device.should_limit_cloud_polling) or (
                (epoch - self.last_poll_epoch) > self.polling_period_cloud
            ):
                await self.async_poll_queue()
                return
            # mqtt rate-limiting is in effect..we'll eventually skip this poll
            assert device.mqtt
            self.log(
                self.DEBUG,
                "Skipping poll to avoid mqtt rate-limiting (queue delay=%d s)",
                device.mqtt.connection.get_rl_safe_delay(device.id),
            )
        # This happens when polling is not needed at this time or when mqtt rate-limiting is in effect.
        # We'll eventually try to leverage any available space in current outgoing NS_MULTIPLE keeping an
        # ordered queue of 'wish to be polled' handlers (see async_poll_flush).
        # Insert into the lazypoll_requests ordering by next_poll_epoch so that priority goes to the most urgent
        # (even if in the future). This might lead to low priority polling ns never being polled because
        # higher ones always 'steals' the spot. In previous iterations, ordering was based off last_poll_epoch
        # which always guaranteed a round robin like poll.
        if device.multiple_max:
            insort_right(
                device._lazypoll_requests,
                self,
                key=lambda h: h.next_poll_epoch - epoch,
            )

    async def async_polling_strategy_once(self, /):
        """
        This strategy is for 'constant' namespace data which do not change and only
        need to be requested once (after onlining that is). When polling use
        same queueing policy as async_polling_strategy_smart to don't overwhelm the cloud mqtt
        """
        if not self.last_poll_epoch:
            await self.async_polling_strategy_smart()

    async def async_polling_strategy_chunked(self, /):
        """
        This strategy allows splitting the request (which might lead to a huge response payload)
        into smaller chunks in order to fit into the device response buffer.
        This was historically developed for Hub devices where the number of subdevices might grow huge
        and the response to a full GET request might exceed the device capabilities (see #244 for insights).
        TODO: we might want to dynamically 'swap' this strategy with async_polling_strategy_default
        whenever the number of registered parsers is small enough to fit into the device
        response buffer in one go and avoid all of this mess.
        """
        device = self.parent
        if (device.mqtt and device.mqtt.is_connected and self.last_poll_epoch) or (
            device.polling_epoch < self.next_poll_epoch
        ):
            # BEWARE: we don't check for ns push support since this is strictly used for
            # namespaces which are known to carry data normally pushed (hub subdevice state)
            return

        payload_item_size = self.id.payload_item_size
        size_available = (
            device.polling_response_size_available - NamespaceHandler.HEADER_AVG_SIZE
        )
        if size_available < payload_item_size:
            if device._multiple_requests:
                await device.async_poll_flush()
                size_available = (
                    device.polling_response_size_available
                    - NamespaceHandler.HEADER_AVG_SIZE
                )
            else:
                self.log(
                    self.WARNING,
                    "async_poll_chunked: not enough space to add polling request (available:%s, device max:%s)",
                    size_available,
                    device.device_response_size_max,
                    timeout=14400,
                )
                return  # defer to next (hopefully)

        if device.should_limit_cloud_polling:
            return  # defer to next (hopefully)

        # Previous implementation was just splitting-up the requests in fixed amounts
        # determined at design time.
        # New implementation tries to leverage the knowledge of allowed response buffers
        # in the device to fill up the most subdevices requests per message.
        indexes = iter(self.parsers.keys())
        polling_request_payload = self.polling_request_payload
        polling_request_payload.clear()
        self.polling_response_size = NamespaceHandler.HEADER_AVG_SIZE
        while True:
            if size_available > payload_item_size:
                try:
                    polling_request_payload.append(next(indexes))
                    size_available -= payload_item_size
                    self.polling_response_size += payload_item_size
                    continue
                except StopIteration:
                    if polling_request_payload:
                        await self.async_poll_queue()
                    else:
                        # exit path when no indexes to poll: ensure the nh state
                        # is as if it were polled
                        self.last_poll_epoch = device.polling_epoch
                        self.next_poll_epoch = (
                            device.polling_epoch + self.polling_period
                        )
                    # no need to flush multiple since the polling loop
                    # will continue with standard handling
                    break

            if polling_request_payload:
                await self.async_poll_queue()
            if device._multiple_requests:
                # ensure we (eventually) flush multiple requests
                await device.async_poll_flush()

            # reset for next chunk
            polling_request_payload.clear()
            self.polling_response_size = NamespaceHandler.HEADER_AVG_SIZE
            size_available = (
                device.polling_response_size_available
                - NamespaceHandler.HEADER_AVG_SIZE
            )
            if size_available < payload_item_size:
                # This is pathological since we've just flushed everything
                self.log(
                    self.WARNING,
                    "async_poll_chunked: not enough space to add polling request (available:%s, device max:%s)",
                    size_available,
                    device.device_response_size_max,
                    timeout=14400,
                )
                break

    async def async_polling_strategy_ns_all(self, /):
        """
        This is a special policy for NS_ALL.
        It is basically an 'async_poll_default' policy so it kicks-in whenever we poll
        the state in 'device._async_request_updates' but contrary to 'legacy' behavior
        where NS_ALL was always polled (unless mqtt active).
        This will alternate polling NS_ALL to the group of namespaces responsible for
        the state carried in 'digest'. This is an improvement since NS_ALL, even if carrying
        the whole state in one query, might be huge (because of the 'time' key) but also because
        most of its data are pretty static (never or seldom changing) info of the device.
        This new policy will interleave querying NS_ALL once in a while with smaller direct
        equivalent queries for the state carried in digest. (If the device doesn't support
        NS_MULTIPLE, it will likely do more queries though but this is unlikely)
        """
        if self.parent.polling_epoch >= self.next_poll_epoch:
            # periodically ask for NS_ALL..plain
            await self.async_poll_queue()
            return

        # query specific namespaces instead of NS_ALL since we hope this is
        # better (less overhead/http sessions) together with ns_multiple packing.
        # Here, we don't query if digest key/namespace hasn't any entity registered
        # this also prevents querying a somewhat 'malformed' ToggleX reply
        # appearing in an mrs100 (#447)
        # TODO: consider refining this one
        # possible issues are:
        # Appliance.Control.ToggleX for covers (data maybe provided but useless since the
        # ToggleX doesn't look like providing any info)
        # - resulting request being bulkier than using ns_all
        for nh, polling_strategy in tuple(
            (nh, nh.polling_strategy)
            for nh in self.parent.ns_handlers.values()
            if nh.digest and nh.polling_strategy and nh.parsers
        ):
            await polling_strategy(nh)

    async def async_poll_queue(self, /):
        """Forwards the polling request to the device. This is invoked by the device polling loop
        through any of the polling strategies. This method will either queue the request for a NS_MULTIPLE query
        (inside the device polling loop) or directly dispatch the request and handle the response.
        """
        device = self.parent
        self.next_poll_epoch = device.polling_epoch + self.polling_period
        if (not device.multiple_max) or (
            self.polling_response_size >= device.device_response_size_max
        ):
            # multiple requests are disabled
            # or this request alone would overflow the device response size limit
            self.handle(await device.async_request(*self.polling_request))
            return
        # estimate the size of the multiple response
        multiple_response_size = (
            device._multiple_response_size + self.polling_response_size
        )
        if multiple_response_size >= device.device_response_size_max:
            # this request (together with already previously packed)
            # would overflow the device response size limit
            if not device._multiple_requests:
                # again this request alone would overflow the device response size limit
                self.handle(await device.async_request(*self.polling_request))
                return
            # flush the pending multiple requests
            await device.async_poll_flush()
            multiple_response_size = (
                device._multiple_response_size + self.polling_response_size
            )
        device._multiple_requests.append(self)
        device._multiple_response_size = multiple_response_size
        if len(device._multiple_requests) >= device.multiple_max:
            await device.async_poll_flush()

    async def async_trace(self, async_request_func: "Device.AsyncRequestFunc", /):
        """
        Used while tracing abilities. Depending on our 'knowledge' of this ns
        we're going a straigth route (when the ns is well-known) or experiment some
        euristics.
        TODO: try to refine our knowledge by seeing if our PayloadType.LIST_C_STRICT GET
        really needs to be that verbose: it looks like Meross app often uses 'plain empty' GET
        (much like namespaces where we found PUSH working as a query method).
        In general, current Namespace class restructure (dec 2025) tried to mantain our knowledge from
        the 'field' but that might likely be too much for many of these namespaces.
        """

        self.log(self.DEBUG, "Tracing")
        ns = self.id

        async def _async_wrapped_get(payload: "mt.JsonDict"):
            try:
                return await async_request_func(ns, mc.METHOD_GET, payload)
            except Exception:
                # Right now we just keep on going..
                # It would be better to detect if the device is offline and leave the whole
                # tracing at that point (maybe).
                return None

        async def _async_wrapped_push():
            try:
                return await async_request_func(ns, mc.METHOD_PUSH, mn.EMPTY_DICT)
            except Exception:
                # Right now we just keep on going..
                # It would be better to detect if the device is offline and leave the whole
                # tracing at that point (maybe).
                return None

        if ns.grammar is mn.Grammar.STABLE:
            try:
                match ns.payload_get:
                    case (
                        mn.PayloadType.LIST_IDX
                        | mn.PayloadType.LIST_IDX_STRICT
                        | mn.PayloadType.LIST_IDX_DATA_STRICT
                    ):
                        try:
                            if self.polling_request_payload:
                                await async_request_func(*self.polling_request)
                            else:
                                # when a 'LIST_C_STRICT' namespace has no registered parsers, self.polling_request will fail
                                # so we use the mocked default request
                                await async_request_func(*ns.request_default)
                        except AttributeError as ae:
                            if ae.name == "polling_request_payload":
                                # might be if payload_type is LIST_C though...
                                # so we use the mocked default request
                                await async_request_func(*ns.request_default)
                    case mn.PayloadType.UNSUPPORTED:
                        if ns.has_psq:
                            await _async_wrapped_push()
                    case _:
                        await async_request_func(*self.polling_request)

            except Exception:
                # TODO: log exception?
                pass

            return

        ns_key = ns.key
        match ns.grammar:
            case mn.Grammar.EXPERIMENTAL:
                # These are typically known in their structure and likely to be channelized
                # supporting at least GET. We'll check if the 'channelization' works and how
                # This is inspired by 'lacking of state polling (#538)' issue and was initially
                # specifically implemented for GarageDoor.State. Other issues that might be due
                # to the same 'structural querying format error' are #517 and others involving
                # the namespaces marked as EXPERIMENTAL in our mn.grammar
                await _async_wrapped_push()
                await _async_wrapped_get({})

                # FIXME
                channels_payload = [*self.parsers]
                if not channels_payload:
                    channels = self.parent.descriptor.channels or (0,)
                    match self.index_type:
                        case mn.IndexType.channel:
                            channels_payload = [
                                {KEY_CHANNEL: channel} for channel in channels
                            ]
                        case mn.IndexType.id:
                            channels_payload = [
                                {KEY_ID: subdevice_id}
                                for subdevice_id in self.parent.subdevices
                            ]
                        case mn.IndexType.subId:
                            channels_payload = [
                                {KEY_SUBID: subdevice_id, KEY_CHANNEL: 0}
                                for subdevice_id in self.parent.subdevices
                            ]
                            channels_payload.append({KEY_CHANNEL: 0})
                        case _:
                            channels_payload = [
                                {KEY_CHANNEL: channel} for channel in channels
                            ]

                channels_count = len(channels_payload)

                # We'll try then querying with those different payload structures as they're well known
                # for channelized devices, starting from the most complex (verbose) to the least one.
                # If any of these works it will candidate for this NamespaceHandler polling_request format.
                detected_request_payload_type: mn.PayloadType | None = None

                async def _async_check(_payload: "mt.MerossPayloadType"):
                    try:
                        _response = await async_request_func(
                            ns, mc.METHOD_GET, _payload
                        )
                        payload = _response.payload[ns_key]
                        if type(payload) is list:
                            return channels_count == len(payload)
                        else:  # dict
                            return channels_count == 1
                    except Exception:
                        return False

                if await _async_check({ns_key: channels_payload}):
                    detected_request_payload_type = mn.PayloadType.LIST_IDX_STRICT

                # check ordered from more to less 'data heavy' payloads
                # so that the last one working (less data) is the fallback
                for _payload_type in (
                    mn.PayloadType.DICT_IDX_65535,
                    mn.PayloadType.DICT_IDX_STRICT,
                    mn.PayloadType.LIST_IDX,
                    mn.PayloadType.DICT_IDX,
                ):
                    if await _async_check(_payload_type.build(ns)):
                        detected_request_payload_type = _payload_type

                if detected_request_payload_type:
                    # this will override the request_payload format from its default
                    self.polling_request_configure(detected_request_payload_type)
                    return

                # If our 'well-known' heuristics don't work, try these exotic queries:
                # looking for DICT_IDX_STRICT request type
                for payload in channels_payload:
                    await _async_wrapped_get({ns_key: payload})

            case mn.Grammar.UNKNOWN:
                # We don't know yet how to query this ns so we'll brute-force it
                if ns.has_psh:
                    if response := await _async_wrapped_push():
                        ns_key = mn.Namespace.infer_key(ns, response.payload)

                if ns.has_get:
                    if response := await _async_wrapped_get({}):
                        ns_key = mn.Namespace.infer_key(ns, response.payload)
                    elif response := await _async_wrapped_get({ns.key: []}):
                        ns_key = ns.key
                    else:
                        # ns.key might be wrong or verb GET unsupported
                        if ns_key and (ns_key != ns.key):
                            # try the namespace key from PUSH attempt
                            response = await _async_wrapped_get({ns_key: []})
                        if (not response) and ns.key.endswith("x"):
                            # euristic(!)
                            ns_key = ns.key[:-1]
                            response = await _async_wrapped_get({ns_key: []})
                        if not response:
                            # no chance
                            return

                    response_payload = response.payload.get(ns_key)  # type: ignore
                    if response_payload or (type(response_payload) is not list):
                        return
                    # the namespace might need an index in the request
                    # 'channel' index might be used in any kind of device (also hubs)
                    await _async_wrapped_get({ns_key: [{KEY_CHANNEL: 0}]})
                    if self.parent.descriptor.is_hub:
                        # typical 'legacy' devices are queried by "id"
                        subdevices = self.parent.descriptor.subdevices
                        if response := await _async_wrapped_get(
                            {
                                ns_key: [
                                    {KEY_ID: subdevice.id} for subdevice in subdevices
                                ]
                            },
                        ):
                            response_payload = response.payload.get(ns_key)
                            if response_payload:
                                return
                        # many other new ones (ms130 for example) need a "subId/channel" pair
                        await _async_wrapped_get(
                            {
                                ns_key: [
                                    {KEY_SUBID: subdevice.id, KEY_CHANNEL: 0}
                                    for subdevice in subdevices
                                ]
                            },
                        )

    HEADER_AVG_SIZE = 300
    POLLING_CONFIG_DEFAULT = (0, 60, async_polling_strategy_default)
    POLLING_CONFIG_NONE = (300, 1200, None)
    # TODO: rename all these global *MAP* symbols to xxxx_MAP_yyyy ?
    NS_CONTENT_POLLING_CONFIG_MAP = {
        mn.Content.UNKNOWN: POLLING_CONFIG_NONE,
        mn.Content.CONSTANT: (0, 0, async_polling_strategy_once),
        mn.Content.INFO: (600, 1800, async_polling_strategy_default),
        mn.Content.CONFIG: (300, 1200, async_polling_strategy_default),
        mn.Content.CONTROL: POLLING_CONFIG_DEFAULT,
        mn.Content.STATE: POLLING_CONFIG_DEFAULT,
        mn.Content.SENSOR_FAST: (0, 180, async_polling_strategy_smart),
        mn.Content.SENSOR_SLOW: (300, 600, async_polling_strategy_smart),
        mn.Content.HISTORY: (300, 1800, async_polling_strategy_smart),
    }

    class Factory:
        """NamespaceHandler factory class. This is used to configure the initialization of a namespace handler
        in a reusable way and installed in the Device.NAMESPACE_INIT map as a way to configure namespaces.
        """

        if TYPE_CHECKING:

            class InitFunc[D: Device](Protocol):
                def __call__(
                    self,
                    ns: mn.Namespace,
                    device: D,
                    /,
                    **kwargs: Unpack[NamespaceHandler.Args],
                ) -> Any: ...

            initializer: Final[str]
            """Function used as factory to initialize a NamespaceHandler instance for a given namespace.
            This could either be a NamespaceHandler class (or derived) or a plain function which will be
            invoked when the device needs to build the NamespaceHandler for a given namespace in its abilities.
            At definition time we could pass a string with the module path and function name which will be
            resolved at runtime when the async_init is called."""
            auto: Final[bool]
            """If True, the Device.async_init method will automatically register the NamespaceHandler for the given namespace
            on initial loading (if the namespace is listed in device abilities).
            If False, the handler will only be initialized later when eventually needed."""
            kwargs: Final[NamespaceHandler.Args]

            build: InitFunc

        __slots__ = (
            "initializer",
            "auto",
            "kwargs",
            "build",
        )

        def __init__(
            self,
            initializer: "InitFunc | str",
            auto: bool = True,
            kwargs: "NamespaceHandler.Args" = {},  # type: ignore
            /,
        ):
            self.auto = auto
            self.kwargs = kwargs
            if type(initializer) is str:
                self.initializer = initializer
            else:
                self.initializer = initializer.__name__  # type: ignore
                self._init_build(initializer, kwargs)  # type: ignore

        def _init_build(self, initializer: "InitFunc", kwargs: "NamespaceHandler.Args"):
            if kwargs:
                self.build = lambda ns, device, **extra: initializer(
                    ns, device, **(kwargs | extra)  # type: ignore
                )
            else:
                self.build = initializer

        async def async_build(self, ns: mn.Namespace, device: "Device", /):
            try:
                self.build(ns, device)
            except AttributeError:
                if hasattr(self, "build"):
                    raise
                try:
                    module, functor = self.initializer.rsplit(".", 1)
                    initializer = getattr(
                        await async_import_module(
                            module, device.NAMESPACE_INIT_PACKAGE
                        ),
                        functor,
                    )
                except Exception as exception:
                    device.log_exception(
                        device.WARNING,
                        exception,
                        "loading namespace initializer for %s",
                        ns,
                    )
                    initializer = NamespaceHandler
                else:
                    try:
                        # Check if we're looking up a Parser class instead of a function
                        # and get the namespace_init static method
                        initializer = initializer.namespace_init
                    except AttributeError:
                        pass
                self._init_build(initializer, self.kwargs)
                initializer(ns, device, **self.kwargs)


class NamespaceParser(logging.Loggable):
    """
    Represents the final 'parser' of a message after 'handling' in NamespaceHandler.
    In this model, NamespaceHandler is responsible for unpacking those messages
    who are intended to be delivered to different entities based off some indexing
    keys. These are typically: "channel", "Id", "subId" depending on the namespace itself.
    The correct subclass implementation needs to also expose a proper _parse_{key_namespace}
    or override the __call__ method to be used as a callback for the NamespaceHandler when delivering
    the payload (see NamespaceHandler.register_parser).
    """

    @final
    class Dispatcher:
        """Small helper class to implement dispatching the same payload to
        multiple registered NamespaceParsers.
        By default (and historically), only a single parser is registered to
        receive a (channel) payload when dispatching message data for a namespace.
        When needed though, we might want to dispatch the same payload to multiple
        Parsers/Entities. This is typically needed when we have multiple data field in a payload
        each one binded or needed to be forwarded to a different entity.
        The single parser model overcomes this by installing a parser that subsequently
        dispatches the data to the multiple entities. This helper class simplifies
        and generalizes this pattern by automatically creating the 'dispatcher parser'
        responsible to deliver data to multiple entities."""

        if TYPE_CHECKING:
            type ParsersContainer = list["ParserFunc | NamespaceParser"]
            parsers: Final[ParsersContainer]

        __slots__ = ("parsers",)

        def __init__(self, *parsers: "ParserFunc | NamespaceParser"):
            self.parsers = list(parsers)

        def __call__(self, payload: "mt.JsonMapping", /):
            for parser in self.parsers:
                parser(payload)

    if TYPE_CHECKING:
        HANDLER_CHANNELS: ClassVar[tuple]
        """Optional class attribute providing a static pre-defined set of channels to be used when initializing
        the NamespaceHandler parser(s). When not specified, the code will default to all those as
        computed by the device Descriptor."""
        parent: Final[Device]  # type: ignore[override]
        _INIT_ns: ClassVar[mn.Namespace]
        """Class default used to initialize the 'ns' instance attribute."""
        ns: mn.Namespace
        """The (primary) namespace this parser is associated with. This is used to issue requests."""
        index: Final[mn.IndexValue]  # type: ignore
        """The channel/id/subId key value according to the namespace (indexed or not).
        This is used by the NamespaceHandler to route messages to the correct parser."""
        ns_value: mt.JsonType
        """The last parsed payload."""
        _handler_registrations: Final[list[tuple[NamespaceHandler, mn.IndexValue]]]
        """Set of NamespaceHandlers this parser is registered to. This is used to manage the link back
        to the handler for issuing requests and for cleanup on shutdown."""

        class Args(logging.Loggable.Args):
            ns: NotRequired[mn.Namespace]
            ns_value: NotRequired[mt.JsonType]
            index: NotRequired[mn.IndexValue]

        def __init__(self, id, parent: Device, /, **kwargs: Unpack[Args]): ...

    _INIT_ns_value = mn.EMPTY_DICT
    _INIT_index = mn.IndexType.none.get()
    _AUTO_INIT = (
        "ns",
        "ns_value",
        "index",
    )
    _SLOTS = ("_handler_registrations",)

    def shutdown(self):
        super().shutdown()
        try:
            _dispatcher: "NamespaceParser.Dispatcher"
            for handler, index in self._handler_registrations:
                _dispatcher = handler.parsers[index]  # type: ignore[assignment]
                if type(_dispatcher) is NamespaceParser.Dispatcher:
                    # remove from dispatcher
                    _dispatcher.parsers.remove(
                        getattr(self, f"_parse_{handler.id.slug_end}", self)
                    )
                    if not _dispatcher.parsers:
                        del handler.parsers[index]
                else:
                    del handler.parsers[index]
            self._handler_registrations.clear()
        except AttributeError:  # never registered
            pass
        try:
            del self.__dict__["handler_ns"]  # type: ignore
        except KeyError:
            pass

    def _namespace_registered(
        self, handler_registration: tuple["NamespaceHandler", mn.IndexValue], /
    ):
        """This is called by the NamespaceHandler when registering this parser to the handler.
        This is useful to setup the link back to the NamespaceHandler for issuing requests.
        """
        try:
            self._handler_registrations.append(handler_registration)
        except AttributeError:
            self._handler_registrations = [handler_registration]  # type: ignore[assignment]

    @cached_property
    def handler_ns(self):
        return self.parent.ns_handlers[self.ns]

    @final
    async def async_request_payload(self, payload: "mt.JsonDict", /):
        return await self.parent.async_request(
            *self.ns.request_set(self.index | payload)
        )

    @final
    async def async_request_parse(self, payload: "mt.JsonDict", /):
        response = await self.parent.async_request(
            *self.ns.request_set(self.index | payload)
        )
        self(payload)
        return response

    @final
    async def async_request_parse_ex(self, payload: "mt.JsonDict", /):
        response = await self.parent.async_request(
            *self.ns.request_set(self.index | payload)
        )
        self(merge_dicts(dict(self.ns_value), payload))  # type: ignore (ns_value should be a dict..)
        return response

    def __call__(self, payload: "mt.JsonMapping", /):
        """Default payload message parser. This is invoked by the NamespaceHandler
        routing mechanics when the parser is registered as a sink and no specific
        _parse_{NamespaceHandler.id.slug_end} is available.
        As a convention this is also the 'official' parser method for self.ns related
        payloads and thus invoked as a callback when succesfully sending SET requests.
        """
        self.ns_value = payload
        self.log(
            self.WARNING,
            "Parsing undefined for payload:(%s)",
            _payload=payload,
            timeout=14400,
        )

    @classmethod
    def namespace_init(
        cls,
        ns: mn.Namespace,
        device: "Device",
        /,
        **kwargs: "Unpack[NamespaceHandler.Args]",
    ):
        """Helper to register a specialized entity class to the proper namespace handler providing the class itself
        as the 'parser_class'."""
        kwargs["parser_class"] = cls
        if "channels" not in kwargs:
            try:
                kwargs["channels"] = cls.HANDLER_CHANNELS
            except AttributeError:
                pass
        return NamespaceHandler(ns, device, **kwargs)


class ValueParser(NamespaceParser):
    """A specialization of NamespaceParser providing a simple interface to manage
    a single item value in the namespace payload."""

    class KeyValue:
        """Descriptor class to define how to extract the value from the payload and how to format it for requests.
        In general, most of the data points are stored in the first level key of a dictionary payload, but in
        some cases they are stored in nested dictionaries. This descriptor allows to abstract this logic and provide
        a consistent interface for both cases."""

        class Cache(dict[tuple[str, ...], "ValueParser.KeyValue"]):

            def __missing__(self, key: tuple[str, ...]):
                if len(key) == 1:
                    return ValueParser.SimpleKeyValue(*key)
                key_value = object.__new__(ValueParser.KeyValue)
                key_value.key = key
                self[key] = key_value
                return key_value

        if TYPE_CHECKING:
            CACHE: Final[Cache]
            key: tuple[str, ...]

        CACHE = Cache()

        __slots__ = ("key",)

        def __new__(cls, *key: str):
            return cls.CACHE[key]

        def __str__(self):
            return "_".join(self.key)

        def __repr__(self):
            return repr(self.key)

        def parse(self, payload: "mt.JsonMapping") -> "mt.JsonType":
            """Extracts the value from the payload using the key(s) defined in this descriptor."""
            for key in self.key:
                payload = payload[key]
            # This generator expression would be equivalent but less efficient
            # in a scenario where we have few keys nesting.
            # tuple((payload := payload[key] for key in self.keys))
            return payload

        def payload(self, value: "mt.JsonType") -> "mt.JsonDict":
            """Returns a dict with the key(s) defined in this descriptor and the value provided as argument."""
            for key in reversed(self.key):
                value = {key: value}
            return value  # type: ignore[return-value]

        def chain(self, key: str):
            """Helper to create a new KeyValue with the given key chained to the current one.
            This is useful to create nested key descriptors in a fluent way."""
            return self.CACHE[self.key + (key,)]

    class RootKeyValue(KeyValue):
        """Descriptor for the simple case where the value is the payload."""

        __slots__ = ("parse", "payload")

        def __new__(cls, /):
            # RootKeyValue is a singleton
            key = ()
            if key in cls.CACHE:
                return cls.CACHE[key]
            key_value = object.__new__(cls)
            key_value.key = key
            cls.CACHE[key] = key_value
            # install optimized parse and payload methods for simple keys
            key_value.parse = lambda payload: payload
            key_value.payload = lambda value: value  # type: ignore[return-value]
            return key_value

        def __str__(self):
            # We could maybe think of using "_" as root key str/slug
            return mc.KEY_

    RootKeyValue()

    class SimpleKeyValue(KeyValue):
        """Descriptor for the simple case where the value is stored in the first level key of the payload."""

        __slots__ = ("parse", "payload")

        def __new__(cls, *key: str):
            # In general we'll use KeyValue generic constructor which tries using the cache first.
            # This 'explicit' constructor is needed just to initialize the default _INIT_key_value for
            # ValueParser since the default KeyValue constructor will only work once we leave the
            # ValueParser class definition
            key_value = object.__new__(cls)
            key_value.key = key
            cls.CACHE[key] = key_value
            # install optimized parse and payload methods for simple keys
            _key = key[0]
            key_value.parse = lambda payload: payload[_key]
            key_value.payload = lambda value: {_key: value}
            return key_value

        def __str__(self):
            return self.key[0]

    if TYPE_CHECKING:

        _INIT_key_value: ClassVar[KeyValue]
        key_value: KeyValue

        class Args(NamespaceParser.Args):
            key_value: NotRequired[ValueParser.KeyValue]

        def __init__(self, id, parent: Device, /, **kwargs: Unpack[Args]): ...

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

    _INIT_ns_value = None
    _INIT_key_value = SimpleKeyValue(mc.KEY_VALUE)

    _AUTO_INIT = ("key_value",)

    def update_device_value(self, device_value: "mt.JsonType", /) -> bool | None:
        # Called when the device value is being updated, either by parsing a new payload or by issuing a request.
        # This is intended as a placeholder to be overridden by derived classes to implement custom logic on device value update,
        # such as updating the entity state or triggering side effects. By default, it just updates the internal
        # ns_value and returns True if the value has changed, False otherwise.
        if self.ns_value != device_value:
            self.ns_value = device_value
            return True

    async def async_request_value(self, device_value: "mt.JsonType", /) -> None:
        """Issues a command SET to update the device and also updates
        the entity state if the command was acknowledged by the device.
        Raises exception on connection/protocol errors."""
        await self.parent.async_request(
            *self.ns.request_set(self.index | self.key_value.payload(device_value))
        )
        self.update_device_value(device_value)

    @override  # NamespaceParser
    def __call__(self, payload: "mt.JsonMapping", /):
        self.update_device_value(self.key_value.parse(payload))


class BooleanParser(ValueParser):
    """A specialization of ValueParser to manage boolean values with custom on/off values in the device.
    By default it assumes that the device uses 1 for 'on' and 0 for 'off', but this can be customized by setting the
    'value_on' and 'value_off' attributes."""

    if TYPE_CHECKING:
        _INIT_value_on: ClassVar[int]
        value_on: int
        """The actual device value representing the 'on' state."""
        _INIT_value_off: ClassVar[int]
        value_off: int
        """The actual device value representing the 'off' state."""
        is_on: bool | None

        class Args(ValueParser.Args):
            value_on: NotRequired[int]
            value_off: NotRequired[int]
            is_on: NotRequired[bool]

    _INIT_key_value = ValueParser.KeyValue(mc.KEY_ONOFF)
    _INIT_value_on = 1
    _INIT_value_off = 0

    _AUTO_INIT = ("value_on", "value_off", "is_on")

    @override
    def update_device_value(self, device_value, /) -> bool | None:
        if self.ns_value != device_value:
            self.ns_value = device_value
            match device_value:
                case self.value_on:
                    self.is_on = True
                case self.value_off:
                    self.is_on = False
                case _:
                    self.is_on = None
            return True

    # interface compatibility with HA toggle entities, allowing to use this class as a
    # mixin with other NamespaceParser specializations
    async def async_turn_on(self, **kwargs):
        await self.async_request_value(self.value_on)

    async def async_turn_off(self, **kwargs):
        await self.async_request_value(self.value_off)


class MappingParser(ValueParser):
    """An hybrid parser specialization acting as a 'dispatcher parser' for multiple
    sub-parsers based on the presence of keys in the payload. Every key is mapped to a target parser
    and the payload is dispatched to the first parser whose key is present in the payload.
    This is a more sophisticated implementation of the Dispatcher pattern implemented in NamespaceParser.Dispatcher.
    """

    if TYPE_CHECKING:
        parsers: Final[dict[str, ValueParser]]  # type: ignore[assignment]

        _INIT_excluded: ClassVar[frozenset[str]]
        excluded: set[str] | frozenset[str]
        """List of well-known keys which are to be excluded from mapping since they're generally
        'structural' keys and/or not carrying meaningful data. Excluded keys might also be defined
        in the 'init: ParserDefsEx' argument as None-valued keys. This allows a different path for
        customization since we generally want to leverage the default '_INIT_excluded' without having
        to copy/inherit that when a local customization is needed.
        At init time the attribute will receive the frozenset as in kwargs typing but it will be eventually
        mutated to an owned set should we need to enlarge it while setting up parser_defs."""

        type ParserType = type[ValueParser]
        type ParserTypeEx = type[ValueParser] | None
        type ParserDefs = Mapping[str, ParserType]
        type ParserDefsEx = Mapping[str, ParserTypeEx]
        _INIT_parser_defs: ClassVar[ParserDefsEx]
        _INIT_optional_parser_defs: ClassVar[ParserDefs]
        optional_parser_defs: Final[ParserDefs]
        """Mapping between payload keys and a specialized ValueParser class to be used to parse the
        value associated with that key. This is used to automatically create the proper ValueParser
        when the key is found in the payload.
        The actual parser_defs syntax, allows to define nested levels of parsing by simply nesting
        the parser definitions in a MappingParser.DEF.
        To explicitly disable/ignore parsing for a key, set the value to None.
        Parsers definitions can be split in 2 groups: those in 'parser_defs' will
        be built at MappingParser initialization time while those in
        'optional_parser_defs' will only be built on-demand when an actual key is parsed."""

        _INIT_fallback_parser_def: ClassVar[ParserTypeEx]
        fallback_parser_def: ParserTypeEx
        """This is a fallback parser definition to be used when no specific parser_def is found
        for a key in the payload. This is useful for debugging/dumping purposes.
        Setting to None will disable the fallback and ignore any unknown (no parser_def) key parsing."""

        class Args(ValueParser.Args):
            parsers: NotRequired[dict[str, ValueParser]]
            """Pre-initialized parsers to be used by this handler.
            This is useful when we want to pre-create the parsers for this handler
            and not rely on the 'lazy' initialization done in payload parsing."""
            excluded: NotRequired[frozenset[str]]
            parser_defs: NotRequired[MappingParser.ParserDefsEx]
            optional_parser_defs: NotRequired[MappingParser.ParserDefs]
            fallback_parser_def: NotRequired[MappingParser.ParserTypeEx]

        @classmethod
        def DEF(cls, **kwargs: Unpack[Args]) -> type[Self]: ...

    _INIT_excluded = frozenset(
        {
            mc.KEY_ID,
            mc.KEY_SUBID,
            mc.KEY_CHANNEL,
            mc.KEY_LMTIME,
            mc.KEY_LMTIME_,
            mc.KEY_TIMESTAMP,
            mc.KEY_TIMESTAMPMS,
        }
    )
    _INIT_parser_defs = {}
    _INIT_optional_parser_defs = {}
    # By default we will automatically skip parsing undefined keys in payload
    # but we can install an explicit fallback parser this way:
    # ...
    # _INIT_fallback_parser_def = ValueParser
    # ...
    # or pass along 'fallback_parser_def' in constructor.
    _INIT_fallback_parser_def = None
    _INIT_key_value = ValueParser.KeyValue()

    _SLOTS = (
        "parsers",
        "excluded",
        "optional_parser_defs",
        "fallback_parser_def",
    )

    def __init__(self, *args, **kwargs: "Unpack[Args]"):
        self.parsers = kwargs.pop("parsers", {})
        excluded = kwargs.pop("excluded", self._INIT_excluded)
        parser_defs = kwargs.pop("parser_defs", self._INIT_parser_defs)
        self.optional_parser_defs = kwargs.pop(
            "optional_parser_defs", self._INIT_optional_parser_defs
        )
        self.fallback_parser_def = kwargs.pop(
            "fallback_parser_def", self._INIT_fallback_parser_def
        )
        super().__init__(*args, **kwargs)
        _needed_keys = set(self.optional_parser_defs.keys())
        _more_excluded_keys = set()
        for key, parser_def in parser_defs.items():
            if parser_def is None:
                _more_excluded_keys.add(key)
            else:
                self.parsers[key] = parser_def(
                    self.index.value,
                    self.parent,
                    ns=self.ns,
                    index=self.index,
                    key_value=self.key_value.chain(key),
                )
                _needed_keys.add(key)
        # This might still need review. The idea is to try hard to keep using the provided 'excluded'
        # without duplicating memory since 99% of the times that's enough. For the rare cases where we might need
        # dynamic overrides of excluded due to None-values in 'parser_defs' or keys in parser_defs that need to
        # be parsed (despite their appearing in default 'excluded') we'll setup our private copy.
        if _more_excluded_keys or not _needed_keys.isdisjoint(excluded):
            excluded = {*excluded, *_more_excluded_keys}
            excluded -= _needed_keys
        self.excluded = excluded

    def shutdown(self):
        self.parsers.clear()
        super().shutdown()

    @override
    def __call__(self, payload: "mt.JsonMapping", /):
        self.ns_value = payload
        for key, value in payload.items():
            if key in self.excluded:
                continue
            try:
                self.parsers[key].update_device_value(value)
            except Exception as e:
                if key not in self.parsers:  # likely a KeyError
                    try:
                        parser_def = self.optional_parser_defs[key]
                    except KeyError:
                        # No def provided: setup a fallback default parsing engine
                        if self.fallback_parser_def is None:
                            if type(self.excluded) is not set:
                                self.excluded = {*self.excluded}
                            self.excluded.add(key)
                            continue
                        if type(value) is dict:
                            parser_def = MappingParser
                        # FIXME: setup list parsing
                        # elif type(value) is list:
                        #    parser_def = self.fallback_parser_def
                        else:
                            parser_def = self.fallback_parser_def

                    self.parsers[key] = parser = parser_def(
                        self.index.value,
                        self.parent,
                        ns=self.ns,
                        index=self.index,
                        key_value=self.key_value.chain(key),
                    )
                    # There are some ValueParser implementations that still don't process
                    # ns_value in construction (MappingParser or EventEntity for instance)
                    # so we need to explicitly forward payload value after construction.
                    parser.update_device_value(value)
                else:
                    self.log_exception(
                        self.WARNING,
                        e,
                        "parsing key '%s': value=%s",
                        key,
                        _any=value,
                        timeout=14400,
                    )

    # for interface compatibility with ValueParser and to be used as callback for parser_defs
    update_device_value = __call__  # type: ignore


class ParserHandler(NamespaceParser, NamespaceHandler):
    """
    A specialized NamespaceHandler which is also a NamespaceParser.
    This is intended to be used where the namespace is not indexed so that handling
    the payload is just a matter of parsing the (root) payload keys as simple data-points.
    As an even further simplification, there are some namespaces (Appliance.System.Runtime or DND)
    carrying just one data-point so that the whole handling/parsing is just a matter of processing a single key value.
    In case of multiple keys, we can mixin a MappingParser (see MappingParserHandler)
    so that multiple keys could be automatically parsed.
    TODO: remove this design concept (handler+parser) since it is rather ugly
    """

    if TYPE_CHECKING:
        id: Final[mn.Namespace]  # type: ignore[override]

        type InitArgs = tuple[mn.Namespace, Device]

        class Args(NamespaceParser.Args, NamespaceHandler.Args):
            pass

        def __init__(self, *args: *InitArgs, **kwargs: Unpack[Args]): ...

    @classmethod
    @override
    def namespace_init(
        cls,
        ns: mn.Namespace,
        device: "Device",
        /,
        **kwargs: "Unpack[NamespaceHandler.Args]",
    ):
        """The factory method will create the Handler/Parser combo as a single mixed-in object."""
        return cls(ns, device, **kwargs, ns=ns)

    @override
    def _handle(self, message: "MerossMessage", /):
        self(message.payload[self.id.key])

    @override
    def parse_digest(self, digest: "mt.JsonMapping", /):
        self(digest)


class MappingParserHandler(MappingParser, ParserHandler):
    """A more specialized ParserHandler which is also a MappingParser. This is intended to be used where
    the namespace is not indexed but carries multiple data-points which can be easily parsed through a MappingParser.
    TODO: remove this design concept (handler+parser) since it is rather ugly
    """

    if TYPE_CHECKING:

        type InitArgs = ParserHandler.InitArgs

        class Args(MappingParser.Args, ParserHandler.Args):
            pass

        def __init__(self, *args: *InitArgs, **kwargs: Unpack[Args]): ...
