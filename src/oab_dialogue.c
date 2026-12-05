/* SPDX-License-Identifier: MIT
 * Independent LADSPA wrapper for the adaptive spectral dialogue core.
 * Production fuses the same internal core into the linked gain descriptor.
 */
#include "mini_ladspa.h"
#include "dialogue_core.h"

enum { IN_L, IN_R, OUT_L, OUT_R, PORTS };
typedef struct {LADSPA_Data *port[PORTS];OabDialogue *core;} DialoguePlugin;
static LADSPA_Handle create(const LADSPA_Descriptor *d,unsigned long rate){
    (void)d;DialoguePlugin *p=calloc(1,sizeof(*p));if(!p)return NULL;
    p->core=oab_dialogue_create(rate);if(!p->core){free(p);return NULL;}return p;
}
static void connect(LADSPA_Handle h,unsigned long port,LADSPA_Data *data){DialoguePlugin *p=h;if(p&&port<PORTS)p->port[port]=data;}
static void activate(LADSPA_Handle h){DialoguePlugin *p=h;if(p)oab_dialogue_activate(p->core);}
static void run(LADSPA_Handle h,unsigned long count){
    DialoguePlugin *p=h;if(!p||!p->port[IN_L]||!p->port[IN_R]||!p->port[OUT_L]||!p->port[OUT_R])return;
    for(unsigned long i=0;i<count;++i)oab_dialogue_process(p->core,p->port[IN_L][i],p->port[IN_R][i],&p->port[OUT_L][i],&p->port[OUT_R][i]);
}
static void cleanup(LADSPA_Handle h){DialoguePlugin *p=h;if(p){oab_dialogue_free(p->core);free(p);}}
static const LADSPA_PortDescriptor ports[PORTS]={9,9,10,10};
static const char *const names[PORTS]={"Input L","Input R","Output L","Output R"};
static const LADSPA_PortRangeHint hints[PORTS]={{0,0,0},{0,0,0},{0,0,0},{0,0,0}};
static const LADSPA_Descriptor descriptor={795420,"oab_dialogue_presence",LADSPA_PROPERTY_HARD_RT_CAPABLE,
    "NolAudio adaptive stereo dialogue presence","Open Audio Bridge project","MIT",PORTS,ports,names,hints,NULL,
    create,connect,activate,run,NULL,NULL,NULL,cleanup};
const LADSPA_Descriptor *ladspa_descriptor(unsigned long index){return index==0?&descriptor:NULL;}

/* Test-only attribution: compute decisions on the actual mixture, then use
 * those same frame gains on the known separate stems. This is not an audio
 * runtime interface and is excluded from normal builds. */
#ifdef OAB_DIALOGUE_TEST
unsigned long oab_dialogue_test_latency(unsigned long rate){return oab_dialogue_latency(rate);}
int oab_dialogue_test_render_stems(unsigned long rate,unsigned long n,const float *guide_l,const float *guide_r,
    const float *voice_l,const float *voice_r,const float *music_l,const float *music_r,
    float *out_voice_l,float *out_voice_r,float *out_music_l,float *out_music_r){
    OabDialogue *guide=oab_dialogue_create(rate),*voice=oab_dialogue_create(rate),*music=oab_dialogue_create(rate);
    if(!guide||!voice||!music){oab_dialogue_free(guide);oab_dialogue_free(voice);oab_dialogue_free(music);return 0;}
    for(unsigned long i=0;i<n;++i){
        float l,r;oab_dialogue_process(guide,guide_l[i],guide_r[i],&l,&r);
        oab_dlg_sample(voice,voice_l[i],voice_r[i],&out_voice_l[i],&out_voice_r[i],guide);
        oab_dlg_sample(music,music_l[i],music_r[i],&out_music_l[i],&out_music_r[i],guide);
    }
    oab_dialogue_free(guide);oab_dialogue_free(voice);oab_dialogue_free(music);return 1;
}
#endif
