"""Own explicit Line-in streams and follow the current system output."""
import hashlib
import json
import math
import signal
import subprocess
import time
from pathlib import Path


def description(node):
    props = node.get('properties', {})
    return next((name for name in [node.get('description'), props.get('node.nick'),
                                  props.get('device.description'), node['name']]
                 if name and name != '(null)'), node['name'])


def desired_routes(config, cards, sources, sinks, default):
    result = {}
    for card in cards:
        identity = card['name']
        settings = config.get('devices', {}).get(identity, {})
        if not settings.get('enabled'):
            continue
        selected = settings.get('target', 'default')
        sink = next((s for s in sinks if s['name'] == (default if selected == 'default' else selected)), None)
        if sink is None:
            continue
        index = str(card.get('properties', {}).get('alsa.card', ''))
        source = next((s for s in sources
                       if s.get('name', '').startswith('alsa_input.')
                       and str(s.get('properties', {}).get('alsa.card', '')) == index
                       and s.get('active_port') == 'analog-input-linein'), None)
        if source is None:
            continue
        result[identity] = dict(source=source['name'], source_index=source['index'],
                                sink=sink['name'], sink_index=sink['index'],
                                source_serial=source.get('properties', {}).get('object.serial'),
                                sink_serial=sink.get('properties', {}).get('object.serial'),
                                destination=description(sink),
                                volume=settings.get('volume', 52), mute=settings.get('mute', False),
                                gain_db=settings.get('gain_db', 0),
                                identity=identity)
    return result


class Controller:
    def __init__(self, spawn, adjust, begin_adjust=None):
        self.spawn = spawn
        self.adjust = adjust
        self.begin_adjust = begin_adjust
        self.children = {}

    def _stop(self, identity):
        child, _ = self.children.pop(identity)
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)

    def update(self, desired):
        connected = {}
        for identity, (child, old) in list(self.children.items()):
            route = desired.get(identity)
            if (route is None or child.poll() is not None
                    or any(old.get(key) != route.get(key) for key in
                           ('source_index', 'sink_index', 'source_serial', 'sink_serial'))):
                self._stop(identity)
        for identity, route in desired.items():
            if identity not in self.children:
                self.children[identity] = (self.spawn(route), dict(route))
        if self.begin_adjust is not None:
            self.begin_adjust()
        for identity, route in desired.items():
            child, _ = self.children[identity]
            connected[identity] = bool(self.adjust(child, route))
            self.children[identity] = (child, dict(route))
        return connected

    def close(self):
        for identity in list(self.children):
            self._stop(identity)

    def needs_update(self, connected):
        return any(child.poll() is not None or not connected.get(identity)
                   for identity, (child, _) in self.children.items())


def _name(identity):
    return 'nolaudio.line.' + hashlib.sha256(identity.encode()).hexdigest()[:16]


def spawn(route):
    name = _name(route['identity'])
    # Start muted; the controller applies the desired volume before unmuting.
    # No fallback to a microphone if the explicitly selected Line-in vanishes.
    return subprocess.Popen([
        'pw-loopback', '-n', name, '-l', '20', '-C', route['source'], '-P', route['sink'],
        '-i', 'node.dont-fallback=true node.dont-reconnect=true',
        '-o', 'application.name="NolAudio Line-in" state.restore-props=false node.dont-fallback=true '
              'node.dont-reconnect=true node.param.Props={mute=true}'],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def playback_level(route):
    volume, gain = route['volume'], route.get('gain_db', 0)
    if (type(volume) not in (int, float) or type(gain) not in (int, float)
            or not math.isfinite(volume) or not math.isfinite(gain)
            or not 0 <= volume <= 100 or not 0 <= gain <= 18):
        raise ValueError('Volume ou ganho de reprodução inválido.')
    # Pulse volume is cubic: adding dB to amplitude scales its raw value by
    # 10^(gain/60), not 10^(gain/20). The latter would triple the requested dB.
    return round(volume * 65536 / 100 * 10 ** (gain / 60))


def adjust(child, route, streams=None):
    import line_monitor as lm
    if streams is None:
        streams = lm._json('sink-inputs')
    stream = next((s for s in streams if s.get('properties', {}).get('node.name') == 'output.' + _name(route['identity'])), None)
    if stream is None or stream.get('sink') != route['sink_index']:
        return False
    current = [value.get('value') for value in stream.get('volume', {}).values()]
    wanted = playback_level(route)
    if not current or any(value != wanted for value in current):
        lm._checked(['pactl', 'set-sink-input-volume', str(stream['index']), str(wanted)])
    if stream.get('mute') != route['mute']:
        lm._checked(['pactl', 'set-sink-input-mute', str(stream['index']), '1' if route['mute'] else '0'])
    return True


class StreamAdjuster:
    """One stream snapshot per reconciliation, even with multiple inputs."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.streams = None

    def __call__(self, child, route):
        import line_monitor as lm
        if self.streams is None:
            self.streams = lm._json('sink-inputs')
        return adjust(child, route, self.streams)


def prepare_sources(config, cards, sources, prepared, touched=None):
    import line_monitor as lm
    for card in cards:
        if not config.get('devices', {}).get(card['name'], {}).get('enabled'):
            continue
        index = str(card.get('properties', {}).get('alsa.card', ''))
        if not index.isdecimal():
            continue
        def selected():
            return next((s for s in sources if s['name'].startswith('alsa_input.')
                         and str(s.get('properties', {}).get('alsa.card', '')) == index), None)
        def signature(source):
            value = (index, source['index'] if source else None)
            serial = source.get('properties', {}).get('object.serial') if source else None
            return value + (serial,) if serial is not None else value
        source = selected()
        if prepared.get(card['name']) == signature(source) and source and source.get('active_port') == 'analog-input-linein':
            continue
        if touched is not None:
            touched.add(card['name'])
        lm.prepare_capture(card, source)
        sources = lm._json('sources')
        current = selected()
        if current is None:
            prepared.pop(card['name'], None)
            continue
        if source is None or signature(source) != signature(current):
            # Activating duplex creates a source but does not prepare its mixer.
            # Do that before remembering its new ID, even if its port is Line.
            lm.prepare_capture(card, current)
        prepared[card['name']] = signature(current)
    return sources


def implementation_revision(paths=None):
    if paths is None:
        paths = revision_paths()
    digest = hashlib.sha256()
    try:
        for path in paths:
            digest.update(path.read_bytes())
    except OSError:
        return None
    return digest.digest()


def revision_paths():
    return [Path(__file__), Path(__file__).with_name('line_monitor.py'),
            Path(__file__).with_name('pulse_events.py')]


class RevisionMonitor:
    """Cheap stat checks between bounded content verification of installed code."""
    def __init__(self, paths=None, interval=2., now=0.):
        self.paths = revision_paths() if paths is None else paths
        self.interval = interval
        self.last_checked = now
        self.signature = self._signature()
        self.revision = implementation_revision(self.paths)

    def _signature(self):
        try:
            return tuple((s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                         for s in (p.stat() for p in self.paths))
        except OSError:
            return None

    def changed(self, now):
        signature = self._signature()
        if signature == self.signature and now - self.last_checked < self.interval:
            return False
        revision = implementation_revision(self.paths)
        self.signature, self.last_checked = signature, now
        return revision is not None and revision != self.revision


def _route_selection(config):
    """Settings that can change device discovery, unlike playback controls."""
    return frozenset((identity, settings.get('target', 'default'))
                     for identity, settings in config.get('devices', {}).items()
                     if settings.get('enabled'))


class RoutingPoller:
    """Reconcile immediately on relevant Pulse events or config/child changes.

    A bounded full snapshot catches events missed during subscription startup
    and restores externally changed playback levels. If the subscription dies,
    the daemon uses its original full-poll cadence until it reconnects.
    """
    def __init__(self, controller, events, fallback=1.2):
        self.controller = controller
        self.events = events
        self.fallback = fallback
        self.prepared = {}
        self.snapshot = None
        self.selection = None
        self.routes = {}
        self.connected = {}
        self.last_full = None

    def tick(self, now):
        import line_monitor as lm
        config = lm.read_config()
        event_set = self.events.poll(now)
        events = event_set or set()
        selection = _route_selection(config)
        # Card/profile/default changes and source/route recreation need an
        # authoritative snapshot. Master volume/mute changes are sink changes
        # alone: inspect the sinks, but do not restart or re-adjust line streams
        # unless the route actually changed.
        full = (self.snapshot is None or event_set is None
                or self.last_full is None or now - self.last_full >= self.fallback
                or selection != self.selection
                or any(kind in ('card', 'server')
                       or kind in ('source', 'sink') and action != 'change'
                       for action, kind in events))
        if full:
            cards = lm._json('cards')
            sources = lm._json('sources')
            # Keep preparation decisions only for currently enabled, connected
            # cards. A recreated source is detected by its index/active port.
            enabled = {identity for identity, _ in selection}
            present = {card['name'] for card in cards}
            self.prepared = {key: value for key, value in self.prepared.items()
                             if key in enabled and key in present}
            if any(action in ('new', 'remove') and kind in ('card', 'source')
                   for action, kind in events):
                # Older Pulse servers may not report a source serial. Only
                # then invalidate on an ambiguous recreation event; otherwise
                # prepare_sources compares the actual source incarnation.
                self.prepared = {key: value for key, value in self.prepared.items()
                                 if len(value) >= 3}
            sources = prepare_sources(config, cards, sources, self.prepared)
            sinks = lm._json('sinks')
            default = lm._checked(['pactl', 'get-default-sink']).stdout.strip()
            self.snapshot = (cards, sources, sinks, default)
            self.last_full = now
        elif ('change', 'sink') in events or ('change', 'source') in events:
            cards, sources, sinks, default = self.snapshot
            touched = set()
            if ('change', 'source') in events:
                sources = prepare_sources(config, cards, lm._json('sources'), self.prepared, touched=touched)
            if ('change', 'sink') in events or touched:
                sinks = lm._json('sinks')
            if touched:
                # Input profile/port preparation can also recreate a sink.
                default = lm._checked(['pactl', 'get-default-sink']).stdout.strip()
            self.snapshot = (cards, sources, sinks, default)
        routes = desired_routes(config, *self.snapshot)
        if (full or routes != self.routes or any(kind == 'sink-input' for _, kind in events)
                or self.controller.needs_update(self.connected)):
            self.connected = self.controller.update(routes)
        self.selection = selection
        self.routes = routes
        return {'routes': {identity: dict(destination=r['destination'], sink=r['sink'], source=r['source'])
                           for identity, r in routes.items() if self.connected.get(identity)}, 'error': ''}

    def recover(self):
        """After an error, stop the old streams and require a fresh snapshot."""
        self.controller.close()
        self.snapshot = None
        self.prepared.clear()
        self.routes = {}
        self.connected = {}

    def close(self):
        try:
            self.controller.close()
        finally:
            self.events.close()


def daemon():
    import line_monitor as lm
    from pulse_events import PulseEvents
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    adjuster = StreamAdjuster()
    controller = Controller(spawn, adjuster, begin_adjust=adjuster.reset)
    poller = RoutingPoller(controller, PulseEvents())
    revision = RevisionMonitor(now=time.monotonic())
    last = None
    try:
        while not stopping:
            now = time.monotonic()
            if revision.changed(now):
                # An atomic app upgrade replaced our code. Release the streams
                # and let systemd restart us with the new implementation.
                raise SystemExit(75)
            try:
                state = poller.tick(now)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                poller.recover()
                state = {'routes': {}, 'error': str(error)}
            if state != last:
                lm._save(lm.RUNTIME, state)
                last = state
            time.sleep(.3)
    finally:
        poller.close()
        lm._save(lm.RUNTIME, {'routes': {}, 'error': ''})


if __name__ == '__main__':
    daemon()
