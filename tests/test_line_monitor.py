import json,sys,subprocess,unittest,tempfile
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
try:import line_monitor as lm
except ImportError:lm=None

LINE="""Simple mixer control 'Line',0
  Capabilities: pvolume pswitch
  Front Left: Playback 16 [52%] [-10.50dB] [on]
  Front Right: Playback 16 [52%] [-10.50dB] [on]
"""
MIX="""Simple mixer control 'Loopback Mixing',0
  Capabilities: enum
  Items: 'Disabled' 'Enabled'
  Item0: 'Enabled'
"""
class Hardware:
 def __init__(self):self.index='2';self.volume=52;self.mute=False;self.enabled=True;self.writes=[]
 def run(self,args,**kwargs):
  if args==['pactl','--format=json','list','sinks']:return subprocess.CompletedProcess(args,0,json.dumps([{'name':'alsa_output.usb-headset','description':'(null)','properties':{'node.nick':'HyperX Cloud Flight Wireless'}},{'name':'alsa_output.realtek','description':'Alto-falantes','properties':{}}]),'')
  if args==['pactl','--format=json','list','cards']:
   return subprocess.CompletedProcess(args,0,json.dumps([{'name':'alsa_card.pci-realtek','properties':{'alsa.card':self.index,'device.description':'Realtek'}}]),'')
  if args[:3]!=['amixer','-c',self.index]:raise AssertionError(args)
  if args[3:] == ['sget','Line']:
   out=LINE.replace('[52%]',f'[{self.volume}%]').replace('[on]','[off]' if self.mute else '[on]')
  elif args[3:]==['sget','Loopback Mixing']:out=MIX.replace("Item0: 'Enabled'",f"Item0: '{'Enabled' if self.enabled else 'Disabled'}'")
  elif args[3:5]==['sset','Line']:
   self.writes.append(args)
   for arg in args[5:]:
    if arg.endswith('%'):self.volume=int(arg[:-1])
    elif arg in ('mute','unmute'):self.mute=arg=='mute'
    else:raise AssertionError(args)
   out=''
  elif args[3:5]==['sset','Loopback Mixing']:
   self.writes.append(args);self.enabled=args[5]=='Enabled';out=''
  else:raise AssertionError(args)
  return subprocess.CompletedProcess(args,0,out,'')

class LineMonitorTests(unittest.TestCase):
 def setUp(self):
  self.assertIsNotNone(lm,'ALSA Line monitoring adapter has not been implemented')
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
  patch=mock.patch.object(lm,'CONFIG',Path(self.temp.name)/'line.json',create=True);patch.start();self.addCleanup(patch.stop)
  patch=mock.patch.object(lm,'RUNTIME',Path(self.temp.name)/'runtime.json',create=True);patch.start();self.addCleanup(patch.stop)
  patch=mock.patch.object(lm,'_ensure_service',lambda:None,create=True);patch.start();self.addCleanup(patch.stop)
 def test_reads_playback_not_capture_without_mutating_hardware(self):
  h=Hardware()
  with mock.patch.object(lm.subprocess,'run',h.run):s=lm.status()
  self.assertEqual(s['devices'],[{'id':'alsa_card.pci-realtek','description':'Realtek','volume':52,'mute':False,'enabled':True}]);self.assertEqual(h.writes,[])
 def test_populated_output_list_uses_device_labels_without_shadowing_formatter(self):
  h=Hardware()
  with mock.patch.object(lm.subprocess,'run',h.run):s=lm.status()
  self.assertEqual(s['outputs'],[{'name':'alsa_output.usb-headset','description':'HyperX Cloud Flight Wireless'},{'name':'alsa_output.realtek','description':'Alto-falantes'}])
 def test_slider_mute_and_route_are_independent_and_zero_is_valid(self):
  h=Hardware()
  with mock.patch.object(lm.subprocess,'run',h.run):
   lm.apply({'id':'alsa_card.pci-realtek','volume':0});self.assertEqual(lm.status()['devices'][0]['volume'],0);self.assertTrue(h.enabled);self.assertFalse(h.mute);self.assertEqual(h.volume,52)
   lm.apply({'id':'alsa_card.pci-realtek','mute':True});self.assertTrue(lm.status()['devices'][0]['mute']);self.assertTrue(h.enabled)
   lm.apply({'id':'alsa_card.pci-realtek','enabled':False});self.assertFalse(lm.status()['devices'][0]['enabled'])
 def test_renumbered_card_resolves_by_identity_and_invalid_payload_never_writes(self):
  h=Hardware();h.index='7'
  with mock.patch.object(lm.subprocess,'run',h.run):
   lm.apply({'id':'alsa_card.pci-realtek','volume':48});self.assertEqual(lm.status()['devices'][0]['volume'],48);self.assertEqual(h.volume,52)
   before=len(h.writes)
   for value in [-1,101,float('nan'),True,'50%']:
    with self.assertRaises(ValueError):lm.apply({'id':'alsa_card.pci-realtek','volume':value})
   for payload in [{'id':'missing','volume':10},{'id':'alsa_card.pci-realtek','mute':'false'},{'id':'alsa_card.pci-realtek','enabled':1},{'id':'alsa_card.pci-realtek','capture':50},{'id':'alsa_card.pci-realtek','target':None},{'id':'alsa_card.pci-realtek','target':'bad\nname'}]:
    with self.assertRaises(ValueError):lm.apply(payload)
   self.assertEqual(len(h.writes),before)
 def test_unsupported_or_failed_control_read_does_not_invent_a_muted_device(self):
  h=Hardware()
  def run(args,**kw):
   if args[0]=='amixer':return subprocess.CompletedProcess(args,1,'','no control')
   return h.run(args,**kw)
  with mock.patch.object(lm.subprocess,'run',run):self.assertEqual(lm.status()['devices'],[])
 def test_reactivates_capture_with_real_pactl_profile_map(self):
  card={'name':'alsa_card.pci-realtek','properties':{'alsa.card':'2'},'profiles':{'off':{},'output:analog-stereo':{},'output:analog-stereo+input:analog-stereo':{}}}
  hardware={'profile':'output:analog-stereo'}
  def run(args,**kw):
   if args==['pactl','set-card-profile','alsa_card.pci-realtek','output:analog-stereo+input:analog-stereo']:
    hardware['profile']=args[-1];return subprocess.CompletedProcess(args,0,'','')
   raise AssertionError(args)
  with mock.patch.object(lm.subprocess,'run',run):lm.prepare_capture(card,None)
  self.assertEqual(hardware['profile'],'output:analog-stereo+input:analog-stereo')
 def test_first_disable_stops_inherited_hardware_monitoring(self):
  h=Hardware()
  with mock.patch.object(lm.subprocess,'run',h.run):
   lm.apply({'id':'alsa_card.pci-realtek','enabled':False})
   self.assertFalse(lm.status()['devices'][0]['enabled'])
  self.assertFalse(h.enabled,'Hardware monitor stayed audible after the GUI switched it off')
 def test_playback_gain_is_saved_without_changing_adc_or_hardware_volume(self):
  h=Hardware()
  with mock.patch.object(lm.subprocess,'run',h.run):
   lm.apply({'id':'alsa_card.pci-realtek','gain_db':6})
   self.assertEqual(lm.status()['devices'][0]['gain_db'],6)
   for gain in [True,-1,19,float('inf'),float('nan'),'6']:
    with self.assertRaises(ValueError):lm.apply({'id':'alsa_card.pci-realtek','gain_db':gain})
  self.assertEqual(h.writes,[])

if __name__=='__main__':unittest.main()
