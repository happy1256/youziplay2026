"""One bounded mmap slot: one IPC copy, no camera duplication or frame backlog.

The worker holds this module's lock, never the camera/face lock. Parent offers
use LOCK_NB and drop immediately when busy, so native inference cannot block
capture, face analysis or the GUI. Readers keep a stable view through event I/O.
"""
import json,mmap,os,struct,time
from contextlib import contextmanager
from pathlib import Path

HEADER=struct.Struct('<QdIII');OFFSET=64

def atomic_json(path,payload):
    path=Path(path);temp=path.with_suffix(path.suffix+'.tmp')
    temp.write_text(json.dumps(payload,ensure_ascii=False,allow_nan=False),encoding='utf-8');temp.replace(path)

def read_json(path,default=None):
    try:return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError,ValueError):return default

class FrameSlot:
    def __init__(self,folder,max_bytes,create=False):
        import fcntl
        self.fcntl=fcntl;self.folder=Path(folder);self.max_bytes=max_bytes
        self.folder.mkdir(parents=True,exist_ok=True)
        self.lock=(self.folder/'frame.lock').open('a+b')
        self.file=(self.folder/'frame.mmap').open('w+b' if create else 'r+b')
        if create:self.file.truncate(OFFSET+max_bytes);os.chmod(self.folder/'frame.mmap',0o600)
        self.memory=mmap.mmap(self.file.fileno(),OFFSET+max_bytes)
        self.last_seq=0

    def offer(self,frame,seq,captured_at):
        import numpy as np
        if frame.dtype!=np.uint8 or frame.ndim!=3 or frame.shape[2]!=3 or frame.nbytes>self.max_bytes:
            return False
        try:self.fcntl.flock(self.lock.fileno(),self.fcntl.LOCK_EX|self.fcntl.LOCK_NB)
        except BlockingIOError:return False
        try:
            h,w,c=frame.shape
            dest=np.ndarray((h,w,c),np.uint8,buffer=self.memory,offset=OFFSET)
            np.copyto(dest,frame);del dest
            self.memory[:HEADER.size]=HEADER.pack(seq,captured_at,h,w,c)
            return True
        finally:self.fcntl.flock(self.lock.fileno(),self.fcntl.LOCK_UN)

    @contextmanager
    def latest(self):
        import numpy as np
        self.fcntl.flock(self.lock.fileno(),self.fcntl.LOCK_EX)
        view=None
        try:
            seq,stamp,h,w,c=HEADER.unpack(self.memory[:HEADER.size])
            if seq and seq!=self.last_seq and c==3 and h>0 and w>0 and h*w*c<=self.max_bytes:
                self.last_seq=seq;view=np.ndarray((h,w,c),np.uint8,buffer=self.memory,offset=OFFSET)
                yield (view,seq,stamp)
            else:yield None
        finally:
            view=None;self.fcntl.flock(self.lock.fileno(),self.fcntl.LOCK_UN)

    def close(self):
        self.memory.close();self.file.close();self.lock.close()
