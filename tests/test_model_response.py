"""Real-time-paced, 48 kHz end-to-end DPDFNet + LSP film response.

The worker must deliver actual model audio to the normal streaming callback;
a faster-than-real-time, offline invocation can exercise only the dry safety
fallback and is not proof of neural dialogue quality. This test validates
the actual selected engine and signal, not a mock or separate model render.
"""
from array import array
import ctypes as ct
import math
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import tempfile
import time
import unittest

from test_all import DPtr
from test_film_scenarios import PEAK, RATE, db_ratio, overlap_fixture, rms, sample_count
from test_response_scenarios import active_fragment, joined, projected_sdr

ROOT=Path(__file__).resolve().parents[1]
MODEL_RATE=48000
LSP=Path(os.environ.get('NOLAUDIO_LSP_LIBRARY','/usr/lib/ladspa/lsp-plugins-ladspa.so'))


def cpu_supports_model():
    if platform.machine()!='x86_64':
        return False
    try:
        cpu=Path('/proc/cpuinfo').read_text()
    except OSError:
        return False
    return all(word in cpu.split() for word in ('avx2','fma','f16c'))


def flite_source(speaker,text):
    result=subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-nostdin','-f','lavfi',
                           '-i',f"flite=text='{text}':voice={speaker}",'-ar',str(RATE),
                           '-ac','1','-f','f32le','-'],capture_output=True,check=True,timeout=15)
    samples=array('f');samples.frombytes(result.stdout)
    assert len(samples)>RATE
    return samples


def twice(samples):
    output=array('f')
    for x,y in zip(samples,samples[1:]):
        output.extend((x,.5*(x+y)))
    output.extend((samples[-1],samples[-1]))
    return output


def overlapping_scene(source):
    # First actor arrives after continuous accompaniment, not a quiet intro.
    pre=sample_count(1.8);n=pre+sample_count(.88)
    _,l,r=overlap_fixture(source,seconds=n/RATE)
    speech=active_fragment(source,seconds=.62,target_rms=.024)
    voice=joined(array('f',[0.])*pre,speech,array('f',[0.])*(n-pre-len(speech)))
    mixed=tuple(array('f',(a+b for a,b in zip(c,voice))) for c in (l,r))
    reference=twice(voice)
    return tuple(twice(c) for c in mixed),(reference,array('f',reference)),tuple(twice(c) for c in (l,r)),pre*2


@unittest.skipUnless(shutil.which('gcc') and shutil.which('ffmpeg') and LSP.is_file()
                     and cpu_supports_model(), 'real AVX2 model, LSP and Flite prerequisites required')
class ModelResponseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Voice fixture must be real synthesized speech. The deterministic
        # formant fallback is suitable for dynamics, but not a trained voice
        # detector (whose purpose is to reject synthetic tones).
        try:
            flite_source('slt','Hello. Can you hear my voice?')
        except (OSError,subprocess.SubprocessError):
            raise unittest.SkipTest('FFmpeg build lacks real Flite voice synthesis')
        cls.temp=tempfile.TemporaryDirectory(prefix='oab-model-response-')
        archive_path=os.environ.get('NOLAUDIO_DPDFNET_ARCHIVE')
        archive=Path(archive_path) if archive_path else Path(cls.temp.name)/'libdpdfnet.a'
        if not archive_path:
            subprocess.run(['bash',str(ROOT/'vendor/dpdfnet/build.sh'),str(archive)],check=True,
                           capture_output=True,text=True,timeout=180)
        binary=Path(cls.temp.name)/'model_response.so'
        subprocess.run(['gcc','-O2','-std=c11','-Wall','-Wextra','-Werror','-shared','-fPIC',
                        '-DNOLAUDIO_LSP_LIBRARY="'+str(LSP.resolve())+'"','-DOAB_HAVE_DPDFNET','-DHOP_BUDGET_MS=1e9',
                        '-I'+str(ROOT/'vendor/dpdfnet/include'),
                        '-I'+str(ROOT/'vendor/dpdfnet/kissfft'),
                        str(ROOT/'src/oab_lsp_film.c'),str(ROOT/'src/oab_dpdfnet.c'),str(archive),
                        '-pthread','-ldl','-lm','-o',str(binary)],check=True,capture_output=True,text=True)
        cls.lib=ct.CDLL(str(binary))
        cls.lib.ladspa_descriptor.argtypes=[ct.c_ulong]
        cls.lib.ladspa_descriptor.restype=DPtr
        cls.lib.oab_lsp_film_dialogue_engine.argtypes=[ct.c_void_p]
        cls.lib.oab_lsp_film_dialogue_engine.restype=ct.c_int

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def render(self, pair, focus, volume=.8):
        descriptor=self.lib.ladspa_descriptor(int(focus))
        self.assertTrue(descriptor);d=descriptor.contents
        self.assertEqual(d.PortCount,10)
        handle=d.instantiate(descriptor,MODEL_RATE)
        self.assertTrue(handle,'production wrapper cannot initialize')
        n=len(pair[0])
        self.assertEqual(n,len(pair[1]))
        output=(array('f',[0.])*n,array('f',[0.])*n)
        buffers=[(ct.c_float*n).from_buffer(c) for c in (*pair,*output)]
        controls=[ct.c_float(x) for x in (volume,volume,1.,18.,-1.2,0.)]
        try:
            for i,c in enumerate(controls,4):
                d.connect_port(handle,i,ct.pointer(c))
            self.assertEqual(self.lib.oab_lsp_film_dialogue_engine(handle),int(focus),
                             'trained dialogue model not selected; dry/spectral fallback is not proof')
            if d.activate:
                d.activate(handle)
            start=time.monotonic()
            for at in range(0,n,1024):
                count=min(1024,n-at)
                for i,c in enumerate(buffers):
                    d.connect_port(handle,i,ct.cast(ct.byref(c,at*ct.sizeof(ct.c_float)),ct.POINTER(ct.c_float)))
                d.run(handle,count)
                if focus:
                    # O bloco padrão do PipeWire traz mais de dois quadros da rede de uma vez.
                    time.sleep(max(0.,start+(at+count)/MODEL_RATE-time.monotonic()))
            latency=round(controls[5].value)
            if focus:
                self.assertGreater(latency,.095*MODEL_RATE)
                self.assertLess(latency,.145*MODEL_RATE)
            else:
                self.assertGreater(latency,.020*MODEL_RATE)
                self.assertLess(latency,.060*MODEL_RATE)
            self.assertTrue(all(math.isfinite(x) for c in output for x in c))
            self.assertLessEqual(max(abs(x) for c in output for x in c),PEAK+1e-5)
            return tuple(c[latency:] for c in output),latency
        finally:
            d.cleanup(handle)

    def test_real_model_improves_early_speech_after_continuous_loud_music(self):
        result=[]
        for speaker,text in (
            ('slt','Keep your voice down. Please wait here until I call you.'),
            ('awb','Please stop and turn around. I have something important to tell you.'),
            ('kal16','Wait. Can you hear the sound? This is our last chance.'),
        ):
            with self.subTest(speaker=speaker):
                pair,voice,_,onset=overlapping_scene(flite_source(speaker,text))
                dry,base_delay=self.render(pair,False)
                wet,model_delay=self.render(pair,True)
                windows=((0.,.05),(.05,.10),(.10,.20),(.20,.40),(0.,.62))
                ranges=[[(onset+round(a*MODEL_RATE),onset+round(b*MODEL_RATE))] for a,b in windows]
                scores=[projected_sdr(wet,voice,frame,MODEL_RATE)-projected_sdr(dry,voice,frame,MODEL_RATE)
                        for frame in ranges]
                print(f'Actual real-time 48k model speaker {speaker}: first windows/whole SI-SDR '
                      f'{[round(x,1) for x in scores]}dB; reported delay {model_delay/MODEL_RATE*1000.:.1f}ms')
                # Even if focus is configured, a late result or all-dry
                # fallback cannot pass this actual-signal requirement.
                self.assertGreater(scores[-1],2.,'no real speech improvement with model active')
                result.append(scores)
        # Different speakers have different first consonants; use multiple
        # genuine voices and require meaningful benefit in the first word.
        for i in (0,1,2):
            self.assertGreater(statistics.median(row[i] for row in result),3.,
                               'trained model not making the first 200 ms more intelligible')

    def test_music_without_speech_preserved_by_realtime_model(self):
        _,_,music,_=overlapping_scene(flite_source('slt','Keep your voice down. Please wait here until I call you.'))
        dry,_=self.render(music,False)
        wet,_=self.render(music,True)
        a,b=round(.5*MODEL_RATE),round(2.3*MODEL_RATE)
        dry_rms=math.sqrt(sum(rms(ch[a:b])**2 for ch in dry))
        wet_rms=math.sqrt(sum(rms(ch[a:b])**2 for ch in wet))
        change=db_ratio(wet_rms,dry_rms)
        residual=math.sqrt(sum(rms(array('f',(x-y for x,y in zip(w[a:b],d[a:b]))))**2 for w,d in zip(wet,dry)))
        print(f'Real-time model music-only loudness {change:+.2f}dB; waveform residual {db_ratio(residual,dry_rms):.1f}dBc')
        self.assertLess(abs(change),1.,'trained model changes global music-only volume')
        self.assertLess(db_ratio(residual,dry_rms),-18.,'trained model materially alters music-only samples')
