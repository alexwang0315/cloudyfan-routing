"""Each client's limits (#105, ADR 0039 decision 2, rule 15): how many messages a minute, how large one
message may be, and how much file spool it may hold at once.

One client must not be able to fill the platform's shared spool or flood it with messages. Limits are
per sender, whoever submits for it (the client itself or the base acting for it). The operator can raise
or lower them for one client (`admin quota`) or disable the client altogether. Receipts are the
platform's own bookkeeping and do not count.
"""
import threading
import time
from collections import deque
from dataclasses import dataclass

DEFAULT_PER_MINUTE = 60
DEFAULT_MAX_MESSAGE_BYTES = 1024 * 1024
DEFAULT_SPOOL_BYTES = 512 * 1024 * 1024
WINDOW = 60.0


@dataclass(frozen=True)
class Quota:
    per_minute: int = DEFAULT_PER_MINUTE
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES
    spool_bytes: int = DEFAULT_SPOOL_BYTES

    def to_json(self):
        return {'per_minute': self.per_minute, 'max_message_bytes': self.max_message_bytes,
                'spool_bytes': self.spool_bytes}


DEFAULT_QUOTA = Quota()


class QuotaExceeded(Exception):
    """A request over one of the sender's limits. `status` is the HTTP status, `code` the reason."""

    def __init__(self, status, code, explanation):
        super().__init__(explanation)
        self.status, self.code = status, code


class RateLimiter:
    """How many submissions each sender made in the last minute. Kept in memory: a restart forgets it."""

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._recent = {}
        self._pruned = float('-inf')

    def take(self, sender, per_minute):
        """Count one submission by `sender`, or raise QuotaExceeded if it already made `per_minute`."""
        now = self._clock()
        with self._lock:
            if len(self._recent) > 10000 and now - self._pruned >= WINDOW:   # e.g. many addresses
                self._pruned = now
                for key in [key for key, times in self._recent.items() if not times or times[-1] <= now - WINDOW]:
                    del self._recent[key]
            recent = self._recent.setdefault(sender, deque())
            while recent and recent[0] <= now - WINDOW:
                recent.popleft()
            if len(recent) >= per_minute:
                wait = recent[0] + WINDOW - now
                raise QuotaExceeded(429, 'rate_limited', f'{sender} 這一分鐘已經送了 {per_minute} 則，'
                                                         f'約 {wait:.0f} 秒後再送')
            recent.append(now)


def check_message_size(sender, size, quota):
    if size > quota.max_message_bytes:
        raise QuotaExceeded(413, 'too_large', f'{sender} 的單則上限是 {quota.max_message_bytes} 位元組，'
                                              f'這則有 {size} 位元組；大檔請用檔案傳輸')


def check_spool(sender, in_use, size, quota):
    if in_use + size > quota.spool_bytes:
        raise QuotaExceeded(413, 'over_quota', f'{sender} 的暫存空間上限是 {quota.spool_bytes} 位元組，'
                                               f'已用 {in_use}，這個檔案還要 {size}')
