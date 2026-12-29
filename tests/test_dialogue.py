"""Regression tests for simultaneous central speech and wide masking audio.

Test the real LADSPA plugin, not a substitute for source separation: the
known synthetic stems let us measure how much dialogue presence improves
relative to stereo masking and verify that all stems use the actual mixture's adaptive guidance (not different gain decisions).
"""
import ctypes as ct
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from test_all import DPtr

ROOT = Path(__file__).resolve().parents[1]


def rms(values):
    return math.sqrt(sum(v*v for v in values)/len(values))


def db_ratio(a,b):
    return 20*math.log10(max(a,1e-18)/max(b,1e-18))


def amplitude(values, hz, rate):
    count=len(values)
    a=sum(v*math.cos(2*math.pi*hz*i/rate) for i,v in enumerate(values))
    b=sum(v*math.sin(2*math.pi*hz*i/rate) for i,v in enumerate(values))
    return 2*math.hypot(a,b)/count


@unittest.skipUnless(shutil.which('gcc'),'gcc required')
class DialogueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory(prefix='oab-dialogue-')
        cls.addClassCleanup(cls.temp.cleanup)
        binary=Path(cls.temp.name)/'dialogue.so'
        subprocess.run(['gcc','-O2','-std=c11','-shared','-fPIC','-Wall','-Wextra','-Werror','-DOAB_DIALOGUE_TEST',
                        str(ROOT/'src/oab_dialogue.c'),'-lm','-o',str(binary)],check=True,capture_output=True,text=True)
        cls.lib=ct.CDLL(str(binary)); cls.lib.ladspa_descriptor.argtypes=[ct.c_ulong]; cls.lib.ladspa_descriptor.restype=DPtr
        cls.lib.oab_dialogue_test_latency.argtypes=[ct.c_ulong]
        cls.lib.oab_dialogue_test_latency.restype=ct.c_ulong
        cls.lib.oab_dialogue_test_render_stems.argtypes=[ct.c_ulong,ct.c_ulong]+[ct.POINTER(ct.c_float)]*10
        cls.lib.oab_dialogue_test_render_stems.restype=ct.c_int

    def render(self,left,right,rate=48000,blocks=None):
        self.assertEqual(len(left),len(right)); n=len(left)
        d=self.lib.ladspa_descriptor(0); self.assertTrue(d)
        self.assertEqual(d.contents.Label,b'oab_dialogue_presence')
        self.assertEqual(d.contents.PortCount,4)
        self.assertEqual([d.contents.PortNames[i] for i in range(4)],[b'Input L',b'Input R',b'Output L',b'Output R'])
        h=d.contents.instantiate(d,rate); self.assertTrue(h)
        d.contents.activate(h)
        bufs=[(ct.c_float*n)(*left),(ct.c_float*n)(*right),(ct.c_float*n)(),(ct.c_float*n)()]
        try:
            start=k=0; steps=blocks or [n]
            while start<n:
                size=min(steps[k%len(steps)],n-start)
                for i,buf in enumerate(bufs):
                    d.contents.connect_port(h,i,ct.cast(ct.byref(buf,start*ct.sizeof(ct.c_float)),ct.POINTER(ct.c_float)))
                d.contents.run(h,size); start+=size; k+=1
            return list(bufs[2]),list(bufs[3])
        finally:
            d.contents.cleanup(h)

    def known(self, voice, music, rate):
        mix=tuple([a+b for a,b in zip(v,b)] for v,b in zip(voice,music))
        n=len(mix[0]); bufs=[(ct.c_float*n)(*x) for x in (*mix,*voice,*music)] + [(ct.c_float*n)() for _ in range(4)]
        self.assertEqual(self.lib.oab_dialogue_test_render_stems(rate,n,*bufs),1)
        actual=self.render(*mix,rate=rate,blocks=[101,511,33])
        parts=[list(buf) for buf in bufs[-4:]]
        for y,v,b in zip(actual,parts[:2],parts[2:]):
            self.assertLess(max(abs(a-m-k) for a,m,k in zip(y,v,b)),2e-7)
        delay=self.lib.oab_dialogue_test_latency(rate)
        return tuple(tuple(x[delay:] for x in pair) for pair in (parts[:2],parts[2:]))

    def test_centered_dialogue_improves_against_simultaneous_stereo_soundtrack(self):
        rate=24000; n=rate*2
        dialogue=[]; music_l=[]; music_r=[]
        for i in range(n):
            t=i/rate
            syl=.2+.8*math.sin(2*math.pi*2.3*t)**2
            voice=.046*syl*(.40*math.sin(2*math.pi*432*t)+.32*math.sin(2*math.pi*864*t)+.20*math.sin(2*math.pi*1728*t)+.08*math.sin(2*math.pi*2592*t))
            center_bass=.18*math.sin(2*math.pi*65*t)
            wide=.20*math.sin(2*math.pi*680*t)+.10*math.sin(2*math.pi*1210*t)+.05*math.sin(2*math.pi*3100*t)
            center_mask=.025*math.sin(2*math.pi*943*t)
            dialogue.append(voice); music_l.append(center_bass+center_mask+wide); music_r.append(center_bass+center_mask-wide)
        enhanced_voice,enhanced_music=self.known((dialogue,dialogue),(music_l,music_r),rate)
        src_mid=[(a+b)*.5 for a,b in zip(dialogue,dialogue)]
        src_side=[(a-b)*.5 for a,b in zip(music_l,music_r)]
        dst_mid=[(a+b)*.5 for a,b in zip(*enhanced_voice)]
        dst_side=[(a-b)*.5 for a,b in zip(*enhanced_music)]
        improvement=db_ratio(rms(dst_mid[rate:]),rms(dst_side[rate:]))-db_ratio(rms(src_mid[rate:len(dst_mid)]),rms(src_side[rate:len(dst_side)]))
        self.assertGreater(improvement,4.5,improvement)
        # Centered bass remains a legitimate part of the soundtrack, rather
        # than being removed indiscriminately. Test actual known stem ratios.
        before=db_ratio(rms(dialogue[rate:len(enhanced_voice[0])]),rms(music_l[rate:len(enhanced_voice[0])]))
        after=db_ratio(rms(enhanced_voice[0][rate:]),rms(enhanced_music[0][rate:]))
        self.assertGreater(after-before,2.5)

    def test_independent_stereo_music_and_center_masking_limits(self):
        # Left and right instruments are genuinely different (not an ideal
        # antiphase fixture), and music also has a center component. Spatial
        # emphasis should help, but can't separate sources sharing the center.
        rate=24000;n=rate*2
        speech=[];music_l=[];music_r=[]
        for i in range(n):
            t=i/rate
            speech.append(.035*(.35+.65*math.sin(2*math.pi*3.1*t)**2)*(.55*math.sin(2*math.pi*1100*t)+.27*math.sin(2*math.pi*1650*t)+.18*math.sin(2*math.pi*2750*t)))
            center=.045*math.sin(2*math.pi*980*t)+.1*math.sin(2*math.pi*76*t)
            music_l.append(center+.15*math.sin(2*math.pi*720*t)+.06*math.sin(2*math.pi*2200*t))
            music_r.append(center+.13*math.sin(2*math.pi*920*t)+.06*math.sin(2*math.pi*1600*t))
        voice,music=self.known((speech,speech),(music_l,music_r),rate)
        stop=len(voice[0]);
        def stereo_rms(l,r):return math.sqrt((rms(l[rate:stop])**2+rms(r[rate:stop])**2)*.5)
        before=db_ratio(stereo_rms(speech,speech),stereo_rms(music_l,music_r))
        after=db_ratio(stereo_rms(*voice),stereo_rms(*music))
        self.assertGreater(after-before,1.5)
        # If the sources are colocated and spectrally indistinguishable, they
        # receive the same gain. This plugin does not perform voice isolation.
        x=[.025*math.sin(2*math.pi*1200*i/rate) for i in range(n)]
        mask=[v*8. for v in x]
        (v,_),(w,_)=self.known((x,x),(mask,mask),rate)
        self.assertAlmostEqual(db_ratio(rms(v[rate:]),rms(w[rate:])),db_ratio(rms(x[rate:]),rms(mask[rate:])),places=5)

    def test_music_only_and_bass_treble_preserve_detail(self):
        rate=48000;n=rate*3
        tones=[(70,.10),(1200,.10),(9000,.10)]
        x=[sum(a*math.sin(2*math.pi*f*i/rate) for f,a in tones) for i in range(n)]
        mid_l,mid_r=self.render(x,x,rate=rate); side_l,side_r=self.render(x,[-v for v in x],rate=rate)
        self.assertLess(max(abs(a-b) for a,b in zip(mid_l,mid_r)),1e-7)
        self.assertLess(max(abs(a+b) for a,b in zip(side_l,side_r)),1e-7)
        delay=self.lib.oab_dialogue_test_latency(rate)
        mg=[db_ratio(amplitude(mid_l[rate+delay:2*rate+delay],f,rate),a) for f,a in tones]
        sg=[db_ratio(amplitude(side_l[rate+delay:2*rate+delay],f,rate),a) for f,a in tones]
        # One continuous centered tone alone is not credible speech activity;
        # inactive music should be reconstructed, not persistently narrowed.
        self.assertLess(max(map(abs,mg)),.65,mg)
        self.assertLess(max(map(abs,sg)),.65,sg)
        self.assertLess(max(abs(a-b) for a,b in zip(side_l[rate+delay:],x[rate:-delay])),.005)

    def test_blocks_sample_rate_silence_and_invalid_input(self):
        gains=[]
        for rate in (8000,24000,48000,96000):
            n=rate; x=[.10*math.sin(2*math.pi*1000*i/rate) for i in range(n)]
            y=[.13*math.sin(2*math.pi*1700*i/rate) for i in range(n)]
            a=self.render(x,y,rate=rate);b=self.render(x,y,rate=rate,blocks=[31,512,19,1023]);self.assertEqual(a,b)
            delay=self.lib.oab_dialogue_test_latency(rate)
            section=a[0][rate//2+delay:rate]
            gains.append(db_ratio(amplitude(section,1000,rate),amplitude(x[rate//2:-delay],1000,rate)))
            silence=self.render([0.]*200,[0.]*200,rate=rate); self.assertEqual(max(map(abs,silence[0]+silence[1])),0.)
            invalid=[0.,float('nan'),float('inf'),-float('inf'),.1,-.1,3.4e38]*100
            out=self.render(invalid,invalid,rate=rate,blocks=[5,17]);self.assertTrue(all(math.isfinite(v) for v in out[0]+out[1]))
        self.assertLess(max(gains)-min(gains),.5,gains)
