"""Track physical drift on fixed ACP playback controls of USB volume-wheel devices.

The desktop volume remains the sole listening-volume authority. ALSA constants
are applied by ACP only when a route is activated; a device can subsequently
move its own control without updating the software volume. This module never
generates volume-key events or changes a PipeWire volume, microphone or mute
switch. The caller must serialize with route/mute operations and handle a
possible increase in physical gain before authorizing repair.
"""
from dataclasses import dataclass
import ctypes
from pathlib import Path
import re
import struct
import threading
import time

import native_mixer


@dataclass(frozen=True)
class MixerReading:
    """ALSA's current raw values and centi-dB map, along with the safe reserve."""
    reserved: int
    values: tuple[int, ...]
    db: tuple[int, ...]
    reserved_db: int
    # Exact hardware maximum, only present when ALSA's +1 rounding for 0dB
    # actually selects that raw step (and it has a valid dB mapping).
    unity_db: int | None = None

    def target_db(self, target, unity_policy):
        if unity_policy:
            if target == self.reserved + 1 and self.unity_db is not None:
                if self.unity_db > -9999999 and 0 <= self.unity_db-self.reserved_db <= 300:
                    return self.unity_db
        elif target == self.reserved:
            return self.reserved_db
        return None


@dataclass(frozen=True)
class MixerDrift:
    key: tuple[str, int]
    target: int
    values: tuple[int, ...]
    jump_db: float
    identity: tuple
    route: tuple


def _usb_parent(path: Path):
    # USB audio and HID are different interfaces, but siblings under one
    # actual usb_device. Vendor/product IDs alone cannot distinguish devices.
    for candidate in (path, *path.parents):
        try:
            if 'DEVTYPE=usb_device' in (candidate/'uevent').read_text().splitlines():
                return candidate
        except OSError:
            continue
    return None


def _volume_keys(path: Path) -> bool:
    try:
        words = path.read_text().split()
        # The kernel exposes unsigned-long hexadecimal bitmap words, most
        # significant first. KEY_VOLUMEDOWN/UP are 114/115, respectively.
        width = struct.calcsize('L') * 8
        values = [int(word, 16) for word in reversed(words)]
        return all(code//width < len(values) and
                   values[code//width] & (1 << (code % width))
                   for code in (114, 115))
    except (OSError, ValueError):
        return False


def _card_identity(sink, sysfs):
    props = sink.get('properties', {})
    if (not sink.get('name', '').startswith('alsa_output.') or
            props.get('device.bus') != 'usb' or
            not props.get('device.name', '').startswith('alsa_card.') or
            'HW_VOLUME_CTRL' in sink.get('flags', [])):
        return None
    card = str(props.get('alsa.card', props.get('api.alsa.pcm.card', '')))
    if not re.fullmatch(r'[0-9]+', card):
        return None
    # Reject contradictory card identifiers (some adapters expose both).
    if ('api.alsa.pcm.card' in props and
            str(props['api.alsa.pcm.card']) != card):
        return None
    try:
        path = (sysfs/'class'/'sound'/('card'+card)).resolve(strict=True)
        if not path.is_relative_to(sysfs):
            return None
        alsa_id = (path/'id').read_text().strip()
        if not alsa_id or (props.get('alsa.id') and str(props['alsa.id']) != alsa_id):
            return None
        parent = _usb_parent(path)
        if parent is None or not parent.is_relative_to(sysfs):
            return None
        stat, usb_stat = path.stat(), parent.stat()
        return (card, path, stat.st_dev, stat.st_ino, alsa_id, parent,
                usb_stat.st_dev, usb_stat.st_ino, props['device.name'])
    except OSError:
        return None


def _has_usb_volume_keys(identity, sysfs):
    parent = identity[5]
    for event in (sysfs/'class'/'input').glob('event*'):
        try:
            device = (event/'device').resolve(strict=True)
        except OSError:
            continue
        if device.is_relative_to(parent) and _usb_parent(device) == parent:
            if _volume_keys(device/'capabilities'/'key'):
                return True
    return False


def _mapping_tokens(profile, mapping):
    current = None
    tokens = None
    prefix = native_mixer._prefix(profile.parent.parent)
    for line in profile.read_text().splitlines():
        body = native_mixer._body(line)
        if body.startswith('[') and body.endswith(']'):
            current = body[1:-1].strip()
        elif current == 'Mapping '+mapping and re.match(r'paths-output\s*=', body):
            values = body.split('=', 1)[1].split()
            if not values or any(not v.startswith(prefix) or
                                 not re.fullmatch(r'[A-Za-z0-9_.+-]+', v)
                                 for v in values):
                return ()
            if tokens is not None and tokens != tuple(values):
                return ()
            tokens = tuple(values)
    return tokens or ()


def _numeric_controls(root: Path, paths_dir: Path):
    # Recurse only into the generated path directory. An inactive route,
    # conflicting directives, capture direction, or volume-limit must never
    # be treated as a fixed playback constant.
    volumes = {}
    captures = set()
    limits = {}
    visiting = set()

    def parse(path):
        path = path.resolve(strict=True)
        if not path.is_relative_to(paths_dir) or not path.is_file() or path in visiting:
            raise ValueError('Unsafe or cyclic ACP include')
        visiting.add(path)
        try:
            for _, body, key in native_mixer._element_lines(path.read_text().splitlines()):
                if body.startswith('.include '):
                    ref = Path(body[9:].strip())
                    if '..' in ref.parts:
                        raise ValueError('Invalid ACP reference')
                    parse(ref if ref.is_absolute() else path.parent/ref)
                elif key is not None:
                    if re.fullmatch(r'direction\s*=\s*capture', body):
                        captures.add(key)
                    elif re.match(r'volume\s*=', body):
                        volumes.setdefault(key, set()).add(body.split('=',1)[1].strip())
                    elif re.match(r'volume-limit\s*=', body):
                        value = body.split('=',1)[1].strip()
                        limits[key] = min(limits.get(key, 0xffffffff),
                                          int(value) if re.fullmatch(r'[0-9]+', value) else -1)
        finally:
            visiting.remove(path)

    parse(root)
    result = {}
    for key, values in volumes.items():
        if key in captures or len(values) != 1:
            continue
        value = next(iter(values))
        if re.fullmatch(r'[0-9]+', value):
            target = int(value)
            if target <= limits.get(key, 0xffffffff):
                result[key] = target
    return result


def _route_targets(sink, managed):
    try:
        profile = Path(managed['profile']).resolve(strict=True)
        if profile.parent.name != 'profile-sets' or not profile.is_file():
            return None
        folder = profile.parent.parent
        paths_dir = (folder/'paths').resolve(strict=True)
        if not paths_dir.is_relative_to(folder):
            return None
        mapping = sink['properties']['device.profile.name']
        if not isinstance(mapping, str) or not mapping:
            return None
        tokens = _mapping_tokens(profile, mapping)
        if not tokens:
            return None
        active = sink.get('active_port')
        if isinstance(active, dict):
            active = active.get('name')
        if active:
            if active not in tokens:
                return None
            selected = (active,)
        elif not sink.get('ports'):
            # Some USB devices have an implicit path and report no ports.
            # Only controls explicitly fixed to the same value in EVERY
            # path of this mapping can be inferred safely.
            selected = tokens
        else:
            return None
        group = [_numeric_controls(paths_dir/(token+'.conf'), paths_dir)
                 for token in selected]
        targets = dict(group[0])
        for other in group[1:]:
            targets = {key: value for key, value in targets.items()
                       if other.get(key) == value}
        if not targets:
            return None
        props = sink['properties']
        route = (sink['name'], sink.get('index'), props.get('object.serial'),
                 str(profile), mapping, selected, tuple(sorted(targets.items())),
                 managed.get('policy') == 'unity')
        return route, targets
    except (KeyError, TypeError, ValueError, OSError):
        return None


class _AlsaMixer:
    """One persistent mixer handle, refreshed without subprocesses per read."""
    def __init__(self, card):
        if not re.fullmatch(r'[0-9]+', card):
            raise OSError('Invalid ALSA card index')
        self.lib = ctypes.CDLL('libasound.so.2')
        lib = self.lib
        self.handle = ctypes.c_void_p()
        ptr, number, integer = ctypes.c_void_p, ctypes.c_long, ctypes.c_int
        number_ptr = ctypes.POINTER(number)
        signatures = {
            'snd_mixer_open': (integer, [ctypes.POINTER(ptr), integer]),
            'snd_mixer_attach': (integer, [ptr, ctypes.c_char_p]),
            'snd_mixer_selem_register': (integer, [ptr, ptr, ptr]),
            'snd_mixer_load': (integer, [ptr]),
            'snd_mixer_handle_events': (integer, [ptr]),
            'snd_mixer_close': (integer, [ptr]),
            'snd_mixer_first_elem': (ptr, [ptr]),
            'snd_mixer_elem_next': (ptr, [ptr]),
            'snd_mixer_selem_is_active': (integer, [ptr]),
            'snd_mixer_selem_get_name': (ctypes.c_char_p, [ptr]),
            'snd_mixer_selem_get_index': (ctypes.c_uint, [ptr]),
            'snd_mixer_selem_has_playback_volume': (integer, [ptr]),
            'snd_mixer_selem_has_common_volume': (integer, [ptr]),
            'snd_mixer_selem_has_capture_volume': (integer, [ptr]),
            'snd_mixer_selem_has_playback_channel': (integer, [ptr, integer]),
            'snd_mixer_selem_get_playback_volume_range': (integer, [ptr, number_ptr, number_ptr]),
            'snd_mixer_selem_ask_playback_dB_vol': (integer, [ptr, number, integer, number_ptr]),
            'snd_mixer_selem_ask_playback_vol_dB': (integer, [ptr, number, number_ptr]),
            'snd_mixer_selem_get_playback_volume': (integer, [ptr, integer, number_ptr]),
            'snd_mixer_selem_set_playback_volume_all': (integer, [ptr, number]),
        }
        for name, (result, args) in signatures.items():
            function = getattr(lib, name)
            function.restype, function.argtypes = result, args
        self._check(lib.snd_mixer_open(ctypes.byref(self.handle), 0), 'open mixer')
        try:
            self._check(lib.snd_mixer_attach(self.handle, ('hw:'+card).encode()), 'attach mixer')
            self._check(lib.snd_mixer_selem_register(self.handle, None, None), 'register mixer')
            self._check(lib.snd_mixer_load(self.handle), 'load mixer')
        except Exception:
            self.close()
            raise

    @staticmethod
    def _check(code, operation):
        if code < 0:
            raise OSError(-code, 'ALSA '+operation)

    def _reading(self, element):
        lib = self.lib
        num = ctypes.c_long
        if (lib.snd_mixer_selem_is_active(element) <= 0 or
                lib.snd_mixer_selem_has_playback_volume(element) <= 0 or
                lib.snd_mixer_selem_has_common_volume(element) != 0 or
                lib.snd_mixer_selem_has_capture_volume(element) != 0):
            return None
        low, high, unity = num(), num(), num()
        if (lib.snd_mixer_selem_get_playback_volume_range(element, ctypes.byref(low), ctypes.byref(high)) < 0 or
                not 0 <= low.value < high.value <= 0xffffffff or
                lib.snd_mixer_selem_ask_playback_dB_vol(element, 0, 1, ctypes.byref(unity)) < 0 or
                unity.value != high.value):
            return None
        reserved = high.value - 1
        unity_db, reserved_db = num(), num()
        if (lib.snd_mixer_selem_ask_playback_vol_dB(element, high.value, ctypes.byref(unity_db)) < 0 or
                lib.snd_mixer_selem_ask_playback_vol_dB(element, reserved, ctypes.byref(reserved_db)) < 0 or
                reserved_db.value <= -9999999 or
                not 0 <= unity_db.value-reserved_db.value <= 300):
            return None
        values, db = [], []
        # ALSA's SND_MIXER_SCHN_LAST is 31; use playback channels only.
        for channel in range(32):
            if lib.snd_mixer_selem_has_playback_channel(element, channel) <= 0:
                continue
            value, level = num(), num()
            if (lib.snd_mixer_selem_get_playback_volume(element, channel, ctypes.byref(value)) < 0 or
                    not low.value <= value.value <= high.value or
                    lib.snd_mixer_selem_ask_playback_vol_dB(element, value.value, ctypes.byref(level)) < 0 or
                    level.value <= -9999999):
                return None
            values.append(value.value)
            db.append(level.value)
        if not values:
            return None
        return MixerReading(reserved, tuple(values), tuple(db), reserved_db.value, unity_db.value)

    def _elements(self):
        if not self.handle:
            raise OSError('Mixer has been closed')
        lib = self.lib
        self._check(lib.snd_mixer_handle_events(self.handle), 'refresh mixer')
        result = {}
        element = lib.snd_mixer_first_elem(self.handle)
        while element:
            current = element
            element = lib.snd_mixer_elem_next(element)
            reading = self._reading(current)
            raw_name = lib.snd_mixer_selem_get_name(current)
            if reading is not None and raw_name:
                try:
                    name = raw_name.decode('utf-8')
                except UnicodeDecodeError:
                    continue
                result[(name, lib.snd_mixer_selem_get_index(current))] = (current, reading)
        return result

    def snapshot(self):
        return {key: reading for key, (_, reading) in self._elements().items()}

    def write_if(self, key, expected_values, target):
        # Re-enumerate elements after handling possible removal/value events;
        # never keep an old ALSA element pointer across an event refresh.
        pair = self._elements().get(key)
        if pair is None:
            return False
        element, reading = pair
        if (reading.values != expected_values or
                (reading.target_db(target, False) is None and
                 reading.target_db(target, True) is None)):
            return False
        self._check(self.lib.snd_mixer_selem_set_playback_volume_all(element, target),
                    'restore fixed playback volume')
        return True

    def rearm_if(self, key, target):
        """Force a cached-at-target hardware element to refresh its real value."""
        pair = self._elements().get(key)
        if pair is None:
            return False
        element, reading = pair
        target_db = reading.target_db(target, False)
        if target_db is None:
            target_db = reading.target_db(target, True)
        # A reported drift goes through normal repair, not the two-write pulse.
        if (target_db is None or not reading.values or
                any(v != target for v in reading.values)):
            return False
        lib = self.lib
        low, high, lower_db = ctypes.c_long(), ctypes.c_long(), ctypes.c_long()
        lower = target - 1
        if (lib.snd_mixer_selem_get_playback_volume_range(element, ctypes.byref(low), ctypes.byref(high)) < 0 or
                not 0 <= low.value <= lower < target <= high.value or
                lib.snd_mixer_selem_ask_playback_vol_dB(element, lower, ctypes.byref(lower_db)) < 0 or
                lower_db.value <= -9999999 or
                not 0 <= target_db-lower_db.value <= 300):
            return False
        # USB ALSA controls can cache a value that differs from a device's
        # internal gain. Rewriting the same raw value may be optimized away.
        # An adjacent safe LOWER step forces a transport write. Immediately
        # restore the prepared value, even if the first write partly failed.
        try:
            self._check(lib.snd_mixer_selem_set_playback_volume_all(element, lower),
                        'rearm fixed playback volume')
        finally:
            self._check(lib.snd_mixer_selem_set_playback_volume_all(element, target),
                        'restore fixed playback volume after rearm')
        return True

    def close(self):
        if self.handle:
            self.lib.snd_mixer_close(self.handle)
            self.handle = ctypes.c_void_p()


class MixerGuard:
    """Identify and conditionally repair drift on an owned, fixed ACP path."""
    def __init__(self, sysfs=Path('/sys'), backend_factory=_AlsaMixer):
        self.sysfs = Path(sysfs).resolve()
        self._factory = backend_factory
        self._handles = {}
        self._contexts = {}
        self._lock = threading.RLock()

    def _discard(self, identity):
        for key in list(self._contexts):
            if key[0] == identity:self._contexts.pop(key,None)
        backend = self._handles.pop(identity, None)
        if backend is not None:
            backend.close()

    def _remove_reused_cards(self, identity):
        for old in list(self._handles):
            if old[0] == identity[0] and old != identity:
                self._discard(old)

    def _context(self, sink, managed, *, observation=False):
        identity = _card_identity(sink, self.sysfs)
        if identity is None:
            return None
        self._remove_reused_cards(identity)
        if not isinstance(managed, dict):
            return None
        # Cache only the static path/HID lookup for regular READS. Device and
        # route identity are still checked every tick; write paths deliberately
        # reparse the actual profile and USB topology without this cache.
        props=sink.get('properties',{})
        port=sink.get('active_port')
        if isinstance(port,dict):port=port.get('name')
        key=(identity,sink.get('name'),sink.get('index'),props.get('object.serial'),
             props.get('device.profile.name'),port,bool(sink.get('ports')),
             str(managed.get('profile')),managed.get('policy','reserve'))
        now=time.monotonic()
        if observation:
            cached=self._contexts.get(key)
            if cached is not None and now<cached[0]:return cached[1]
        route=_route_targets(sink,managed) if _has_usb_volume_keys(identity,self.sysfs) else None
        context=(identity,*route) if route is not None else None
        if observation:
            for old in list(self._contexts):
                if old[:2]==key[:2] and old!=key:self._contexts.pop(old,None)
            self._contexts[key]=(now+1.0,context)
        return context

    def _inspect(self, context):
        identity, route, targets = context
        try:
            if identity not in self._handles:
                self._handles[identity] = self._factory(identity[0])
            readings = self._handles[identity].snapshot()
        except OSError:
            self._discard(identity)
            return []
        drifts = []
        for key, target in sorted(targets.items()):
            reading = readings.get(key)
            if (reading is None or not reading.values or
                    all(v == target for v in reading.values) or
                    len(reading.db) != len(reading.values) or
                    any(db <= -9999999 for db in reading.db)):
                continue
            target_db = reading.target_db(target, route[-1])
            if target_db is None:
                continue
            jump_db = max(0., max((target_db-db)/100. for db in reading.db))
            drifts.append(MixerDrift(key, target, reading.values, jump_db, identity, route))
        return drifts

    def inspect(self, sink, managed):
        with self._lock:
            context = self._context(sink, managed, observation=True)
            if context is None:
                return []
            result = self._inspect(context)
            if _card_identity(sink, self.sysfs) != context[0]:
                self._discard(context[0])
                return []
            return result

    def repair(self, sink, managed, drift):
        """Write only a still-observed drift on the same live physical route."""
        expected = [drift] if isinstance(drift, MixerDrift) else list(drift)
        if not expected or not all(isinstance(d, MixerDrift) for d in expected):
            return False
        with self._lock:
            context = self._context(sink, managed)
            if context is None:
                return False
            identity, route, _ = context
            if any(d.identity != identity or d.route != route for d in expected):
                return False
            current = self._inspect(context)
            if current != expected:
                return False
            backend = self._handles.get(identity)
            if backend is None:
                return False
            try:
                for item in expected:
                    if _card_identity(sink, self.sysfs) != identity:
                        self._discard(identity)
                        return False
                    if not backend.write_if(item.key, item.values, item.target):
                        return False
                return True
            except OSError:
                self._discard(identity)
                return False

    @staticmethod
    def _healthy_targets(backend, route, targets):
        readings = backend.snapshot()
        selected = []
        for key, target in sorted(targets.items()):
            reading = readings.get(key)
            if reading is None:
                continue
            target_db = reading.target_db(target, route[-1])
            if target_db is None:
                continue
            if (not reading.values or len(reading.values) != len(reading.db) or
                    any(value != target for value in reading.values) or
                    any(db != target_db for db in reading.db)):
                # Do not pulse any element of a device with visible drift.
                return None
            selected.append((key, target))
        return selected

    def rearm(self, sink, managed):
        """For verified fixed paths only, refresh hidden hardware gain drift.

        The caller debounces real logical-volume changes and handles listening
        safety. This method reads no key data and never moves the logical volume.
        """
        with self._lock:
            context = self._context(sink, managed)
            if context is None:
                return False
            identity, route, targets = context
            try:
                if identity not in self._handles:
                    self._handles[identity] = self._factory(identity[0])
                backend = self._handles[identity]
                selected = self._healthy_targets(backend, route, targets)
                if not selected:
                    return False
                for key, target in selected:
                    # Revalidate immediately before touching hardware. The
                    # backend also refreshes ALSA events and checks the exact
                    # current raw value and safe neighbouring dB step.
                    if self._context(sink, managed) != context:
                        return False
                    if self._healthy_targets(backend, route, targets) != selected:
                        return False
                    if not backend.rearm_if(key, target):
                        return False
                return True
            except OSError:
                self._discard(identity)
                return False

    def retain(self, sinks):
        """Release handles for disconnected/unowned cards."""
        with self._lock:
            connected = {_card_identity(s, self.sysfs) for s in sinks}
            for key in list(self._contexts):
                if key[0] not in connected:self._contexts.pop(key,None)
            for identity in list(self._handles):
                if identity not in connected:
                    self._discard(identity)

    def close(self):
        with self._lock:
            self._contexts.clear()
            for identity in list(self._handles):
                self._discard(identity)
