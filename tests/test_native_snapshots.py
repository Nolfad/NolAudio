"""Bounded idle native snapshots, immediate volume/topology invalidation."""
import copy
import unittest
from unittest import mock
import native


def sink(name='alsa_output.test', index=2, serial=3, port='analog-output', value=23000):
    return {'name':name, 'index':index, 'active_port':port,
            'volume':{'front-left':{'value':value},'front-right':{'value':value}},
            'mute':False, 'flags':[], 'properties':{'object.serial':str(serial),
              'device.id':'9', 'device.name':'alsa_card.test','device.profile.name':'analog-stereo'}}


class NativeSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.sinks = [sink()]
        self.nodes = {'alsa_output.test': {'id':7}}
        self.events = mock.Mock()
        self.events.poll.return_value = set()
        self.read_sinks = mock.Mock(side_effect=lambda:copy.deepcopy(self.sinks))
        self.read_nodes = mock.Mock(side_effect=lambda:copy.deepcopy(self.nodes))
        self.config = {'enabled':True,'curve':'boost'}
        self.snapshots = native.NativeSnapshots(self.events, self.read_sinks, self.read_nodes)

    def tick(self, now, events=(), force=False):
        self.events.poll.return_value = None if events is None else set(events)
        return self.snapshots.read(self.config, now, force=force)

    def test_idle_queries_are_reduced_and_periodic_authoritative_fallback_remains(self):
        for n in range(50):
            self.tick(n*.2)
        # Previously 50 pactl and 50 pw-dump commands. A one-second bound
        # leaves no permanently stale cache and cuts idle subprocesses a lot.
        self.assertLessEqual(self.read_sinks.call_count, 12)
        self.assertLessEqual(self.read_nodes.call_count, 12)
        self.assertGreater(self.read_sinks.call_count, 1)

    def test_volume_only_changes_are_visible_on_next_tick_without_full_node_dump(self):
        self.tick(0.)
        self.sinks[0]['volume']['front-left']['value'] = 10000
        self.sinks[0]['mute'] = True
        items, nodes = self.tick(.2, {('change','sink')})
        self.assertEqual(items[0]['volume']['front-left']['value'], 10000)
        self.assertTrue(items[0]['mute'])
        self.assertEqual(self.read_sinks.call_count, 2)
        self.assertEqual(self.read_nodes.call_count, 1)

    def test_unrelated_client_events_from_queries_do_not_invalidate_cache(self):
        self.tick(0.)
        self.assertTrue(self.snapshots.sinks_fresh)
        self.tick(.2, {('new','client'), ('remove','client'), ('change','source'),
                       ('change','sink-input')})
        self.assertFalse(self.snapshots.sinks_fresh)
        self.assertEqual(self.read_sinks.call_count, 1)
        self.assertEqual(self.read_nodes.call_count, 1)

    def test_port_identity_change_and_hotplug_force_authoritative_nodes(self):
        self.tick(0.)
        self.sinks[0]['active_port'] = 'headphone'
        self.nodes['alsa_output.test']['id'] = 20
        items, nodes = self.tick(.2, {('change','sink')})
        self.assertEqual(items[0]['active_port'], 'headphone')
        self.assertEqual(nodes['alsa_output.test']['id'], 20)
        self.sinks.append(sink('alsa_output.new', index=10, serial=12))
        self.nodes['alsa_output.new'] = {'id':55}
        items, nodes = self.tick(.4, {('new','sink')})
        self.assertIn('alsa_output.new', nodes)
        self.assertEqual(len(items),2)
        self.assertEqual(self.read_nodes.call_count,3)

    def test_config_arrival_and_local_graph_mutation_force_both_queries(self):
        self.tick(0.)
        self.config['sound'] = {'preset':'live'}
        self.tick(.2)
        self.tick(.4, force=True)
        self.snapshots.invalidate()
        self.tick(.6)
        self.assertEqual(self.read_sinks.call_count,4)
        self.assertEqual(self.read_nodes.call_count,4)

    def test_lost_subscription_falls_back_to_previous_polling_cadence(self):
        self.tick(0.)
        self.sinks[0]['volume']['front-left']['value'] = 321
        items, _ = self.tick(.2, None)
        self.assertEqual(items[0]['volume']['front-left']['value'],321)
        self.tick(.4, None)
        self.assertEqual(self.read_sinks.call_count,3)
        self.assertEqual(self.read_nodes.call_count,3)

    def test_unsignalled_change_detected_by_bounded_fallback(self):
        self.tick(0.)
        self.nodes['alsa_output.test']['id']=99
        self.sinks[0]['volume']['front-left']['value']=222
        self.tick(.2)
        items, nodes = self.tick(1.0)
        self.assertEqual(items[0]['volume']['front-left']['value'],222)
        self.assertEqual(nodes['alsa_output.test']['id'],99)

    def test_server_and_card_change_refresh_both_even_when_same_sink_identity(self):
        self.tick(0.)
        self.tick(.2, {('change','server')})
        self.tick(.4, {('change','card')})
        self.assertEqual(self.read_sinks.call_count,3)
        self.assertEqual(self.read_nodes.call_count,3)


class NativeConfigureNoOpTests(unittest.TestCase):
    def test_equivalent_sound_target_and_curve_do_not_restart_or_mute(self):
        config = {'enabled': True, 'target': 'alsa_output.offline',
                  'curve': 'boost', 'sound': native.sound.normalize({'preset': 'rock'})}
        with mock.patch.object(native, 'settings', return_value=config), \
             mock.patch.object(native.b, 'run') as run, \
             mock.patch.object(native.b, 'sinks') as list_sinks, \
             mock.patch.object(native.b, 'save') as save, \
             mock.patch.object(native, 'restore_levels') as restore:
            # Normalization resolves preset-specified bands and default options.
            native.configure('sound', {'preset': 'rock'})
            # A disconnected but unchanged target is still a valid preference.
            native.configure('target', 'alsa_output.offline')
            native.configure('curve', 'boost')
            run.assert_not_called()
            list_sinks.assert_not_called()
            save.assert_not_called()
            restore.assert_not_called()

    def test_distinct_sound_still_uses_muting_restart_and_level_restore(self):
        config = {'enabled': True, 'curve': 'boost',
                  'sound': native.sound.normalize()}
        with mock.patch.object(native, 'settings', return_value=config), \
             mock.patch.object(native.b, 'run') as run, \
             mock.patch.object(native.b, 'sinks', return_value=[sink()]), \
             mock.patch.object(native.b, 'save') as save, \
             mock.patch.object(native, 'wait_ready') as ready, \
             mock.patch.object(native, 'restore_levels') as restore:
            native.configure('sound', {'preset':'rock','eq_enabled':True})
            run.assert_any_call(['pactl','set-sink-mute','alsa_output.test','1'])
            run.assert_any_call(['systemctl','--user','restart','open-audio-bridge'], timeout=20)
            save.assert_called_once()
            ready.assert_called_once()
            restore.assert_called_once_with({'alsa_output.test':{'volume':[23000,23000],'mute':False}})
