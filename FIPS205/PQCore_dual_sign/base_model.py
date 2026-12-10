"""SLH-DSA three-register core model; shared 64-bit ingress/egress.
Not a cryptographic SLH-DSA implementation. See README.
"""
from dataclasses import dataclass,field
import collections,math,random,json,pathlib,argparse,time
PARAMS=[('128s',16,63,7,12,14),('128f',16,66,22,6,33),('192s',24,63,7,14,17),('192f',24,66,22,8,33),('256s',32,64,8,14,22),('256f',32,68,17,9,35)]
SIGROWS=1040;MSGOFF=49920
# Sources/sinks: (kind,bank,row_or_byte_offset,length).
def src(k,b,a,n):return (k,b,a,n)
@dataclass
class Task:
    inputs:list
    outputs:list=field(default_factory=list)
    cycles:int=12
    cached:bool=True
    uid:int=0
@dataclass
class Job:
    tasks:list
    index:int=0
    def task(self):return self.tasks[self.index]
@dataclass
class Core:
    inp:object=None
    calc:object=None
    out:object=None

class Engine:
    def __init__(self,p,n,half_duplex=False,trace=False,local_feedback=True):
        self.p=p;self.n=n;self.cores=[Core() for _ in range(p)];self.t=0
        self.ram=[bytearray(1280*12) for _ in range(4)]
        self.sig_expect={};self.count=collections.Counter();self.bankcycles=[0]*4
        self.iblock=None;self.idata=bytes(48);self.iready=0
        self.oblock=None;self.odata=bytearray(48);self.omask=0
        self.flush=None;self.merged=None;self.sigblocked=False
        self.igrant=None;self.ogrant=None;self.half=half_duplex;self.local_feedback=local_feedback
        self.trace=trace;self.events=[];self.phase='';self.sig_sequences=[];self.locks={};self.owners={};self.conflict_examples=[]
    def event(self,*x):
        if self.trace and len(self.events)<20000:self.events.append((self.t,*x))
    def stripe_read(self,block):
        assert 0<=block<1280
        return b''.join(bytes(m[block*12:block*12+12]) for m in self.ram)
    def stripe_write(self,block,data):
        assert len(data)==48 and 0<=block<SIGROWS
        for b in range(4):self.ram[b][block*12:block*12+12]=data[b*12:b*12+12]
    def reserve(self,banks,used,label):
        if any(b in used for b in banks):
            self.count['bank_denied_'+label]+=1
            for b in banks:
                if b in used:
                    owner=self.owners.get(b,'unknown')
                    self.count['conflict_'+label+'_vs_'+owner]+=1
                    if len(self.conflict_examples)<30:self.conflict_examples.append([self.t,self.phase,b,label,owner])
            return False
        used.update(banks)
        for b in banks:self.bankcycles[b]+=1;self.owners[b]=label
        self.event(label,tuple(banks));return True
    def flush_step(self,used):
        if not self.flush:return
        if self.flush=='read':
            if not self.reserve(range(4),used,'sig_rmw_read'):return
            old=self.stripe_read(self.oblock)
            # Reuse signature INPUT register for old-line preservation; no third 384b reg.
            self.idata=old;self.iblock=self.oblock;self.iready=self.t+1
            self.flush='write';self.count['sig_rmw_reads']+=1;return
        if not self.reserve(range(4),used,'sig_flush'):return
        if self.omask==(1<<48)-1:data=self.odata
        else:data=bytes(self.odata[i] if self.omask>>i&1 else self.idata[i] for i in range(48))
        self.stripe_write(self.oblock,data)
        if self.iblock==self.oblock:self.iblock=None # invalidate read cache
        self.count['sig_flush_cycles']+=1
        self.count['sig_flush_valid_bytes']+=self.omask.bit_count()
        self.event('flush_valid',self.omask.bit_count())
        self.oblock=None;self.omask=0;self.flush=None
    def start_flush(self,reason):
        assert self.omask and not self.flush
        full=self.omask==(1<<48)-1
        self.flush='write' if full else 'read'
        self.count['sig_'+('full' if full else 'partial')+'_flushes']+=1
        self.count['sig_flush_reason_'+reason]+=1
    def read_sig(self,off,size,used):
        block,offset=divmod(off,48);take=min(size,48-offset)
        if self.iblock!=block:
            if self.flush=='write' and self.omask!=(1<<48)-1:
                self.count['sig_input_rmw_lock']+=1;return None
            if not self.reserve(range(4),used,'sig_refill'):return None
            self.idata=self.stripe_read(block);self.iblock=block;self.iready=self.t+1
            self.count['sig_refills' if off<MSGOFF else 'message_refills']+=1
            return None
        if self.t<self.iready:return None
        return self.idata[offset:offset+take]
    def write_sig(self,off,data):
        block,offset=divmod(off,48)
        if self.flush or self.sigblocked:
            self.count['sig_writer_wait_flush']+=1;return 0
        if self.oblock is not None and self.oblock!=block:
            self.start_flush('tag_switch');self.count['sig_tag_switch_stalls']+=1;return 0
        if self.oblock is None:self.oblock=block;self.odata=bytearray(48);self.omask=0
        take=min(len(data),48-offset)
        assert 0<=off and off+take<MSGOFF+1
        for i in range(take):
            pos=offset+i;assert not(self.omask>>pos&1),'duplicate buffer byte'
            self.odata[pos]=data[i];self.omask|=1<<pos
            assert off+i not in self.sig_expect,'duplicate signature address'
            self.sig_expect[off+i]=data[i]
        if take<len(data):self.count['sig_split_beats']+=1
        self.count['sig_output_beats']+=1;self.count['sig_output_bytes']+=take
        if self.omask==(1<<48)-1:self.start_flush('full')
        return take
    def result_data(self,task):return bytes((task.uid*17+i)%256 for i in range(self.n))
    def ref_outputs(self,job):
        refs=getattr(job,'refs',[])
        found=[]
        for ref in refs:
            matches=[c.out for c in self.cores if c.out and c.out['job'] is ref and c.out['ready']<=self.t and c.out.get('pin',False)]
            if not matches:return None
            found.append(matches[0])
        return found
    def run(self,jobs):
        pending=collections.deque(jobs);self.pending=pending;completed=0;stagnant=0
        # All data values live only in the three modeled register groups.
        while pending or any(c.inp or c.calc or c.out for c in self.cores) or self.flush:
            used=set();self.owners={};progress=False;out_bus=False;self.sigblocked=bool(self.flush)
            self.flush_step(used)
            # Retire fully drained output or move feedback into INPUT when it is free.
            for c in self.cores:
                if c.out and not c.out.get('pin',False) and not c.out['feeding'] and c.out['pos']>=len(c.out['actions']):
                    job=c.out['job']
                    if job.index+1<len(job.tasks):
                        if c.inp is None:
                            job.index+=1;c.inp={'job':job,'ready':self.t+(1 if job.task().cached else 0),'pos':0,'offset':0,'fb':c.out['data'],'fbowner':True}
                            self.count['cached_load_cycles']+=int(job.task().cached)
                            # Output held until feedback source is consumed.
                            c.out['feeding']=True
                            if self.local_feedback:
                                assert job.task().inputs and job.task().inputs[0][0]=='F'
                                c.inp['pos']=1;c.inp['fbowner']=False;c.out=None
                                self.count['local_feedback_loads']+=1
                    else:
                        c.out=None;completed+=1;progress=True
                        if hasattr(job,"callback"):job.callback()
            # Computation can capture only if OUTPUT is free.
            for c in self.cores:
                if c.calc and c.calc['done']<=self.t and c.out is None:
                    job=c.calc['job'];task=job.task()
                    c.out={'job':job,'actions':task.outputs,'pos':0,'offset':0,'data':self.result_data(task),'feeding':False,'ready':self.t+1,'pin':(getattr(job,'final_pin',False) if job.index==len(job.tasks)-1 and hasattr(job,'final_pin') else getattr(job,'pin',False))}
                    c.calc=None;self.count['captures']+=1;progress=True
                    if hasattr(job,'on_capture'):job.on_capture()
                elif c.calc and c.calc['done']<=self.t:
                    self.count['compute_blocked_output']+=1
            # Commit INPUT to COMPUTE in one edge; 12 cycles until result.
            for c in self.cores:
                if c.inp and c.calc is None and self.t>=c.inp['ready'] and c.inp['pos']>=len(c.inp['job'].task().inputs):
                    if c.inp['fbowner']:
                        c.out=None # feedback value has been transferred completely
                    job=c.inp['job'];v=c.inp
                    job.task().payload=(v['fb'] or b'')+bytes(v.get('raw',b''))+v.get('pair_data',b'')
                    c.calc={'job':job,'done':self.t+job.task().cycles}
                    self.count['compute_cycles']+=job.task().cycles
                    self.count['hash_tasks']+=int(job.task().cycles>0)
                    c.inp=None;progress=True
            # At most one fresh job per free INPUT; feedback gets priority.
            for ci,c in enumerate(self.cores):
                if c.inp is None and pending and len({id(v['job']) for v in (c.inp,c.calc,c.out) if v})<3 and not(c.out and c.out['pos']>=len(c.out['actions']) and c.out['job'].index+1<len(c.out['job'].tasks)):
                    eligible_jobs=[j for j in pending if ci in getattr(j,'allowed',range(self.p))]
                    live=[v['job'] for v in (c.inp,c.calc,c.out) if v]
                    eligible_jobs=[j for j in eligible_jobs if getattr(j,'eligible_time',0)<=self.t
                        and self.ref_outputs(j) is not None
                        and (ci not in self.locks or getattr(j,'token',None)==self.locks[ci])
                        and (not getattr(j,'exclusive_start',False) or not live)
                        and (len({id(v) for v in live})<2 or (getattr(j,'pipeline_safe',False) and all(getattr(v,'pipeline_safe',False) for v in live)))]
                    if not eligible_jobs:continue
                    job=min(eligible_jobs,key=lambda j:getattr(j,'priority',1));idx=next(i for i,j in enumerate(pending) if j is job);del pending[idx]
                    c.inp={'job':job,'ready':self.t+int(job.task().cached),'pos':0,'offset':0,'fb':None,'fbowner':False}
                    refs=self.ref_outputs(job)
                    if refs:
                        c.inp['pair_data']=b''.join(o['data'] for o in refs)
                        assert len(c.inp['pair_data'])==len(refs)*self.n
                        assert len(refs) in (1,2)
                        self.count['single_node_feedback_transfers']+=int(len(refs)==1)
                        self.count['pair_feedback_transfers']+=1
                        self.count['feedback_with_pending_signature']+=int(any(getattr(o['job'],'signature_tap',False) and o['pos']<len(o['actions']) for o in refs))
                        for o in refs:o['pin']=False
                    self.count['cached_load_cycles']+=int(job.task().cached);progress=True
            # One global 64-bit egress, burst arbitration per sink range.
            eligible=[i for i,c in enumerate(self.cores) if c.out and not c.out['feeding'] and c.out['ready']<=self.t and c.out['pos']<len(c.out['actions'])]
            if self.ogrant not in eligible:self.ogrant=eligible[0] if eligible else None
            if self.ogrant is not None:
                c=self.cores[self.ogrant];o=c.out;k,b,addr,length=o['actions'][o['pos']];off=o['offset'];take=min(8,length-off);data=o['data'][off:off+take]
                done=0
                if k=='W':
                    if self.reserve([b],used,'workspace_write'):
                        self.ram[b][(addr+off//8)*12:(addr+off//8)*12+take]=data;done=take
                elif k=='S':
                    done=self.write_sig(addr+off,data)
                    if not done:self.count['sig_output_no_beat_cycles']+=1
                else:raise ValueError(k)
                if done:
                    self.count['output_bus_beats']+=1;out_bus=True;progress=True;o['offset']+=done
                    if o['offset']==length:o['pos']+=1;o['offset']=0;self.ogrant=None
            # One global 64-bit ingress includes output->input chain feedback.
            eligible=[i for i,c in enumerate(self.cores) if c.inp and self.t>=c.inp['ready'] and c.inp['pos']<len(c.inp['job'].task().inputs)]
            if getattr(self,'ordered_reads',False):
                sig_eligible=[i for i in eligible if self.cores[i].inp['job'].task().inputs[self.cores[i].inp['pos']][0]=='S']
                if sig_eligible:
                    earliest=min(sig_eligible,key=lambda i:self.cores[i].inp['job'].task().inputs[self.cores[i].inp['pos']][2]+self.cores[i].inp['offset'])
                    if self.igrant is None or self.igrant in sig_eligible:self.igrant=earliest
            if self.igrant not in eligible:self.igrant=eligible[0] if eligible else None
            if self.igrant is not None and not(self.half and out_bus):
                c=self.cores[self.igrant];v=c.inp;k,b,addr,length=v['job'].task().inputs[v['pos']];off=v['offset'];take=min(8,length-off);done=0
                if k=='R':
                    if self.reserve([b],used,'workspace_read'):done=take
                elif k=='S':
                    data=self.read_sig(addr+off,take,used)
                    if data is None and addr<MSGOFF:self.count['sig_input_no_beat_cycles']+=1
                    if data is not None:
                        done=len(data);self.count['sig_input_beats' if addr<MSGOFF else 'message_input_beats']+=1
                        if done<take:self.count['sig_input_split_beats']+=1
                elif k=='F':
                    assert v['fb'] is not None and c.out and c.out['feeding'], (self.t,v,c.out);done=take;self.count['feedback_beats']+=1
                else:raise ValueError(k)
                if done:
                    if k=='R':data=self.ram[b][(addr+off//8)*12:(addr+off//8)*12+done]
                    if k in ('R','S'):v.setdefault('raw',bytearray()).extend(data[:done])
                    self.count['input_bus_beats']+=1;v['offset']+=done;v['ready']=self.t+1;progress=True
                    if v['offset']==length:v['pos']+=1;v['offset']=0;self.igrant=None
                    if k=='F' and v['offset']==0:
                        # The complete feedback value is now in input register.
                        c.out=None;v['fbowner']=False
            self.count['cycles_with_sram_command']+=bool(used)
            stagnant=0 if progress or used else stagnant+1
            if stagnant>1000:raise RuntimeError(('deadlock',self.t,self.cores))
            # Future-cycle jump only when no I/O or runnable stage exists.
            if not progress and not used and not self.flush and self.igrant is None and self.ogrant is None:
                future=[c.calc['done'] for c in self.cores if c.calc and c.calc['done']>self.t]
                future += [c.inp['ready'] for c in self.cores if c.inp and c.inp['ready']>self.t]
                future += [c.out['ready'] for c in self.cores if c.out and c.out['ready']>self.t and not c.out['feeding']]
                if future:self.t=min(future);continue
            self.t+=1
            if self.t>2000000000:raise RuntimeError('deadlock')
        assert all(c.inp is None and c.calc is None and c.out is None for c in self.cores)
    def finish(self):
        if self.omask:self.start_flush('final')
        while self.flush:
            self.flush_step(set());self.t+=1
        for off,value in self.sig_expect.items():assert self.stripe_read(off//48)[off%48]==value
    def result(self):
        return dict(cycles=self.t,**self.count,bank_utilization=[x/self.t for x in self.bankcycles],compute_utilization=self.count['compute_cycles']/(self.p*self.t))

class Workload:
    def __init__(self,param,p,half=False,local_feedback=True):
        self.name,self.n,self.h,self.d,self.a,self.k=param;self.hp=self.h//self.d;self.l=2*self.n+3;self.q=self.n//8
        self.e=Engine(p,self.n,half,local_feedback=local_feedback);self.rng=random.Random(1);self.uid=0;self.peaks=[0]*4;self.phases={}
    def task(self,inputs=[],outputs=[],cycles=12,cached=True):
        self.uid+=1;return Task(list(inputs),list(outputs),cycles,cached,self.uid)
    def ws(self,k,b,row,n=None):
        n=self.n if n is None else n;assert 1040<=row and row+math.ceil(n/8)<=1280
        self.peaks[b]=max(self.peaks[b],row+math.ceil(n/8)-1040)
        return src(k,b,row,n)
    def endpoint(self,k,i):return self.ws(k,i%2,1040+i//2*self.q)
    def root(self,k,i):return self.ws(k,2+i%2,(1112 if i%2==0 else 1104)+i//2*self.q)
    def sig(self,off):return src('S',0,off,self.n)
    def fb(self):return src('F',0,0,self.n)
    def wots(self,verify,base=None):
        digits=[self.rng.randrange(16) for _ in range(2*self.n)];cs=sum(15-v for v in digits);digits += [(cs>>8)&15,(cs>>4)&15,cs&15]
        jobs=[]
        for i,digit in enumerate(digits):
            if verify:
                count=15-digit
                tasks=[self.task([self.sig(base+i*self.n)],cycles=12 if count else 0)]
                tasks += [self.task([self.fb()]) for _ in range(max(0,count-1))]
            else:
                tasks=[self.task([])]+[self.task([self.fb()]) for _ in range(15)]
                if base is not None:tasks[digit].outputs.append(self.sig(base+i*self.n))
            tasks[-1].outputs.append(self.endpoint('W',i));jobs.append(Job(tasks))
        self.e.run(jobs)
        self.stream([self.endpoint('R',i) for i in range(self.l)],self.l*self.n,self.n+32)
    def stream(self,sources,length,prefix):
        # Same SHAKE state retained in core 0 across blocks; no other jobs in this call.
        rem=length;si=0;so=0;blocks=(prefix+length)//136+1
        for block in range(blocks):
            take=min(rem,136-prefix if block==0 else 136);rem-=take;inp=[]
            while take:
                k,b,addr,sz=sources[si];piece=min(take,sz-so)
                inp.append(src(k,b,addr+so if k=='S' else addr+so//8,piece))
                so+=piece;take-=piece
                if so==sz:si+=1;so=0
            self.e.run([Job([self.task(inp,cached=block==0)])])
        assert rem==0
    def tree(self,height,kind,base=None,selected=0):
        levels=[[] for _ in range(height+1)];pools=[list(range(18)),list(range(16))]
        def alloc(h):
            assert pools[h%2];return (h,pools[h%2].pop(0))
        def access(k,node):h,s=node;return self.ws(k,2+h%2,1040+s*self.q)
        def release(node):h,s=node;pools[h%2].append(s);pools[h%2].sort()
        def auth(h,i):
            if base is None or h>=height or i!=((selected>>h)^1):return []
            return [self.sig(base+((1 if kind=='fors' else self.l)+h)*self.n)]
        for first in range(0,1<<height,4):
            jobs=[]
            for i in range(first,min(first+4,1<<height)):
                node=alloc(0);levels[0].append((node,i));outputs=[access('W',node)]+auth(0,i)
                if kind=='fors':
                    t=self.task([], [self.sig(base)] if base is not None and i==selected else [])
                    jobs.append(Job([t,self.task([self.fb()],outputs)]))
                else:
                    self.wots(False,base if i==selected else None)
                    # Leaf value survives stream in output register conceptually; transfer only.
                    self.e.run([Job([self.task([],outputs,cycles=0,cached=False)])])
            if jobs:self.e.run(jobs)
            for h in range(height):
                jobs=[];old=[]
                while len(levels[h])>=2:
                    left,li=levels[h].pop(0);right,ri=levels[h].pop(0);assert li%2==0 and ri==li+1
                    parent=alloc(h+1);levels[h+1].append((parent,li//2));old += [left,right]
                    jobs.append(Job([self.task([access('R',left),access('R',right)],[access('W',parent)]+auth(h+1,li//2))]))
                if jobs:self.e.run(jobs)
                for node in old:release(node)
        assert len(levels[height])==1
        # Read root for following compression/output; no permutation.
        self.e.run([Job([self.task([access('R',levels[height][0][0])],cycles=0,cached=False)])])
    def fors(self,mode):
        if mode=='sign':
            for i in range(self.k):
                self.tree(self.a,'fors',self.n+i*(self.a+1)*self.n,self.rng.randrange(1<<self.a))
                self.e.run([Job([self.task([],[self.root('W',i)],cycles=0,cached=False)])])
        else:
            jobs=[]
            for i in range(self.k):
                base=self.n+i*(self.a+1)*self.n
                tasks=[self.task([self.sig(base)])]
                for h in range(self.a):tasks.append(self.task([self.fb(),self.sig(base+(h+1)*self.n)]))
                tasks[-1].outputs=[self.root('W',i)];jobs.append(Job(tasks))
            self.e.run(jobs)
        self.stream([self.root('R',i) for i in range(self.k)],self.k*self.n,self.n+32)
    def ht(self,mode):
        for layer in range(self.d):
            base=self.n*(1+self.k*(self.a+1)+layer*(self.l+self.hp))
            if mode=='sign':self.tree(self.hp,'xmss',base,self.rng.randrange(1<<self.hp))
            else:
                self.wots(True,base)
                # Current root kept in output; first transfer included as local 64b source via
                # explicit dummy producer, no hash counted.
                tasks=[self.task([],cycles=0,cached=False)]
                tasks += [self.task([self.fb(),self.sig(base+(self.l+h)*self.n)]) for h in range(self.hp)]
                self.e.run([Job(tasks)])
    def message(self,mode):
        length=10240+257
        for b in range(4):self.e.ram[b][1040*12:]=bytes((i+b)%256 for i in range(240*12))
        reads=[src('S',0,MSGOFF,length)]
        if mode=='sign':
            self.stream(reads,length,2*self.n)
            self.e.run([Job([self.task([],[self.sig(0)],cycles=0,cached=False)])])
        # Verify R is cached as part of prefix after reading signature.
        else:self.e.run([Job([self.task([self.sig(0)],cycles=0,cached=False)])])
        self.stream(reads,length,3*self.n)
    def run(self,mode):
        for phase,fn in [('message',lambda:self.message(mode)),('fors',lambda:self.fors(mode)),('hypertree',lambda:self.ht(mode))]:
            before=self.e.t;cnt=self.e.count.copy();self.e.phase=phase;fn();self.phases[phase]=dict(cycles=self.e.t-before,counters=dict(self.e.count-cnt))
        self.e.finish();size=self.n*(1+self.k*(self.a+1)+self.h+self.d*self.l)
        if mode=='sign':assert len(self.e.sig_expect)==size and min(self.e.sig_expect)==0 and max(self.e.sig_expect)==size-1
        return dict(parameter=self.name,cores=self.e.p,mode=mode,half_duplex=self.e.half,local_feedback=self.e.local_feedback,signature_bytes=size,peaks=self.peaks,phases=self.phases,**self.e.result())

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--sets',default=','.join(x[0] for x in PARAMS));ap.add_argument('--modes',default='sign,verify');ap.add_argument('--cores',default='2,4');ap.add_argument('--half-duplex',action='store_true');ap.add_argument('--serial-feedback',action='store_true');ap.add_argument('--out',default='results');args=ap.parse_args();p=pathlib.Path(args.out);p.mkdir(parents=True,exist_ok=True);rr=[]
    for param in PARAMS:
        if param[0] not in args.sets.split(','):continue
        for mode in args.modes.split(','):
            for cores in map(int,args.cores.split(',')):
                t=time.time();r=Workload(param,cores,args.half_duplex,not args.serial_feedback).run(mode);rr.append(r);print(param[0],mode,cores,r['cycles'],round(time.time()-t,2),flush=True)
                (p/'results.json').write_text(json.dumps(dict(config=vars(args),runs=rr),indent=2))
if __name__=='__main__':main()
