"""Private duplex pipe per aging worker. The parent alone opens AZ serial ports."""
from contextlib import contextmanager
import threading


class WorkerAzBus:
    def __init__(self, pipe):
        self.pipe = pipe
        self.lock = threading.Lock()

    def _call(self, action, *args):
        self.pipe.send((action, args))
        if not self.pipe.poll(6):
            # Never pair a late reply with another request or replay a timed-out write.
            self.pipe.close()
            raise TimeoutError("格平总线服务超时，输出状态未知")
        ok, result = self.pipe.recv()
        if not ok:
            raise RuntimeError(result)
        return result

    def open(self, *args):
        with self.lock:
            self._call("open", *args)
        return self

    def close(self):
        with self.lock:
            self._call("close")

    @contextmanager
    def transaction(self, address):
        with self.lock:
            self._call("begin", address)
            try:
                yield self._exchange
            finally:
                self._call("end")

    def _exchange(self, *args):
        return self._call("exchange", *args)


def serve_az_bus(pipe, pool):
    """Release the bus on worker loss, including during an unfinished operation."""
    session = transaction = exchange = None
    try:
        while True:
            if transaction and not pipe.poll(5):
                # Never retain a serial lock indefinitely for an unresponsive child.
                return
            action, args = pipe.recv()
            result = None
            try:
                if action == "open" and session is None:
                    session = pool.open(*args)
                elif action == "begin" and session and not transaction:
                    context = session.transaction(*args)
                    exchange = context.__enter__()
                    transaction = context
                elif action == "exchange" and transaction:
                    result = exchange(*args)
                elif action == "end" and transaction:
                    transaction.__exit__(None, None, None)
                    transaction = exchange = None
                elif action == "close" and session and not transaction:
                    session.close()
                    session = None
                else:
                    raise RuntimeError("格平串口会话状态无效")
            except Exception as exc:
                pipe.send((False, str(exc) or type(exc).__name__))
            else:
                pipe.send((True, result))
    except (EOFError, OSError):
        pass
    finally:
        if transaction:
            transaction.__exit__(None, None, None)
        try:
            if session:
                session.close()
        finally:
            pipe.close()
