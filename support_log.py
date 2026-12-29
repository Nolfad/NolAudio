"""Log que a pessoa salva num arquivo e manda para quem vai investigar um problema.

Os motores anotam cada início e troca de saída; o relatório junta essas anotações com a situação atual do áudio.
Nada é enviado: o arquivo só vai para onde a pessoa escolher.
"""
from datetime import datetime
import getpass
import json
import os
from pathlib import Path
import platform
import re
import sys

import bridge as b

LIMIT = 200_000
OWN_UNITS = ('open-audio-bridge', 'nolaudio-line-monitor')
SYSTEM_UNITS = ('wireplumber', 'pipewire', 'pipewire-pulse')
_last = None


def event(text):
    """Anota uma mudança. O log nunca pode interromper o áudio."""
    global _last
    if text == _last:
        return
    _last = text
    path = b.STATE / 'events.log'
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > LIMIT:
            b.atomic(path, path.read_text(errors='replace')[-LIMIT // 2:])
        with path.open('a') as log:
            log.write(f'{datetime.now():%d/%m/%Y %H:%M:%S} {text}\n')
    except OSError:
        pass


def audio():
    """Saída escolhida, saída em uso e saídas presentes, numa linha."""
    try:
        names = ', '.join(s['name'] for s in b.sinks())
        return f"escolhida: {b.configured_default('sink')}; em uso: {b.default_sink()}; presentes: {names or 'nenhuma'}"
    except (b.BridgeError, ValueError) as error:
        return f'áudio indisponível: {error}'


def report():
    sections = {
        f'NolAudio {b.VERSION} — {datetime.now():%d/%m/%Y %H:%M:%S}': _system(),
        'Som agora': audio(),
        'Ajustes': _files('settings.json', 'legacy-choice.json', 'legacy-target.json', 'line-monitor.json'),
        'Saídas': _pactl('sinks', _sink),
        'Placas': _pactl('cards', _card),
        'O que o NolAudio fez': _tail(b.STATE / 'events.log'),
        'Serviço do NolAudio': _output('systemctl', '--user', 'show', OWN_UNITS[0], '-p',
                                       'ActiveState,SubState,Result,NRestarts,UnitFileState,ExecMainStartTimestamp'),
        'Mensagens do NolAudio': _journal(OWN_UNITS, '-n', '300'),
        'Áudio do sistema, desde que ligou': _journal(SYSTEM_UNITS, '-b')[:30_000],
    }
    return _private('\n\n'.join(f'== {title}\n{text}' for title, text in sections.items()) + '\n')


def save(path):
    Path(path).write_text(report(), encoding='utf-8')


def _system():
    release = _tail(Path('/etc/os-release'))
    name = re.search(r'^PRETTY_NAME="?([^"\n]*)', release, re.M)
    processor = re.search(r'^model name\s*: (.*)', _tail(Path('/proc/cpuinfo')), re.M)
    lines = {
        'Sistema': name.group(1) if name else '?', 'Kernel': platform.release(),
        'Computador': _tail(Path('/sys/class/dmi/id/product_name')).strip(),
        'Processador': f"{processor.group(1) if processor else '?'} ({os.cpu_count()} núcleos lógicos)",
        'Realce de diálogos neste computador': _dialogue_engine(),
        'Área de trabalho': f"{os.environ.get('XDG_CURRENT_DESKTOP', '?')} ({os.environ.get('XDG_SESSION_TYPE', '?')})",
        'Ligado em': _output('uptime', '-s'), 'PipeWire': _output('pipewire', '--version').replace('\n', ' '),
        'WirePlumber': _output('wireplumber', '--version').replace('\n', ' '),
    }
    return '\n'.join(f'{key}: {value}' for key, value in lines.items())


def _dialogue_engine():
    code = 'import ctypes,sys;print({1:"rede neural",0:"modo leve"}.get(ctypes.CDLL(sys.argv[1]).oab_lsp_film_engine(),"não abriu"))'
    return _output(sys.executable, '-c', code, str(b.APP / 'lib/liboab_lsp_film.so'))


def _sink(sink):
    ports = ', '.join(f"{p.get('name')} ({p.get('availability', '?')})" for p in sink.get('ports', []))
    return (f"{sink['name']} | {b.device_description(sink)} | {sink.get('state')} | {b.percent_of(sink):.0f}%"
            f"{' | mudo' if sink.get('mute') else ''} | porta: {sink.get('active_port')} | portas: {ports}")


def _card(card):
    profiles = '\n'.join(f"  {name}: {'disponível' if profile.get('available') else 'indisponível'}, prioridade {profile.get('priority')}"
                         for name, profile in card.get('profiles', {}).items())
    return f"{card['name']} | perfil em uso: {card.get('active_profile')}\n{profiles}"


def _pactl(kind, describe):
    try:
        return '\n'.join(map(describe, json.loads(b.run(['pactl', '-f', 'json', 'list', kind]).stdout)))
    except (b.BridgeError, ValueError, KeyError, AttributeError) as error:
        return f'não foi possível ler: {error}'


def _output(*command):
    try:
        result = b.run(list(command), check=False)
        return (result.stdout or result.stderr).strip()
    except b.BridgeError as error:
        return f'não foi possível ler: {error}'


def _journal(units, *limit):
    return _output('journalctl', '--user', '--no-pager', '-o', 'short-iso', *limit, *(part for unit in units for part in ('-u', unit)))


def _files(*names):
    return '\n'.join(f'{name}: {_tail(b.STATE / name).strip()}' for name in names)


def _tail(path):
    try:
        return path.read_text(errors='replace')[-60_000:]
    except OSError:
        return 'não existe'


def _private(text):
    """Tira o nome da pessoa, o do computador e os endereços Bluetooth."""
    text = text.replace(str(Path.home()), '~')
    for value, label in ((platform.node(), '[computador]'), (getpass.getuser(), '[usuário]')):
        if value:
            text = re.sub(rf'(?<!\w){re.escape(value)}(?!\w)', label, text)
    return re.sub(r'(?i)(?<![0-9a-f])(?:[0-9a-f]{2}[:_]){5}[0-9a-f]{2}(?![0-9a-f])', '[bluetooth]', text)
