"""Cold-onset film dynamics: measure the first syllable, not the next second.

The fixtures deliberately give *the identical source clip* two different
histories (loud action or quiet speech). This makes startup suppression and
excessive effect attack measurable independently of the natural dynamics of
the actor's voice or music. No real audio stack or speakers are used.
"""
from array import array
import os
import math
import ctypes as ct
from pathlib import Path
import shutil
import statistics
import subprocess
import tempfile
import unittest

from test_all import DPtr
from test_clean import delay_samples
from test_film_scenarios import (
    CleanRenderer, DialogueRenderer, PEAK, RATE, active_indexes, db_ratio, film_fixture, overlap_fixture,
    rms, sample_count, soundtrack, speech_source,
    stereo_sbr, mix_stereo,
)

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = ((0., .05), (.05, .10), (.10, .20), (.20, .40))


def edge_taper(samples, ms=3):
    """Small source-side fade to avoid measuring artificial editing clicks."""
    taper = sample_count(ms / 1000)
    n = len(samples)
    return array('f', (x * min(1., i/taper, (n-1-i)/taper) for i, x in enumerate(samples)))


def active_fragment(source, seconds=.62, target_rms=.021):
    """Clip the start of a phrase with meaningful energy in the first 50 ms."""
    n = sample_count(seconds)
    frame = sample_count(.01)
    powers = [rms(source[i:i+frame]) for i in range(0, len(source)-frame, frame)]
    threshold = max(powers) * .10
    onset = next(i*frame for i, p in enumerate(powers) if p >= threshold)
    onset = max(0, onset-sample_count(.003))
    data = array('f', source[onset:onset+n])
    if len(data) != n:
        raise AssertionError('too little speech')
    active = [rms(data[i:i+frame]) for i in range(0, n-frame, frame)]
    scale = target_rms / statistics.median(p for p in active if p > threshold)
    return edge_taper(array('f', (x*scale for x in data)))


def repeated(speech, seconds):
    n = sample_count(seconds)
    return array('f', (speech[i % len(speech)] for i in range(n)))


def joined(*parts):
    result = array('f')
    for part in parts:
        result.extend(part)
    return result


def paired_mono(x):
    return x, array('f', x)


def segment_db(rendered, reference, at, delay, windows=WINDOWS):
    output = []
    for start, end in windows:
        a, b = at + delay + sample_count(start), at + delay + sample_count(end)
        measured = (rms(rendered[0][a:b])**2 + rms(rendered[1][a:b])**2)**.5
        baseline = (rms(reference[0][a:b])**2 + rms(reference[1][a:b])**2)**.5
        output.append(db_ratio(measured, baseline))
    return output


def make_transition_cases(source):
    duration=2.
    speech=active_fragment(source)
    quiet=repeated(speech,duration)
    # Use a naturally energetic mid-action excerpt (not a long synthetic
    # 35 ms soundtrack fade-in). A 3 ms edit taper prevents artificial clicks.
    loud=soundtrack(3.,1.,action=True)
    a,b=sample_count(.37),sample_count(.37)+len(speech)
    effect=tuple(edge_taper(c[a:b]) for c in loud)
    precondition=tuple(edge_taper(c[:sample_count(duration)]) for c in loud)
    # The precondition ends on a scene cut; matched reference and target clip
    # are exactly equal, making early-response metrics source-independent.
    pad=array('f',[0.])*sample_count(.25)
    at=sample_count(duration)
    def scene(pre, target):
        return tuple(joined(p,t,pad) for p,t in zip(pre,target))
    quiet_pair=paired_mono(quiet)
    return at, (
        'speech after action',scene(precondition,paired_mono(speech)),scene(quiet_pair,paired_mono(speech))
    ), (
        'effect after speech',scene(quiet_pair,effect),scene(precondition,effect)
    )


class LspFilmRenderer:
    """Drive the real streaming LSP wrapper, including its measured latency."""
    def __init__(self, library):
        self.lib=ct.CDLL(str(library))
        self.lib.ladspa_descriptor.argtypes=[ct.c_ulong]
        self.lib.ladspa_descriptor.restype=DPtr
        self.latency=None

    def render(self, left, right, *, volume, leveling=True, dialogue=False,
               blocks=(83,511,1024), drive=18):
        descriptor=self.lib.ladspa_descriptor(1 if dialogue else 0)
        assert descriptor, 'film descriptor unavailable'
        d=descriptor.contents
        assert d.Label== (b'oab_lsp_film_dialogue_gain' if dialogue else b'oab_lsp_film_gain')
        assert d.PortCount==10
        handle=d.instantiate(descriptor,RATE)
        if not handle:
            raise AssertionError('Cannot initialize the actual upstream LSP film processor')
        n=len(left)
        assert len(right)==n
        out_l,out_r=array('f',[0.])*n,array('f',[0.])*n
        buffers=[(ct.c_float*n).from_buffer(x) for x in (left,right,out_l,out_r)]
        controls=[ct.c_float(x) for x in (volume,volume,1.,drive,-1.2,0.)]
        for i,c in enumerate(controls,4):
            d.connect_port(handle,i,ct.pointer(c))
        try:
            if d.activate:
                d.activate(handle)
            offset=k=0
            while offset<n:
                count=min(blocks[k%len(blocks)],n-offset)
                for port,buffer in enumerate(buffers):
                    d.connect_port(handle,port,ct.cast(ct.byref(buffer,offset*ct.sizeof(ct.c_float)),ct.POINTER(ct.c_float)))
                d.run(handle,count)
                offset+=count;k+=1
            self.latency=round(controls[-1].value)
            assert 0 <= self.latency <= sample_count(.1), f'unacceptable film DSP latency: {self.latency/RATE:.3f}s'
        finally:
            d.cleanup(handle)
        return out_l,out_r


def projected_sdr(observed, reference, ranges, rate=RATE):
    """Reference speech projection: residual includes competing music AND
    processing distortion. Unlike exact guided-mask SBR, this remains useful
    on established oversampled processors with internal state.
    """
    def filtered(x):
        hp=1.-math.exp(-2.*math.pi*250./rate)
        lp=1.-math.exp(-2.*math.pi*4000./rate)
        low=mid=0.;out=array('f')
        for value in x:
            low+=hp*(value-low);mid+=lp*((value-low)-mid);out.append(mid)
        return out
    ey=exy=ex=0.
    for y,x in zip(observed,reference):
        y=filtered(y);x=filtered(x)
        for a,b in ranges:
            yy=y[a:b];xx=x[a:b]
            ex+=sum(v*v for v in xx);ey+=sum(v*v for v in yy)
            exy+=sum(a*b for a,b in zip(xx,yy))
    proj=exy*exy/max(ex,1e-20)
    return 10.*math.log10(max(proj,1e-20)/max(ey-proj,1e-20))


@unittest.skipUnless(shutil.which('gcc'), 'gcc required for response regression')
class ResponseScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory(prefix='oab-response-test-')
        lsp=Path(os.environ.get('NOLAUDIO_LSP_LIBRARY','/usr/lib/ladspa/lsp-plugins-ladspa.so'))
        if not lsp.is_file():
            raise unittest.SkipTest('actual LSP LADSPA package required (or NOLAUDIO_LSP_LIBRARY)')
        lib=Path(cls.temp.name)/'clean.so'
        subprocess.run(['gcc','-O2','-std=c11','-shared','-fPIC','-Wall','-Wextra','-Werror',
                        '-DNOLAUDIO_LSP_LIBRARY="'+str(lsp)+'"',str(ROOT/'src/oab_lsp_film.c'),'-ldl','-lm','-o',str(lib)],check=True,capture_output=True,text=True)
        cls.renderer=LspFilmRenderer(lib)
        normal_lib=Path(cls.temp.name)/'normal.so'
        subprocess.run(['gcc','-O2','-std=c11','-shared','-fPIC','-Wall','-Wextra','-Werror',
                        str(ROOT/'src/oab_clean.c'),'-lm','-o',str(normal_lib)],check=True,capture_output=True,text=True)
        cls.normal=CleanRenderer(normal_lib)
        lib2=Path(cls.temp.name)/'presence.so'
        subprocess.run(['gcc','-O2','-std=c11','-shared','-fPIC','-Wall','-Wextra','-Werror',
                        '-DOAB_DIALOGUE_TEST',str(ROOT/'src/oab_dialogue.c'),'-lm','-o',str(lib2)],
                       check=True,capture_output=True,text=True)
        cls.presence=DialogueRenderer(lib2)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_first_syllables_and_effects_at_scene_cuts(self):
        for fallback in (False,True):
            source,kind=speech_source(force_fallback=fallback)
            at,speech_case,effect_case=make_transition_cases(source)
            for focus in (False,True):
                for volume in (.4,.8,1.):
                    for name,scenario,reference in (speech_case,effect_case):
                        with self.subTest(source=kind,dialogue=focus,volume=volume,transition=name):
                            output=self.renderer.render(*scenario,volume=volume,leveling=True,dialogue=focus)
                            settled=self.renderer.render(*reference,volume=volume,leveling=True,dialogue=focus)
                            differences=segment_db(output,settled,at,self.renderer.latency)
                            print(f'{kind} {name} {volume:.0%} focus={focus}: first 50/100/200/400ms rel settled {[round(x,1) for x in differences]}')
                            self.assertLessEqual(max(abs(v) for c in output for v in c),PEAK+1e-5)
                            # Identical early content should be nearly history-
                            # independent. The original 1.1.2 lost >20 dB on
                            # the first syllable and >4 dB effect overshoot.
                            for difference,limit in zip(differences,(1.5,1.,1.,1.)):
                                self.assertLessEqual(abs(difference),limit,'scene transition changes the level of identical content')

    def test_repeated_short_action_dialogue_cuts_do_not_lose_new_words(self):
        source,kind=speech_source()
        speech=active_fragment(source,seconds=.36,target_rms=.021)
        quiet=paired_mono(repeated(speech,2.))
        loud=soundtrack(3.,1.,action=True)
        effect=tuple(edge_taper(ch[sample_count(.37):sample_count(.37)+sample_count(.28)]) for ch in loud)
        loud_pre=tuple(edge_taper(ch[:sample_count(2.)]) for ch in loud)
        pad=array('f',[0.])*sample_count(.25)
        cases=[]
        reference=[]
        markers=[]
        total=sample_count(2.)
        for _ in range(4):
            markers.append(total)
            # Matching quiet material at a cut, preserving actual target clip.
            cases.append(paired_mono(speech));reference.append(paired_mono(speech))
            total+=len(speech)
            cases.append(effect);reference.append(paired_mono(repeated(speech,.28)))
            total+=len(effect[0])
        def combine(initial,parts):
            return tuple(joined(initial[ch],*(part[ch] for part in parts),pad) for ch in range(2))
        mixed=combine(loud_pre,cases)
        settled=combine(quiet,reference)
        for focus in (False,True):
            observed=[]
            for vol in (.4,.8,1.):
                out=self.renderer.render(*mixed,volume=vol,leveling=True,dialogue=focus)
                ref=self.renderer.render(*settled,volume=vol,leveling=True,dialogue=focus)
                delay=self.renderer.latency
                cold=[]
                for at in markers:
                    first=segment_db(out,ref,at,delay,WINDOWS[:3])
                    cold.append(first)
                    for difference,limit in zip(first,(1.5,1.,1.)):
                        self.assertLessEqual(abs(difference),limit,'recurrent dialogue onset lost or overshoots after short effects')
                print(f'{kind} recurrent short scenes {vol:.0%} focus={focus}: min cold margins {[round(min(row[i] for row in cold),1) for i in range(3)]}')
                measured=[rms(out[0][at+delay:at+delay+sample_count(.2)]) for at in markers]
                observed.append(measured)
                self.assertLessEqual(max(abs(v) for c in out for v in c),PEAK+1e-5)
            self.assertTrue(all(all(a<b for a,b in zip(lower,higher)) for lower,higher in zip(observed,observed[1:])), 'early recovered voice does not obey listening volume')

    def test_actual_lsp_film_loudness_balance_across_a_complete_scene(self):
        # Relative onset correctness alone could be obtained by reducing all
        # audio to an identical, unusably low level. Verify absolute speech
        # benefit and effect control against the unchanged normal DSP.
        for fallback in (False,True):
            left,right,sections,kind=film_fixture(force_fallback=fallback)
            ranges={name:active_indexes(left,sections[name],min_time=.3,max_time=2.5)
                    for name in ('dialogue','after_action','recurrent','ordinary_dialogue',
                                 'new_scene','music','action')}
            def levels(output,lag):
                return {name:statistics.median(rms(output[i+lag:j+lag]) for i,j in frames)
                        for name,frames in ranges.items()}
            for focus in (False,True):
                observed=[]
                for volume in (.2,.4,.8,1.):
                    with self.subTest(source=kind,volume=volume,dialogue=focus):
                        normal,_=self.normal.render(left,right,volume=volume,leveling=False)
                        actual,r=self.renderer.render(left,right,volume=volume,dialogue=focus)
                        ref=levels(normal,delay_samples(RATE))
                        adjusted=levels(actual,self.renderer.latency)
                        gains={name:db_ratio(adjusted[name],value) for name,value in ref.items()}
                        whole=db_ratio(rms(actual),rms(normal))
                        contrast=db_ratio(adjusted['after_action'],adjusted['action'])
                        print(f'{kind} LSP full scene {volume:.0%} focus={focus}: dialogue '
                              f'{gains["after_action"]:+.1f}dB, effects {gains["action"]:+.1f}dB, '
                              f'overall {whole:+.1f}dB, speech/effect {contrast:+.1f}dB')
                        self.assertGreater(gains['dialogue'],2.)
                        self.assertGreater(gains['after_action'],3.)
                        self.assertGreater(gains['recurrent'],1.)
                        self.assertGreater(gains['new_scene'],2.)
                        self.assertGreater(gains['ordinary_dialogue'],-1.5)
                        self.assertGreater(gains['music'],-4.)
                        self.assertGreater(whole,-2.5)
                        self.assertLess(gains['action'],-.25)
                        self.assertLess(abs(contrast),8.,'speech/effect contrast still excessive')
                        self.assertLessEqual(max(abs(x) for ch in (actual,r) for x in ch),PEAK+1e-5)
                        observed.append(adjusted['after_action'])
                self.assertTrue(all(l<h for l,h in zip(observed,observed[1:])), 'volume progression lost')

    def test_first_syllable_when_soundtrack_is_already_playing(self):
        """Measure known speech/background stems under exactly the mixed masks."""
        for fallback in (False,True):
            source,kind=speech_source(force_fallback=fallback)
            pre=sample_count(1.8)
            n=pre+sample_count(.8)
            _,l,r=overlap_fixture(source,seconds=n/RATE)
            voice_clip=active_fragment(source,seconds=.62,target_rms=.024)
            # Keep the panned backdrop identical and active throughout. The
            # actor enters from silence with the same first syllable measured
            # in the matched reference (actor already speaking earlier).
            tail=joined(voice_clip,array('f',[0.])*(n-pre-len(voice_clip)))
            v=joined(array('f',[0.])*pre,tail)
            settled_v=joined(repeated(voice_clip,pre/RATE),tail)
            background=(l,r)
            voice=(v,v)
            settled_voice=(settled_v,settled_v)
            mixed=mix_stereo(voice,background)
            settled_mix=mix_stereo(settled_voice,background)
            # The adaptive spectral masks can be attributed exactly to the
            # known stems before the LSP stage; LSP's oversampled, adaptive
            # processing is validated on actual output by projection onto the
            # known speech (background and processing distortion are residual).
            presence=self.presence
            focused_stems=presence.render_known_stems(mixed,voice,background)
            settled_stems=presence.render_known_stems(settled_mix,settled_voice,background)
            enhanced=presence.render(mixed)
            for actual,a,b in zip(enhanced,*focused_stems):
                self.assertLess(max(abs(x-y-z) for x,y,z in zip(actual,a,b)),2e-6)
            lag=presence.latency()
            ranges=[[(pre+sample_count(a),pre+sample_count(b))] for a,b in WINDOWS]
            aligned=[[(a+lag,b+lag) for a,b in frame] for frame in ranges]
            improvements=[stereo_sbr(focused_stems,out,speech_band=True)-stereo_sbr((voice,background),frame,speech_band=True)
                          for frame,out in zip(ranges,aligned)]
            loss=[stereo_sbr(focused_stems,out,speech_band=True)-stereo_sbr(settled_stems,out,speech_band=True) for out in aligned]
            print(f'{kind} spectral first syllables: SBR changes {[round(x,1) for x in improvements]}, relative settled {[round(x,1) for x in loss]}')
            # Preserve the existing adaptive focus benefit; this is not
            # perfect source separation and no deep model is used here.
            for gain,target in zip(improvements,(.5,1.,2.5,3.)):
                self.assertGreaterEqual(gain,target,'dialogue enhancement regressed over established music')
            for diff,target in zip(loss,(-3.,-2.5,-2.,-2.)):
                self.assertGreaterEqual(diff,target,'first syllables remain masked compared to same settled dialogue')
            for volume in (.4,.8,1.):
                with self.subTest(source=kind,volume=volume):
                    actual=self.renderer.render(*mixed,volume=volume,dialogue=True);actual_lag=self.renderer.latency
                    baseline=self.renderer.render(*mixed,volume=volume,dialogue=False);base_lag=self.renderer.latency
                    actual=tuple(x[actual_lag:] for x in actual)
                    baseline=tuple(x[base_lag:] for x in baseline)
                    gain=[projected_sdr(actual,voice,frame)-projected_sdr(baseline,voice,frame) for frame in ranges]
                    print(f'{kind} mixed LSP {volume:.0%} focus improvement (speech-band SI-SDR) {[round(x,1) for x in gain]}')
                    self.assertLessEqual(max(abs(v) for c in actual for v in c),PEAK+1e-5)
                    self.assertGreaterEqual(gain[0],.5,'dialogue focus does not improve first 50ms after final protection')
                    self.assertGreaterEqual(gain[1],.5,'dialogue focus does not improve first 100ms after final protection')
