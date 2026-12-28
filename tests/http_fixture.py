"""优先真实回环 HTTP。发布验证可设 WAREHOUSE_REQUIRE_TCP=1 禁止降级。"""
import atexit
import io
import os
import sys
import warnings
from http.client import HTTPConnection


_connections = {"tcp": 0, "fallback": 0}


@atexit.register
def _report_connections():
    if any(_connections.values()):
        print(f"HTTP fixture: TCP={_connections['tcp']}, fallback={_connections['fallback']}", file=sys.stderr)


class _Stream:
    def __init__(self, data=b""):
        self.input = io.BytesIO(data)
        self.output = io.BytesIO()

    def sendall(self, data):
        self.output.write(data)

    def makefile(self, mode, *args):
        if mode != "rb":
            raise ValueError(mode)
        return self.input

    def close(self):
        self.output.close()


class _LocalRequest(_Stream):
    def __init__(self, server):
        super().__init__()
        self.server = server

    def makefile(self, mode, *args):
        # HTTPConnection 已序列化请求，标准库 HTTPResponse 将解析处理器写出的响应。
        handler_stream = _Stream(self.output.getvalue())
        self.server.finish_request(handler_stream, self.server.server_address)
        return io.BytesIO(handler_stream.output.getvalue())


def http_connection(server):
    client = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        client.connect()
    except PermissionError as exc:
        if getattr(exc, "winerror", None) != 10013 or os.environ.get("WAREHOUSE_REQUIRE_TCP") == "1":
            raise
        warnings.warn("WinError 10013，使用进程内 HTTP 字节流，未验证 TCP 连接", RuntimeWarning)
        client.sock = _LocalRequest(server)
        _connections["fallback"] += 1
    else:
        _connections["tcp"] += 1
    return client
