"""Facade over the protobuf classes shipped in the `ctrader-open-api` package.

The rest of the code never touches generated classes directly; it asks this facade to build requests by
short name (``build("NewOrder", symbolId=1, ...)`` -> ``ProtoOANewOrderReq``), to wrap/unwrap frames and to
translate enum names. That keeps the cTrader code testable with plain fakes and the import lazy (the package
is an optional extra: ``pip install -e ".[ctrader]"``).
"""

from __future__ import annotations

from typing import Any

from brokers.base import BrokerError


def short_name(cls_name: str) -> str:
    for prefix in ("ProtoOA", "Proto"):
        if cls_name.startswith(prefix):
            return cls_name[len(prefix):]
    return cls_name


class ProtoMessages:
    def __init__(self) -> None:
        import os

        # Spotware's generated message code is old; newer protobuf needs its pure-Python mode to read it.
        os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")
        try:
            from ctrader_open_api.messages import OpenApiCommonMessages_pb2 as common
            from ctrader_open_api.messages import OpenApiMessages_pb2 as api
            from ctrader_open_api.messages import OpenApiModelMessages_pb2 as model
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise BrokerError('the cTrader library is missing: install it (see README, "cTrader setup", step 3)') from exc
        self._common, self._api, self._model = common, api, model
        self._registry: dict[int, type] = {}
        for module in (common, api):
            for obj in vars(module).values():
                descriptor = getattr(obj, "DESCRIPTOR", None)
                fields = getattr(descriptor, "fields_by_name", None)
                field = fields.get("payloadType") if fields else None
                if field is not None and field.has_default_value:
                    self._registry[int(field.default_value)] = obj

    # -- building / (de)serialising
    def build(self, name: str, **fields: Any) -> Any:
        if name == "Heartbeat":
            return self._common.ProtoHeartbeatEvent(**fields)
        return getattr(self._api, f"ProtoOA{name}Req")(**fields)

    def wrap(self, msg: Any, client_msg_id: str | None) -> bytes:
        pm = self._common.ProtoMessage(payloadType=msg.payloadType, payload=msg.SerializeToString())
        if client_msg_id:
            pm.clientMsgId = client_msg_id
        return pm.SerializeToString()

    def unwrap(self, data: bytes) -> tuple[str, Any, str | None]:
        pm = self._common.ProtoMessage()
        pm.ParseFromString(data)
        cls = self._registry.get(pm.payloadType)
        client_id = pm.clientMsgId or None
        if cls is None:
            return "Unknown", None, client_id
        msg = cls()
        msg.ParseFromString(pm.payload)
        return short_name(cls.__name__), msg, client_id

    # -- enums
    def enum(self, enum_name: str, value: str) -> int:
        return getattr(self._model, f"ProtoOA{enum_name}").Value(value)

    def enum_name(self, enum_name: str, number: int) -> str:
        try:
            return getattr(self._model, f"ProtoOA{enum_name}").Name(number)
        except ValueError:
            return str(number)

    def has(self, msg: Any, field: str) -> bool:
        try:
            return bool(msg.HasField(field))
        except (AttributeError, ValueError):
            return getattr(msg, field, None) is not None
