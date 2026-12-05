#ifndef MICRO_RATE_H
#define MICRO_RATE_H
#include <stdint.h>

/* Baseline is the 1.22 scheduler driven by the SAME input trace.  This
 * module never queues an error, changes a PWM amplitude or drives hardware. */
typedef struct {
    uint32_t epoch;
    uint32_t reference_authorizations;
    uint32_t actual_authorizations;
    float fraction,last_factor;
    uint8_t reference_state, reference_auth_seq, reference_barrier_seq;
    uint8_t reference_last_step_seq, reference_consecutive;
    int8_t reference_last_dir, last_input_dir;
    uint8_t credits, used_seq, used_count, frame_limit;
} MicroRate;

typedef struct {
    uint32_t epoch;
    uint32_t age_ms;       /* time since latest valid visual command */
    uint8_t seq;           /* existing 8-bit MCU visual sequence */
    uint8_t control_ok;
    uint8_t axis_active;
    uint8_t calibrated;    /* requested direction's pulse/step are nonzero */
    float error_deg;
    float error_speed_dps;
    float demand_dps;
} MicroRateInput;

void MicroRate_Init(MicroRate *s,uint8_t seq,uint32_t epoch);
void MicroRate_Abort(MicroRate *s,uint8_t seq,uint32_t epoch);
/* Call once each 100Hz task iteration, including while the real axis is busy.
 * Uses only the latest input. Return direction -1/0/+1 eligible RIGHT NOW. */
int MicroRate_Update(MicroRate *s,const MicroRateInput *in);
/* Call only immediately before the real scheduler changes IDLE/WAIT->ARMED,
 * after rechecking current prediction, calibration and current source age.
 * At most three authorizations can be spent against one current seq. */
int MicroRate_Take(MicroRate *s,uint8_t seq);
float MicroRate_Factor(float predicted_magnitude_deg);
#endif
