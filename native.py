#!/usr/bin/env python3
"""DSP inside real output nodes; KDE remains the owner of routing and volume."""
from pathlib import Path
import argparse,ast,copy,hashlib,json,os,shutil,signal,subprocess,sys,tempfile,time
import bridge as b
import sound
import updater
import audio_routes
import support_log
import native_volume
from pulse_events import PulseEvents

RULE=b.HOME_DIR/'.config/wireplumber/wireplumber.conf.d/93-open-audio-bridge-native.conf'
DROPIN=b.HOME_DIR/'.config/systemd/user/pipewire.service.d/91-open-audio-bridge-native.conf'
BASE=b.STATE/'native-baseline.json'
OWNED=b.STATE/'native-owned.json'
READY=b.STATE/'native-ready.json'
KEY='audioconvert.filter-graph.77'
PLUGINS={s:b.HOME_DIR/f'.ladspa/liboab_native_03_{s}.so' for s in ['dynamics','volume']}
PLUGINS.update({s:b.HOME_DIR/f'.ladspa/liboab_native_06_{s}.so' for s in ['clean','music']})
# PipeWire may retain loaded LADSPA handles. Never reuse the old cinematic
# library path: the integrated dynamics uses a new clean descriptor.
PLUGINS.update({s:b.HOME_DIR/f'.ladspa/liboab_native_112_{s}.so' for s in ['clean','music']})
PLUGINS['film']=b.HOME_DIR/'.ladspa/liboab_native_113_film.so'
MARKER='# Managed by Open Audio Bridge native'
ACP_PATHS=Path(os.environ.get('XDG_CONFIG_HOME',str(b.HOME_DIR/'.config')))/'alsa-card-profile/mixer/paths'
ACP_STOCK_PATHS=Path('/usr/share/alsa-card-profile/mixer/paths')
MIXER_REVISION=2

def settings():return b.read(b.SETTINGS,{})
def sync_startup():
 config=settings();startup=config.get('autostart',True)
 b.atomic(b.AUTOSTART,b.desktop_text(True)+('' if startup else 'Hidden=true\n'))
 b.run(['systemctl','--user','enable' if startup and config.get('enabled',False) else 'disable','open-audio-bridge'],timeout=20)

def set_startup(enabled):
 if type(enabled) is not bool:raise ValueError('Preferência de inicialização inválida.')
 if not BASE.exists():raise b.BridgeError('Instale o Open Audio Bridge primeiro.')
 previous=settings();desktop=b.snapshot([b.AUTOSTART])
 try:
  b.save(b.SETTINGS,dict(previous,autostart=enabled));sync_startup()
 except Exception:
  b.save(b.SETTINGS,previous)
  try:sync_startup()
  finally:b.restore(desktop)
  raise

def resume():
 if BASE.exists() and settings().get('enabled',False):b.start_service()

def finish_install(before,running,preserve_enabled):
 desired=before.get('enabled',True) if preserve_enabled else True
 b.save(b.SETTINGS,dict(settings(),enabled=desired))
 if desired and (not preserve_enabled or running):enable()
 else:sync_startup()

def target_name(config,default):return default if config.get('target','default')=='default' else config['target']
def candidates(items):return [s for s in items if s['name'].startswith(('alsa_output.','bluez_output.')) and len(s.get('volume',{}))==2]
def selected_names(config,items):return {s['name'] for s in items if config.get('target','default')=='default' or config['target']==s['name']}
def nodes():
 return {o['info']['props']['node.name']:o for o in json.loads(b.run(['pw-dump']).stdout) if o.get('type')=='PipeWire:Interface:Node' and 'node.name' in o.get('info',{}).get('props',{})}
def params(node):
 return {k:v for obj in node.get('info',{}).get('params',{}).get('Props',[]) for k,v in zip(obj.get('params',[])[::2],obj.get('params',[])[1::2])}
class NativeSnapshots:
 """Use Pulse events to refresh snapshots without slowing the mixer guard."""
 def __init__(self,events,sink_reader=None,node_reader=None,interval=1.):
  self.events=events;self.sink_reader=sink_reader or b.sinks;self.node_reader=node_reader or nodes
  self.interval=interval;self.items=[];self.current={};self.config=None
  self.sink_time=self.node_time=float('-inf');self.identity=None;self.dirty=True;self.sinks_fresh=False

 @staticmethod
 def signature(items):
  keys=('object.serial','device.id','device.name','device.profile.name','device.bus',
        'device.bus-path','alsa.card','alsa.id','api.alsa.pcm.card')
  return tuple(sorted(((native_volume.device_key(s),s.get('index'),s.get('state'),
                       tuple(sorted(s.get('flags',[]))),
                       tuple(s.get('properties',{}).get(k) for k in keys)) for s in items),
                      key=lambda entry:entry[0]))

 def invalidate(self):
  self.dirty=True

 def read(self,config,now,force=False):
  events=self.events.poll(now)
  full=force or self.dirty or events is None or config!=self.config
  events=events or set()
  topology=any(kind in ('card','server') or (kind=='sink' and action!='change')
               for action,kind in events)
  self.sinks_fresh=full or topology or any(kind=='sink' for _,kind in events) or now-self.sink_time>=self.interval
  if self.sinks_fresh:
   self.items=candidates(self.sink_reader());self.sink_time=now
   identity=self.signature(self.items)
   topology=topology or identity!=self.identity
   self.identity=identity
  if full or topology or now-self.node_time>=self.interval:
   self.current=self.node_reader();self.node_time=now
  if config!=self.config:self.config=copy.deepcopy(config)
  self.dirty=False
  return self.items,self.current

def owns_node(node):return 'oab_native_volume:Curve' in params(node)
def serial(node):return str(node['info']['props'].get('object.serial',node['id']))
def raw_levels(sink):return [v['value'] for v in sink['volume'].values()]
def graph(curve,levels,mute,sound_config=None):
 g=b.make_graph(Path('.'),curve,sound_config)
 for node in g['nodes']:
  node['name']='oab_native_'+node['name']
  if node.get('type')=='ladspa':node['plugin']=str(PLUGINS[{'oab_clean_gain':'clean','oab_leveling_gain':'clean','oab_leveling_dialogue_gain':'clean','oab_lsp_film_gain':'film','oab_lsp_film_dialogue_gain':'film','oab_music_enhance':'music'}[node['label']]])
  if node['name']=='oab_native_volume':
   node['control'].update({'Volume L':0 if mute else levels[0]**(1/3),'Volume R':0 if mute else levels[1]**(1/3)})
 for link in g['links']:
  for end in ['input','output']:link[end]='oab_native_'+link[end]
 for direction in ['inputs','outputs']:g[direction]=['oab_native_'+x for x in g[direction]]
 for volume in g['capture.volumes']:volume['control']='oab_native_'+volume['control']
 return g

def set_props(node,value):b.run(['pw-cli','set-param',str(node['id']),'Props',json.dumps(value)])
def level_snapshot():
 return {s['name']:{'volume':raw_levels(s),'mute':s['mute']} for s in candidates(b.sinks())}
def level_store():return native_volume.LevelStore(b.STATE/'native-volume.json',native_volume.boot_id())
def seed_levels(config):
 # Called after installation or an explicit enable; preserve the live values
 # rather than replaying an older boot's snapshot during a manual operation.
 store=level_store()
 try:
  items=candidates(b.sinks());wanted=selected_names(config,items)
  for sink in items:
   if sink['name'] in wanted:store.observe(sink)
 except (b.BridgeError,OSError,ValueError):pass
def observe_levels(store,items,owned):
 # Commands such as EQ/profile changes temporarily mute the graph. Never save
 # that internal transition as the user's last listening level.
 try:
  with (b.STATE/'native.lock').open('a') as lock:
   try:b.fcntl.flock(lock,b.fcntl.LOCK_SH|b.fcntl.LOCK_NB)
   except BlockingIOError:return False
   for sink in items:
    record=owned.get(sink['name'])
    if record is not None and record.get('device_key',native_volume.device_key(sink))==native_volume.device_key(sink):store.observe(sink)
  return True
 except (OSError,ValueError):return False
def remember_restored(store,sink,prior):
 try:
  confirmed=b.sink_by_name(sink['name'])
  if confirmed and native_volume.device_key(confirmed)==native_volume.device_key(sink):store.observe(confirmed,prior)
 except (b.BridgeError,OSError,ValueError):pass
def restore_levels(levels):
 for name,level in levels.items():
  if b.sink_by_name(name):
   b.run(['pactl','set-sink-volume',name]+[str(v) for v in level['volume']])
   b.run(['pactl','set-sink-mute',name,'1' if level['mute'] else '0'])
def resolved_sink():
 name=target_name(settings(),b.default_sink());s=b.sink_by_name(name)
 if not s or not candidates([s]):raise b.BridgeError('A saída selecionada não está disponível em estéreo.')
 return s

def set_volume(value):
 p=b.validate_percent(value);s=resolved_sink();values=raw_levels(s);values=values if any(values) else [1]*len(values);largest=max(values)
 b.run(['pactl','set-sink-volume',s['name']]+b.raw_volume_args(p,[v/largest for v in values]))
def set_mute(flag):b.run(['pactl','set-sink-mute',resolved_sink()['name'],'1' if flag else '0'])

def status():
 try:
  config=settings();items=candidates(b.sinks());default=b.default_sink();target=target_name(config,default)
  sink=next((s for s in items if s['name']==target),None);ready=b.read(READY,{})
  return {'installed':config.get('routing')=='native','routing':'native','version':b.VERSION,'sound':sound.normalize(config.get('sound')),'updates':updater.status(),'autostart':config.get('autostart',True),'curve':config.get('curve','boost'),'enabled':config.get('enabled',False),'target':config.get('target','default'),'resolved_target':target,'resolved_description':b.device_description(sink) if sink else target,'default':default,'connected':sink is not None,'playing':b.playback_present(sink),'active':bool(config.get('enabled') and target in ready.get('attached',[])),'volume':round(b.percent_of(sink),1) if sink else 0,'mute':sink['mute'] if sink else False,'devices':[{'name':s['name'],'description':b.device_description(s)} for s in items],'error':ready.get('error','')}
 except b.BridgeError as e:return {'routing':'native','installed':BASE.exists(),'autostart':settings().get('autostart',True),'enabled':False,'active':False,'devices':[],'error':str(e),'version':b.VERSION}

def attach(node,sink,curve,owned,sound_config=None,prior=None):
 name=sink['name']
 if 'HW_VOLUME_CTRL' in sink.get('flags',[]):raise b.BridgeError('A saída '+b.device_description(sink)+' ainda exige preparação do controle nativo.')
 extra=[key for key,value in params(node).items() if (':' in key and not key.startswith('oab_native_')) or (key.startswith('audioconvert.filter-graph') and key!='audioconvert.filter-graph.disable' and bool(value))]
 if extra:raise b.BridgeError('Existe outro processamento nesta saída; ele foi preservado: '+name)
 prior=prior if prior is not None else {'volume':raw_levels(sink),'mute':sink['mute']}
 # Persist ownership before touching a node, so ExecStopPost can recover failures.
 owned[name]={'id':node['id'],'serial':serial(node),'boot':native_volume.boot_id(),'device_key':native_volume.device_key(sink),'curve':curve,'sound':sound.normalize(sound_config)};b.save(OWNED,owned)
 b.run(['pactl','set-sink-mute',name,'1'])
 try:
  set_props(node,{'params':[KEY,json.dumps(graph(curve,[(v/65536)**3 for v in prior['volume']],prior['mute'],sound_config))]})
  set_props(node,{'channelVolumes':[(v/65536)**3 for v in prior['volume']],'mute':prior['mute']})
 finally:restore_levels({name:prior})

def detach(node,sink):
 prior={'volume':raw_levels(sink),'mute':sink['mute']}
 b.run(['pactl','set-sink-mute',sink['name'],'1'])
 try:
  set_props(node,{'params':[KEY,'']})
  # The graph previously consumed channelVolumes; return volume ownership to channelmix.
  set_props(node,{'channelVolumes':[(v/65536)**3 for v in prior['volume']],'softVolumes':[(v/65536)**3 for v in prior['volume']],'mute':prior['mute'],'softMute':prior['mute']})
 finally:restore_levels({sink['name']:prior})

def recover():
 owned=b.read(OWNED,{})
 if not owned:return
 current=nodes();sinks={s['name']:s for s in candidates(b.sinks())};boot=native_volume.boot_id()
 for name,record in list(owned.items()):
  node=current.get(name)
  # PipeWire serial IDs may repeat after a reboot. A stale ownership record
  # must not detach a newly-created node or write its temporary startup level.
  same_boot=bool(boot and record.get('boot')==boot)
  if node and serial(node)==record['serial'] and name in sinks and (same_boot or owns_node(node)):detach(node,sinks[name])
  owned.pop(name,None);b.save(OWNED,owned)
 READY.unlink(missing_ok=True)

def restore_rule():
 baseline=b.read(BASE,{})
 if str(RULE) in baseline.get('files',{}):b.restore({str(RULE):baseline['files'][str(RULE)]})
def wait_policy_devices(levels):
 deadline=time.monotonic()+8;stable=0
 while time.monotonic()<deadline:
  if b.run(['systemctl','--user','is-failed','wireplumber'],check=False).returncode==0:raise b.BridgeError('O gerenciador de áudio não iniciou; restaurando a configuração anterior.')
  try:stable=stable+1 if set(levels)<=set(level_snapshot()) else 0
  except (b.BridgeError,ValueError,OSError):stable=0
  if stable>=2:break
  time.sleep(.1)

def restart_policy(levels):
 # Guarda a escolha da pessoa, não a saída provisória usada enquanto ela está desconectada.
 default=b.chosen_sink();routes=audio_routes.snapshot()
 support_log.event(f'reiniciando o controle de áudio; {support_log.audio()}')
 b.run(['systemctl','--user','restart','wireplumber'],timeout=20)
 wait_policy_devices(levels)
 restore_levels(levels)
 b.choose_sink(default)
 audio_routes.restore(routes)

def restart_audio_server(levels):
 # Only needed if the running server lacks the required LADSPA search path.
 # Preserve levels and default microphone before it destroys the old IDs.
 routes=audio_routes.snapshot()
 b.run(['systemctl','--user','restart','pipewire','pipewire-pulse','wireplumber'],timeout=25)
 wait_policy_devices(levels);restore_levels(levels);audio_routes.restore(routes)

def card_for_sink(sink,cards):
 props=sink.get('properties',{})
 return next((card for card in cards if card.get('name')==props.get('device.name') or (props.get('device.id') is not None and str(card.get('properties',{}).get('object.id'))==str(props['device.id']))),None)

def publish_paths(prepared):
 import native_mixer
 baseline=b.read(BASE,{})
 if 'files' not in baseline:raise b.BridgeError('Registro de restauração ausente.')
 for filename,source in native_mixer.prepared_paths(prepared).items():
  target=ACP_PATHS/filename
  if str(target) not in baseline['files']:
   if target.exists() or target.is_symlink():raise b.BridgeError('Perfil de áudio desconhecido preservado: '+str(target))
   baseline['files'].update(b.snapshot([target]));b.save(BASE,baseline)
  b.atomic(target,source.read_text())

def validate_mixers(config):
 for item in config.get('mixer_cards',{}).values():
  profile=Path(item.get('profile',''))
  if not profile.is_file() or not profile.resolve().is_relative_to((b.APP/'mixer').resolve()):raise b.BridgeError('Perfil de áudio preparado ausente ou fora da instalação; operação cancelada: '+str(profile))


def mixer_policy(config,name):
 # Keep the already deployed compatibility choice unless the user requests
 # the original unity/maximum behavior for this individual physical device.
 policy=config.get('mixer_policies',{}).get(name,'reserve')
 if policy not in ('reserve','unity'):raise ValueError('Modo do mixer físico inválido.')
 return policy

def mixer_current(config,name,managed):
 return managed is not None and managed.get('revision')==MIXER_REVISION and managed.get('policy','reserve')==mixer_policy(config,name)

def pending_mixers(config,items):
 """Include old managed cards, even though their software-volume flag is set."""
 known=config.get('mixer_cards',{})
 stale=any(not mixer_current(config,name,item) for name,item in known.items())
 pending=[]
 for sink in candidates(items):
  if not sink['name'].startswith('alsa_output.'):continue
  name=sink.get('properties',{}).get('device.name');managed=known.get(name)
  if 'HW_VOLUME_CTRL' in sink.get('flags',[]) or (managed is not None and not mixer_current(config,name,managed)) or (not name and stale):
   pending.append(sink['name'])
 return tuple(sorted(pending))


def prepare_mixers():
 """Prepare or migrate playback mixer paths using the live hardware's raw steps."""
 import native_mixer
 config=settings();previous=json.loads(json.dumps(config));rule_before=b.snapshot([RULE]);known=config.get('mixer_cards',{})
 validate_mixers(config)
 if RULE.exists() and not RULE.read_text().startswith(MARKER):raise b.BridgeError('Regra nativa desconhecida foi preservada.')
 cards=json.loads(b.run(['pactl','-f','json','list','cards']).stdout)
 seen=set();publish=[];changed_cards=set();items=candidates(b.sinks())
 for sink in items:
  if not sink['name'].startswith('alsa_output.'):continue
  if sink['name'] not in pending_mixers(config,[sink]):continue
  card=card_for_sink(sink,cards)
  if not card:
   if 'HW_VOLUME_CTRL' in sink.get('flags',[]):raise b.BridgeError('Não consegui identificar a placa de '+b.device_description(sink))
   continue # A disappearing/non-local sink cannot be safely migrated yet.
  props=card['properties'];name=props.get('device.name')
  if not name:raise b.BridgeError('A placa não informa um identificador estável.')
  if name in seen:continue
  seen.add(name);managed=known.get(name)
  if mixer_current(config,name,managed):continue
  policy=mixer_policy(config,name);same_policy=managed is not None and managed.get('policy','reserve')==policy
  if managed is None and 'HW_VOLUME_CTRL' not in sink.get('flags',[]):continue
  # Probe, never write or guess a device's physical volume. If a card has
  # temporarily disappeared, retain its working profile and retry on reconnect.
  try:steps=native_mixer.reserved_playback_steps(str(props.get('api.alsa.card',props.get('alsa.card',''))))
  except OSError as exc:
   print('ALSA: '+str(exc),file=sys.stderr,flush=True);steps=None
  if managed is not None and steps is None:continue
  if managed is not None and not steps and same_policy:
   known[name]=dict(managed,revision=MIXER_REVISION);continue
  if steps is not None and policy=='unity':steps={key:raw+1 for key,raw in steps.items()}
  # The card currently reports OUR profile, not its original ACP profile.
  profile_name=managed['source'] if managed is not None else props.get('device.profile-set','default.conf')
  try:profile=native_mixer.find_profile(profile_name)
  except FileNotFoundError as exc:
   if managed is None:raise
   print('Perfil ALSA original indisponível; mantendo o perfil atual: '+str(exc),file=sys.stderr,flush=True);continue
  if profile.is_relative_to((b.APP/'mixer').resolve()):raise b.BridgeError('Perfil ALSA original não identificado: '+str(profile))
  # Use a fresh namespace for a migration; never overwrite the profile still
  # referenced by running devices. Rollback can restore the old rule verbatim.
  token=hashlib.sha256(name.encode()).hexdigest()[:16]
  folder=b.APP/'mixer'/(token+f'-v{MIXER_REVISION}'+('-unity' if policy=='unity' else '') if steps is not None else token)
  applied=set()
  try:prepared=native_mixer.prepare_profile(profile,folder,ACP_STOCK_PATHS,steps=steps,applied=applied)
  except FileNotFoundError as exc:
   if managed is None:raise
   print('Caminho ALSA original indisponível; mantendo o perfil atual: '+str(exc),file=sys.stderr,flush=True);continue
  if managed is not None and not applied and same_policy:
   known[name]=dict(managed,revision=MIXER_REVISION);continue
  publish.append(prepared);changed_cards.add(name)
  known[name]={'profile':str(prepared),'source':str(profile),'policy':policy}
  if steps is not None:known[name]['revision']=MIXER_REVISION
 config['mixer_cards']=known
 rules=[{'matches':[{'device.name':name}],'actions':{'update-props':{'device.profile-set':item['profile']}}} for name,item in known.items()]
 content=MARKER+'\nmonitor.alsa.rules = '+json.dumps(rules,indent=2)+'\n'
 if RULE.exists() and RULE.read_text()==content:
  if config!=previous:b.save(b.SETTINGS,config)
  return False
 path_targets=[ACP_PATHS/filename for prepared in publish for filename in native_mixer.prepared_paths(prepared)]
 if path_targets:
  baseline=b.read(BASE,{})
  if 'files' not in baseline:raise b.BridgeError('Registro de restauração ausente.')
  for path in path_targets:
   if str(path) not in baseline['files'] and (path.exists() or path.is_symlink()):raise b.BridgeError('Perfil de áudio desconhecido preservado: '+str(path))
 paths_before=b.snapshot([BASE,*path_targets]) if path_targets else {}
 levels=level_snapshot()
 # Mute outputs during the transition and snapshot the routes and levels.
 # The original rule and files remain recoverable if the new profile fails.
 policy_changed=False
 try:
  for prepared in publish:publish_paths(prepared)
  for name in levels:b.run(['pactl','set-sink-mute',name,'1'])
  b.atomic(RULE,content)
  policy_changed=True;b.save(b.SETTINGS,config)
  restart_policy(levels)
  # A rejected mixer profile must not silently remove a connected output.
  # Physical unplugging during the restart is allowed; the next arrival
  # will use the newly prepared profile as usual.
  if changed_cards:
   remaining={s['name'] for s in candidates(b.sinks())}
   missing=[]
   for sink in items:
    if sink['name'] in remaining:continue
    card=card_for_sink(sink,cards)
    name=card.get('properties',{}).get('device.name') if card else None
    if name in changed_cards:missing.append((sink['name'],name))
   if missing:
    connected={c.get('properties',{}).get('device.name') for c in json.loads(b.run(['pactl','-f','json','list','cards']).stdout)}
    rejected=[name for name,card in missing if card in connected]
    if rejected:raise b.BridgeError('O perfil de áudio não restaurou a saída: '+', '.join(rejected))
 except Exception:
  b.restore(paths_before);b.restore(rule_before);b.save(b.SETTINGS,previous)
  if policy_changed:restart_policy(levels)
  raise
 finally:restore_levels(levels)
 return True

def set_mixer_policy(name,policy):
 if not isinstance(name,str) or not name.startswith('alsa_card.') or policy not in ('reserve','unity'):
  raise ValueError('Modo do mixer físico inválido.')
 previous=settings()
 if name not in previous.get('mixer_cards',{}) and not any(s.get('properties',{}).get('device.name')==name for s in candidates(b.sinks())):
  raise b.BridgeError('Dispositivo físico desconhecido.')
 candidate=dict(previous,mixer_policies=dict(previous.get('mixer_policies',{}),**{name:policy}))
 b.save(b.SETTINGS,candidate)
 try:
  if previous.get('enabled'):prepare_mixers()
 except Exception:
  b.save(b.SETTINGS,previous);raise

def prepare_mixers_daemon():
 # UI commands and the installer hold this same exclusive lock. Do not race
 # their configuration snapshots, and do not block the service's ready signal.
 with (b.STATE/'native.lock').open('a') as lock:
  try:b.fcntl.flock(lock,b.fcntl.LOCK_EX|b.fcntl.LOCK_NB)
  except BlockingIOError:return False
  prepare_mixers()
 return True

def mixer_guard_profile(sink,node,record,config):
 # The guard follows only a graph this service currently owns. Its backend
 # independently validates USB/HID topology, the active ACP path and ALSA step.
 if not config.get('enabled') or not record or not node:return None
 name=sink.get('name')
 if not isinstance(name,str) or not name.startswith('alsa_output.') or config.get('target','default') not in ('default',name):return None
 if 'HW_VOLUME_CTRL' in sink.get('flags',[]) or not owns_node(node):return None
 if record.get('serial')!=serial(node) or record.get('device_key')!=native_volume.device_key(sink):return None
 return config.get('mixer_cards',{}).get(sink.get('properties',{}).get('device.name'))

def repair_mixer_drift(guard,sink,node,record,config):
 """Re-arm a managed physical mixer without issuing a second wheel event."""
 managed=mixer_guard_profile(sink,node,record,config)
 if not managed or not guard.inspect(sink,managed):return False
 name=sink['name']
 # A hardware event can arrive during an EQ update, port switch, disable or
 # uninstall. Don't write to an obsolete mixer or race the installer.
 with (b.STATE/'native.lock').open('a') as lock:
  try:b.fcntl.flock(lock,b.fcntl.LOCK_EX|b.fcntl.LOCK_NB)
  except BlockingIOError:return False
  fresh=b.sink_by_name(name);current=nodes().get(name)
  latest=settings()
  if not fresh or mixer_guard_profile(fresh,current,record,latest)!=managed:return False
  if fresh.get('index')!=sink.get('index') or fresh.get('properties',{}).get('alsa.card')!=sink.get('properties',{}).get('alsa.card'):return False
  drift=guard.inspect(fresh,managed)
  if not drift:return False
  # Several fixed controls can form one gain chain; bound the worst case.
  jump=sum(max(0.,item.jump_db) for item in drift)
  # Ordinary wheel movement is already represented by KDE's native volume.
  # Keep that level intact. Only when restoring a large lost physical gain
  # at an already over-amplified system volume, preserve a safer listening
  # level instead of suddenly blasting the headset.
  levels=raw_levels(fresh);largest=max(levels,default=0)
  temporary_mute=False
  try:
   if jump>3.0 and not fresh['mute']:
    b.run(['pactl','set-sink-mute',name,'1']);temporary_mute=True
   if jump>=6.0 and largest>65536:
    p=min(b.MAX_VOLUME,100*largest/65536)
    curve=latest.get('curve','boost')
    safe=min(100.,b.inverse_percent(b.equivalent_percent(p,curve)*10**(-jump/60),curve))
    b.run(['pactl','set-sink-volume',name]+b.raw_volume_args(safe,[v/largest for v in levels]))
   return guard.repair(fresh,managed,drift)
  finally:
   if temporary_mute:
    confirmed=b.sink_by_name(name)
    if confirmed and confirmed.get('index')==fresh.get('index') and native_volume.device_key(confirmed)==native_volume.device_key(fresh):
     b.run(['pactl','set-sink-mute',name,'0'])

class MixerRefreshTracker:
 """Coalesce wheel/slider changes before reprogramming a cached USB gain."""
 def __init__(self):self.entries={}
 @staticmethod
 def key(sink,node,record):return (sink['name'],serial(node),native_volume.device_key(sink))
 def due(self,sink,node,record,now):
  key=self.key(sink,node,record)
  signature=(tuple(raw_levels(sink)),sink['mute'])
  item=self.entries.get(key)
  if item is None:
   self.entries[key]={'value':signature,'since':now,'last':now,'pending':True,'retry':0.,'attempts':0}
   return False
  if item['value']!=signature:
   if not item['pending']:item['since']=now
   item.update(value=signature,last=now,pending=True,retry=0.,attempts=0)
  return item['pending'] and now>=item['retry'] and (now-item['last']>=.12 or now-item['since']>=.4)
 def done(self,sink,node,record,now,success):
  item=self.entries.get(self.key(sink,node,record))
  if item is None:return
  if success or item['attempts']>=1:item['pending']=False
  else:item.update(attempts=item['attempts']+1,retry=now+.4)
 def retain(self,owned,current):
  for key in list(self.entries):
   name,sn,device=key;record=owned.get(name);node=current.get(name)
   if not record or not node or serial(node)!=sn or record.get('device_key')!=device:self.entries.pop(key,None)

def rearm_mixer_volume(guard,sink,node,record,config):
 """Resend fixed physical gain without changing the desktop's volume."""
 managed=mixer_guard_profile(sink,node,record,config)
 if not managed or sink.get('properties',{}).get('device.bus')!='usb':return False
 name=sink['name']
 with (b.STATE/'native.lock').open('a') as lock:
  try:b.fcntl.flock(lock,b.fcntl.LOCK_EX|b.fcntl.LOCK_NB)
  except BlockingIOError:return False
  fresh=b.sink_by_name(name);current=nodes().get(name);latest=settings()
  if not fresh or mixer_guard_profile(fresh,current,record,latest)!=managed:return False
  if fresh.get('index')!=sink.get('index') or fresh.get('properties',{}).get('alsa.card')!=sink.get('properties',{}).get('alsa.card'):return False
  return guard.rearm(fresh,managed)

def daemon():
 stopping=False
 def stop(*_):
  nonlocal stopping;stopping=True
 signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
 from native_mixer_guard import MixerGuard
 guard=MixerGuard();refresh=MixerRefreshTracker();events=PulseEvents();snapshots=NativeSnapshots(events)
 support_log.event(f'NolAudio {b.VERSION} iniciou; {support_log.audio()}')
 recover();owned={};last=None;last_owned=None;attempted=();retry_at=0;mixer_error='';levels=level_store();arrivals=native_volume.ArrivalTracker()
 pending=False;deferred_mixer=False
 try:
  while not stopping:
   config=settings();items,current=snapshots.read(config,time.monotonic(),force=pending or deferred_mixer)
   signature=pending_mixers(config,items);deferred_mixer=False
   if not signature:attempted=();mixer_error=''
   elif signature!=attempted or time.monotonic()>=retry_at:
    # Migrate already-prepared cards when they arrive, not only new devices
    # exposing HW_VOLUME_CTRL. Retry transient probe failures with backoff.
    try:
     if prepare_mixers_daemon():
      attempted=signature;retry_at=time.monotonic()+15
      config=settings();items,current=snapshots.read(config,time.monotonic(),force=True);mixer_error=''
     else:deferred_mixer=True;mixer_error=''
    except (b.BridgeError,ValueError,OSError) as e:
     attempted=signature;retry_at=time.monotonic()+15;mixer_error=str(e)
     # Failed migration can also recreate nodes while rolling back.
     items,current=snapshots.read(config,time.monotonic(),force=True)
   wanted=selected_names(config,items) if config.get('enabled') else set()
   # The Pulse sink can be announced before its node is visible in pw-dump.
   # Retry at the original poll cadence until both views agree.
   if wanted-current.keys():snapshots.invalidate()
   guard.retain(items)
   arrivals.retain({(native_volume.device_key(s),serial(current[s['name']])) for s in items if s['name'] in wanted and s['name'] in current})
   errors=[mixer_error] if mixer_error else [];pending=False;changed_ports=set()
   for name,record in list(owned.items()):
    node=current.get(name);sink=next((s for s in items if s['name']==name),None)
    if not node or serial(node)!=record['serial']:owned.pop(name,None)
    elif name not in wanted or record['curve']!=config.get('curve','boost') or record.get('sound')!=sound.normalize(config.get('sound')):
     if sink:
      snapshots.invalidate();detach(node,sink)
     owned.pop(name,None)
    elif sink and record.get('device_key')!=native_volume.device_key(sink):
     # A card can change its physical port without changing the PipeWire node.
     # Wait for the new route before saving or restoring its own listening level.
     if not arrivals.ready(sink,serial(node),time.monotonic()):
      pending=True;continue
     prior=levels.restore_for(sink,allow_restore=config.get('autostart',True))
     if prior is not None:
      try:
       snapshots.invalidate();b.run(['pactl','set-sink-mute',name,'1']);restore_levels({name:prior})
       remember_restored(levels,sink,prior)
      except b.BridgeError as e:
       try:restore_levels({name:{'volume':raw_levels(sink),'mute':sink['mute']}})
       except b.BridgeError:pass
       errors.append(str(e));continue
     owned[name]=dict(record,device_key=native_volume.device_key(sink));changed_ports.add(name)
   refresh.retain(owned,current)
   # Restore only the fixed playback element of an active, owned route. The
   # multimedia key itself remains under the desktop's normal volume handling.
   for sink in items:
    name=sink['name'];record=owned.get(name);node=current.get(name)
    if not record or name in changed_ports:continue
    try:
     if repair_mixer_drift(guard,sink,node,record,config):
      # Observe the corrected logical level on the next fresh snapshot.
      snapshots.invalidate();changed_ports.add(name)
      continue
     # USB audio drivers may serve a stale cached physical value when the
     # receiver has its own volume state. Resend the known target once after
     # a desktop volume adjustment; do not wait for an ALSA change event.
     if mixer_guard_profile(sink,node,record,config) and sink.get('properties',{}).get('device.bus')=='usb':
      now=time.monotonic()
      if refresh.due(sink,node,record,now):
       success=False
       try:success=rearm_mixer_volume(guard,sink,node,record,config)
       finally:refresh.done(sink,node,record,time.monotonic(),success)
    except (b.BridgeError,ValueError,OSError) as exc:errors.append('ALSA: '+str(exc))
   # Only save levels from already attached live nodes; never from a transient
   # startup snapshot or the teardown path in recover().
   # Never persist a cached sample from a temporary mute/transition
   # after the writer releases its lock. Retry a fresh read if it was busy.
   if snapshots.sinks_fresh and not observe_levels(levels,[s for s in items if s['name'] not in changed_ports],owned):
    snapshots.invalidate()
   for sink in items:
    name=sink['name'];node=current.get(name)
    if name not in wanted or name in owned or not node:continue
    # An output appearing during enable/update can be prepared once the UI
    # releases its lock. Do not fail or deadlock the in-flight ready handshake.
    if deferred_mixer and 'HW_VOLUME_CTRL' in sink.get('flags',[]):continue
    if not arrivals.ready(sink,serial(node),time.monotonic()):
     pending=True;continue
    prior=levels.restore_for(sink,allow_restore=config.get('autostart',True))
    try:
     snapshots.invalidate();attach(node,sink,config.get('curve','boost'),owned,config.get('sound'),prior=prior)
     if prior is not None:
      # Mark this boot only after successful restoration, and keep records for
      # disconnected devices until they actually arrive.
      remember_restored(levels,sink,prior)
    except b.BridgeError as e:
     errors.append(str(e))
     # Keep ownership after a partial attachment until removal succeeds.
     if name in owned:
      fresh=b.sink_by_name(name)
      if fresh:detach(node,fresh)
      owned.pop(name,None)
   if owned!=last_owned:b.save(OWNED,owned);last_owned=dict(owned)
   result={'ready':not pending,'pid':os.getpid(),'attached':sorted(owned),'error':'\n'.join(errors)}
   if result!=last:
    b.save(READY,result);last=result
    support_log.event(f"processando: {', '.join(sorted(owned)) or 'nada'}; {support_log.audio()}"+(f"; erro: {result['error']}" if errors else ''))
   time.sleep(.2)
 finally:
  try:events.close()
  finally:
   try:guard.close()
   finally:recover()

def wait_ready():
 pid=int(b.run(['systemctl','--user','show','open-audio-bridge','--property=MainPID','--value']).stdout.strip() or 0)
 deadline=time.monotonic()+10
 while time.monotonic()<deadline:
  ready=b.read(READY,{})
  if ready.get('ready') and ready.get('pid')==pid:
   if ready.get('error'):raise b.BridgeError(ready['error'])
   return
  if b.run(['systemctl','--user','is-active','open-audio-bridge'],check=False).returncode:break
  time.sleep(.1)
 raise b.BridgeError('O processamento nativo não iniciou.')

def enable():
 if not BASE.exists():raise b.BridgeError('Instale o Open Audio Bridge primeiro.')
 previous=settings();levels=level_snapshot();rule=b.snapshot([RULE])
 try:
  config=dict(previous,enabled=True);b.save(b.SETTINGS,config)
  if not previous.get('enabled'):seed_levels(config)
  prepare_mixers();READY.unlink(missing_ok=True)
  sync_startup()
  b.run(['systemctl','--user','restart','open-audio-bridge'],timeout=20);wait_ready()
 except Exception:
  b.run(['systemctl','--user','disable','--now','open-audio-bridge'],check=False,timeout=20)
  if b.run(['systemctl','--user','is-active','open-audio-bridge'],check=False).returncode==0:raise b.BridgeError('Não consegui parar o serviço; backups e estado foram preservados.')
  recover();policy_changed=b.snapshot([RULE])!=rule
  b.restore(rule);b.save(b.SETTINGS,dict(previous,enabled=False))
  if policy_changed:restart_policy(levels)
  else:restore_levels(levels)
  raise


def suspend():
 """Detach DSP for an upgrade without unloading profiles or changing preferences."""
 b.run(['systemctl','--user','stop','open-audio-bridge'],timeout=20)
 if b.run(['systemctl','--user','is-active','open-audio-bridge'],check=False).returncode==0:raise b.BridgeError('Não consegui parar o processamento; configurações foram preservadas.')
 recover()


def disable():
 config=settings();config['enabled']=False;b.save(b.SETTINGS,config)
 b.run(['systemctl','--user','disable','--now','open-audio-bridge'],timeout=20)
 if b.run(['systemctl','--user','is-active','open-audio-bridge'],check=False).returncode==0:raise b.BridgeError('Não consegui parar o processamento; configurações foram preservadas.')
 recover();levels=level_snapshot();restore_rule();restart_policy(levels)

def configure(key,value):
 config=settings()
 if key=='target' and isinstance(value,str) and value==config.get('target','default'):return
 if key=='target' and value!='default' and value not in {s['name'] for s in candidates(b.sinks())}:raise b.BridgeError('Saída estéreo indisponível.')
 if key=='curve':
  if value not in ['normal','boost']:raise b.BridgeError('Curva inválida.')
  if value==config.get('curve','boost'):return
 if key=='sound':
  value=sound.normalize(value)
  if value==sound.normalize(config.get('sound')):return
 previous=config.copy();levels={};converted={}
 if key in ['curve','sound'] and config.get('enabled'):
  items=candidates(b.sinks())
  for sink in items:
   if sink['name'] not in selected_names(config,items):continue
   levels[sink['name']]={'volume':raw_levels(sink),'mute':sink['mute']}
   if key=='sound':
    converted[sink['name']]=levels[sink['name']].copy();continue
   p=b.inverse_percent(b.equivalent_percent(b.percent_of(sink),config.get('curve','boost')),value)
   values=raw_levels(sink);largest=max(values) or 1
   converted[sink['name']]={'volume':[round(p*65536/100*v/largest) for v in values],'mute':sink['mute']}
 try:
  for name in levels:b.run(['pactl','set-sink-mute',name,'1'])
  config[key]=value;b.save(b.SETTINGS,config)
  if config.get('enabled'):
   b.run(['systemctl','--user','restart','open-audio-bridge'],timeout=20);wait_ready()
  restore_levels(converted)
 except Exception:
  b.save(b.SETTINGS,previous)
  try:
   if previous.get('enabled'):b.run(['systemctl','--user','restart','open-audio-bridge'],timeout=20);wait_ready()
  finally:restore_levels(levels)
  raise


def uninstall():
 if not BASE.exists():return
 import line_monitor
 line_monitor.remove_service(unit=b.SERVICE.with_name('nolaudio-line-monitor.service'),state=b.STATE)
 updater.remove_schedule();disable();base=b.read(BASE);b.restore(base['files'])
 b.run(['systemctl','--user','daemon-reload']);restart_policy(base.get('volumes',{}))
 if base.get('default') and b.sink_by_name(base['default']):b.run(['pactl','set-default-sink',base['default']])
 if b.APP.exists():shutil.rmtree(b.APP)
 b.SETTINGS.unlink(missing_ok=True);OWNED.unlink(missing_ok=True);READY.unlink(missing_ok=True);updater.STATUS.unlink(missing_ok=True);(b.STATE/'native-volume.json').unlink(missing_ok=True)
 BASE.rename(BASE.with_name('native-uninstalled-'+str(time.time_ns())+'.json'))
 if b.BASELINE.exists():b.BASELINE.rename(b.BASELINE.with_name('legacy-retired-'+str(time.time_ns())+'.json'))

def migration_percent(version,curve,value):
 if curve=='normal':equivalent=value
 elif version in ['0.2.0','0.2.1']:equivalent=2*value if value<=40 else 80+(value-40)/3 if value<=100 else value
 elif version=='0.2.2':equivalent=2*value
 else:equivalent=b.equivalent_percent(value,curve)
 return b.inverse_percent(equivalent,curve)

def compatibility_migration_levels(virtual,physical,curve):
 # Compatibility had two independent stages (virtual volume and physical
 # master). Preserve their combined amplitude when removing the virtual sink,
 # rather than applying the virtual percentage alone to unity hardware.
 balance=virtual.get('balance',[1.,1.])
 volumes=[]
 for raw,ratio in zip(physical['volume'],balance):
  virtual_equivalent=b.equivalent_percent(virtual['volume']*ratio,curve)
  equivalent=virtual_equivalent*min(1.,raw/65536)
  p=min(50.,b.inverse_percent(equivalent,curve))
  volumes.append(round(p*65536/100))
 return {'volume':volumes,'mute':bool(virtual['mute'] or physical['mute'])}

def plugin_sources(app):
 # Installed native paths use a versioned name independent of the build artifact.
 return {target:Path(app)/'lib'/('liboab_lsp_film.so' if stem=='film' else f'liboab_{stem}.so') for stem,target in PLUGINS.items()}

def install_plugin(source,target):
 # Never truncate a library that the audio server may still have mapped.
 b.atomic(target,source.read_bytes(),source.stat().st_mode&0o777)

def restore_state(source):
 # Keep advisory lock inodes alive while restoring all other application state.
 b.STATE.mkdir(parents=True,exist_ok=True)
 for entry in b.STATE.iterdir():
  if entry.name.endswith('.lock'):continue
  if entry.is_dir() and not entry.is_symlink():shutil.rmtree(entry)
  else:entry.unlink()
 if source.exists():
  for entry in source.iterdir():
   if entry.name.endswith('.lock'):continue
   if entry.is_dir():shutil.copytree(entry,b.STATE/entry.name)
   else:shutil.copy2(entry,b.STATE/entry.name)

def install(source,preserve_enabled=False,scheduled=False):
 b.prerequisites()
 import oab
 if oab.version('pipewire')<(1,6,0) or oab.version('wireplumber')<(0,5,15):raise b.BridgeError('A integração nativa exige PipeWire 1.6+ e WirePlumber 0.5.15+.')
 for command in ['pw-cli','pw-dump']:
  if not shutil.which(command):raise b.BridgeError('Falta '+command)
 before=settings();is_native=before.get('routing')=='native';legacy=bool(b.read(b.BASELINE)) and not is_native
 managed_legacy=legacy and before.get('routing')=='legacy';legacy_target=None
 if b.APP.exists() and not is_native and not legacy:raise b.BridgeError('Aplicação existente sem registro gerenciado; arquivos preservados.')
 if not candidates(b.sinks()):raise b.BridgeError('Conecte uma saída estéreo para preparar a integração nativa.')
 baseline=b.read(BASE,{})
 for path in [RULE,*PLUGINS.values()]:
  if path.exists() and (not BASE.exists() or (path in PLUGINS.values() and str(path) not in baseline.get('files',{}))):raise b.BridgeError('Arquivo não gerenciado preservado: '+str(path))
 if is_native:validate_mixers(before)
 stage=b.APP.with_name('app.native-staging');shutil.rmtree(stage,ignore_errors=True)
 shutil.copytree(source,stage,ignore=shutil.ignore_patterns('.git','dist','lib','__pycache__','mixer','docs'))
 b.compile_plugins(stage)
 missing=[str(path) for path in plugin_sources(stage).values() if not path.is_file()]
 if missing:
  shutil.rmtree(stage,ignore_errors=True)
  raise b.BridgeError('Build incompleto; áudio preservado: '+', '.join(missing))
 backup=b.STATE.parent/'open-audio-bridge-upgrades'/str(time.time_ns());backup.mkdir(parents=True)
 if b.APP.exists():shutil.copytree(b.APP,backup/'app')
 if b.STATE.exists():shutil.copytree(b.STATE,backup/'state')
 shadow=b.obsolete_menu_shadow()
 shadow_paths=[shadow] if shadow else []
 # A legacy-to-native migration can inherit an already managed shadow. Keep
 # its actual content in the immediate snapshot for failed migration rollback.
 prior_shadow=b.DESKTOP.with_name(b.OLD_PACKAGE_DESKTOP.name)
 if managed_legacy and str(prior_shadow) in b.read(b.BASELINE,{}).get('files',{}):shadow_paths.append(prior_shadow)
 files=list(dict.fromkeys([b.SERVICE,b.DESKTOP,b.AUTOSTART,b.LEGACY,RULE,DROPIN,*PLUGINS.values(),*shadow_paths,*[Path(p) for p in b.read(BASE,{}).get('files',{})]]))
 snap=b.snapshot(files);b.save(backup/'files.json',snap)
 legacy_sink=b.sink_by_name(b.SINK)
 streams=[x['index'] for x in json.loads(b.run(['pactl','-f','json','list','sink-inputs']).stdout) if legacy_sink and x['sink']==legacy_sink['index']]
 levels=level_snapshot();default=b.chosen_sink();running=b.run(['systemctl','--user','is-active','open-audio-bridge'],check=False).returncode==0
 try:
  if scheduled and (not updater.automatic() or updater.playback_busy()):raise updater.DeferredUpdate('Atualização adiada até uma pausa na reprodução.')
 except updater.DeferredUpdate:
  shutil.rmtree(stage,ignore_errors=True);shutil.rmtree(backup,ignore_errors=True)
  raise
 try:
  if is_native:suspend()
  elif managed_legacy:
   import legacy as compatibility
   legacy_target=compatibility.current_target(before)
   compatibility.suspend()
   # The compatibility backend may have been restoring a transient mute.
   # Rollback must use the real physical state after deactivation.
   levels=level_snapshot()
   if b.read(compatibility.OWNED,{}).get('devices'):raise b.BridgeError('Reconecte as saídas usadas pelo modo compatibilidade antes de migrar ao modo nativo.')
   before=dict(before,**compatibility.saved_levels(before))
  elif legacy:b.disable();before=settings()
  if b.LEGACY.exists():
   if not b.LEGACY.read_text().startswith('# Managed by Open Audio Bridge'):raise b.BridgeError('Regra antiga não gerenciada foi preservada.')
   b.LEGACY.unlink()
  if not BASE.exists():
   original=b.read(b.BASELINE,{}) if legacy else {}
   snapshots=dict(snap);snapshots.update(original.get('files',{}))
   # The original virtual service must not be restored by native uninstall.
   b.save(BASE,{'files':snapshots,'volumes':level_snapshot(),'default':default if default!=b.SINK else original.get('default')})
  else:
   baseline=b.read(BASE);baseline['files'].update({str(path):snap[str(path)] for path in (*PLUGINS.values(),*shadow_paths) if str(path) not in baseline['files']});b.save(BASE,baseline)
  # These files are still referenced by live WirePlumber cards. Keep their exact
  # contents and stable installed paths when replacing application code.
  if is_native and (b.APP/'mixer').exists():shutil.copytree(b.APP/'mixer',stage/'mixer')
  if b.APP.exists():shutil.rmtree(b.APP)
  stage.rename(b.APP)
  for target,artifact in plugin_sources(b.APP).items():install_plugin(artifact,target)
  paths=f'{b.HOME_DIR}/.ladspa:/usr/lib64/ladspa:/usr/lib/ladspa:/usr/lib/x86_64-linux-gnu'
  b.atomic(DROPIN,'# Managed by Open Audio Bridge native\n[Service]\nEnvironment="LADSPA_PATH='+paths+'"\n')
  selected=before.get('target','default') if is_native or managed_legacy else 'default'
  config={'routing':'native','target':selected,'curve':before.get('curve','boost'),'enabled':False,'autostart':before.get('autostart',True),'volume_curve_version':3,'mixer_cards':before.get('mixer_cards',{}) if is_native else {},'mixer_policies':before.get('mixer_policies',{}) if is_native else {},'sound':sound.normalize(before.get('sound'))}
  b.save(b.SETTINGS,config)
  executable=json.dumps(sys.executable);backend=json.dumps(str(b.APP/'native.py').replace('%','%%'))
  b.atomic(b.SERVICE,'[Unit]\nDescription=Open Audio Bridge native DSP\nAfter=pipewire.service pipewire-pulse.service wireplumber.service\nRequires=pipewire.service\n\n[Service]\nType=simple\nExecStart='+executable+' '+backend+' daemon\nExecStopPost='+executable+' '+backend+' recover\nRestart=on-failure\nRestartSec=1\nTimeoutStopSec=10\n\n[Install]\nWantedBy=default.target\n')
  b.atomic(b.DESKTOP,b.desktop_text());b.atomic(b.AUTOSTART,b.desktop_text(True));b.hide_obsolete_menu(shadow)
  b.run(['systemctl','--user','daemon-reload'])
  pid=b.run(['systemctl','--user','show','pipewire','--property=MainPID','--value']).stdout.strip()
  environment=Path('/proc')/pid/'environ'
  if str(b.HOME_DIR/'.ladspa').encode() not in environment.read_bytes():
   restart_audio_server(level_snapshot())
  # Migration starts from the previous processed listening level; cap other outputs once.
  current=level_snapshot()
  if not is_native and (not managed_legacy or before.get('enabled') and running):
   for level in current.values():level['volume']=[min(v,int(.35*65536)) for v in level['volume']]
   old=before.get('volume',25)
   # The installed 0.2.1 may carry newer settings after a manual reinstall.
   installed=(backup/'app/bridge.py').read_text() if (backup/'app/bridge.py').exists() else ''
   version=next((ast.literal_eval(n.value) for n in ast.parse(installed).body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='VERSION' for t in n.targets)),'0.2.3')
   target=legacy_target if managed_legacy else before.get('target')
   if target in current:
    if managed_legacy and target in levels:current[target]=compatibility_migration_levels(before,levels[target],config['curve'])
    elif managed_legacy:pass
    else:
     p=min(50,migration_percent(version,config['curve'],old));current[target]={'volume':[round(p*65536/100*x) for x in before.get('balance',[1,1])],'mute':before.get('mute',False)}
  restore_levels(current)
  seed_levels(config)
  finish_install(before,running,preserve_enabled)
  updater.setup()
  destination=default if default!=b.SINK else legacy_target if managed_legacy else before.get('target',b.default_sink())
  if b.sink_by_name(destination):
   b.run(['pactl','set-default-sink',destination])
   for stream in streams:b.run(['pactl','move-sink-input',str(stream),destination],check=False)
 except Exception:
  b.run(['systemctl','--user','disable','--now','open-audio-bridge'],check=False,timeout=20)
  if b.run(['systemctl','--user','is-active','open-audio-bridge'],check=False).returncode==0:raise b.BridgeError('Não consegui parar o serviço para reverter. Backup preservado em '+str(backup))
  recover()
  policy_changed=b.snapshot([RULE])!={str(RULE):snap.get(str(RULE))}
  # Include helper files created during this attempt in the rollback.
  created={name:value for name,value in b.read(BASE,{}).get('files',{}).items() if name not in snap}
  b.restore(created);b.restore(snap)
  if b.APP.exists():shutil.rmtree(b.APP)
  if (backup/'app').exists():shutil.copytree(backup/'app',b.APP)
  restore_state(backup/'state')
  b.run(['systemctl','--user','daemon-reload']);updater.sync_schedule()
  if (not is_native and not managed_legacy) or policy_changed:restart_policy(levels)
  else:restore_levels(levels)
  if is_native:sync_startup()
  elif managed_legacy:
   import legacy as compatibility
   compatibility.sync_startup()
  if running:
   b.run(['systemctl','--user','start','open-audio-bridge'],timeout=20)
   if not is_native and not managed_legacy:b.run(['systemctl','--user','enable','open-audio-bridge'],timeout=20)
   pid=int(b.run(['systemctl','--user','show','open-audio-bridge','--property=MainPID','--value']).stdout.strip())
   for _ in range(100):
    ready=b.read(READY if is_native else b.STATE/'ready.json',{})
    if ready.get('ready') and ready.get('pid')==pid:break
    time.sleep(.1)
  if b.sink_by_name(default):b.run(['pactl','set-default-sink',default])
  raise
 finally:shutil.rmtree(stage,ignore_errors=True)

def main():
 p=argparse.ArgumentParser();p.add_argument('command',choices=['install','install-update','update','update-auto','update-notify','set-startup','resume','enable','disable','uninstall','status','set-device','set-curve','set-sound','set-mixer-policy','volume','mute','daemon','recover']);p.add_argument('value',nargs='?');a=p.parse_args()
 try:
  if a.command=='status':print(json.dumps(status(),ensure_ascii=False));return
  if a.command=='update':print(json.dumps(updater.check_apply(manual=True),ensure_ascii=False));return
  if a.command=='update-auto':updater.set_auto(a.value=='1');print('Concluído.');return
  if a.command=='update-notify':updater.set_notifications(a.value=='1');print('Concluído.');return
  b.STATE.mkdir(parents=True,exist_ok=True)
  with (b.STATE/'native.lock').open('w') as lock:
   if a.command not in ['daemon','recover']:b.fcntl.flock(lock,b.fcntl.LOCK_EX)
   if a.command=='install':install(Path(__file__).resolve().parent)
   elif a.command=='install-update':
    if not updater.installed():raise b.BridgeError('A instalação foi removida; atualização cancelada.')
    if updater.version_tuple(b.VERSION)<=updater.version_tuple(updater.file_version(b.APP/'bridge.py')):print('A instalação já está atualizada.');return
    if a.value=='scheduled' and (not updater.automatic() or updater.playback_busy()):print('Atualização adiada até uma pausa na reprodução.');sys.exit(75)
    install(Path(__file__).resolve().parent,preserve_enabled=True,scheduled=a.value=='scheduled')
   elif a.command=='set-startup':
    if a.value not in ['0','1']:raise ValueError('Use 0 ou 1 para a inicialização automática.')
    set_startup(a.value=='1')
   elif a.command=='set-device':configure('target',a.value)
   elif a.command=='set-curve':configure('curve',a.value)
   elif a.command=='set-sound':configure('sound',json.loads(a.value))
   elif a.command=='set-mixer-policy':
    request=json.loads(a.value)
    if not isinstance(request,dict) or set(request)!= {'device','policy'}:raise ValueError('Modo do mixer físico inválido.')
    set_mixer_policy(request['device'],request['policy'])
   elif a.command=='volume':set_volume(a.value)
   elif a.command=='mute':set_mute(a.value=='1')
   elif a.command=='daemon':b.keep_trying(daemon,recover)
   else:globals()[a.command]()
  print('Concluído.')
 except updater.DeferredUpdate as e:print(str(e));sys.exit(75)
 except (b.BridgeError,ValueError,OSError) as e:print('ERRO: '+str(e),file=sys.stderr);sys.exit(1)
if __name__=='__main__':main()
