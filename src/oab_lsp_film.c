/* SPDX-License-Identifier: MIT
 * NolAudio adapter for the upstream Linux Studio Plugins LADSPA DSP.
 *
 * Dynamic range processing and oversampled peak limiting are performed by the
 * actual distribution-provided LSP Sidechain Dynamics Processor Stereo and
 * Limiter Stereo (LGPL-3.0-or-later), not a private compressor approximation.
 * This adapter supplies the existing volume law, linked detector routing and
 * controls, an optional dialog analyzer, and a stable LADSPA interface.
 * All plugin loading, allocation, validation and latency measurement happen
 * before the first real-time callback.
 */
#include "mini_ladspa.h"
#include "dialogue_core.h"
#ifdef OAB_HAVE_DPDFNET
#include "oab_dpdfnet.h"
#endif
#include <dlfcn.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef NOLAUDIO_LSP_LIBRARY
#define NOLAUDIO_LSP_LIBRARY "/usr/lib/ladspa/lsp-plugins-ladspa.so"
#endif
#define BLOCK 256
#define NAMESP "http://lsp-plug.in/plugins/ladspa/"
#define FILM_ID 795423
#define DIALOGUE_ID 795424

enum { IN_L, IN_R, OUT_L, OUT_R, VOL_L, VOL_R, CURVE, DRIVE, CEILING, LATENCY, PORTS };
typedef const LADSPA_Descriptor *(*DescriptorFn)(unsigned long);
typedef struct {
    const LADSPA_Descriptor *desc;
    LADSPA_Handle handle;
    float *controls;
    unsigned long rate;
    int active;
    float *audio[6];
    unsigned long audio_index[6], audio_count;
} Upstream;
/* Média móvel da potência. */
typedef struct { double *ring,sum; unsigned long size,at; } Average;
typedef struct {
    LADSPA_Data *port[PORTS];
    void *library;
    Upstream dp, lim;
    float in[2][BLOCK], side[BLOCK], middle[2][BLOCK], out[2][BLOCK];
    unsigned long rate, latency;
    unsigned long dp_outgain, dp_gain[3], lim_threshold;
    Average power[2];
    double balance[2], balance_step, volume_current;
    int volume_initialized;
    OabDialogue *dialogue;
#ifdef OAB_HAVE_DPDFNET
    oab_dpdfnet *model;
#endif
} Film;

static double bounded(double value, double low, double high, double invalid) {
    return isfinite(value) ? fmin(high,fmax(low,value)) : invalid;
}
static double db_gain(double db) { return pow(10.,db/20.); }
static double average(Average *a,double value) {
    a->sum+=value-a->ring[a->at];a->ring[a->at]=value;
    if(++a->at==a->size)a->at=0;
    return fmax(0.,a->sum/a->size);
}
/* Nível do som para o nivelador. Um ciclo de voz grave dura até 13 ms: uma
 * média mais curta sobe e desce dentro do ciclo, o ganho vai junto e a voz sai
 * áspera. Duas médias de tamanhos diferentes apagam o ciclo e, ao contrário de
 * uma queda exponencial, esquecem a cena anterior por completo em 22 ms. */
static float level(Film *p,double left,double right) {
    return (float)sqrt(average(&p->power[1],average(&p->power[0],.5*(left*left+right*right))));
}
static int create_level(Film *p) {
    const double seconds[]={.013,.009};
    for(unsigned i=0;i<2;++i) {
        p->power[i].size=(unsigned long)(seconds[i]*p->rate);
        p->power[i].ring=calloc(p->power[i].size,sizeof(double));
        if(!p->power[i].ring)return 0;
    }
    return 1;
}
static void reset_level(Film *p) {
    for(unsigned i=0;i<2;++i) {
        memset(p->power[i].ring,0,p->power[i].size*sizeof(double));
        p->power[i].sum=0.;p->power[i].at=0;
    }
}

/* LADSPA default hints are an ABI convention shared by old and new LSP
 * binaries; never assume a specific port number or a missing control=zero. */
static float port_default(const LADSPA_PortRangeHint *h) {
    const unsigned hint=(unsigned)h->HintDescriptor;
    const double lo=h->LowerBound, hi=h->UpperBound;
    double value=0.;
    switch(hint&0x3c0u) {
        case 0x40: value=lo; break;
        case 0x140: value=hi; break;
        case 0x80: case 0xc0: case 0x100: {
            double fraction=(hint&0x3c0u)==0x80?.25:(hint&0x3c0u)==0xc0?.5:.75;
            value=((hint&0x10u) && lo>0. && hi>0.) ?
                exp((1.-fraction)*log(lo)+fraction*log(hi)) : (1.-fraction)*lo+fraction*hi;
            break;
        }
        case 0x240: value=1.; break;
        case 0x280: value=100.; break;
        case 0x2c0: value=440.; break;
        default: break;
    }
    if ((hint&1u) && value<lo) value=lo;
    if ((hint&2u) && value>hi) value=hi;
    if (hint&0x20u) value=round(value);
    return (float)value;
}
static const LADSPA_Descriptor *find_desc(DescriptorFn fn,const char *name) {
    for (unsigned long i=0;i<1024;++i) {
        const LADSPA_Descriptor *d=fn(i);
        if (!d) break;
        if (d->Label && strcmp(d->Label,name)==0) return d;
    }
    return NULL;
}
static int find_port(const Upstream *u,const char *name,int type) {
    for (unsigned long i=0;i<u->desc->PortCount;++i)
        if (u->desc->PortDescriptors[i]==type && u->desc->PortNames[i] &&
            strcmp(u->desc->PortNames[i],name)==0) return (int)i;
    return -1;
}
static int set_control(Upstream *u,const char *name,float value) {
    int i=find_port(u,name,LADSPA_PORT_INPUT|LADSPA_PORT_CONTROL);
    if (i<0) return 0;
    const LADSPA_PortRangeHint *h=&u->desc->PortRangeHints[i];
    if ((h->HintDescriptor&1) && value<h->LowerBound) return 0;
    if ((h->HintDescriptor&2) && value>h->UpperBound) return 0;
    u->controls[i]=value; return 1;
}
static int optional_control(Upstream *u,const char *name,float val) {
    int i=find_port(u,name,LADSPA_PORT_INPUT|LADSPA_PORT_CONTROL);
    return i<0 || set_control(u,name,val);
}
static void stop_module(Upstream *u) {
    if (u->handle) {
        if (u->active && u->desc->deactivate) u->desc->deactivate(u->handle);
        u->desc->cleanup(u->handle);
    }
    u->handle=NULL;u->active=0;
}
static void free_module(Upstream *u) {
    stop_module(u);free(u->controls);u->controls=NULL;
}
static int start_module(Upstream *u) {
    u->handle=u->desc->instantiate(u->desc,u->rate);
    if (!u->handle) return 0;
    for (unsigned long i=0;i<u->desc->PortCount;++i)
        if (u->desc->PortDescriptors[i]&LADSPA_PORT_CONTROL)
            u->desc->connect_port(u->handle,i,&u->controls[i]);
    for (unsigned long i=0;i<u->audio_count;++i)
        u->desc->connect_port(u->handle,u->audio_index[i],u->audio[i]);
    if (u->desc->activate) u->desc->activate(u->handle);
    u->active=1;
    return 1;
}
static int prepare_module(Upstream *u,const LADSPA_Descriptor *d,unsigned long rate,
                          float *in_l,float *in_r,float *out_l,float *out_r,float *side) {
    if (!d || !d->instantiate || !d->connect_port || !d->run || !d->cleanup ||
        !d->PortNames || !d->PortDescriptors || !d->PortRangeHints || d->PortCount>4096) return 0;
    u->desc=d;u->rate=rate;
    u->controls=calloc(d->PortCount,sizeof(float));
    if (!u->controls) return 0;
    for (unsigned long i=0;i<d->PortCount;++i)
        if (d->PortDescriptors[i]==(LADSPA_PORT_INPUT|LADSPA_PORT_CONTROL))
            u->controls[i]=port_default(&d->PortRangeHints[i]);
    static const char *const names[]={"Input L","Input R","Output L","Output R",
                                     "Sidechain input Left","Sidechain input Right"};
    float *buffers[]={in_l,in_r,out_l,out_r,side,side};
    u->audio_count=side?6:4;
    unsigned long found=0;
    for (unsigned long i=0;i<d->PortCount;++i)
        if (d->PortDescriptors[i]&LADSPA_PORT_AUDIO) ++found;
    if (found!=u->audio_count) return 0;
    for (unsigned long i=0;i<u->audio_count;++i) {
        int type=LADSPA_PORT_AUDIO|((i==2||i==3)?LADSPA_PORT_OUTPUT:LADSPA_PORT_INPUT);
        int ix=find_port(u,names[i],type);
        if (ix<0) return 0;
        u->audio_index[i]=(unsigned long)ix;u->audio[i]=buffers[i];
    }
    return 1;
}
static int configure_modules(Film *p) {
    Upstream *dp=&p->dp,*lim=&p->lim;
    /* External sidechain receives the stereo level, so a loud out-of-phase
     * or panned effect cannot disappear in a mono sum. level() already
     * averages it (hence peak mode); LSP performs the attack/release,
     * curve, and lookahead. */
    const struct {const char *name;float value;} dp_controls[]={
        {"Bypass",0},{"Input gain (G)",1},{"Output gain (G)",1},
        {"Sidechain type",2},{"Sidechain mode",0},{"Sidechain lookahead (ms)",20},
        {"Sidechain source",0},{"Sidechain reactivity (ms)",5},{"Sidechain preamp (G)",1},
        {"Sidechain listen",0},{"High-pass filter mode",0},{"Low-pass filter mode",0},
        {"Attack time default (ms)",3},{"Release time default (ms)",5},
        {"Low-level ratio",1},{"High-level ratio",4},{"Overall makeup gain (G)",1},
        {"Dry gain (G)",0},{"Wet gain (G)",1}
    };
    for (unsigned long i=0;i<sizeof(dp_controls)/sizeof(dp_controls[0]);++i)
        if (!set_control(dp,dp_controls[i].name,dp_controls[i].value)) return 0;
    if (!optional_control(dp,"Stereo split",0) ||
        !optional_control(dp,"Hold time (ms)",0) ||
        !optional_control(dp,"Dry/Wet balance (%)",100)) return 0;
    /* LSP 1.2.37 adds pre-mix cross-feeds. Keep external detector and
     * audio paths independent just like the earlier LADSPA modules. */
    const char *const pre_mix[] = {"Input to Link mix (G)","Link to Input mix (G)",
        "Link to Sidechain mix (G)","Input to Sidechain mix (G)",
        "Sidechain to Input mix (G)","Sidechain to Link mix (G)"};
    for (unsigned i=0;i<sizeof(pre_mix)/sizeof(pre_mix[0]);++i)
        if (!optional_control(dp,pre_mix[i],0) || !optional_control(lim,pre_mix[i],0)) return 0;
    /* Curve points are levels (input dBFS -> output dBFS), not fixed
     * compressor makeup boosts. The output levels of the last three points
     * are selected by the existing volume law, below. */
    const double inputs[]={-60.,-42.,-23.,-7.};
    const double outputs[]={-60.,-30.,-20.,-13.};
    char name[64];
    /* Upstream renamed the four indexed control groups 0..3 -> 1..4
     * in newer LSP. Select the exact naming scheme once, not aliases
     * per point (which could silently assign the same control twice). */
    unsigned base = find_port(dp,"Point enable 0",LADSPA_PORT_INPUT|LADSPA_PORT_CONTROL)>=0?0:1;
    for (unsigned i=0;i<4;++i) {
        unsigned point=i+base;
        snprintf(name,sizeof(name),"Point enable %u",point);
        if (!set_control(dp,name,1)) return 0;
        snprintf(name,sizeof(name),"Threshold %u (G)",point);
        if (!set_control(dp,name,(float)db_gain(inputs[i]))) return 0;
        snprintf(name,sizeof(name),"Gain %u (G)",point);
        if (!set_control(dp,name,(float)db_gain(outputs[i]))) return 0;
        int ix=find_port(dp,name,LADSPA_PORT_INPUT|LADSPA_PORT_CONTROL);
        if (i) p->dp_gain[i-1]=(unsigned long)ix;
        snprintf(name,sizeof(name),"Knee %u (G)",point);
        if (!set_control(dp,name,(float)db_gain(-2))) return 0;
        snprintf(name,sizeof(name),"Attack enable %u",point);
        if (!set_control(dp,name,0)) return 0;
        snprintf(name,sizeof(name),"Release enable %u",point);
        if (!set_control(dp,name,0)) return 0;
    }
    const struct {const char *name;float value;} lim_controls[]={
        {"Bypass",0},{"Input gain (G)",1},{"Output gain (G)",1},{"Sidechain preamp (G)",1},
        {"Automatic level regulation",0},{"Operating mode",0},{"Threshold (G)",.8f},
        {"Gain boost",0},{"Lookahead (ms)",8},{"Attack time (ms)",3},
        {"Release time (ms)",20},{"Oversampling",6},{"Dithering",0},{"Stereo linking (%)",100}
    };
    for (unsigned long i=0;i<sizeof(lim_controls)/sizeof(lim_controls[0]);++i)
        if (!set_control(lim,lim_controls[i].name,lim_controls[i].value)) return 0;
    /* Limiter 1.2.37 distinguishes knee level from ALR knee smoothing.
     * Its former Knee (G) control maps exactly to Knee level (G).
     * Automatic level regulation is disabled, as before. */
    const char *knee=find_port(lim,"Knee (G)",LADSPA_PORT_INPUT|LADSPA_PORT_CONTROL)>=0?
        "Knee (G)":"Knee level (G)";
    if (!set_control(lim,knee,1) || !optional_control(lim,"Sidechain type",0)) return 0;
    p->dp_outgain=(unsigned long)find_port(dp,"Output gain (G)",LADSPA_PORT_INPUT|LADSPA_PORT_CONTROL);
    p->lim_threshold=(unsigned long)find_port(lim,"Threshold (G)",LADSPA_PORT_INPUT|LADSPA_PORT_CONTROL);
    return 1;
}
static double set_volume(Film *p,double m,double curve,double drive,double ceiling) {
    const double mapped=curve>=.5?(m<=.2?2.*m:m+.2):m;
    const double request=mapped*mapped*mapped*db_gain(drive);
    const double budget=db_gain(ceiling-.4)*pow(fmin(1.,mapped/(curve>=.5?1.2:1.)),1.5);
    p->dp.controls[p->dp_outgain]=(float)request;
    /* Scale the curve relative to the user's selected volume/headroom so
     * normal-level effects do not drive the limiter harder the higher the
     * slider goes. For quiet content retain the original max gain law;
     * at -60 dBFS the curve is unity before requested drive. The target
     * points are not an absolute listening-level cap. */
    const double caps[]={.22,.26,.26};
    const double natural[]={db_gain(-30),db_gain(-20),db_gain(-13)};
    for (unsigned i=0;i<3;++i) {
        double target=request>1e-20?fmin(natural[i],caps[i]*budget/request):natural[i];
        p->dp.controls[p->dp_gain[i]]=(float)fmax(db_gain(-72),target);
    }
    p->lim.controls[p->lim_threshold]=(float)fmax(db_gain(-48),budget);
    return budget;
}
static void run_modules(Film *p,unsigned long count) {
    p->dp.desc->run(p->dp.handle,count);
    p->lim.desc->run(p->lim.handle,count);
}
/* Older LSP 1.1.x LADSPA exposes "latency" but reports 0. The actual
 * sample delay is measured once on an inaudible isolated impulse, before
 * the graph is connected, and the probe instances are destroyed instead
 * of leaking their state into real playback. This also handles the
 * different oversampling group delays in distro versions. */
static int measure_latency(Film *p) {
    (void)set_volume(p,.8,1.,18.,-1.2);
    const unsigned long at=p->rate/50, end=p->rate/8;
    double amplitude=0.;unsigned long peak=0;
    for (unsigned long i=0;i<end;) {
        unsigned long count=end-i>BLOCK?BLOCK:end-i;
        for (unsigned long j=0;j<count;++j) {
            const float x=i+j==at?.02f:0.f;
            p->in[0][j]=p->in[1][j]=p->side[j]=x;
        }
        run_modules(p,count);
        for (unsigned long j=0;j<count;++j) {
            double value=fabs(p->out[0][j]);
            if (value>amplitude) {amplitude=value;peak=i+j;}
        }
        i+=count;
    }
    if (!isfinite(amplitude)||amplitude<1.e-8||peak<at) return 0;
    p->latency=peak-at;
    if (p->latency<p->rate/50||p->latency>p->rate/20) return 0;
    if (p->dialogue) p->latency+=oab_dialogue_latency(p->rate);
#ifdef OAB_HAVE_DPDFNET
    if (p->model) p->latency+=oab_dpdfnet_latency(p->model);
#endif
    return 1;
}
static void cleanup(LADSPA_Handle handle) {
    Film *p=handle;if(!p)return;
    free_module(&p->dp);free_module(&p->lim);oab_dialogue_free(p->dialogue);
    for(unsigned i=0;i<2;++i)free(p->power[i].ring);
#ifdef OAB_HAVE_DPDFNET
    oab_dpdfnet_free(p->model);
#endif
    if (p->library) dlclose(p->library);
    free(p);
}
static LADSPA_Handle create(const LADSPA_Descriptor *d,unsigned long rate) {
    if (!d||rate<8000||rate>768000) return NULL;
    Film *p=calloc(1,sizeof(*p));if(!p)return NULL;
    p->rate=rate;p->balance_step=1.-exp(-1./(.010*rate));
    if(!create_level(p)){cleanup(p);return NULL;}
    if(d->UniqueID==DIALOGUE_ID) {
#ifdef OAB_HAVE_DPDFNET
        p->model=oab_dpdfnet_create(rate);
        if (!p->model)
#endif
        {
            p->dialogue=oab_dialogue_create(rate);
            if(!p->dialogue){cleanup(p);return NULL;}
        }
    }
    /* This absolute path is supplied by the packaging/installer and verified
     * before committing any system audio routing changes. */
    const char *path=NOLAUDIO_LSP_LIBRARY;
    if(path[0]!='/'){cleanup(p);return NULL;}
    p->library=dlopen(path,RTLD_NOW|RTLD_LOCAL);
    if(!p->library){cleanup(p);return NULL;}
    DescriptorFn fn=(DescriptorFn)dlsym(p->library,"ladspa_descriptor");
    if(!fn || !prepare_module(&p->dp,find_desc(fn,NAMESP "sc_dyna_processor_stereo"),rate,
                             p->in[0],p->in[1],p->middle[0],p->middle[1],p->side) ||
       !prepare_module(&p->lim,find_desc(fn,NAMESP "limiter_stereo"),rate,
                             p->middle[0],p->middle[1],p->out[0],p->out[1],NULL) ||
       !configure_modules(p)||!start_module(&p->dp)||!start_module(&p->lim)||!measure_latency(p)) {
        cleanup(p);return NULL;
    }
    /* Discard calibration state, recreate production instances. */
    stop_module(&p->dp);stop_module(&p->lim);
    if(!start_module(&p->dp)||!start_module(&p->lim)){cleanup(p);return NULL;}
    return p;
}
static void connect(LADSPA_Handle handle,unsigned long port,LADSPA_Data *data) {
    Film *p=handle;
    if(p&&port<PORTS){p->port[port]=data;if(port==LATENCY&&data)*data=(float)p->latency;}
}
static void activate(LADSPA_Handle handle) {
    Film *p=handle;if(!p)return;
    p->balance[0]=p->balance[1]=0.;p->volume_initialized=0;
    reset_level(p);
    if(p->dialogue)oab_dialogue_activate(p->dialogue);
#ifdef OAB_HAVE_DPDFNET
    if(p->model)oab_dpdfnet_activate(p->model);
#endif
    if(p->dp.desc->activate)p->dp.desc->activate(p->dp.handle);
    if(p->lim.desc->activate)p->lim.desc->activate(p->lim.handle);
    if(p->port[LATENCY])*p->port[LATENCY]=(float)p->latency;
}
static void process(LADSPA_Handle handle,unsigned long count) {
    Film *p=handle;if(!p||!p->port[IN_L]||!p->port[IN_R]||!p->port[OUT_L]||!p->port[OUT_R])return;
    const double left=bounded(p->port[VOL_L]?*p->port[VOL_L]:0.,0.,1.5,0.);
    const double right=bounded(p->port[VOL_R]?*p->port[VOL_R]:0.,0.,1.5,0.);
    const double m=fmax(left,right);
    const double curve=bounded(p->port[CURVE]?*p->port[CURVE]:0.,0.,1.,0.);
    const double drive=bounded(p->port[DRIVE]?*p->port[DRIVE]:0.,0.,18.,0.);
    const double ceiling=bounded(p->port[CEILING]?*p->port[CEILING]:-1.2,-12.,-1.,-1.2);
    /* Upstream LSP controls take effect at run() boundaries. Smooth only
     * externally requested volume changes in small control-update blocks,
     * never the scene detector or the audio dynamic envelope. Keep true mute
     * immediate and use ordinary 256-sample blocks for stable settings. */
    if(!p->volume_initialized || m==0.) {
        p->volume_current=m;p->volume_initialized=1;
    }
    const double bal[]={m>0.?pow(left/m,3.):0.,m>0.?pow(right/m,3.):0.};
    const double max_sample=db_gain(ceiling);
    for(unsigned long at=0;at<count;) {
        unsigned long n=count-at>BLOCK?BLOCK:count-at;
        if(fabs(p->volume_current-m)>1.e-5) {
            n=n>8?8:n;
            p->volume_current+=(1.-exp(-(double)n/(p->rate*.025)))*(m-p->volume_current);
        } else p->volume_current=m;
        (void)set_volume(p,p->volume_current,curve,drive,ceiling);
        for(unsigned long i=0;i<n;++i) {
            float l=p->port[IN_L][at+i],r=p->port[IN_R][at+i];
            /* Discard non-audio pathological floats before any plugin
             * squares them internally. Ordinary floating-point headroom
             * still passes unchanged. */
            if(!isfinite(l)||fabsf(l)>256.f)l=0.f;
            if(!isfinite(r)||fabsf(r)>256.f)r=0.f;
#ifdef OAB_HAVE_DPDFNET
            if(p->model)oab_dpdfnet_process(p->model,l,r,&l,&r);
            else
#endif
            if(p->dialogue)oab_dialogue_process(p->dialogue,l,r,&l,&r);
            p->in[0][i]=l;p->in[1][i]=r;
            p->side[i]=level(p,l,r);
        }
        run_modules(p,n);
        for(unsigned long i=0;i<n;++i){
            for(unsigned c=0;c<2;++c) {
                if(bal[c]==0.)p->balance[c]=0.;
                else p->balance[c]+=p->balance_step*(bal[c]-p->balance[c]);
            }
            double l=(double)p->out[0][i]*p->balance[0],r=(double)p->out[1][i]*p->balance[1];
            if(!isfinite(l))l=0.;
            if(!isfinite(r))r=0.;
            /* Exceptional numerical guard, not the ordinary compressor.
             * The upstream oversampled limiter performs peak protection. */
            double peak=fmax(fabs(l),fabs(r));
            if(peak>max_sample){double q=max_sample/peak;l*=q;r*=q;}
            p->port[OUT_L][at+i]=(float)l;p->port[OUT_R][at+i]=(float)r;
        }
        at+=n;
    }
    if(p->port[LATENCY])*p->port[LATENCY]=(float)p->latency;
}
static const LADSPA_PortDescriptor ports[PORTS]={9,9,10,10,5,5,5,5,5,6};
static const char *const names[PORTS]={"Input L","Input R","Output L","Output R",
    "Volume L","Volume R","Curve","Drive (dB)","Ceiling (dB)","latency"};
static const LADSPA_PortRangeHint hints[PORTS]={{0,0,0},{0,0,0},{0,0,0},{0,0,0},
    {3,0,1.5f},{3,0,1.5f},{3,0,1},{3,0,18},{3,-12,-1},{0,0,0}};
static const LADSPA_Descriptor film_descriptor={FILM_ID,"oab_lsp_film_gain",LADSPA_PROPERTY_HARD_RT_CAPABLE,
    "NolAudio film dynamics (Linux Studio Plugins)","NolAudio project","MIT",PORTS,
    ports,names,hints,NULL,create,connect,activate,process,NULL,NULL,NULL,cleanup};
static const LADSPA_Descriptor dialogue_descriptor={DIALOGUE_ID,"oab_lsp_film_dialogue_gain",LADSPA_PROPERTY_HARD_RT_CAPABLE,
    "NolAudio film dynamics and dialogue focus (Linux Studio Plugins)","NolAudio project","MIT",PORTS,
    ports,names,hints,NULL,create,connect,activate,process,NULL,NULL,NULL,cleanup};
const LADSPA_Descriptor *ladspa_descriptor(unsigned long i) {
    return i==0?&film_descriptor:i==1?&dialogue_descriptor:NULL;
}
int oab_lsp_film_probe(void) {
    LADSPA_Handle a=create(&film_descriptor,48000),b=create(&dialogue_descriptor,48000);
    int result=a!=NULL&&b!=NULL;
    cleanup(a);cleanup(b);return result;
}

/* Diagnóstico para o log: 1 = rede neural, 0 = modo leve, -1 = não abriu. */
int oab_lsp_film_engine(void) {
    Film *p=create(&dialogue_descriptor,48000);
    int engine=p?p->dialogue==NULL:-1;
    cleanup(p);return engine;
}

/* Optional diagnostic for offline validation: 1=real neural model, 0=
 * spectral fallback or pure leveler. This does not add a graph control. */
int oab_lsp_film_dialogue_engine(LADSPA_Handle handle) {
#ifdef OAB_HAVE_DPDFNET
    Film *p=handle;
    return p&&p->model?1:0;
#else
    (void)handle;
    return 0;
#endif
}
