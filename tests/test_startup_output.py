"""A saída escolhida volta depois de ligar o computador, mesmo aparecendo com atraso.

Usa os programas instalados num servidor de som particular: pastas, soquetes e política próprios, sem descobrir
placas e sem tocar no áudio da área de trabalho. As saídas são nulas e entram e saem como um HDMI de verdade.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SOURCE = Path(__file__).resolve().parent.parent
COMPUTER, HDMI = 'alsa_output.computador', 'alsa_output.hdmi'


@unittest.skipUnless(os.environ.get('OAB_PRIVATE_PIPEWIRE'), 'defina OAB_PRIVATE_PIPEWIRE=1 para testar com um PipeWire particular')
class StartupOutput(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='oab-inicio-')
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.runtime = self.home / 'run'
        self.runtime.mkdir(mode=0o700)
        self.env = {
            'PATH': f"{self.home / 'bin'}:{os.environ['PATH']}", 'LC_ALL': 'C', 'HOME': str(self.home),
            'XDG_CONFIG_HOME': str(self.home / '.config'), 'XDG_STATE_HOME': str(self.home / '.local/state'),
            'XDG_RUNTIME_DIR': str(self.runtime), 'PIPEWIRE_RUNTIME_DIR': str(self.runtime), 'PIPEWIRE_REMOTE': 'pipewire-0',
            'PULSE_SERVER': f'unix:{self.runtime}/pulse/native', 'DBUS_SESSION_BUS_ADDRESS': f'unix:path={self.runtime}/sem-dbus',
            'DBUS_SYSTEM_BUS_ADDRESS': f'unix:path={self.runtime}/sem-dbus',
        }
        self.processes = {}
        self.addCleanup(self.shutdown)
        self.app = self.home / '.local/share/open-audio-bridge/app'
        shutil.copytree(SOURCE, self.app, ignore=shutil.ignore_patterns('.git', 'tests', '__pycache__'))
        (self.app / 'lib').mkdir(exist_ok=True)
        for stem in ('clean', 'music'):
            subprocess.run(['gcc', '-O2', '-fPIC', '-shared', '-std=c11', str(SOURCE / f'src/oab_{stem}.c'), '-lm',
                            '-o', str(self.app / f'lib/liboab_{stem}.so')], check=True, capture_output=True)

    def start(self, name, *command):
        log = (self.home / f'{name}.log').open('ab')
        self.addCleanup(log.close)
        self.processes[name] = subprocess.Popen(command, env=self.env, stdout=log, stderr=log)

    def stop(self, name):
        child = self.processes.pop(name, None)
        if child is None:
            return
        child.terminate()
        try:
            child.wait(timeout=8)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)

    def shutdown(self):
        for name in ('daemon', 'wireplumber', 'pulse', 'pipewire'):
            self.stop(name)

    def boot(self, *outputs):
        """Liga o servidor só com as saídas que já responderam."""
        self.start('pipewire', 'pipewire')
        self.wait(lambda: (self.runtime / 'pipewire-0').exists(), 'o PipeWire não iniciou')
        self.start('pulse', 'pipewire-pulse')
        self.wait(lambda: self.pactl('info'), 'o PipeWire Pulse não iniciou')
        self.start_wireplumber()
        for output in outputs:
            self.connect(output)
        self.wait(lambda: self.pactl('get-default-sink') not in ('', '@DEFAULT_SINK@'), 'o WirePlumber não escolheu uma saída')

    def start_wireplumber(self):
        """Só a política de saídas, sem procurar placas: um perfil na versão 0.5, uma cópia da configuração na 0.4."""
        version = subprocess.run(['wireplumber', '--version'], env=self.env, capture_output=True, text=True).stdout
        if 'libwireplumber 0.4' not in version:
            self.start('wireplumber', 'wireplumber', '-p', 'policy')
            return
        config = self.home / 'wireplumber-0.4'
        if not config.exists():
            shutil.copytree('/usr/share/wireplumber', config)
            main = config / 'wireplumber.conf'
            main.write_text(main.read_text().replace('{ name = bluetooth.lua, type = config/lua }', ''))
            (config / 'main.lua.d/90-enable-all.lua').write_text('load_module("metadata")\ndevice_defaults.enable()\n')
            self.env.update(WIREPLUMBER_CONFIG_DIR=str(config), WIREPLUMBER_DATA_DIR=str(config))
        self.start('wireplumber', 'wireplumber', '-c', str(config / 'wireplumber.conf'))

    def pactl(self, *args):
        return subprocess.run(['pactl', *args], env=self.env, capture_output=True, text=True, timeout=6).stdout.strip()

    def names(self):
        return {s['name'] for s in json.loads(self.pactl('-f', 'json', 'list', 'sinks') or '[]')}

    def connect(self, output):
        self.pactl('load-module', 'module-null-sink', 'sink_name=' + output, 'channels=2')
        self.wait(lambda: output in self.names(), f'{output} não apareceu')

    def disconnect(self, output):
        module = next(line.split()[0] for line in self.pactl('list', 'short', 'modules').splitlines() if output in line)
        self.pactl('unload-module', module)

    def wait(self, condition, message, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.1)
        logs = '\n'.join(f'== {p.name}\n{p.read_text(errors="replace")[-900:]}' for p in self.home.glob('*.log'))
        self.fail(f'{message}. Padrão: {self.pactl("get-default-sink")}; ligada em: {self.played_on()}\n{logs}')

    def played_on(self):
        """Saída física que recebe o som processado."""
        sinks = {str(s['index']): s['name'] for s in json.loads(self.pactl('-f', 'json', 'list', 'sinks') or '[]')}
        return next((sinks.get(str(s['sink'])) for s in json.loads(self.pactl('-f', 'json', 'list', 'sink-inputs') or '[]')
                     if s.get('properties', {}).get('node.name') == 'oab_playback'), None)

    def start_compatibility(self, target='default'):
        state = self.home / '.local/state/open-audio-bridge-desktop'
        state.mkdir(parents=True, exist_ok=True)
        (state / 'settings.json').write_text(json.dumps({'routing': 'legacy', 'target': target, 'enabled': True}))
        self.start('daemon', sys.executable, str(self.app / 'legacy.py'), 'daemon')

    def test_compatibility_returns_to_late_hdmi(self):
        self.boot(COMPUTER, HDMI)
        self.pactl('set-default-sink', HDMI)
        self.start_compatibility()
        self.wait(lambda: self.played_on() == HDMI, 'a escolha inicial não foi respeitada')
        self.shutdown()

        self.boot(COMPUTER)
        self.start_compatibility()
        self.wait(lambda: self.played_on() == COMPUTER, 'sem HDMI, o som precisa sair pelo computador')
        time.sleep(1)
        self.connect(HDMI)
        self.wait(lambda: self.played_on() == HDMI, 'o som não voltou para o HDMI')

        # Desligar e religar o monitor durante o uso não muda a escolha, nem depois de outro início.
        self.disconnect(HDMI)
        self.wait(lambda: self.played_on() == COMPUTER, 'sem HDMI, o som precisa sair pelo computador')
        self.shutdown()
        self.boot(COMPUTER)
        self.start_compatibility()
        self.wait(lambda: self.played_on() == COMPUTER, 'sem HDMI, o som precisa sair pelo computador')
        self.connect(HDMI)
        self.wait(lambda: self.played_on() == HDMI, 'o som não voltou para o HDMI depois de outro início')

        # Escolher o computador de propósito vale do mesmo jeito.
        self.pactl('set-default-sink', COMPUTER)
        self.wait(lambda: self.played_on() == COMPUTER, 'a troca feita pela pessoa foi ignorada')
        time.sleep(1.5)  # O WirePlumber só grava a escolha em disco depois de um segundo.
        self.shutdown()
        self.boot(COMPUTER)
        self.start_compatibility()
        self.wait(lambda: self.played_on() == COMPUTER, 'a escolha pelo computador se perdeu')
        self.connect(HDMI)
        time.sleep(2)
        self.assertEqual(self.played_on(), COMPUTER, 'o HDMI tomou o lugar da saída escolhida')

    def test_compatibility_waits_for_output_chosen_in_the_app(self):
        self.boot(COMPUTER)
        self.start_compatibility(target=HDMI)
        time.sleep(1.5)
        self.assertEqual(self.pactl('get-default-sink'), COMPUTER)
        self.connect(HDMI)
        self.wait(lambda: self.played_on() == HDMI and self.pactl('get-default-sink') == 'oab_output', 'o HDMI escolhido no programa não foi usado')

    def test_compatibility_starts_before_the_audio_server(self):
        self.start_compatibility()
        self.wait((self.home / '.local/state/open-audio-bridge-desktop/retry.json').exists, 'a primeira falha não foi registrada')
        self.boot(COMPUTER)
        self.wait(lambda: self.played_on() == COMPUTER, 'o serviço não voltou quando o som ficou pronto')

    def test_policy_restart_keeps_disconnected_choice(self):
        self.boot(COMPUTER, HDMI)
        self.pactl('set-default-sink', HDMI)
        self.wait(lambda: self.pactl('get-default-sink') == HDMI, 'a escolha inicial não foi respeitada')
        self.disconnect(HDMI)
        self.wait(lambda: self.pactl('get-default-sink') == COMPUTER, 'sem HDMI, o som precisa sair pelo computador')
        # O serviço real é trocado por um roteiro que reinicia só o WirePlumber particular.
        script = self.home / 'bin/systemctl'
        script.parent.mkdir()
        script.write_text('#!/bin/sh\ncase "$*" in *restart*) touch "$HOME/reiniciar"; sleep 2;; *is-failed*) exit 1;; *) echo 0;; esac\n')
        script.chmod(0o755)
        self.start('daemon', sys.executable, '-c', f'import sys; sys.path.insert(0, {str(self.app)!r}); import native; native.restart_policy({{}})')
        self.wait(lambda: (self.home / 'reiniciar').exists(), 'o controle de áudio não foi reiniciado')
        self.stop('wireplumber')
        self.start_wireplumber()
        self.assertEqual(self.processes['daemon'].wait(timeout=15), 0)
        self.connect(HDMI)
        self.wait(lambda: self.pactl('get-default-sink') == HDMI, 'o reinício trocou a escolha pela saída provisória')


if __name__ == '__main__':
    unittest.main()
