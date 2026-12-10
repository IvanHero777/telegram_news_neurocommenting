"""Keep this panel on the configured SOCKS5 endpoint and stop on transport failure."""
from contextlib import contextmanager
import logging
import threading
from urllib.parse import urlsplit


log = logging.getLogger(__name__)


PROXY_HOST = "136.162.193.26"
PROXY_PORT = 50101
STOP_MESSAGE = "Связь с прокси потеряна. Отправки остановлены. Проверь соединение в настройках."


class ProxyBlocked(ValueError):
    pass


def normalize_proxy(value):
    parsed = urlsplit(value)
    if (parsed.scheme not in ("socks5", "socks5h") or parsed.hostname != PROXY_HOST
            or parsed.port != PROXY_PORT or not parsed.username or not parsed.password):
        raise ProxyBlocked("Нужен сохранённый SOCKS5-прокси на 136.162.193.26:50101.")
    return "socks5h://" + parsed.netloc


class ProxyGate:
    def __init__(self, value, on_fault):
        self.value = value
        self.on_fault = on_fault
        self.ready = threading.Event()
        self.fault = ""
        self._lock = threading.Lock()
        self._probe_lock = threading.Lock()
        self._active = {}

    @property
    def url(self):
        return normalize_proxy(self.value)

    def require(self):
        if not self.ready.is_set():
            raise ProxyBlocked(self.fault or "Идёт проверка SOCKS5-прокси.")

    @contextmanager
    def track(self, start, cancel):
        key = object()
        with self._lock:
            self.require()
            resource = start()
            self._active[key] = (cancel, resource)
        try:
            yield resource
        finally:
            with self._lock:
                self._active.pop(key, None)

    def trip(self, detail=STOP_MESSAGE, *, source="unspecified"):
        with self._lock:
            if not self.ready.is_set() and self.fault:
                return
            self.fault = detail
            self.ready.clear()
            active = list(self._active.values())
            self._active.clear()
        for cancel, resource in active:
            try:
                cancel(resource)
            except (OSError, RuntimeError):
                pass
        log.warning("SOCKS5 gate closed: %s", source)
        self.on_fault(detail)

    def probe(self):
        from python_socks import ProxyError
        from python_socks.sync import Proxy

        proxy = Proxy.from_url(self.url.replace("socks5h://", "socks5://", 1), rdns=True)
        try:
            with proxy.connect(dest_host="api.telegram.org", dest_port=443, timeout=3) as sock:
                return sock.getpeername()[:2] == (PROXY_HOST, PROXY_PORT)
        except ProxyError as error:
            raise OSError("SOCKS5 probe failed") from error

    def check(self, recover=False, *, probe_closed=False):
        with self._probe_lock:
            if not recover and not probe_closed and not self.ready.is_set():
                return
            try:
                if not self.probe():
                    raise OSError("unexpected proxy peer")
            except ProxyBlocked as error:
                self.trip(str(error), source="invalid proxy configuration")
                raise
            except (OSError, RuntimeError, ValueError, ImportError) as error:
                cause = error.__cause__ or error
                errno = getattr(cause, "errno", None)
                reason = f"{type(cause).__name__}, errno={errno}"
                self.trip(source=f"{'manual' if recover else 'periodic'} SOCKS5 probe ({reason})")
                raise ProxyBlocked(self.fault) from None
            if recover:
                with self._lock:
                    had_fault = bool(self.fault)
                    self.fault = ""
                    self.ready.set()
                if had_fault:
                    log.warning("SOCKS5 connection rechecked on configured endpoint")

    def monitor(self, stop, reconnect=None):
        healthy = 0
        while not stop.wait(15 if self.fault and not self.ready.is_set() else 3):
            if self.ready.is_set():
                healthy = 0
                try:
                    self.check()
                except ProxyBlocked:
                    pass
            elif self.fault and reconnect is not None:
                try:
                    self.check(probe_closed=True)
                except ProxyBlocked:
                    healthy = 0
                    continue
                healthy += 1
                if healthy >= 2 and not stop.is_set():
                    # Reconnection takes its own final probe before opening the gate.
                    reconnect()
                    healthy = 0
