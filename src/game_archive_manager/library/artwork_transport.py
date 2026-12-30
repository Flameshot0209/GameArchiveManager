"""Account-free artwork transport with conservative pacing and origin cooldowns."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlsplit


class ArtworkDeferred(RuntimeError):
    """A temporary external condition; keep the durable job pending."""
    def __init__(self, seconds):
        self.seconds = max(15, seconds)
        super().__init__("Artwork provider temporarily unavailable; retry deferred")


class ArtworkTransport:
    def __init__(self, transport, *, clock=monotonic, wait=sleep):
        self.transport = transport
        self.clock = clock
        self.wait = wait
        self._lock = Lock()
        self._next = 0
        self._cooldowns = {}
        self._denied = set()

    def fetch(self, url, *, max_bytes):
        if not any(rule.permits(url) for rule in self.transport.rules):
            raise ValueError("Artwork URL is not covered by an explicit automated access rule")
        host = urlsplit(url).netloc
        with self._lock:
            if host in self._denied:
                raise ValueError('Artwork origin denied automated access for this session')
            now = self.clock()
            cooldown = self._cooldowns.get(host, 0)
            if cooldown > now:
                raise ArtworkDeferred(cooldown-now)
            if self._next > now:
                self.wait(self._next-now)
            self._next = self.clock() + 1
            try:
                return self.transport.fetch(url, max_bytes=max_bytes)
            except HTTPError as exc:
                if exc.code == 403 and not (exc.headers and exc.headers.get("Retry-After")):
                    self._denied.add(host)
                    exc.close()
                    raise ValueError("Artwork origin denied automated access") from None
                if exc.code not in (403, 429, 500, 502, 503, 504):
                    exc.close()
                    raise
                delay = 300 if exc.code in (403, 429) else 60
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if retry_after:
                    try:
                        delay = max(delay, int(retry_after))
                    except (ValueError, OverflowError):
                        try:
                            delay = max(delay, (parsedate_to_datetime(retry_after)
                                                  - datetime.now(timezone.utc)).total_seconds())
                        except (TypeError, ValueError, OverflowError):
                            pass
                self._cooldowns[host] = self.clock() + delay
                exc.close()
                raise ArtworkDeferred(delay) from None
            except OSError:
                self._cooldowns[host] = self.clock() + 60
                raise ArtworkDeferred(60) from None
