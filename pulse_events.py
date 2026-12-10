"""A persistent, advisory Pulse subscription for the user audio daemons.

The subscription only invalidates cached snapshots. An unavailable connection
or malformed stream means the caller should use its normal full poll; the
caller also keeps a bounded authoritative refresh for missed/startup events.
No event is used as authority for writing mixer state.
"""
import os
import re
import subprocess
import time

_EVENT = re.compile(rb"Event '(new|change|remove)' on ([a-z-]+)(?: #\d+)?$")


class PulseEvents:
    def __init__(self):
        self.child = None
        self.buffer = b''
        self.retry_at = 0.

    def close(self):
        child, self.child = self.child, None
        self.buffer = b''
        if child is None:
            return
        try:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=.5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=.5)
            else:
                child.wait(timeout=.5)
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            if child.stdout is not None:
                child.stdout.close()

    def _lost(self, now):
        self.close()
        self.retry_at = now + 1.
        return None

    def poll(self, now=None):
        """Return event pairs, empty set while idle, or None to request full polling."""
        if now is None:
            now = time.monotonic()
        if self.child is None:
            if now < self.retry_at:
                return None
            try:
                self.child = subprocess.Popen(
                    ['pactl', 'subscribe'], stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=dict(os.environ, LC_ALL='C'), bufsize=0)
                os.set_blocking(self.child.stdout.fileno(), False)
            except OSError:
                return self._lost(now)
            # Registration may still be in progress. Always make the caller
            # obtain a fresh snapshot when starting/restarting the watcher.
            return None
        try:
            if self.child.poll() is not None:
                return self._lost(now)
            # Nonblocking and bounded even during a storm of ignored client
            # events or while a slow machine is catching up.
            for _ in range(16):
                try:
                    data = os.read(self.child.stdout.fileno(), 4096)
                except BlockingIOError:
                    break
                if not data:
                    return self._lost(now)
                self.buffer += data
                if len(self.buffer) > 65536:
                    self.buffer = b''
                    return None
            else:
                self.buffer = b''
                return None
        except OSError:
            return self._lost(now)
        if b'\n' not in self.buffer:
            return set()
        lines = self.buffer.split(b'\n')
        self.buffer = lines.pop()
        result = set()
        for line in lines:
            line = line.strip()
            if not line:
                continue
            match = _EVENT.fullmatch(line)
            if not match:
                return None
            result.add(tuple(part.decode('ascii') for part in match.groups()))
        return result
