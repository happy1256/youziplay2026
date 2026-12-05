#include "micro_rate.h"
#include <math.h>
#include <string.h>

enum {IDLE,ARMED,PULSE,NEUTRAL,WAIT};

float MicroRate_Factor(float magnitude)
{
    if(magnitude<=2.0f)return 1.0f;
    if(magnitude>=8.0f)return 3.0f;
    return 1.0f+(magnitude-2.0f)/3.0f;
}

void MicroRate_Init(MicroRate *s,uint8_t seq,uint32_t epoch)
{
    memset(s,0,sizeof(*s));
    s->epoch=epoch;s->reference_auth_seq=seq;
    s->reference_barrier_seq=seq;s->reference_last_step_seq=seq;s->used_seq=seq;
    s->frame_limit=1;s->last_factor=1.0f;
}

void MicroRate_Abort(MicroRate *s,uint8_t seq,uint32_t epoch)
{
    uint32_t reference=s->reference_authorizations,actual=s->actual_authorizations;
    MicroRate_Init(s,seq,epoch);
    s->reference_authorizations=reference;s->actual_authorizations=actual;
}

static uint8_t baseline_gap(float demand,float magnitude)
{
    if(magnitude>=2.0f || demand>=3.0f)return 1;
    if(magnitude>=1.0f || demand>=1.0f)return 2;
    return 3;
}

int MicroRate_Update(MicroRate *s,const MicroRateInput *in)
{
    uint32_t elapsed=in->epoch-s->epoch;
    float predicted=in->error_deg+in->error_speed_dps*(in->age_ms+80u)*0.001f;
    uint8_t fresh,delta,gap;
    int direction;
    if(!in->control_ok || in->age_ms>250u) {
        MicroRate_Abort(s,in->seq,in->epoch);return 0;
    }
    if(!isfinite(predicted) || !isfinite(in->error_deg) ||
       !isfinite(in->error_speed_dps) || !isfinite(in->demand_dps) ||
       !in->axis_active || !in->calibrated || fabsf(predicted)<=0.25f ||
       predicted*in->error_deg<=0.0f) {
        MicroRate_Abort(s,in->seq,in->epoch);return 0;
    }
    direction=predicted>0.0f?1:-1;
    if(s->last_input_dir && s->last_input_dir!=direction) {
        /* Old-side references and spare credits cannot authorize a reversal.
         * The current exposure must first authorize the baseline again. */
        MicroRate_Abort(s,in->seq,in->epoch);
        s->last_input_dir=(int8_t)direction;
        return 0;
    }
    s->last_input_dir=(int8_t)direction;
    if(s->used_seq!=in->seq) {s->used_seq=in->seq;s->used_count=0;}
    {
        float factor=MicroRate_Factor(fabsf(predicted));
        s->frame_limit=(factor>2.0f)?3:((factor>1.0f)?2:1);
        /* A far-side quota or fractional bonus must not survive arrival at
         * the near-center band. The latest geometry also bounds each frame. */
        if(factor<=1.0f && s->last_factor>1.0f) {
            s->credits=0;s->fraction=0.0f;
        }
        if(s->credits>s->frame_limit)s->credits=s->frame_limit;
        s->last_factor=factor;
    }
    if(elapsed) {
        if(elapsed>1u) {
            s->reference_state=WAIT;s->reference_barrier_seq=in->seq;
            s->reference_consecutive=0;s->credits=0;s->fraction=0;
            s->epoch=in->epoch;return 0;
        }
        if(s->reference_state==ARMED)s->reference_state=PULSE;
        else if(s->reference_state==PULSE) {
            s->reference_state=NEUTRAL;
            s->reference_last_dir=(int8_t)direction;
            s->reference_last_step_seq=s->reference_auth_seq;
            if(s->reference_consecutive<255u)s->reference_consecutive++;
        }
        else if(s->reference_state==NEUTRAL) {
            s->reference_state=WAIT;s->reference_barrier_seq=in->seq;
        }
        s->epoch=in->epoch;
    }
    if(s->reference_state==IDLE || s->reference_state==WAIT) {
        fresh=(s->reference_state==IDLE)?in->seq!=s->reference_auth_seq:
                                             in->seq!=s->reference_barrier_seq;
        delta=(uint8_t)(in->seq-s->reference_last_step_seq);
        gap=baseline_gap(fabsf(in->demand_dps),fabsf(predicted));
        if(fresh && delta>=gap &&
           !(s->reference_consecutive>=4u && delta<2u)) {
            uint8_t grant=1;
            s->fraction+=MicroRate_Factor(fabsf(predicted))-1.0f;
            /* At most two bonus steps per baseline grant. This remainder is
             * bounded fractional rate dithering, never queued movement. */
            while(grant<3u && s->fraction>=0.999999f) {
                grant++;s->fraction-=1.0f;
            }
            if(s->fraction<0.0f)s->fraction=0.0f;
            s->reference_state=ARMED;s->reference_auth_seq=in->seq;
            s->reference_authorizations++;
            /* Assignment is essential: never accumulate old movement credit. */
            s->credits=grant;
        }
    }
    return direction;
}

int MicroRate_Take(MicroRate *s,uint8_t seq)
{
    if(seq!=s->used_seq)return 0;
    if(!s->credits || s->used_count>=s->frame_limit)return 0;
    s->credits--;s->used_count++;s->actual_authorizations++;
    return 1;
}
