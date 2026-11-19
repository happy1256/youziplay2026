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
        self._quiet=deque(maxlen=150);self._bootstrap=deque(maxlen=12)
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
            self._bootstrap.append(level)
            if len(self._bootstrap)<12:
                # A lower quantile avoids treating an initial vowel peak as
                # the permanent noise floor; pre-roll retains these samples.
                ordered=sorted(self._bootstrap);self._floor=min(-35.,ordered[len(ordered)//5])
            floor=self._floor;snr=level-floor
            speech=level>-58. and snr>=4.5
            if not speech:
                self._quiet.append(level)
                ordered=sorted(self._quiet)
                estimate=ordered[max(0,len(ordered)//5)]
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
        enhanced_rms=float(np.sqrt(np.mean(output.astype(np.float64)**2))) if output.size else 0.
        raw_level=sum(levels)/len(levels) if levels else -90.
        return output.tobytes(),{'voice_active':voiced>=max(1,min(2,windows)),
            'noise_dbfs':round(self._floor,1),'snr_db':round(max(-20.,raw_level-self._floor),1),
            'enhanced_dbfs':self.db(enhanced_rms),'gain_db':round(20*math.log10(max(.001,self._gain)),1)}
