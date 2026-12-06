"""Cabinet-to-cabinet transports.

The business logic only depends on the tiny :meth:`Transport.call` shape:

``call(target_cabinet, method, path, payload, headers) -> (status, payload)``

* :class:`HttpTransport` is the production wiring: each cabinet is an
  independent HTTP service and calls the other over the network with a shared
  secret header.
* :class:`InProcessTransport` routes calls straight into peer
  :class:`~rackflow.node.CabinetNode` instances — used by fast tests and the
  demo's deterministic race act.
* :class:`FaultyTransport` wraps any transport with a scripted fault policy so
  tests can simulate dropped calls, partitions, short circuits and record all
  messages (late / duplicate / out-of-order delivery is then orchestrated by
  the test itself).
"""

from __future__ import annotations

import http.client
import json
import logging
from dataclasses import dataclass, field
from typing import Callable

from .errors import TransportUnavailable

LOG = logging.getLogger("rackflow.transport")

DEFAULT_TIMEOUT = 10.0


@dataclass
class CallRecord:
    target: str
    method: str
    path: str
    payload: dict
    headers: dict = field(default_factory=dict)
    attempt: int = 1


class HttpTransport:
    """Real JSON HTTP client calling peer cabinet services."""

    def __init__(self, base_urls: dict[str, str], secret: str,
                 timeout: float = DEFAULT_TIMEOUT):
        self.base_urls = {k: v.rstrip("/") for k, v in base_urls.items()}
        self.secret = secret
        self.timeout = timeout

    def call(self, target: str, method: str, path: str, payload: dict,
             headers: dict | None = None) -> tuple[int, dict]:
        base = self.base_urls.get(target)
        if not base:
            raise TransportUnavailable(f"没有配置柜 {target} 的服务地址")
        if not path.startswith("/"):
            path = "/" + path
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = base + path
        # http.client wants host/port; parse the base URL simply.
        from urllib.parse import urlparse

        parsed = urlparse(base)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        conn = http.client.HTTPConnection(host, port, timeout=self.timeout)
        req_headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "X-Rackflow-Secret": self.secret,
        }
        if headers:
            req_headers.update(headers)
        try:
            conn.request(method, path, body=body, headers=req_headers)
            response = conn.getresponse()
            raw = response.read()
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                data = {"error": {"code": "bad_peer_response",
                                  "message": raw[:200].decode("utf-8", "replace")}}
            return response.status, data if isinstance(data, dict) else {}
        except (OSError, http.client.HTTPException) as exc:
            raise TransportUnavailable(f"调用柜 {target} ({url}) 失败: {exc}") from exc
        finally:
            conn.close()


class InProcessTransport:
    """Route calls directly to in-process cabinet nodes."""

    def __init__(self, nodes: dict):
        # nodes: {"A": CabinetNode, "B": CabinetNode}
        self.nodes = nodes

    def call(self, target: str, method: str, path: str, payload: dict,
             headers: dict | None = None) -> tuple[int, dict]:
        node = self.nodes.get(target)
        if node is None:
            raise TransportUnavailable(f"没有注册柜 {target} 的节点")
        return node.internal_dispatch(path, payload, headers or {})


# A fault policy inspects a call and either:
#   * returns None            -> deliver through the inner transport;
#   * returns (status, body)  -> short-circuit with that response;
#   * raises an Exception     -> simulate a transport failure (retryable).
FaultPolicy = Callable[[CallRecord], "tuple[int, dict] | None"]


class FaultyTransport:
    """Wraps a transport and applies a configurable fault policy."""

    def __init__(self, inner, policy: FaultPolicy | None = None):
        self.inner = inner
        self.policy = policy
        self.calls: list[CallRecord] = []
        self.delivered: list[CallRecord] = []

    def set_policy(self, policy: FaultPolicy | None) -> None:
        self.policy = policy

    def call(self, target: str, method: str, path: str, payload: dict,
             headers: dict | None = None) -> tuple[int, dict]:
        record = CallRecord(target=target, method=method, path=path,
                            payload=payload, headers=dict(headers or {}))
        self.calls.append(record)
        if self.policy is not None:
            decision = self.policy(record)
            if isinstance(decision, Exception):
                raise decision
            if decision is not None:
                return decision
        self.delivered.append(record)
        return self.inner.call(target, method, path, payload, headers)


def drop_policy(*, paths: set[str] | None = None, targets: set[str] | None = None,
                message: str = "模拟柜间断线") -> FaultPolicy:
    """Policy that drops matching calls (raises a retryable transport error)."""

    def policy(call: CallRecord):
        if paths is not None and call.path not in paths:
            return None
        if targets is not None and call.target not in targets:
            return None
        raise TransportUnavailable(message)

    return policy


def fail_status_policy(status: int = 503, code: str = "peer_unavailable") -> FaultPolicy:
    def policy(call: CallRecord):
        return status, {"error": {"code": code, "message": "模拟对柜服务错误"}}
    return policy
