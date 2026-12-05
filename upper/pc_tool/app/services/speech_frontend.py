"""Lightweight streaming microphone conditioning, before Vosk.

20 ms analysis windows inside the existing 100 ms capture block. Removes
low-frequency rumble, tracks a quiet-frame noise floor, and applies bounded
gain only to speech-like frames. No new device, model, dependency or thread.
"""
import math
from collections import deque
import numpy as np


class SpeechFrontEnd:
    def __init__(self,rate=16000):
        self.rate=rate;self.window=rate//50
        self._pole=math.exp(-2*math.pi*70/rate)
        self._previous_input=0.;self._previous_output=0.;self._gain=1.
        self._quiet=deque(maxlen=150);self._bootstrap=deque(maxlen=75);self._windows_seen=0
        self._stationary=deque(maxlen=75)  # 1.5 s, independent of the current VAD decision
        self._floor=-60.

    @staticmethod
    def db(rms):return max(-90.,20*math.log10(max(1e-9,rms/32768.)))

    def process(self,pcm):
        values=np.frombuffer(pcm,dtype='<i2');filtered=np.empty(values.size,dtype=np.float64)
        last_x=self._previous_input;last_y=self._previous_output;pole=self._pole
        for i,sample in enumerate(values):
            x=float(sample);last_y=x-last_x+pole*last_y;filtered[i]=last_y;last_x=x
        self._previous_input=last_x;self._previous_output=last_y
        output=np.empty(values.size,dtype=np.float64);voiced=0;windows=0;levels=[]
        for offset in range(0,len(filtered),self.window):
            block=filtered[offset:offset+self.window]
            if not block.size:continue
            rms=float(np.sqrt(np.mean(block*block)));level=self.db(rms);levels.append(level)
            self._stationary.append(level)
            self._windows_seen+=1
            if self._windows_seen<=150 and level>-85.:
                # Calibrate during the first three seconds of capture, before
                # ASR startup. USB startup zeros are not room-noise samples.
                self._bootstrap.append(level);ordered=sorted(self._bootstrap)
                self._floor=max(-85.,min(-25.,ordered[len(ordered)//2]))
            floor=self._floor;snr=level-floor
            speech=level>-58. and snr>=4.5
            if not speech and level>-85.:
                self._quiet.append(level)
                ordered=sorted(self._quiet)
                estimate=ordered[len(ordered)//2]
                self._floor+=.06*(estimate-self._floor)
                self._floor=max(-85.,min(-25.,self._floor))
            if speech:
                voiced+=1
            # Do not raise room noise to speech level. Limit amplification
            # to 12 dB and avoid abrupt gain jumps at syllable boundaries.
            desired=max(.5,min(4.,2400./max(rms,1.))) if speech else 1.
            alpha=.35 if desired>self._gain else .18
            before=self._gain;self._gain+=alpha*(desired-self._gain)
            gains=np.linspace(before,self._gain,len(block))
            output[offset:offset+len(block)]=block*gains
            windows+=1
        output=np.clip(output,-30000,30000).astype('<i2')
        # USB microphones often start with zeros before their gain settles.
        # A floor learned from those zeros otherwise classifies the fan/hiss
        # as speech forever: only non-speech frames used to update the floor.
        # Relearn from sustained stationary sound, using robust percentiles;
        # normal syllable-level modulation must not raise the noise floor.
        if len(self._stationary)==self._stationary.maxlen:
            ordered=sorted(self._stationary);low=ordered[len(ordered)//5];high=ordered[len(ordered)*9//10]
            if high-low<6. and low>self._floor+6.:
                self._floor=max(-85.,min(-25.,ordered[len(ordered)//2]))
                self._quiet.clear();self._quiet.append(self._floor)
        enhanced_rms=float(np.sqrt(np.mean(output.astype(np.float64)**2))) if output.size else 0.
        raw_level=sum(levels)/len(levels) if levels else -90.
        return output.tobytes(),{'voice_active':voiced>=max(1,min(2,windows)),
            'noise_dbfs':round(self._floor,1),'snr_db':round(max(-20.,raw_level-self._floor),1),
            'enhanced_dbfs':self.db(enhanced_rms),'gain_db':round(20*math.log10(max(.001,self._gain)),1)}
