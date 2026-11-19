"""Kernel-enforced quota. nice/affinity alone are NOT a 30% CPU cap."""
import json,os,signal,time
from pathlib import Path

def _write(path,value):Path(path).write_text(str(value),encoding='ascii')

def read_mounts():
    result=[]
    for line in Path('/proc/mounts').read_text().splitlines():
        fields=line.split()
        if fields[2] in ('cgroup','cgroup2'):result.append((Path(fields[1]),fields[2],set(fields[3].split(','))))
    return result

class Quota:
    def __init__(self,cfg,token):
        self.cfg=cfg;self.token=token;self.paths=[];self.pid=None;self.kind='';self.memory=None
        self.allowed=sorted(os.sched_getaffinity(0)) if hasattr(os,'sched_getaffinity') else list(range(os.cpu_count() or 1))
        self.cores=len(self.allowed);self.period=100000
        self.quota=max(1000,int(self.period*self.cores*cfg['safety_cpu_fraction']))
        self.paused=False

    def create(self):
        mounts=read_mounts()
        # On the AI Pro's hybrid hierarchy CPU/memory controllers are on v1.
        for root,kind,_ in mounts:
            if kind!='cgroup2':continue
            controllers=set((root/'cgroup.controllers').read_text().split())
            if not {'cpu','memory'}<=controllers:continue
            enabled=set((root/'cgroup.subtree_control').read_text().split())
            missing={'cpu','memory'}-enabled
            if missing:_write(root/'cgroup.subtree_control',' '.join('+'+x for x in sorted(missing)))
            group=root/self.token;group.mkdir();self.paths.append(group)
            _write(group/'cpu.max','%d %d'%(self.quota,self.period));_write(group/'cpu.weight',30)
            _write(group/'memory.max',self.cfg['setup_memory_mb']*1048576)
            if (group/'memory.swap.max').exists():_write(group/'memory.swap.max',0)
            if (group/'memory.oom.group').exists():_write(group/'memory.oom.group',1)
            self.cpu=group;self.memory=group;self.kind='cgroup-v2';return self
        cpu=next((p for p,t,c in mounts if t=='cgroup' and 'cpu' in c),None)
        memory=next((p for p,t,c in mounts if t=='cgroup' and 'memory' in c),None)
        if cpu is None or memory is None:raise RuntimeError('No writable CPU+memory cgroup; safety remains paused')
        self.cpu=cpu/self.token;self.cpu.mkdir();self.paths.append(self.cpu)
        self.memory=memory/self.token;self.memory.mkdir();self.paths.append(self.memory)
        _write(self.cpu/'cpu.cfs_period_us',self.period);_write(self.cpu/'cpu.cfs_quota_us',self.quota)
        _write(self.cpu/'cpu.shares',307)
        _write(self.memory/'memory.limit_in_bytes',self.cfg['setup_memory_mb']*1048576)
        if (self.memory/'memory.swappiness').exists():_write(self.memory/'memory.swappiness',0)
        if (self.memory/'memory.memsw.limit_in_bytes').exists():
            _write(self.memory/'memory.memsw.limit_in_bytes',self.cfg['setup_memory_mb']*1048576)
        self.kind='cgroup-v1';return self

    def attach(self,pid):
        self.pid=pid
        for p in self.paths:_write(p/'cgroup.procs',pid)
        if hasattr(os,'sched_setaffinity'):os.sched_setaffinity(pid,set(self.allowed[-self.cfg['threads']:]))
        if hasattr(os,'setpriority'):os.setpriority(os.PRIO_PROCESS,pid,self.cfg['nice'])

    def limit_runtime_memory(self):
        name='memory.max' if self.kind=='cgroup-v2' else 'memory.limit_in_bytes'
        _write(self.memory/name,self.cfg['worker_memory_mb']*1048576)
        if self.kind=='cgroup-v1' and (self.memory/'memory.memsw.limit_in_bytes').exists():
            _write(self.memory/'memory.memsw.limit_in_bytes',self.cfg['worker_memory_mb']*1048576)

    def pause(self,paused):
        if bool(paused)==self.paused:return
        # All worker children (pip/export included) stay in its own session.
        if self.pid is not None:os.killpg(self.pid,signal.SIGSTOP if paused else signal.SIGCONT)
        self.paused=bool(paused)

    def snapshot(self):
        result={'kind':self.kind,'cpu_fraction_cap':self.cfg['safety_cpu_fraction'],
                'available_cores':self.cores,'quota_us':self.quota,'period_us':self.period,
                'paused':self.paused,'hard_quota':bool(self.kind)}
        if self.kind=='cgroup-v1':
            p=self.cpu/'cpuacct.usage'
            if p.exists():result['cpu_usage_ns']=int(p.read_text())
            result['memory_bytes']=int((self.memory/'memory.usage_in_bytes').read_text())
            result['cpu_stat']=(self.cpu/'cpu.stat').read_text().strip()
        elif self.kind:
            result['cpu_stat']=(self.cpu/'cpu.stat').read_text().strip()
            result['memory_bytes']=int((self.memory/'memory.current').read_text())
        return result

    def close(self):
        if self.pid:
            try:os.killpg(self.pid,signal.SIGKILL)
            except ProcessLookupError:pass
        for path in reversed(self.paths):
            try:path.rmdir()
            except OSError:pass

class CpuLoad:
    def __init__(self):self.previous=None
    def read(self):
        parts=Path('/proc/stat').read_text().splitlines()[0].split()[1:9]
        values=list(map(int,parts));total=sum(values);idle=values[3]+values[4]
        now=(total,idle);previous=self.previous;self.previous=now
        if previous is None or total<=previous[0]:return None
        return max(0.,min(1.,1-(idle-previous[1])/(total-previous[0])))
