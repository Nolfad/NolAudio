"""Compatibility DSP using a virtual PipeWire sink (PipeWire 1.0+, WP 0.4+).

The modern native backend remains the preferred path. This backend owns only
its user service, virtual sink, app files and temporary physical volume changes.
It does not replace distro packages or modify WirePlumber's configuration.
"""
from pathlib import Path
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import bridge as b
import sound
import support_log
import updater

OWNED = b.STATE / 'legacy-owned.json'
READY = b.STATE / 'ready.json'
LAST = b.STATE / 'last-volume.json'
LAST_TARGET = b.STATE / 'legacy-target.json'
CHOICE = b.STATE / 'legacy-choice.json'
TARGET_LEVELS = b.STATE / 'legacy-device-volumes.json'
DISABLED_LEVEL = b.STATE / 'legacy-disabled-level.json'
UNIT = 'open-audio-bridge'
MARKER = '# Managed by NolAudio (Open Audio Bridge compatibility)'


def settings():
    return b.read(b.SETTINGS, {})


def target_for(config, physical, *preferred):
    """Use a real stereo output, not the virtual default that we own."""
    names = [x['name'] for x in physical]
    target = config.get('target', 'default')
    if target != 'default':
        return target if target in names else None
    return next((x for x in (*preferred, *names) if x in names), None)


def current_target(config=None):
    config = settings() if config is None else config
    return target_for(config, b.physical_sinks(), chosen_output(), b.default_sink(),
                      b.read(LAST_TARGET, {}).get('target'))


def chosen_output():
    """Saída real escolhida pela pessoa, mesmo desconectada.

    Um monitor pode aparecer só alguns segundos depois de ligar o computador.
    A saída usada até lá é provisória e não pode tomar o lugar da escolhida.
    """
    configured = b.configured_default('sink')
    # Versões anteriores à 1.2.4 só guardavam a última saída usada.
    target = configured if configured and configured != b.SINK else (b.read(CHOICE) or b.read(LAST_TARGET, {})).get('target')
    if target:
        remember_choice(target)
    return target


def remember_choice(target):
    if b.read(CHOICE, {}).get('target') != target:
        b.save(CHOICE, {'target': target})


def graph(lib, curve='boost', sound_config=None):
    """Translate the modern graph's param_eq into older paired mono biquads."""
    result = b.make_graph(lib, curve, sound_config)
    nodes, links = [], []
    tone = next((x for x in result['nodes'] if x['label'] == 'param_eq'), None)
    if tone is None:
        return result
    replacements = {}
    for ch in (1, 2):
        last = None
        for i, band in enumerate(tone['config']['filters']):
            name = f'compat_eq_{ch}_{i}'
            nodes.append({'type': 'builtin', 'name': name, 'label': 'bq_peaking',
                          'control': {'Freq': band['freq'], 'Q': band['q'],
                                      'Gain': band['gain']}})
            if last:
                links.append({'output': last + ':Out', 'input': name + ':In'})
            else:
                replacements[f'tone:In {ch}'] = name + ':In'
            last = name
        replacements[f'tone:Out {ch}'] = last + ':Out'
    result['nodes'] = [n for n in result['nodes'] if n is not tone] + nodes
    # Keep the protection stage last for clarity; actual processing follows links.
    protection = next(n for n in result['nodes'] if n['name'] == 'volume')
    result['nodes'].remove(protection)
    result['nodes'].append(protection)
    result['links'] = [
        {key: replacements.get(value, value) for key, value in link.items()}
        for link in result['links']
    ] + links
    for key in ('inputs', 'outputs'):
        result[key] = [replacements.get(value, value) for value in result[key]]
    return result


def graph_config(lib, target, curve, sound_config):
    config = b.make_config(lib, target, curve, 0)
    args = config['context.modules'][-1]['args']
    args['filter.graph'] = graph(lib, curve, sound_config)
    args['node.description'] = 'NolAudio'
    args['capture.props']['node.description'] = 'NolAudio'
    args['playback.props']['node.description'] = 'NolAudio — saída'
    return config


def levels(sink):
    raw = [x['value'] for x in sink.get('volume', {}).values()]
    peak = max(raw, default=0)
    return {'volume': b.percent_of(sink), 'mute': bool(sink.get('mute')),
            'balance': [x/peak for x in raw] if peak else [1., 1.]}


def saved_levels(config=None):
    config = settings() if config is None else config
    values = dict(config)
    values.update(b.read(LAST, {}))
    return {'volume': b.validate_percent(values.get('volume', 25)),
            'mute': bool(values.get('mute', False)),
            'balance': values.get('balance', [1., 1.])}


def safe_initial(physical, curve):
    value = levels(physical)
    # A new target might be a headphone. Never transfer a loud speaker
    # setting to an unfamiliar physical output. The physical master is
    # independent and stays exactly where the user left it.
    value['volume'] = min(40., max(25., value['volume']))
    return value


def levels_for(target, config, physical):
    previous = b.read(LAST_TARGET, {}).get('target')
    if previous == target:
        return saved_levels(config)
    remembered = b.read(TARGET_LEVELS, {}).get(target)
    if remembered:
        result = dict(remembered)
        curve = config.get('curve', 'boost')
        result['volume'] = b.inverse_percent(b.equivalent_percent(result['volume'], result.pop('curve', 'boost')), curve)
        return result
    return safe_initial(physical, config.get('curve', 'boost'))


def observe_virtual(target=None):
    virtual = b.sink_by_name(b.SINK)
    if virtual is None:
        return
    value = levels(virtual)
    if max((x['value'] for x in virtual['volume'].values()), default=0) > 65536*b.MAX_VOLUME/100:
        b.set_virtual_volume(b.MAX_VOLUME, value['balance'])
    if b.read(LAST, {}) != value:
        b.save(LAST, value)
    target = target or b.read(LAST_TARGET, {}).get('target')
    if target:
        records = b.read(TARGET_LEVELS, {})
        saved = dict(value, curve=settings().get('curve', 'boost'))
        if records.get(target) != saved:
            records[target] = saved
            b.save(TARGET_LEVELS, records)


def playback_stream(target):
    physical = b.sink_by_name(target)
    if not physical:
        return None
    streams = json.loads(b.run(['pactl', '-f', 'json', 'list', 'sink-inputs']).stdout)
    return next((stream for stream in streams
                 if stream.get('properties', {}).get('node.name') == 'oab_playback'
                 and stream.get('properties', {}).get('target.object') == target
                 and stream.get('properties', {}).get('media.class') == 'Stream/Output/Audio'
                 and str(stream.get('sink')) == str(physical['index'])), None)


def wait_route(target, child):
    deadline = time.monotonic() + 5.
    while time.monotonic() < deadline:
        stream = playback_stream(target)
        if stream:
            # This is the filter's output, not a second user volume control.
            b.run(['pactl', 'set-sink-input-volume', str(stream['index']), '100%'])
            b.run(['pactl', 'set-sink-input-mute', str(stream['index']), '0'])
            return
        if child.poll() is not None:
            break
        time.sleep(.15)
    raise b.BridgeError('O processamento não foi conectado à saída escolhida; áudio anterior preservado.')


def activate(physical, value):
    """Persist the temporary mute and route before changing them."""
    target = physical['name']
    record = b.read(OWNED, {'default': b.default_sink(), 'devices': {}})
    record['devices'].setdefault(target, {
        'mute': bool(physical['mute']),
    })
    b.save(OWNED, record)
    b.run(['pactl', 'set-sink-mute', target, '1'])
    b.run(['pactl', 'set-sink-mute', b.SINK, '1'])
    b.set_virtual_volume(value['volume'], value.get('balance', [1., 1.]))
    # Physical volume is an independent hardware ceiling. Never raise it:
    # applications can bypass a virtual sink and a crash can reroute streams.
    chosen_output()  # Guarda uma troca feita pela pessoa durante a ativação.
    b.run(['pactl', 'set-default-sink', b.SINK])
    b.move_streams(target, b.SINK)
    b.run(['pactl', 'set-sink-mute', b.SINK, '1' if value.get('mute') else '0'])
    b.run(['pactl', 'set-sink-mute', target, '1' if record['devices'][target]['mute'] else '0'])
    # Only the transition mute was modified; subsequent changes by the user
    # must not be overwritten when processing stops.
    record['devices'].pop(target)
    b.save(OWNED, record)


def restore_devices(record, exclude=None):
    """Restore only connected outputs we actually changed; retain absent ones."""
    pending = dict(record.get('devices', {}))
    for name, value in list(pending.items()):
        if name == exclude or not b.sink_by_name(name):
            continue
        b.run(['pactl', 'set-sink-mute', name, '1' if value['mute'] else '0'])
        pending.pop(name)
    return pending


def recover():
    """Fail open to ordinary audio before the virtual graph disappears.

    The persistent record survives abrupt daemon exits. An absent physical
    output is retained for later restoration, never silently forgotten.
    """
    record = b.read(OWNED)
    if not record:
        return
    physical = b.physical_sinks()
    default = b.default_sink()
    if b.sink_by_name(b.SINK):
        b.run(['pactl', 'set-sink-mute', b.SINK, '1'], check=False)
    pending = restore_devices(record)
    chosen = chosen_output()
    target = target_for({'target': 'default'}, physical, default, chosen,
                        b.read(LAST_TARGET, {}).get('target'), record.get('default'))
    if target:
        if default == b.SINK:
            b.choose_sink(chosen or target)
        b.move_streams(b.SINK, target)
    if pending:
        b.save(OWNED, dict(record, devices=pending))
    else:
        OWNED.unlink(missing_ok=True)


def recover_absent_devices(active):
    record = b.read(OWNED)
    if not record:
        return
    pending = restore_devices(record, exclude=active)
    if pending != record.get('devices', {}):
        b.save(OWNED, dict(record, devices=pending))


def status():
    config = settings()
    try:
        physical = b.physical_sinks()
        default = b.default_sink()
        ready = b.read(READY, {})
        target = target_for(config, physical, default,
                            ready.get('target') or b.read(LAST_TARGET, {}).get('target'))
        output = next((s for s in physical if s['name'] == target), None)
        virtual = b.sink_by_name(b.SINK)
        active = bool(config.get('enabled') and virtual and output and
                      ready.get('connected') and default == b.SINK)
        sink = virtual if virtual and config.get('enabled') else output
        volume = levels(sink) if sink else saved_levels(config)
        return {'installed': config.get('routing') == 'legacy' and b.BASELINE.exists(),
                'routing': 'legacy', 'version': b.VERSION,
                'sound': sound.normalize(config.get('sound')),
                'updates': updater.status(), 'autostart': config.get('autostart', True),
                'curve': config.get('curve', 'boost'), 'enabled': bool(config.get('enabled')),
                'target': config.get('target', 'default'),
                'physical_target': target, 'resolved_target': b.SINK if virtual else target,
                'resolved_description': b.device_description(output) if output else (config.get('target') or '—'),
                'default': default, 'connected': output is not None,
                'hardware_volume': round(b.percent_of(output), 1) if output else None,
                'hardware_mute': bool(output['mute']) if output else None,
                'playing': b.playback_present(sink), 'active': active,
                'volume': round(volume['volume'], 1), 'mute': volume['mute'],
                'devices': [{'name': s['name'], 'description': b.device_description(s)} for s in physical],
                'error': ready.get('error', '')}
    except (b.BridgeError, OSError, ValueError) as error:
        return {'routing': 'legacy', 'installed': b.BASELINE.exists(),
                'autostart': config.get('autostart', True), 'active': False, 'enabled': False,
                'devices': [], 'error': str(error), 'version': b.VERSION}


def _running():
    return b.run(['systemctl', '--user', 'is-active', UNIT], check=False).returncode == 0


def sync_startup():
    config = settings()
    startup = config.get('autostart', True)
    b.atomic(b.AUTOSTART, b.desktop_text(True) + ('' if startup else 'Hidden=true\n'))
    b.run(['systemctl', '--user', 'enable' if startup and config.get('enabled') else 'disable', UNIT], timeout=20)


def set_startup(enabled):
    if not b.BASELINE.exists():
        raise b.BridgeError('Instale o NolAudio primeiro.')
    previous = settings()
    desktop = b.snapshot([b.AUTOSTART])
    try:
        b.save(b.SETTINGS, dict(previous, autostart=enabled))
        sync_startup()
    except Exception:
        b.save(b.SETTINGS, previous)
        try:
            sync_startup()
        finally:
            b.restore(desktop)
        raise


def wait_ready():
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        ready = b.read(READY, {})
        if ready.get('ready') and ready.get('connected') and b.sink_by_name(b.SINK):
            return
        if not _running():
            break
        time.sleep(.15)
    raise b.BridgeError('Não foi possível ativar o modo compatibilidade. Restaurando áudio anterior.')


def enable():
    if not b.BASELINE.exists():
        raise b.BridgeError('Instale o NolAudio primeiro.')
    previous = settings()
    target = current_target(previous)
    if not target:
        raise b.BridgeError('Conecte uma saída estéreo disponível antes de ativar.')
    if _running():
        return
    recover()
    if not previous.get('enabled'):
        physical = b.sink_by_name(target)
        disabled = b.read(DISABLED_LEVEL, {})
        if physical and disabled.get('target') == target and disabled.get('value') != levels(physical):
            # User changed volume or muted the physical output while the DSP
            # was disabled. Honor that intent instead of restoring an old
            # amplified/unmuted listening level.
            current = safe_initial(physical, previous.get('curve', 'boost'))
            b.save(LAST, current)
            b.save(LAST_TARGET, {'target': target})
    b.save(b.SETTINGS, dict(previous, enabled=True))
    READY.unlink(missing_ok=True)
    try:
        sync_startup()
        b.run(['systemctl', '--user', 'start', UNIT], timeout=20)
        wait_ready()
    except Exception:
        b.run(['systemctl', '--user', 'stop', UNIT], check=False, timeout=20)
        if _running():
            raise b.BridgeError('O serviço de áudio não parou. Backup preservado.')
        recover()
        b.save(b.SETTINGS, previous)
        sync_startup()
        raise


def resume():
    if b.BASELINE.exists() and settings().get('enabled'):
        b.start_service()


def suspend():
    if _running():
        try:
            observe_virtual()
        except (b.BridgeError, OSError, ValueError):
            # The server may have disappeared. Stop the private graph and
            # restore routes regardless, keeping the last known level.
            pass
        b.run(['systemctl', '--user', 'stop', UNIT], timeout=20)
    if _running():
        raise b.BridgeError('Não consegui parar o processamento. Estado preservado.')
    recover()


def disable():
    previous = settings()
    if not previous:
        return
    suspend()
    target = current_target(previous)
    physical = b.sink_by_name(target) if target else None
    if physical:
        b.save(DISABLED_LEVEL, {'target': target, 'value': levels(physical)})
    b.save(b.SETTINGS, dict(previous, enabled=False))
    sync_startup()


def configure(key, value):
    previous = settings()
    if not b.BASELINE.exists():
        raise b.BridgeError('Instale o NolAudio primeiro.')
    if key == 'target' and value not in {'default', *(x['name'] for x in b.physical_sinks())}:
        raise b.BridgeError('Saída estéreo indisponível.')
    if key == 'curve' and value not in ('normal', 'boost'):
        raise b.BridgeError('Curva inválida.')
    if key == 'sound':
        value = sound.normalize(value)
    if previous.get(key) == value:
        return
    running = _running()
    if running:
        suspend()
    if key == 'curve':
        last = saved_levels(previous)
        last['volume'] = b.inverse_percent(b.equivalent_percent(last['volume'], previous.get('curve', 'boost')), value)
        prior_levels = b.read(LAST)
        b.save(LAST, last)
    try:
        b.save(b.SETTINGS, dict(previous, **{key: value}))
        if running:
            enable()
    except Exception:
        b.save(b.SETTINGS, previous)
        if key == 'curve':
            if prior_levels is None:
                LAST.unlink(missing_ok=True)
            else:
                b.save(LAST, prior_levels)
        if running:
            enable()
        raise


def _control_sink():
    if settings().get('enabled') and b.sink_by_name(b.SINK):
        return b.SINK
    target = current_target()
    if target:
        return target
    raise b.BridgeError('Saída de áudio indisponível.')


def set_volume(value):
    name = _control_sink()
    p = b.validate_percent(value)
    if name == b.SINK:
        b.set_virtual_volume(p)
        observe_virtual()
    else:
        sink = b.sink_by_name(name)
        current = levels(sink)
        b.run(['pactl', 'set-sink-volume', name] +
              b.raw_volume_args(p, current['balance']))
        current['volume'] = p
        b.save(LAST, current)


def set_mute(value):
    name = _control_sink()
    b.run(['pactl', 'set-sink-mute', name, '1' if value else '0'])
    if name == b.SINK:
        observe_virtual()
    else:
        last = saved_levels()
        last['mute'] = value
        b.save(LAST, last)


def _launch(target, config):
    cfg = b.STATE / 'legacy-runtime.conf'
    b.save(cfg, graph_config(b.APP/'lib', target, config.get('curve', 'boost'), config.get('sound')))
    env = dict(os.environ)
    env['LADSPA_PATH'] = str(b.APP/'lib') + ':' + env.get('LADSPA_PATH', '/usr/lib/ladspa:/usr/lib/x86_64-linux-gnu')
    env['NOLAUDIO_MAX_BLOCK'] = str(b.MAX_BLOCK)
    return subprocess.Popen(['pipewire', '-c', str(cfg)], env=env)


def _stop_child(child):
    if child and child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=2)


def daemon():
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    support_log.event(f'NolAudio {b.VERSION} iniciou no modo compatibilidade; {support_log.audio()}')
    recover()
    try:
        while not stopping:
            config = settings()
            if not config.get('enabled'):
                break
            target = current_target(config)
            if not target:
                b.save(READY, {'ready': True, 'connected': False, 'pid': os.getpid(), 'target': None})
                support_log.event(f"esperando a saída {config.get('target', 'default')}; {support_log.audio()}")
                recover_absent_devices(None)
                time.sleep(.5)
                continue
            follows_system = config.get('target', 'default') == 'default'
            child = None
            active = False
            try:
                if b.sink_by_name(b.SINK):
                    raise b.BridgeError('Uma saída oab_output já existe. Nenhum áudio foi alterado.')
                child = _launch(target, config)
                b.wait_sink(b.SINK)
                physical = b.sink_by_name(target)
                if not physical:
                    continue
                # Never raise a physical output to unity merely because the
                # virtual sink exists: require the exact playback link first.
                wait_route(target, child)
                value = levels_for(target, config, physical)
                activate(physical, value)
                active = True
                chosen = chosen_output() if follows_system else target
                b.save(LAST, value)
                b.save(LAST_TARGET, {'target': target})
                b.save(READY, {'ready': True, 'connected': True, 'pid': os.getpid(), 'target': target})
                support_log.event(f'processando: {target}; {support_log.audio()}')
                while not stopping:
                    if child.poll() is not None or not b.sink_by_name(b.SINK):
                        raise b.BridgeError('O processamento de áudio encerrou inesperadamente.')
                    if not b.sink_by_name(target):
                        break
                    if not playback_stream(target):
                        # WirePlumber policy changed or the stream became
                        # unlinked. Do not leave the user on a silent or
                        # misdirected virtual default.
                        break
                    default = b.default_sink()
                    if follows_system and default != b.SINK:
                        # An explicit choice of a new real default changes the
                        # physical destination. Rebuild our graph, not the server.
                        chosen = chosen_output()
                        if default != target and any(s['name'] == default for s in b.physical_sinks()):
                            break
                        if default == target:
                            b.run(['pactl', 'set-default-sink', b.SINK])
                            b.move_streams(target, b.SINK)
                    if chosen and chosen != target and any(s['name'] == chosen for s in b.physical_sinks()):
                        # A saída escolhida voltou: sai da provisória.
                        break
                    observe_virtual(target)
                    recover_absent_devices(target)
                    time.sleep(.4)
            finally:
                READY.unlink(missing_ok=True)
                try:
                    if active:
                        observe_virtual(target)
                finally:
                    try:
                        recover()
                    finally:
                        _stop_child(child)
            if not stopping:
                time.sleep(.2)
    finally:
        READY.unlink(missing_ok=True)


def _unit_file():
    executable = json.dumps(sys.executable)
    backend = json.dumps(str(b.APP/'legacy.py').replace('%', '%%'))
    return (MARKER + '\n[Unit]\nDescription=NolAudio compatibility DSP\n'
            'After=pipewire.service pipewire-pulse.service wireplumber.service\n'
            'Requires=pipewire.service\n\n[Service]\nType=simple\n'
            'ExecStart=' + executable + ' ' + backend + ' daemon\n'
            'ExecStopPost=' + executable + ' ' + backend + ' recover\n'
            'Restart=on-failure\nRestartSec=2\nTimeoutStopSec=10\n'
            '\n[Install]\nWantedBy=default.target\n')


def restore_state(source):
    # Keep lock inodes alive for concurrent updater/GUI commands.
    b.STATE.mkdir(parents=True, exist_ok=True)
    for entry in b.STATE.iterdir():
        if entry.name.endswith('.lock'):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    if source.exists():
        for entry in source.iterdir():
            if entry.name.endswith('.lock'):
                continue
            if entry.is_dir():
                shutil.copytree(entry, b.STATE/entry.name)
            else:
                shutil.copy2(entry, b.STATE/entry.name)


def install(source, preserve_enabled=False, scheduled=False):
    b.prerequisites()
    if b.backend_mode() != 'legacy':
        raise b.BridgeError('Este sistema deve usar a integração nativa.')
    before = settings()
    managed = (before.get('routing') == 'legacy' and
               isinstance(b.read(b.BASELINE, {}).get('files'), dict))
    if before.get('routing') == 'native':
        raise b.BridgeError('Uma instalação nativa existente foi preservada.')
    if not managed:
        if b.APP.exists() or b.BASELINE.exists():
            raise b.BridgeError('Instalação existente sem registro compatível; arquivos preservados.')
        for path in (b.SERVICE, b.DESKTOP, b.AUTOSTART, b.LEGACY):
            if path.exists() or path.is_symlink():
                raise b.BridgeError('Arquivo não gerenciado preservado: ' + str(path))
    if not managed and not b.physical_sinks():
        raise b.BridgeError('Conecte uma saída estéreo antes de instalar.')
    b.APP.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='oab-legacy-stage-', dir=b.APP.parent))
    backup = b.STATE.parent/'open-audio-bridge-upgrades'/str(time.time_ns())
    try:
        shutil.copytree(source, stage, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('.git', 'dist', 'lib', '__pycache__', 'mixer', 'docs'))
        b.compile_plugins(stage)
        if scheduled and (not updater.automatic() or updater.playback_busy()):
            raise updater.DeferredUpdate('Atualização adiada até uma pausa na reprodução.')
        # Capture a stable user preference before touching any running service.
        running = _running()
        if running and managed:
            observe_virtual()
        backup.mkdir(parents=True)
        if b.APP.exists():
            shutil.copytree(b.APP, backup/'app')
        if b.STATE.exists():
            shutil.copytree(b.STATE, backup/'state')
        shadow = b.obsolete_menu_shadow()
        shadow_paths = [shadow] if shadow else []
        files = list(dict.fromkeys([b.SERVICE, b.DESKTOP, b.AUTOSTART, updater.SERVICE, updater.TIMER,
                                   *shadow_paths, *[Path(p) for p in b.read(b.BASELINE, {}).get('files', {})]]))
        snapshot = b.snapshot(files)
        b.save(backup/'files.json', snapshot)
        try:
            if managed:
                suspend()
                if shadow:
                    baseline = b.read(b.BASELINE)
                    baseline['files'].setdefault(str(shadow), snapshot[str(shadow)])
                    b.save(b.BASELINE, baseline)
            else:
                b.save(b.BASELINE, {'files': b.snapshot([b.SERVICE, b.DESKTOP, b.AUTOSTART, *shadow_paths]),
                                    'default': b.default_sink()})
            # No system-wide packages, policy files or audio server restarts.
            if b.APP.exists():
                shutil.rmtree(b.APP)
            stage.rename(b.APP)
            config = dict(before, routing='legacy', target=before.get('target', 'default'),
                          curve=before.get('curve', 'boost'), enabled=False,
                          autostart=before.get('autostart', True),
                          volume_curve_version=3, sound=sound.normalize(before.get('sound')))
            if not managed:
                target = current_target(config)
                physical = b.sink_by_name(target) if target else None
                initial = safe_initial(physical, config['curve']) if physical else {'volume': 25., 'mute': False, 'balance': [1., 1.]}
                b.save(LAST, initial)
                if target:
                    b.save(LAST_TARGET, {'target': target})
            b.save(b.SETTINGS, config)
            b.atomic(b.SERVICE, _unit_file())
            b.atomic(b.DESKTOP, b.desktop_text())
            b.atomic(b.AUTOSTART, b.desktop_text(True))
            b.hide_obsolete_menu(shadow)
            b.run(['systemctl', '--user', 'daemon-reload'])
            desired = before.get('enabled', True) if preserve_enabled else True
            b.save(b.SETTINGS, dict(config, enabled=desired))
            if desired and (not preserve_enabled or running):
                if current_target(config):
                    enable()
                else:
                    # A previously selected device can be temporarily absent;
                    # don't reset that setting merely because an update ran.
                    sync_startup()
                    b.run(['systemctl', '--user', 'start', UNIT], timeout=20)
            else:
                sync_startup()
            updater.setup()
        except Exception:
            b.run(['systemctl', '--user', 'stop', UNIT], check=False, timeout=20)
            if _running():
                raise b.BridgeError('Não consegui parar o serviço para reverter. Backup preservado em ' + str(backup))
            recover()
            created = {name: value for name, value in b.read(b.BASELINE, {}).get('files', {}).items()
                       if name not in snapshot}
            b.restore(created)
            b.restore(snapshot)
            if b.APP.exists():
                shutil.rmtree(b.APP)
            if (backup/'app').exists():
                shutil.copytree(backup/'app', b.APP)
            restore_state(backup/'state')
            b.run(['systemctl', '--user', 'daemon-reload'])
            updater.sync_schedule()
            if managed:
                sync_startup()
                if running:
                    b.run(['systemctl', '--user', 'start', UNIT], timeout=20)
            raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def uninstall():
    if not b.BASELINE.exists():
        return
    import line_monitor
    line_monitor.remove_service(unit=b.SERVICE.with_name('nolaudio-line-monitor.service'),state=b.STATE)
    disable()
    if b.read(OWNED, {}).get('devices'):
        raise b.BridgeError('Áudio desativado. Reconecte as saídas usadas para restaurar o volume antes de concluir a desinstalação.')
    updater.remove_schedule()
    baseline = b.read(b.BASELINE)
    b.restore(baseline['files'])
    b.run(['systemctl', '--user', 'daemon-reload'])
    b.run(['systemctl', '--user', 'reset-failed', UNIT], check=False)
    if b.APP.exists():
        shutil.rmtree(b.APP)
    for path in (b.SETTINGS, CHOICE, LAST, LAST_TARGET, TARGET_LEVELS, DISABLED_LEVEL, OWNED, READY, updater.STATUS):
        path.unlink(missing_ok=True)
    b.BASELINE.rename(b.BASELINE.with_name('legacy-uninstalled-' + str(time.time_ns()) + '.json'))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['install', 'install-update', 'update', 'update-auto',
        'update-notify', 'set-startup', 'resume', 'enable', 'disable', 'uninstall', 'status',
        'set-device', 'set-curve', 'set-sound', 'volume', 'mute', 'daemon', 'recover'])
    parser.add_argument('value', nargs='?')
    args = parser.parse_args()
    try:
        if args.command == 'status':
            print(json.dumps(status(), ensure_ascii=False))
            return
        if args.command == 'update':
            print(json.dumps(updater.check_apply(manual=True), ensure_ascii=False))
            return
        if args.command in ('update-auto', 'update-notify'):
            if args.value not in ('0', '1'):
                raise ValueError('Use 0 ou 1.')
            function = updater.set_auto if args.command == 'update-auto' else updater.set_notifications
            function(args.value == '1')
            print('Concluído.')
            return
        if args.command == 'daemon':
            b.keep_trying(daemon, recover)
            return
        if args.command == 'recover':
            recover()
            return
        b.STATE.mkdir(parents=True, exist_ok=True)
        # Shared advisory lock with native installer and updater protects a
        # migration, even if the old desktop preference command is still open.
        with (b.STATE/'native.lock').open('a') as lock:
            b.fcntl.flock(lock, b.fcntl.LOCK_EX)
            if args.command == 'install':
                install(Path(__file__).resolve().parent)
            elif args.command == 'install-update':
                if not updater.installed():
                    raise b.BridgeError('A instalação foi removida; atualização cancelada.')
                if updater.version_tuple(b.VERSION) <= updater.version_tuple(updater.file_version(b.APP/'bridge.py')):
                    print('A instalação já está atualizada.')
                    return
                install(Path(__file__).resolve().parent, preserve_enabled=True, scheduled=args.value=='scheduled')
            elif args.command == 'set-startup':
                if args.value not in ('0', '1'):
                    raise ValueError('Use 0 ou 1.')
                set_startup(args.value == '1')
            elif args.command == 'set-device':
                configure('target', args.value)
            elif args.command == 'set-curve':
                configure('curve', args.value)
            elif args.command == 'set-sound':
                configure('sound', json.loads(args.value))
            elif args.command == 'volume':
                set_volume(args.value)
            elif args.command == 'mute':
                if args.value not in ('0','1'):
                    raise ValueError('Use 0 ou 1.')
                set_mute(args.value == '1')
            else:
                globals()[args.command]()
        print('Concluído.')
    except updater.DeferredUpdate as error:
        print(str(error))
        sys.exit(75)
    except (b.BridgeError, ValueError, OSError) as error:
        support_log.event(f'erro em {args.command}: {error}; {support_log.audio()}')
        print('ERRO: ' + str(error), file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
