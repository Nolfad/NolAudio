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
                                destination=description(sink),
                                volume=settings.get('volume', 52), mute=settings.get('mute', False),
                                gain_db=settings.get('gain_db', 0),
                                identity=identity)
    return result


class Controller:
    def __init__(self, spawn, adjust):
        self.spawn = spawn
        self.adjust = adjust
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
                    or any(old[key] != route[key] for key in ('source_index', 'sink_index'))):
                self._stop(identity)
        for identity, route in desired.items():
            if identity not in self.children:
                self.children[identity] = (self.spawn(route), dict(route))
            child, _ = self.children[identity]
            connected[identity] = bool(self.adjust(child, route))
            self.children[identity] = (child, dict(route))
        return connected

    def close(self):
        for identity in list(self.children):
            self._stop(identity)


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


def adjust(child, route):
    import line_monitor as lm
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


def prepare_sources(config, cards, sources, prepared):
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
        source = selected()
        signature = (index, source['index'] if source else None)
        if prepared.get(card['name']) == signature and source and source.get('active_port') == 'analog-input-linein':
            continue
        lm.prepare_capture(card, source)
        sources = lm._json('sources')
        current = selected()
        if current is None:
            prepared.pop(card['name'], None)
            continue
        if source is None or source['index'] != current['index']:
            # Activating duplex creates a source but does not prepare its mixer.
            # Do that before remembering its new ID, even if its port is Line.
            lm.prepare_capture(card, current)
        prepared[card['name']] = (index, current['index'])
    return sources


def implementation_revision(paths=None):
    if paths is None:
        paths = [Path(__file__), Path(__file__).with_name('line_monitor.py')]
    digest = hashlib.sha256()
    try:
        for path in paths:
            digest.update(path.read_bytes())
    except OSError:
        return None
    return digest.digest()


def daemon():
    import line_monitor as lm
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    controller = Controller(spawn, adjust)
    revision = implementation_revision()
    prepared = {}
    last = None
    try:
        while not stopping:
            current_revision = implementation_revision()
            if current_revision is not None and current_revision != revision:
                # An atomic app upgrade replaced our code. Release the streams
                # and let systemd restart us with the new implementation.
                raise SystemExit(75)
            try:
                config = lm.read_config()
                cards = lm._json('cards')
                sources = lm._json('sources')
                sources = prepare_sources(config, cards, sources, prepared)
                sinks = lm._json('sinks')
                default = lm._checked(['pactl', 'get-default-sink']).stdout.strip()
                routes = desired_routes(config, cards, sources, sinks, default)
                connected = controller.update(routes)
                state = {'routes': {identity: dict(destination=r['destination'], sink=r['sink'], source=r['source'])
                                    for identity, r in routes.items() if connected.get(identity)}, 'error': ''}
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                controller.close()
                state = {'routes': {}, 'error': str(error)}
            if state != last:
                lm._save(lm.RUNTIME, state)
                last = state
            time.sleep(.3)
    finally:
        controller.close()
        lm._save(lm.RUNTIME, {'routes': {}, 'error': ''})


if __name__ == '__main__':
    daemon()
