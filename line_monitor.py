"""Line-in discovery, saved controls and the default-output routing service."""
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import fcntl
from pathlib import Path

STATE = Path.home() / '.local/state/open-audio-bridge-desktop'
CONFIG = STATE / 'line-monitor.json'
RUNTIME = STATE / 'line-monitor-runtime.json'
SERVICE = Path.home() / '.config/systemd/user/nolaudio-line-monitor.service'


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        json.dump(value, f, ensure_ascii=False)
        temporary = Path(f.name)
    temporary.replace(path)


def read_config():
    try:
        return json.loads(CONFIG.read_text())
    except FileNotFoundError:
        return {'devices': {}}


def _run(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=4,
                          env=dict(os.environ, LC_ALL='C.UTF-8'))


def _checked(args):
    result = _run(args)
    if result.returncode:
        raise OSError(result.stderr.strip() or 'Não foi possível ajustar o encaminhamento de áudio.')
    return result


def _json(kind):
    return json.loads(_checked(['pactl', '--format=json', 'list', kind]).stdout)


def _ensure_service():
    runner = Path(__file__).with_name('line_routing.py').resolve()
    content = ('[Unit]\nDescription=NolAudio Line-in to default output\n'
               'After=pipewire.service pipewire-pulse.service wireplumber.service\n'
               '[Service]\nType=simple\nExecStart=' + json.dumps(sys.executable) + ' '
               + json.dumps(str(runner).replace('%', '%%')) + '\nRestart=on-failure\n'
               'RestartSec=1\nTimeoutStopSec=5\n[Install]\nWantedBy=default.target\n')
    if not SERVICE.exists() or SERVICE.read_text() != content:
        SERVICE.parent.mkdir(parents=True, exist_ok=True)
        SERVICE.write_text(content)
        _checked(['systemctl', '--user', 'daemon-reload'])
    _checked(['systemctl', '--user', 'enable', '--now', SERVICE.name])


def remove_service(unit=None, state=None):
    unit = SERVICE if unit is None else unit
    state = STATE if state is None else state
    if unit.exists():
        _checked(['systemctl', '--user', 'disable', '--now', unit.name])
        unit.unlink()
        _checked(['systemctl', '--user', 'daemon-reload'])
    for name in ('line-monitor.json', 'line-monitor-runtime.json'):
        (state / name).unlink(missing_ok=True)


def prepare_capture(card, source):
    index = str(card['properties']['alsa.card'])
    if not index.isdecimal():
        raise ValueError('Índice de placa ALSA inválido.')
    if source is None:
        profiles = card.get('profiles', [])
        duplex = 'output:analog-stereo+input:analog-stereo'
        if duplex in profiles if isinstance(profiles, dict) else any(p.get('name') == duplex for p in profiles):
            _checked(['pactl', 'set-card-profile', card['name'], duplex])
        return
    if not any(p.get('name') == 'analog-input-linein' for p in source.get('ports', [])):
        raise ValueError('A placa não disponibiliza o Line-in.')
    # Disable the fixed hardware path, otherwise speakers would still play
    # while the software route follows a USB headset.
    _checked(['amixer', '-c', index, 'sset', 'Loopback Mixing', 'Disabled'])
    _checked(['pactl', 'set-source-port', source['name'], 'analog-input-linein'])
    _checked(['amixer', '-c', index, 'sset', 'Line Boost', '0'])
    _checked(['amixer', '-c', index, 'sset', 'Capture', '0dB', 'unmute'])
    _checked(['pactl', 'set-source-mute', source['name'], '0'])


def _cards():
    result = _run(['pactl', '--format=json', 'list', 'cards'])
    if result.returncode:
        raise OSError(result.stderr.strip() or 'Não foi possível consultar as placas de áudio.')
    cards = json.loads(result.stdout)
    for card in cards:
        props = card.get('properties', {})
        index = str(props.get('alsa.card', ''))
        if re.fullmatch(r'[0-9]+', index) and isinstance(card.get('name'), str):
            yield card['name'], index, props.get('device.description') or card['name']


def _read(index):
    line = _run(['amixer', '-c', index, 'sget', 'Line'])
    mix = _run(['amixer', '-c', index, 'sget', 'Loopback Mixing'])
    if line.returncode or mix.returncode:
        return None
    levels = re.findall(r'Playback\s+\d+\s+\[(\d+)%\].*?\[(on|off)\]', line.stdout)
    route = re.search(r"Item0: '(Enabled|Disabled)'", mix.stdout)
    if not levels or not route:
        return None
    return dict(volume=round(sum(int(level) for level, _ in levels) / len(levels)),
                mute=all(switch == 'off' for _, switch in levels),
                enabled=route.group(1) == 'Enabled')


def status():
    from line_routing import description
    devices = []
    config = read_config().get('devices', {})
    try:
        runtime = json.loads(RUNTIME.read_text())
    except FileNotFoundError:
        runtime = {}
    for identity, index, card_description in _cards():
        current = _read(index)
        if current is not None:
            current.update(config.get(identity, {}))
            route = runtime.get('routes', {}).get(identity)
            if route:
                current['destination'] = route['destination']
            devices.append(dict(id=identity, description=card_description, **current))
    outputs = [{'name': sink['name'], 'description': description(sink)} for sink in _json('sinks')
               if sink['name'].startswith(('alsa_output.', 'bluez_output.'))]
    return dict(devices=devices, outputs=outputs, **({'error': runtime['error']} if runtime.get('error') else {}))


def apply(payload):
    if not isinstance(payload, dict) or set(payload) - {'id', 'volume', 'mute', 'enabled', 'target', 'gain_db'}:
        raise ValueError('Ajuste de entrada inválido.')
    if not isinstance(payload.get('id'), str) or not set(payload) & {'volume', 'mute', 'enabled', 'target', 'gain_db'}:
        raise ValueError('Selecione a placa e o ajuste da entrada.')
    if 'volume' in payload:
        value = payload['volume']
        if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError('O volume da entrada deve estar entre 0 e 100%.')
    if 'gain_db' in payload:
        value = payload['gain_db']
        if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 18:
            raise ValueError('O ganho da entrada deve estar entre 0 e 18 dB.')
    for key in ('mute', 'enabled'):
        if key in payload and type(payload[key]) is not bool:
            raise ValueError('O estado da entrada deve ser verdadeiro ou falso.')
    if 'target' in payload and (not isinstance(payload['target'], str) or not payload['target']
                                or len(payload['target']) > 512 or any(c in payload['target'] for c in '\n\r\0')):
        raise ValueError('Selecione uma saída de áudio válida.')
    # Resolve the stable PipeWire identity again: ALSA indices can change.
    card = next((item for item in _cards() if item[0] == payload['id']), None)
    if card is None or _read(card[1]) is None:
        raise ValueError('A entrada Line-in selecionada está desconectada ou indisponível.')
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG.with_suffix('.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = read_config()
        previous = json.loads(json.dumps(config))
        settings = config.setdefault('devices', {}).setdefault(payload['id'], _read(card[1]))
        settings.update({key: value for key, value in payload.items() if key != 'id'})
        _save(CONFIG, config)
        try:
            if payload.get('enabled') is False:
                _checked(['amixer', '-c', card[1], 'sset', 'Loopback Mixing', 'Disabled'])
            _ensure_service()
        except Exception:
            _save(CONFIG, previous)
            raise


def main(command, value=None):
    if command == 'line-monitor-status':
        print(json.dumps(status(), ensure_ascii=False))
    else:
        apply(json.loads(value))
        print('Concluído.')
