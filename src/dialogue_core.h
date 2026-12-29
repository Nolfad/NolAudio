/* SPDX-License-Identifier: MIT
 * NolAudio: bounded, time/frequency-adaptive stereo dialogue focus.
 *
 * A soft spectral mask uses center coherence and plausible speech activity
 * (novel centered energy across multiple speech bands). It can improve the
 * audibility of centered speech competing with panned music and effects. It
 * is not source separation: similar colocated sources share the mask.
 *
 * The transform uses a sqrt-Hann analysis/synthesis pair with fourfold
 * overlap. At unity gain the output reconstructs the input, delayed by one
 * window. All state/coefficients are allocated on create, never in process.
 */
#ifndef OAB_DIALOGUE_CORE_H
#define OAB_DIALOGUE_CORE_H
#include <float.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

#define OAB_DLG_PI 3.1415926535897932384626433832795
#define OAB_DLG_ACTIVITY_BANDS 5

typedef struct { double re,im; } OabDlgComplex;
typedef struct OabDialogue {
    unsigned long rate,n,hop,write,tick,bins;
    unsigned long *reverse;
    double *window,*weight,*input_mid,*input_side,*output_mid,*output_side;
    double *mid_power,*side_power,*floor_power,*gain_mid,*gain_side;
    OabDlgComplex *twiddle,*packed,*mid,*side;
    double activity,coherence_coeff,activity_attack,activity_release;
    double floor_attack,floor_release,mask_attack,mask_release,bin_scale;
} OabDialogue;

static double oab_dlg_smooth(double x) {
    x=fmin(1.,fmax(0.,x)); return x*x*(3.-2.*x);
}
static unsigned long oab_dialogue_latency(unsigned long rate) {
    if (rate<8000 || rate>768000) return 0;
    unsigned long n=128;
    while ((double)n<rate*.018) n*=2;
    return n;
}
static void oab_dialogue_free(OabDialogue *p) {
    if (!p) return;
    free(p->reverse);free(p->window);free(p->weight);
    free(p->input_mid);free(p->input_side);free(p->output_mid);free(p->output_side);
    free(p->mid_power);free(p->side_power);free(p->floor_power);free(p->gain_mid);free(p->gain_side);
    free(p->twiddle);free(p->packed);free(p->mid);free(p->side);free(p);
}
static void oab_dialogue_activate(OabDialogue *p) {
    if (!p) return;
    p->write=p->tick=0;p->activity=0.;
    memset(p->input_mid,0,p->n*sizeof(double));memset(p->input_side,0,p->n*sizeof(double));
    memset(p->output_mid,0,p->n*sizeof(double));memset(p->output_side,0,p->n*sizeof(double));
    memset(p->mid_power,0,p->bins*sizeof(double));memset(p->side_power,0,p->bins*sizeof(double));
    memset(p->floor_power,0,p->bins*sizeof(double));
    for(unsigned long k=0;k<p->bins;++k)p->gain_mid[k]=p->gain_side[k]=1.;
}
static OabDialogue *oab_dialogue_create(unsigned long rate) {
    unsigned long n=oab_dialogue_latency(rate);
    if (!n) return NULL;
    OabDialogue *p=calloc(1,sizeof(*p));if(!p)return NULL;
    p->rate=rate;p->n=n;p->bins=n/2+1;p->hop=n/4;
#define OAB_DLG_ALLOC(field,count) do { p->field=calloc((count),sizeof(*p->field)); if(!p->field){oab_dialogue_free(p);return NULL;} }while(0)
    OAB_DLG_ALLOC(reverse,n);OAB_DLG_ALLOC(window,n);OAB_DLG_ALLOC(weight,p->bins);
    OAB_DLG_ALLOC(input_mid,n);OAB_DLG_ALLOC(input_side,n);OAB_DLG_ALLOC(output_mid,n);OAB_DLG_ALLOC(output_side,n);
    OAB_DLG_ALLOC(mid_power,p->bins);OAB_DLG_ALLOC(side_power,p->bins);OAB_DLG_ALLOC(floor_power,p->bins);
    OAB_DLG_ALLOC(gain_mid,p->bins);OAB_DLG_ALLOC(gain_side,p->bins);OAB_DLG_ALLOC(twiddle,n/2);
    OAB_DLG_ALLOC(packed,n);OAB_DLG_ALLOC(mid,p->bins);OAB_DLG_ALLOC(side,p->bins);
#undef OAB_DLG_ALLOC
    for(unsigned long i=0;i<n;++i){
        p->window[i]=sqrt(.5-.5*cos(2.*OAB_DLG_PI*i/n));
        unsigned long a=i,b=0;for(unsigned long bits=n;bits>1;bits>>=1){b=(b<<1)|(a&1);a>>=1;}p->reverse[i]=b;
    }
    for(unsigned long i=0;i<n/2;++i){double a=-2.*OAB_DLG_PI*i/n;p->twiddle[i].re=cos(a);p->twiddle[i].im=sin(a);}
    for(unsigned long i=0;i<p->bins;++i){
        double hz=(double)i*rate/n;
        /* Include many voices' low harmonics while avoiding sub-bass and
         * high-treble narrowing. Smooth independent spectral boundaries. */
        p->weight[i]=oab_dlg_smooth((hz-100.)/105.)*oab_dlg_smooth((6500.-hz)/2200.);
    }
    double dt=(double)p->hop/rate;
    p->coherence_coeff=-expm1(-dt/.023);
    p->activity_attack=-expm1(-dt/.035);p->activity_release=-expm1(-dt/.240);
    p->floor_attack=-expm1(-dt/.65);p->floor_release=-expm1(-dt/.080);
    p->mask_attack=-expm1(-dt/.030);p->mask_release=-expm1(-dt/.075);
    p->bin_scale=(double)rate/n/50.;
    oab_dialogue_activate(p);return p;
}
static void oab_dlg_fft(OabDialogue *p,OabDlgComplex *data,int inverse) {
    unsigned long n=p->n;
    for(unsigned long i=0;i<n;++i){unsigned long j=p->reverse[i];if(j>i){OabDlgComplex t=data[i];data[i]=data[j];data[j]=t;}}
    for(unsigned long len=2;len<=n;len*=2){
        unsigned long half=len/2,step=n/len;
        for(unsigned long base=0;base<n;base+=len){
            for(unsigned long k=0;k<half;++k){
                OabDlgComplex w=p->twiddle[k*step],a=data[base+k],b=data[base+k+half];
                if(inverse)w.im=-w.im;
                double re=w.re*b.re-w.im*b.im,im=w.re*b.im+w.im*b.re;
                data[base+k]=(OabDlgComplex){a.re+re,a.im+im};data[base+k+half]=(OabDlgComplex){a.re-re,a.im-im};
            }
        }
    }
    if(inverse){double inv=1./n;for(unsigned long i=0;i<n;++i){data[i].re*=inv;data[i].im*=inv;}}
}
static double oab_dlg_abs2(OabDlgComplex z){return z.re*z.re+z.im*z.im;}
static void oab_dlg_analyze(OabDialogue *p) {
    double evidence[OAB_DLG_ACTIVITY_BANDS]={0.};
    const double scale=(double)p->n*p->n;
    for(unsigned long k=0;k<p->bins;++k){
        double em=oab_dlg_abs2(p->mid[k]),es=oab_dlg_abs2(p->side[k]);
        p->mid_power[k]+=p->coherence_coeff*(em-p->mid_power[k]);
        p->side_power[k]+=p->coherence_coeff*(es-p->side_power[k]);
        double centered=fmax(0.,p->mid_power[k]-1.6*p->side_power[k]);
        double previous=p->floor_power[k];
        double coeff=centered>previous?p->floor_attack:p->floor_release;
        p->floor_power[k]+=coeff*(centered-previous);
        if(p->mid_power[k]<1e-25)p->mid_power[k]=0.;
        if(p->side_power[k]<1e-25)p->side_power[k]=0.;
        if(p->floor_power[k]<1e-25)p->floor_power[k]=0.;
        double hz=(double)k*p->rate/p->n;
        if(hz<210.||hz>5750.)continue;
        unsigned band=hz<550.?0:hz<1100.?1:hz<2000.?2:hz<3400.?3:4;
        /* Plausible active center energy: strong coherence, temporal
         * novelty relative to the slower spectral floor, and a noise gate.
         * A single sustained center tone does not qualify by itself. */
        double coherence=centered/(p->mid_power[k]+p->side_power[k]+scale*1e-12);
        double novelty=fmax(0.,centered-previous)/(centered+scale*1e-12);
        double strength=centered/(centered+scale*1e-9);
        evidence[band]+=p->bin_scale*oab_dlg_smooth((coherence-.25)/.50)*oab_dlg_smooth((novelty-.10)/.55)*strength;
    }
    double total=0.,largest=0.;
    for(unsigned i=0;i<OAB_DLG_ACTIVITY_BANDS;++i){
        double presence=oab_dlg_smooth(evidence[i]/2.0);total+=presence;largest=fmax(largest,presence);
    }
    /* Require variation across more than one region. Continuous music beds
     * or a centered pad should not cause persistent global ducking. */
    double target_activity=oab_dlg_smooth((total-largest-.10)/.70);
    double activity_coeff=target_activity>p->activity?p->activity_attack:p->activity_release;
    p->activity+=activity_coeff*(target_activity-p->activity);
    for(unsigned long k=0;k<p->bins;++k){
        double em=p->mid_power[k],es=p->side_power[k];
        double confidence=oab_dlg_smooth(((em-es)/(em+es+scale*1e-12)-.30)/.52);
        double focus=p->weight[k]*p->activity;
        /* Distinguish *whole panned bins* from coherent center. Attenuating
         * only side would still reinforce the mid part of a panned melody.
         * A soft mask preserves gradual spatial cues between the extremes. */
        double mid_target=1.+focus*((.40+1.35*confidence)-1.);
        double side_target=1.+focus*((.40+.18*confidence)-1.);
        if(em+es<scale*1e-12)mid_target=side_target=1.;
        double cm=mid_target<p->gain_mid[k]?p->mask_attack:p->mask_release;
        double cs=side_target<p->gain_side[k]?p->mask_attack:p->mask_release;
        p->gain_mid[k]+=cm*(mid_target-p->gain_mid[k]);p->gain_side[k]+=cs*(side_target-p->gain_side[k]);
    }
}
/* Mid and side are real, so one complex transform carries both: mid in the
 * real part and side in the imaginary part, split by conjugate symmetry. */
static void oab_dlg_frame(OabDialogue *p,const OabDialogue *guide) {
    unsigned long n=p->n,mask=n-1;
    for(unsigned long i=0;i<n;++i){
        unsigned long index=(p->write+i)&mask;
        p->packed[i]=(OabDlgComplex){p->input_mid[index]*p->window[i],p->input_side[index]*p->window[i]};
    }
    oab_dlg_fft(p,p->packed,0);
    for(unsigned long k=0;k<p->bins;++k){
        OabDlgComplex a=p->packed[k],b=p->packed[(n-k)&mask];
        p->mid[k]=(OabDlgComplex){.5*(a.re+b.re),.5*(a.im-b.im)};
        p->side[k]=(OabDlgComplex){.5*(a.im+b.im),.5*(b.re-a.re)};
    }
    if(!guide){oab_dlg_analyze(p);guide=p;}
    for(unsigned long k=0;k<p->bins;++k){
        double gm=guide->gain_mid[k],gs=guide->gain_side[k];
        OabDlgComplex m={p->mid[k].re*gm,p->mid[k].im*gm},s={p->side[k].re*gs,p->side[k].im*gs};
        p->packed[k]=(OabDlgComplex){m.re-s.im,m.im+s.re};
        p->packed[(n-k)&mask]=(OabDlgComplex){m.re+s.im,s.re-m.im};
    }
    oab_dlg_fft(p,p->packed,1);
    for(unsigned long i=0;i<n;++i){
        unsigned long index=(p->write+i)&mask;
        double w=.5*p->window[i];
        p->output_mid[index]+=p->packed[i].re*w;p->output_side[index]+=p->packed[i].im*w;
    }
}
static float oab_dlg_finite(double sample){if(!isfinite(sample))return 0.f;return (float)fmin(fmax(-FLT_MAX,sample),FLT_MAX);}
static void oab_dlg_sample(OabDialogue *p,float left,float right,float *out_l,float *out_r,const OabDialogue *guide) {
    double l=isfinite(left)?left:0.,r=isfinite(right)?right:0.;
    unsigned long i=p->write;
    double mid=p->output_mid[i],side=p->output_side[i];
    p->output_mid[i]=p->output_side[i]=0.;
    p->input_mid[i]=.5*(l+r);p->input_side[i]=.5*(l-r);
    p->write=(i+1)&(p->n-1);
    if(++p->tick==p->hop){p->tick=0;oab_dlg_frame(p,guide);}
    *out_l=oab_dlg_finite(mid+side);*out_r=oab_dlg_finite(mid-side);
}
static void oab_dialogue_process(OabDialogue *p,float left,float right,float *out_l,float *out_r){
    oab_dlg_sample(p,left,right,out_l,out_r,NULL);
}
#endif /* OAB_DIALOGUE_CORE_H */
