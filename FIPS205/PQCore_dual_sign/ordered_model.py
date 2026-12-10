"""V4 bounded SRAM staging + sequential signature accesses. Architectural model only."""
from base_model import *
import base_model as base

class AuditedEngine(base.Engine):
    def __init__(self,*a,**kw):
        super().__init__(*a,**kw);self.last_read=-1;self.last_write=-1
    def run(self,jobs):
        owner=getattr(self,'stage_owner',None)
        if owner is not None and owner.staging is not None:
            for job in jobs:
                for task in job.tasks:
                    for out in task.outputs:
                        if out in owner.stage_reverse:owner.stage_uid[owner.stage_reverse[out]]=task.uid
        return super().run(jobs)
    def read_sig(self,off,size,used):
        data=super().read_sig(off,size,used)
        if data is not None and off<MSGOFF:
            self.count['signature_read_backward']+=int(off<self.last_read)
            self.last_read=off
        return data
    def write_sig(self,off,data):
        done=super().write_sig(off,data)
        if done:
            self.count['signature_write_backward']+=int(off<self.last_write)
            self.last_write=off
        return done

class Workload(base.Workload):
    def __init__(self,param,p,ordered=True,wave=8,mapping='parity',batch_h=False):
        super().__init__(param,p)
        self.e=AuditedEngine(p,self.n);self.e.ordered_reads=ordered;self.e.stage_owner=self;self.ordered=ordered;self.wave=wave;self.mapping=mapping;self.batch_h=batch_h
        self.staging=None;self.stage_uid={};self.stage_peak=0;self.tree_peak=[0,0];self.mapnext=0
        # Reserved after conservative max WOTS, tree and FORS-root regions.
        self.spare=[(b,r) for b,start in enumerate([1176,1172,1224,1220] if batch_h else [1176,1172,1200,1188]) for r in range(start,start+((1280-start)//self.q)*self.q)]
    def root(self,k,i):return self.ws(k,2+i%2,(1152 if self.batch_h else (1128 if i%2==0 else 1120))+i//2*self.q)
    def slot(self,k,index):
        b,r=self.spare[index*self.q]; assert all(self.spare[index*self.q+j]==(b,r+j) for j in range(self.q))
        return self.ws(k,b,r)
    def begin_stage(self,offsets):
        assert self.staging is None
        self.staging={off:i for i,off in enumerate(offsets)};self.stage_uid={}
        assert len(offsets)*self.q<=len(self.spare)
        self.stage_peak=max(self.stage_peak,len(offsets)*self.n)
        self.stage_reverse={self.slot('W',i):off for off,i in self.staging.items()}
    def sig(self,off):
        if self.staging is not None:return self.slot('W',self.staging[off])
        return super().sig(off)
    def task(self,inputs=[],outputs=[],cycles=12,cached=True):
        t=super().task(inputs,outputs,cycles,cached)
        if self.staging is not None:
            for out in outputs:
                if out in self.stage_reverse:self.stage_uid[self.stage_reverse[out]]=t.uid
        return t
    def commit_stage(self):
        staged=self.staging;uids=self.stage_uid;self.staging=None
        for off,i in sorted(staged.items()):
            assert off in uids
            t=self.task([self.slot('R',i)],[super().sig(off)],cycles=0,cached=False)
            t.uid=uids[off] # preserve staged synthetic data identity
            self.e.run([Job([t])])
        self.e.count['staged_signature_bytes']+=len(staged)*self.n
    def tree(self,height,kind,base=None,selected=0):
        levels=[[] for _ in range(height+1)];sizes=[28,28] if self.batch_h else [22,20];pools=[list(range(x)) for x in sizes]
        def alloc(h):
            b=h%2 if self.mapping=='parity' else self.mapnext%2
            self.mapnext+=1
            if not pools[b]:b=1-b
            assert pools[b]
            node=(b,pools[b].pop(0));self.tree_peak[b]=max(self.tree_peak[b],sizes[b]-len(pools[b]));return node
        def access(k,node):b,s=node;return self.ws(k,2+b,1040+s*self.q)
        def release(node):b,s=node;pools[b].append(s);pools[b].sort()
        def auth(h,i):
            if base is None or h>=height or i!=((selected>>h)^1):return []
            return [self.sig(base+((1 if kind=='fors' else self.l)+h)*self.n)]
        for first in range(0,1<<height,self.wave):
            jobs=[]
            for i in range(first,min(first+self.wave,1<<height)):
                node=alloc(0);levels[0].append((node,i));outputs=[access('W',node)]+auth(0,i)
                if kind=='fors':
                    t=self.task([], [self.sig(base)] if base is not None and i==selected else [])
                    jobs.append(Job([t,self.task([self.fb()],outputs)]))
                else:
                    self.wots(False,base if i==selected else None)
                    self.e.run([Job([self.task([],outputs,cycles=0,cached=False)])])
            if jobs:self.e.run(jobs)
            for h in range(height):
                final=first+self.wave >= 1<<height
                threshold=2*getattr(self,"hwidth",self.e.p) if self.batch_h and not final else 2
                while len(levels[h])>=threshold:
                    jobs=[];old=[]
                    pairs=min(getattr(self,"hwidth",self.e.p),len(levels[h])//2) if self.batch_h else len(levels[h])//2
                    self.e.count['tree_H_batches']+=1
                    self.e.count['tree_H_batch_jobs']+=pairs
                    self.e.count['tree_H_underfull_batches']+=int(pairs<self.e.p)
                    for _ in range(pairs):
                        left,li=levels[h].pop(0);right,ri=levels[h].pop(0);assert li%2==0 and ri==li+1
                        parent=alloc(h+1);levels[h+1].append((parent,li//2));old += [left,right]
                        jobs.append(Job([self.task([access('R',left),access('R',right)],[access('W',parent)]+auth(h+1,li//2))]))
                    before_h=self.e.t
                    self.e.run(jobs)
                    self.e.count['serial_'+kind+'_H_elapsed_cycles']+=self.e.t-before_h
                    for node in old:release(node)
        assert len(levels[height])==1
        self.e.run([Job([self.task([access('R',levels[height][0][0])],cycles=0,cached=False)])])
    def fors(self,mode):
        if not self.ordered:return super().fors(mode)
        if mode=='sign':
            for i in range(self.k):
                start=self.n+i*(self.a+1)*self.n
                self.begin_stage(range(start,start+(self.a+1)*self.n,self.n))
                self.tree(self.a,'fors',start,self.rng.randrange(1<<self.a))
                self.commit_stage()
                self.e.run([Job([self.task([],[self.root('W',i)],cycles=0,cached=False)])])
        else:
            # Prefetch p complete paths in signature order, then overlap their computations.
            for first in range(0,self.k,self.e.p):
                count=min(self.e.p,self.k-first);total=count*(self.a+1)
                self.stage_peak=max(self.stage_peak,total*self.n)
                for j in range(total):
                    off=self.n+(first*(self.a+1)+j)*self.n
                    self.e.run([Job([self.task([super().sig(off)],[self.slot('W',j)],cycles=0,cached=False)])])
                jobs=[]
                for j in range(count):
                    tasks=[self.task([self.slot('R',j*(self.a+1))])]
                    for h in range(self.a):tasks.append(self.task([self.fb(),self.slot('R',j*(self.a+1)+h+1)]))
                    tasks[-1].outputs=[self.root('W',first+j)];jobs.append(Job(tasks))
                self.e.run(jobs)
        self.stream([self.root('R',i) for i in range(self.k)],self.k*self.n,self.n+32)
    def ht(self,mode):
        if not self.ordered or mode!='sign':return super().ht(mode)
        for layer in range(self.d):
            start=self.n*(1+self.k*(self.a+1)+layer*(self.l+self.hp))
            self.begin_stage(range(start,start+(self.l+self.hp)*self.n,self.n))
            self.tree(self.hp,'xmss',start,self.rng.randrange(1<<self.hp))
            self.commit_stage()
    def run(self,mode):
        r=super().run(mode)
        r.update(ordered=self.ordered,wave=self.wave,mapping=self.mapping,batch_h=self.batch_h,stage_peak_bytes=self.stage_peak,tree_peak_nodes=self.tree_peak)
        if self.ordered:
            assert not r.get('signature_read_backward',0)
            assert not r.get('signature_write_backward',0)
        return r
