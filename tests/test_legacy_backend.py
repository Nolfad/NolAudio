"""Compatibility backend uses old filter-chain and preserves native systems."""
import tempfile
import unittest
import contextlib
import json
from pathlib import Path
from unittest.mock import patch, Mock

import bridge as b
import legacy
import native


def sink(name='alsa_output.a', levels=(20000, 15000), mute=False, index=3):
    return {'name': name, 'description': name, 'index': index,
            'volume': {str(i): {'value': value} for i, value in enumerate(levels)},
            'mute': mute}


class BackendSelectionTests(unittest.TestCase):
    def test_versions(self):
        self.assertEqual(b.backend_mode((1, 0, 3), (0, 4, 17)), 'legacy')
        self.assertEqual(b.backend_mode((1, 6, 8), (0, 5, 12)), 'legacy')
        self.assertEqual(b.backend_mode((1, 6, 8), (0, 5, 15)), 'native')
        with self.assertRaises(b.BridgeError):
            b.backend_mode((0, 3, 99), (0, 4, 17))

    def test_existing_setup_stays_managed_until_install(self):
        with patch.object(b, 'backend_mode', return_value='native'):
            self.assertEqual(b.choose_backend('status', {'routing': 'legacy'}), 'legacy')
            self.assertEqual(b.choose_backend('recover', {'routing': 'legacy'}), 'legacy')
            self.assertEqual(b.choose_backend('install-update', {'routing': 'legacy'}), 'native')
        with patch.object(b, 'backend_mode', return_value='legacy'):
            self.assertEqual(b.choose_backend('install', {}), 'legacy')
            with self.assertRaises(b.BridgeError):
                b.choose_backend('install-update', {'routing': 'native'})


class LegacyGraphTests(unittest.TestCase):
    def test_eq_expanded_to_stereo_biquads_and_protected_volume(self):
        config = {'eq_enabled': True, 'preset': 'rock', 'music_mode': 'warm'}
        graph = legacy.graph(Path('/tmp/plugins'), 'boost', config)
        nodes = graph['nodes']
        self.assertNotIn('param_eq', [x['label'] for x in nodes])
        filters = [x for x in nodes if x['label'] == 'bq_peaking']
        self.assertGreater(len(filters), 0)
        self.assertEqual(len(filters) % 2, 0)
        self.assertEqual({*filters[0]['control']}, {'Freq', 'Gain', 'Q'})
        self.assertEqual(graph['inputs'], ['music:Input L', 'music:Input R'])
        self.assertEqual(graph['outputs'], ['volume:Output L', 'volume:Output R'])
        self.assertEqual(nodes[-1]['label'], 'oab_clean_gain')
        self.assertEqual(graph['capture.volumes'][0]['scale'], 'cubic')
        self.assertTrue(any(x['input']=='volume:Input L' for x in graph['links']))
        self.assertTrue(any(x['input']=='volume:Input R' for x in graph['links']))

    def test_target_config_uses_own_sink(self):
        cfg = legacy.graph_config(Path('/tmp/plugins'),'alsa_output.a','boost',{})
        args = cfg['context.modules'][-1]['args']
        self.assertEqual(args['capture.props']['node.name'], b.SINK)
        self.assertTrue(args['playback.props']['node.dont-fallback'])
        self.assertEqual(args['playback.props']['target.object'], 'alsa_output.a')

    def test_movie_leveler_remains_independent_after_legacy_biquad_translation(self):
        graph=legacy.graph(Path('/tmp/plugins'),'boost',
                           {'eq_enabled':True,'preset':'movie','music_mode':'warm','leveling':True})
        nodes={x['name']:x for x in graph['nodes']}
        self.assertEqual(nodes['music']['control']['Mode'],1.)
        self.assertEqual(nodes['volume']['label'],'oab_lsp_film_dialogue_gain')
        self.assertNotIn('leveler',nodes)
        self.assertNotIn('dialogue',nodes)
        self.assertNotIn('tone',nodes)
        for channel in ('L','R'):
            self.assertTrue(any(x['output'].startswith('compat_eq_') and x['input']=='volume:Input '+channel for x in graph['links']))
        self.assertEqual(graph['outputs'],['volume:Output L','volume:Output R'])


class LegacyRoutingTests(unittest.TestCase):
    def test_resolves_default_without_treating_virtual_as_device(self):
        outputs = [sink(), sink('alsa_output.b')]
        self.assertEqual(legacy.target_for({'target':'default'}, outputs, 'alsa_output.b', 'alsa_output.a'), 'alsa_output.b')
        self.assertEqual(legacy.target_for({'target':'default'}, outputs, b.SINK, 'alsa_output.a'), 'alsa_output.a')
        self.assertEqual(legacy.target_for({'target':'alsa_output.b'}, outputs, 'alsa_output.a', None), 'alsa_output.b')
        self.assertIsNone(legacy.target_for({'target':'alsa_output.missing'}, outputs, 'alsa_output.a', None))
        self.assertIsNone(legacy.target_for({'target':'default'}, [], b.SINK, 'alsa_output.a'))

    def test_new_target_starts_conservatively_and_remembers_own_level(self):
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
            path=Path(temp)
            for name in ('CHOICE','LAST','LAST_TARGET','TARGET_LEVELS'):
                stack.enter_context(patch.object(legacy,name,path/name))
            b.save(legacy.LAST_TARGET,{'target':'alsa_output.a'})
            b.save(legacy.LAST,{'volume':125,'mute':False,'balance':[1,1]})
            b.save(legacy.TARGET_LEVELS,{'alsa_output.a':{'volume':125,'mute':False,'balance':[1,1],'curve':'boost'}})
            physical=sink('alsa_output.b',(65536,65536),True)
            value=legacy.levels_for('alsa_output.b',{'curve':'boost'},physical)
            self.assertEqual(value['volume'],40)
            self.assertTrue(value['mute'])
            self.assertEqual(legacy.levels_for('alsa_output.a',{'curve':'boost'},physical)['volume'],125)

    def test_playback_must_link_to_exact_physical_target(self):
        streams=[{'index':100,'sink':4,'properties':{'node.name':'oab_playback',
                  'target.object':'alsa_output.a','media.class':'Stream/Output/Audio'}},
                 {'index':101,'sink':3,'properties':{'node.name':'unrelated'}}]
        with patch.object(b,'sink_by_name',return_value=sink(index=3)), patch.object(b,'run',return_value=Mock(stdout=json.dumps(streams))):
            self.assertIsNone(legacy.playback_stream('alsa_output.a'))
        streams[0]['sink']=3
        with patch.object(b,'sink_by_name',return_value=sink(index=3)), patch.object(b,'run',return_value=Mock(stdout=json.dumps(streams))):
            self.assertEqual(legacy.playback_stream('alsa_output.a')['index'],100)

    def test_native_migration_accounts_for_both_compatibility_volume_stages(self):
        virtual={'volume':80,'balance':[1.,.5],'mute':False}
        physical={'volume':[32768,32768],'mute':True}
        converted=native.compatibility_migration_levels(virtual,physical,'boost')
        # 80% virtual = 100% equivalent, times 50% physical = 50%;
        # inverse boost takes it to 30% (rather than 80% or a cap at 50%).
        self.assertEqual(converted['volume'][0],round(.3*65536))
        self.assertTrue(converted['mute'])

    def test_activation_never_changes_physical_volume_and_restores_mute(self):
        with tempfile.TemporaryDirectory() as temp:
            owned = Path(temp)/'owned.json'
            physical = sink(mute=True)
            with patch.object(legacy, 'chosen_output'), patch.object(legacy, 'OWNED', owned), patch.object(b,'default_sink',return_value='alsa_output.a'), patch.object(b,'sink_by_name',return_value=physical), patch.object(b,'set_virtual_volume'), patch.object(b,'move_streams'), patch.object(b,'run') as run:
                def command(args,*a,**kw):
                    self.assertTrue(owned.exists())
                    self.assertNotEqual(args[:3],['pactl','set-sink-volume','alsa_output.a'])
                    return Mock(returncode=0)
                run.side_effect = command
                legacy.activate(physical, {'volume':30,'balance':[1,.75],'mute':False})
                self.assertEqual(b.read(owned)['devices'], {})
                self.assertEqual(run.call_args.args[0],['pactl','set-sink-mute','alsa_output.a','1'])

    def test_choice_comes_from_the_system_or_from_the_last_output_of_an_older_version(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(legacy,'CHOICE',Path(temp)/'choice'), patch.object(legacy,'LAST_TARGET',Path(temp)/'last'):
            b.save(legacy.LAST_TARGET, {'target':'alsa_output.hdmi'})
            with patch.object(b,'configured_default',return_value=b.SINK):
                self.assertEqual(legacy.chosen_output(),'alsa_output.hdmi')
                b.save(legacy.LAST_TARGET, {'target':'alsa_output.provisoria'})
                self.assertEqual(legacy.chosen_output(),'alsa_output.hdmi')
            with patch.object(b,'configured_default',return_value='alsa_output.nova'):
                self.assertEqual(legacy.chosen_output(),'alsa_output.nova')
            self.assertEqual(b.read(legacy.CHOICE)['target'],'alsa_output.nova')

    def test_recover_restores_transition_mute_before_moving_streams(self):
        with tempfile.TemporaryDirectory() as temp:
            owned = Path(temp)/'owned.json'
            b.save(owned, {'default':'alsa_output.a','devices':{'alsa_output.a':{'mute':False}}})
            physical = sink()
            order=[]
            with patch.object(legacy,'OWNED',owned), patch.object(legacy,'chosen_output',return_value=None), patch.object(b,'physical_sinks',return_value=[physical]), patch.object(b,'default_sink',return_value=b.SINK), patch.object(b,'sink_by_name',side_effect=lambda name: physical if name=='alsa_output.a' else sink(b.SINK)), patch.object(b,'run',side_effect=lambda args,*a,**kw:order.append(args) or Mock(returncode=0)), patch.object(b,'move_streams',side_effect=lambda *a:order.append(['move',*a])):
                legacy.recover()
            self.assertFalse(owned.exists())
            level_at = next(i for i,v in enumerate(order) if v==['pactl','set-sink-mute','alsa_output.a','0'])
            move_at = next(i for i,v in enumerate(order) if v[0]=='move')
            self.assertLess(level_at,move_at)
            self.assertFalse(any(x[:3]==['pactl','set-sink-volume','alsa_output.a'] for x in order))

    def test_recover_preserves_unavailable_device_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            owned = Path(temp)/'owned.json'
            data={'default':'alsa_output.a','devices':{'alsa_output.a':{'volume':[20000,15000],'mute':False}}}
            b.save(owned,data)
            with patch.object(legacy,'OWNED',owned), patch.object(legacy,'chosen_output',return_value=None), patch.object(b,'physical_sinks',return_value=[]), patch.object(b,'default_sink',return_value=b.SINK), patch.object(b,'sink_by_name',return_value=None), patch.object(b,'run'):
                legacy.recover()
            self.assertEqual(b.read(owned)['devices'],data['devices'])


class LegacyInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.stack=contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.app=self.root/'app'
        self.source=self.root/'source'
        self.state=self.root/'state'
        self.source.mkdir()
        self.state.mkdir()
        (self.source/'bridge.py').write_text('new version')
        for key,value in {'APP':self.app,'STATE':self.state,'SETTINGS':self.state/'settings.json',
                          'BASELINE':self.state/'baseline.json','SERVICE':self.root/'service',
                          'DESKTOP':self.root/'desktop','AUTOSTART':self.root/'autostart',
                          'LEGACY':self.root/'rule'}.items():
            self.stack.enter_context(patch.object(b,key,value))
        for name in ('CHOICE','LAST','LAST_TARGET','TARGET_LEVELS','DISABLED_LEVEL','OWNED','READY'):
            self.stack.enter_context(patch.object(legacy,name,self.state/name))
        for name in ('SERVICE','TIMER','STATUS'):
            self.stack.enter_context(patch.object(legacy.updater,name,self.root/('updater-'+name)))
        self.stack.enter_context(patch.object(b,'prerequisites'))
        self.stack.enter_context(patch.object(b,'backend_mode',return_value='legacy'))
        self.stack.enter_context(patch.object(b,'compile_plugins'))
        self.stack.enter_context(patch.object(b,'physical_sinks',return_value=[sink()]))
        self.stack.enter_context(patch.object(b,'sink_by_name',return_value=sink()))
        self.stack.enter_context(patch.object(b,'default_sink',return_value='alsa_output.a'))
        self.stack.enter_context(patch.object(b,'configured_default',return_value=None))
        self.run=self.stack.enter_context(patch.object(b,'run',return_value=Mock(returncode=1)))
        self.running=self.stack.enter_context(patch.object(legacy,'_running',return_value=False))
        self.enable=self.stack.enter_context(patch.object(legacy,'enable'))
        self.setup=self.stack.enter_context(patch.object(legacy.updater,'setup'))
        self.stack.enter_context(patch.object(legacy.updater,'sync_schedule'))

    def make_managed(self):
        self.app.mkdir()
        (self.app/'bridge.py').write_text('original')
        config={'routing':'legacy','enabled':False,'autostart':False,'target':'alsa_output.a','curve':'normal',
                'sound':{'eq_enabled':True,'preset':'rock'}}
        b.save(b.SETTINGS,config)
        b.save(b.BASELINE,{'files':{}, 'default':'alsa_output.a'})
        b.save(legacy.LAST,{'volume':42,'mute':True,'balance':[1,.8]})
        b.SERVICE.write_text('original service')
        return config

    def test_fresh_install_selects_legacy_without_policy_change(self):
        legacy.install(self.source)
        self.assertEqual(b.read(b.SETTINGS)['routing'],'legacy')
        self.assertEqual(b.read(b.SETTINGS)['target'],'default')
        self.assertTrue(b.read(b.SETTINGS)['enabled'])
        self.assertEqual(b.read(legacy.LAST_TARGET)['target'],'alsa_output.a')
        self.assertIn('legacy.py',b.SERVICE.read_text())
        self.enable.assert_called_once()
        self.setup.assert_called_once()
        self.assertFalse(any('restart' in c.args[0] for c in self.run.call_args_list))

    def test_new_version_preserves_inactive_preference_and_volume(self):
        self.make_managed()
        legacy.install(self.source,preserve_enabled=True)
        cfg=b.read(b.SETTINGS)
        self.assertFalse(cfg['enabled'])
        self.assertFalse(cfg['autostart'])
        self.assertEqual(cfg['target'],'alsa_output.a')
        self.assertEqual(cfg['sound']['preset'],'rock')
        self.assertEqual(b.read(legacy.LAST),{'volume':42,'mute':True,'balance':[1,.8]})
        self.enable.assert_not_called()
        self.assertEqual((self.app/'bridge.py').read_text(),'new version')

    def test_upgrade_hides_obsolete_package_menu_without_modifying_system(self):
        self.make_managed()
        old=self.root/'system/open-audio-bridge-installer.desktop'
        original='[Desktop Entry]\nType=Application\nName=Install or update NolAudio\nExec=/usr/bin/open-audio-bridge\n'
        b.atomic(old,original);shadow=b.DESKTOP.with_name(old.name)
        with patch.object(b,'OLD_PACKAGE_DESKTOP',old,create=True):legacy.install(self.source,preserve_enabled=True)
        self.assertTrue(shadow.is_file());self.assertIn('Hidden=true',shadow.read_text())
        self.assertEqual(old.read_text(),original)
        files=b.read(b.BASELINE)['files'];self.assertIn(str(shadow),files);self.assertIsNone(files[str(shadow)])
        b.restore({str(shadow):files[str(shadow)]});self.assertFalse(shadow.exists())

    def test_upgrade_preserves_unrecognized_user_menu_override(self):
        self.make_managed()
        old=self.root/'system/open-audio-bridge-installer.desktop';shadow=b.DESKTOP.with_name(old.name)
        b.atomic(old,'[Desktop Entry]\nType=Application\nName=Install or update NolAudio\nExec=/usr/bin/open-audio-bridge\n')
        b.atomic(shadow,'[Desktop Entry]\nType=Application\nName=Custom launcher\nExec=custom\n')
        original=shadow.read_bytes()
        with patch.object(b,'OLD_PACKAGE_DESKTOP',old,create=True):legacy.install(self.source,preserve_enabled=True)
        self.assertEqual(shadow.read_bytes(),original)
        self.assertNotIn(str(shadow),b.read(b.BASELINE)['files'])

    def test_failed_update_restores_files_and_preferences(self):
        original=self.make_managed()
        self.setup.side_effect=RuntimeError('updater setup failed')
        with self.assertRaisesRegex(RuntimeError,'updater setup failed'):
            legacy.install(self.source,preserve_enabled=True)
        self.assertEqual((self.app/'bridge.py').read_text(),'original')
        self.assertEqual(b.SERVICE.read_text(),'original service')
        self.assertEqual(b.read(b.SETTINGS),original)
        self.assertEqual(b.read(legacy.LAST),{'volume':42,'mute':True,'balance':[1,.8]})


class LegacyDaemonTests(unittest.TestCase):
    def exercise(self, observation_failure):
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
            path=Path(temp)
            for name in ('READY','LAST','LAST_TARGET'):
                stack.enter_context(patch.object(legacy,name,path/name))
            config={'routing':'legacy','enabled':True,'target':'default','curve':'boost'}
            stack.enter_context(patch.object(legacy,'settings',side_effect=[config,dict(config,enabled=False)]))
            stack.enter_context(patch.object(legacy,'current_target',return_value='alsa_output.a'))
            stack.enter_context(patch.object(legacy.signal,'signal'))
            recover=stack.enter_context(patch.object(legacy,'recover'))
            stack.enter_context(patch.object(legacy,'wait_route'))
            stack.enter_context(patch.object(legacy,'levels_for',return_value={'volume':40,'mute':False,'balance':[1,1]}))
            stack.enter_context(patch.object(legacy,'activate'))
            stack.enter_context(patch.object(legacy,'recover_absent_devices'))
            stack.enter_context(patch.object(legacy.time,'sleep'))
            stack.enter_context(patch.object(b,'wait_sink'))
            child=Mock()
            child.poll.return_value=None
            launched=[]
            stack.enter_context(patch.object(legacy,'_launch',side_effect=lambda *_:launched.append(True) or child))
            stop_child=stack.enter_context(patch.object(legacy,'_stop_child'))
            stack.enter_context(patch.object(b,'sink_by_name',side_effect=lambda name: sink(name) if name!=b.SINK or launched else None))
            stack.enter_context(patch.object(b,'default_sink',return_value=b.SINK))
            stack.enter_context(patch.object(legacy,'playback_stream',return_value={'index':100} if observation_failure else None))
            observer=stack.enter_context(patch.object(legacy,'observe_virtual'))
            if observation_failure:
                observer.side_effect=b.BridgeError('volume sample failed')
                with self.assertRaisesRegex(b.BridgeError,'volume sample'):
                    legacy.daemon()
            else:
                legacy.daemon()
            # Startup recover plus fail-open on unplug/reroute or any exception.
            self.assertEqual(recover.call_count,2)
            stop_child.assert_called_once_with(child)
            self.assertFalse(legacy.READY.exists())

    def test_unexpected_unlink_recovers_and_stops_private_graph(self):
        self.exercise(False)

    def test_observation_error_cannot_skip_recovery_and_teardown(self):
        self.exercise(True)


if __name__=='__main__':
    unittest.main()
