import sys,unittest,tempfile,os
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
 def adjust(self,child,route):self.active[child.key].update(volume=route['volume'],mute=route['mute']);self.adjustments.append(child.key)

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
 def test_update_detection_uses_contents_even_with_preserved_size_and_mtime(self):
  self.assertTrue(hasattr(lr,'implementation_revision'),'Active daemon cannot detect installed code updates')
  with tempfile.TemporaryDirectory() as root:
   p=Path(root)/'route.py';p.write_text('old');stamp=p.stat().st_mtime_ns
   before=lr.implementation_revision([p]);p.write_text('new');os.utime(p,ns=(stamp,stamp))
   self.assertNotEqual(lr.implementation_revision([p]),before)
   p.unlink();self.assertIsNone(lr.implementation_revision([p]))

if __name__=='__main__':unittest.main()
