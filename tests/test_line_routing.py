import sys,unittest,tempfile,os,copy,collections
from unittest import mock
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
try:import line_routing as lr
except ImportError:lr=None

CARD={'name':'alsa_card.realtek','properties':{'alsa.card':'2'}}
SOURCE={'index':41,'name':'alsa_input.realtek','properties':{'alsa.card':'2'},'ports':[{'name':'analog-input-linein'}],'active_port':'analog-input-linein'}
SINKS=[{'index':7,'name':'alsa_output.speakers','description':'Caixa'},{'index':8,'name':'alsa_output.usb-headset','description':'Fone USB'}]
CONFIG={'devices':{'alsa_card.realtek':{'enabled':True,'volume':52,'mute':False}}}
class Child:
 def __init__(self,owner,key):self.owner=owner;self.key=key;self.dead=False
 def poll(self):return 0 if self.dead else None
 def terminate(self):self.dead=True;self.owner.active.pop(self.key,None)
 def wait(self,timeout=None):return 0
 def kill(self):self.terminate()
class Graph:
 def __init__(self):self.active={};self.counter=0;self.adjustments=[]
 def spawn(self,route):
  self.counter+=1;key=self.counter;self.active[key]=dict(route);return Child(self,key)
 def adjust(self,child,route):self.active[child.key].update(volume=route['volume'],mute=route['mute']);self.adjustments.append(child.key);return True

class RouteEvents:
 def __init__(self):self.events=None
 def poll(self, now):return self.events
 def close(self):pass

class LineState:
 def __init__(self):
  self.config=copy.deepcopy(CONFIG);self.cards=[copy.deepcopy(CARD)];self.sources=[copy.deepcopy(SOURCE)]
  self.sinks=copy.deepcopy(SINKS);self.default=SINKS[0]['name'];self.queries=collections.Counter()
 def read_config(self):return copy.deepcopy(self.config)
 def _json(self,kind):self.queries[kind]+=1;return copy.deepcopy(getattr(self,kind))
 def _checked(self,args):
  self.queries['default']+=1;return mock.Mock(stdout=self.default)
 def prepare_capture(self,card,source):pass

class PollerTests(unittest.TestCase):
 def setUp(self):
  self.assertTrue(hasattr(lr,'RoutingPoller'),'Subscription-aware routing poller is missing')
  self.state=LineState();self.events=RouteEvents();self.graph=Graph()
  self.controller=lr.Controller(self.graph.spawn,self.graph.adjust)
  self.poller=lr.RoutingPoller(self.controller,self.events,fallback=1.2)
  import line_monitor as lm
  self.original=[]
  for method in ('read_config','_json','_checked','prepare_capture'):
   p=mock.patch.object(lm,method,getattr(self.state,method));p.start();self.addCleanup(p.stop)
  self.assertIn('alsa_card.realtek',self.poller.tick(0)['routes'])
  self.state.queries.clear();self.graph.adjustments.clear()
  self.events.events=set()
 def test_no_expensive_queries_while_steady_before_bounded_fallback(self):
  for now in (.3,.6,.9):
   self.poller.tick(now)
  self.assertFalse(self.state.queries)
  self.assertFalse(self.graph.adjustments)
  self.poller.tick(1.2)
  self.assertEqual(self.state.queries,dict(cards=1,sources=1,sinks=1,default=1))
  self.assertEqual(len(self.graph.adjustments),1)
 def test_wheel_sink_change_does_not_rebuild_route_or_adjust_stream(self):
  self.events.events={('change','sink')}
  self.poller.tick(.3)
  self.assertEqual(self.state.queries,dict(sinks=1))
  self.assertFalse(self.graph.adjustments)
  self.assertEqual(self.graph.counter,1)
 def test_sink_and_monitor_source_volume_events_do_not_query_cards_or_default(self):
  self.events.events={('change','sink'),('change','source')}
  self.poller.tick(.3)
  self.assertEqual(self.state.queries,dict(sinks=1,sources=1))
  self.assertFalse(self.graph.adjustments)
  self.assertEqual(self.graph.counter,1)
 def test_line_settings_and_stream_change_applied_immediately_without_topology_poll(self):
  self.state.config['devices']['alsa_card.realtek'].update(volume=12,mute=True,gain_db=3)
  self.events.events={('change','sink-input')}
  self.poller.tick(.3)
  self.assertFalse(self.state.queries)
  self.assertEqual(self.graph.counter,1)
  self.assertEqual(next(iter(self.graph.active.values()))['volume'],12)
  self.assertTrue(next(iter(self.graph.active.values()))['mute'])
 def test_default_and_source_events_recreate_route_or_disconnect_without_waiting_for_fallback(self):
  self.state.default=SINKS[1]['name'];self.events.events={('change','server')}
  result=self.poller.tick(.3)
  self.assertEqual(result['routes']['alsa_card.realtek']['sink'],SINKS[1]['name'])
  self.assertEqual(self.graph.counter,2)
  self.state.sources=[];self.events.events={('remove','source')}
  result=self.poller.tick(.6)
  self.assertFalse(result['routes']);self.assertFalse(self.graph.active)
 def test_exited_loopback_recovers_even_without_event(self):
  self.controller.children['alsa_card.realtek'][0].dead=True
  self.poller.tick(.3)
  self.assertEqual(self.graph.counter,2)
  self.assertFalse(self.state.queries)
 def test_dead_subscription_preserves_old_authoritative_poll_rate(self):
  self.events.events=None
  self.poller.tick(.3);self.poller.tick(.6)
  self.assertEqual(self.state.queries,dict(cards=2,sources=2,sinks=2,default=2))
 def test_unrelated_client_events_do_not_create_query_feedback(self):
  self.events.events={('new','client'),('remove','client'),('change','source-output')}
  self.poller.tick(.3)
  self.assertFalse(self.state.queries)
  self.assertFalse(self.graph.adjustments)
 def test_unconnected_stream_is_retried_at_fast_cadence_without_polling_all_devices(self):
  self.controller.adjust=mock.Mock(side_effect=[False,True])
  self.events.events={('new','sink-input')}
  self.assertFalse(self.poller.tick(.3)['routes'])
  self.events.events=set()
  self.assertIn('alsa_card.realtek',self.poller.tick(.6)['routes'])
  self.assertEqual(self.controller.adjust.call_count,2)
  self.assertFalse(self.state.queries)
 def test_source_recreation_with_same_index_reprepares_but_unrelated_hotplug_does_not(self):
  self.state.sources[0]['properties']['object.serial']='56'
  self.events.events={('change','source')}
  self.poller.tick(.3)
  import line_monitor as lm
  with mock.patch.object(lm,'prepare_capture') as prepare:
   self.state.sources.append(dict(SOURCE,name='alsa_input.unrelated',index=99,
                                  properties={'alsa.card':'8','object.serial':'90'}))
   self.events.events={('new','source')}
   self.poller.tick(.6)
   prepare.assert_not_called()
   self.state.sources[0]['properties']['object.serial']='57'
   self.events.events={('remove','source'),('new','source')}
   self.poller.tick(.9)
   prepare.assert_called_once()
 def test_revision_monitor_avoids_rehash_and_detects_same_size_mtime_replacement(self):
  with tempfile.TemporaryDirectory() as root:
   p=Path(root)/'route.py';p.write_text('old');stamp=p.stat().st_mtime_ns
   with mock.patch.object(lr,'implementation_revision',wraps=lr.implementation_revision) as revision:
    monitor=lr.RevisionMonitor(paths=[p],interval=2)
    self.assertFalse(monitor.changed(.3));self.assertFalse(monitor.changed(.6))
    self.assertEqual(revision.call_count,1)
    p.write_text('new');os.utime(p,ns=(stamp,stamp))
    self.assertTrue(monitor.changed(.9))
    self.assertEqual(revision.call_count,2)

class RoutingTests(unittest.TestCase):
 def setUp(self):self.assertIsNotNone(lr,'Default-output Line-in routing is not implemented')
 def routes(self,default='alsa_output.speakers',sources=None,config=None):return lr.desired_routes(config or CONFIG,[CARD],sources if sources is not None else [SOURCE],SINKS,default)
 def test_source_is_explicit_line_input_and_output_is_current_default(self):
  self.assertEqual(self.routes()['alsa_card.realtek']['sink'],'alsa_output.speakers')
  r=self.routes('alsa_output.usb-headset')['alsa_card.realtek']
  self.assertEqual(r['sink'],'alsa_output.usb-headset');self.assertEqual(r['source'],'alsa_input.realtek')
  self.assertEqual(r['volume'],52)
  mic=dict(SOURCE,name='alsa_input.microphone',active_port='analog-input-rear-mic')
  self.assertEqual(self.routes(sources=[mic]),{})
  self.assertEqual(self.routes(default='missing'),{})
 def test_default_change_removes_old_route_and_keeps_only_new_output(self):
  g=Graph();c=lr.Controller(g.spawn,g.adjust)
  c.update(self.routes());self.assertEqual([x['sink']for x in g.active.values()],['alsa_output.speakers'])
  c.update(self.routes('alsa_output.usb-headset'));self.assertEqual([x['sink']for x in g.active.values()],['alsa_output.usb-headset'])
  c.update({});self.assertEqual(g.active,{})
 def test_volume_mute_do_not_restart_stream_and_recreated_source_recovers(self):
  g=Graph();c=lr.Controller(g.spawn,g.adjust);r=self.routes();c.update(r)
  r['alsa_card.realtek'].update(volume=0,mute=True);c.update(r)
  self.assertEqual(g.counter,1);self.assertEqual(next(iter(g.active.values()))['volume'],0);self.assertTrue(next(iter(g.active.values()))['mute'])
  changed=dict(SOURCE,index=99);c.update(self.routes(sources=[changed]));self.assertEqual(g.counter,2);self.assertEqual(len(g.active),1)
  c.close();self.assertEqual(g.active,{})
 def test_disconnected_line_never_falls_back_to_headset_microphone(self):
  self.assertEqual(self.routes(sources=[]),{})
  disabled={'devices':{'alsa_card.realtek':dict(CONFIG['devices']['alsa_card.realtek'],enabled=False)}}
  self.assertEqual(self.routes(config=disabled),{})
 def test_fixed_output_ignores_default_and_waits_if_selected_device_is_missing(self):
  config={'devices':{'alsa_card.realtek':dict(CONFIG['devices']['alsa_card.realtek'],target='alsa_output.usb-headset')}}
  self.assertEqual(self.routes(config=config)['alsa_card.realtek']['sink'],'alsa_output.usb-headset')
  config['devices']['alsa_card.realtek']['target']='alsa_output.disconnected'
  self.assertEqual(self.routes(config=config),{})
 def test_activated_profile_prepares_new_source_before_caching_it(self):
  import line_monitor as lm
  self.assertTrue(hasattr(lr,'prepare_sources'),'Profile/source preparation is not independently verifiable')
  hardware={'source':None,'direct_monitor':True,'capture_ready':False}
  def prepare(card,source):
   if source is None:hardware['source']=dict(SOURCE,index=99)
   else:hardware.update(direct_monitor=False,capture_ready=True)
  with mock.patch.object(lm,'prepare_capture',prepare),mock.patch.object(lm,'_json',lambda kind:[hardware['source']]):
   cache={};sources=lr.prepare_sources(CONFIG,[CARD],[],cache)
  self.assertFalse(hardware['direct_monitor']);self.assertTrue(hardware['capture_ready'])
  self.assertEqual(sources[0]['index'],99);self.assertEqual(cache['alsa_card.realtek'],('2',99))
 def test_playback_gain_uses_pulse_cubic_scale_and_zero_stays_silent(self):
  self.assertTrue(hasattr(lr,'playback_level'),'Playback gain is missing')
  self.assertEqual(lr.playback_level({'volume':50,'gain_db':0}),32768)
  # +6.0206 dB doubles amplitude: the Pulse volume value rises by cube root 2.
  self.assertEqual(lr.playback_level({'volume':50,'gain_db':6.020599913279624}),41285)
  self.assertEqual(lr.playback_level({'volume':0,'gain_db':18}),0)
 def test_all_routes_share_one_stream_snapshot_after_spawn(self):
  import line_monitor as lm
  self.assertTrue(hasattr(lr,'StreamAdjuster'))
  r=self.routes()['alsa_card.realtek']
  routes={r['identity']:r, 'second':dict(r,identity='second')}
  streams=[{'index':index,'sink':r['sink_index'],'mute':r['mute'],
            'properties':{'node.name':'output.'+lr._name(identity)},
            'volume':{'L':{'value':lr.playback_level(r)},'R':{'value':lr.playback_level(r)}}}
           for index,identity in enumerate(routes)]
  adjuster=lr.StreamAdjuster();g=Graph()
  controller=lr.Controller(g.spawn,adjuster,begin_adjust=adjuster.reset)
  with mock.patch.object(lm,'_json',return_value=streams) as read,mock.patch.object(lm,'_checked') as write:
   self.assertTrue(all(controller.update(routes).values()))
   self.assertEqual(read.call_count,1)
   self.assertTrue(all(controller.update(routes).values()))
   self.assertEqual(read.call_count,2)
   write.assert_not_called()
 def test_update_detection_uses_contents_even_with_preserved_size_and_mtime(self):
  self.assertTrue(hasattr(lr,'implementation_revision'),'Active daemon cannot detect installed code updates')
  with tempfile.TemporaryDirectory() as root:
   p=Path(root)/'route.py';p.write_text('old');stamp=p.stat().st_mtime_ns
   before=lr.implementation_revision([p]);p.write_text('new');os.utime(p,ns=(stamp,stamp))
   self.assertNotEqual(lr.implementation_revision([p]),before)
   p.unlink();self.assertIsNone(lr.implementation_revision([p]))

if __name__=='__main__':unittest.main()
