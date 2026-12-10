from ordered_model import *
import ordered_model as prior

class Workload(prior.Workload):
 def __init__(self,param,p=4,ordered=False,selection=None):
  super().__init__(param,p,ordered,2,'parity',True)
  self.selection=selection;self.records=[];self.order=[]
  self.spare=[(b,r) for b,start in enumerate([1176,1172,1180,1164]) for r in range(start,start+((1280-start)//self.q)*self.q)]
 def root(self,k,i):return self.ws(k,2+i%2,(1108 if i%2==0 else 1096)+i//2*self.q)
 def tree(self,height,kind,base=None,selected=0):
  if self.selection is not None:selected=self.selection% (1<<height)
  e=self.e;stored=[None]*height;sequence=[];pending_pair=[];current_leaf=0;hcount=[0];leafcount=[0];peak=[0]*height
  before=e.t;beforecnt=e.count.copy()
  def at(k,h,j):return self.ws(k,2+h%2,1040+((h//2)*2+j)*self.q)
  def tap(h,i):
   if base is None or h>=height or i!=((selected>>h)^1):return []
   return [self.sig(base+((1 if kind=='fors' else self.l)+h)*self.n)]
  def enqueue(job,allowed,done=None,capture=None):
   job.allowed=allowed;job.eligible_time=e.t+1
   if done:job.callback=done
   if capture:job.on_capture=capture
   if self.staging is not None:
    for t in job.tasks:
     for out in t.outputs:
      if out in self.stage_reverse:self.stage_uid[self.stage_reverse[out]]=t.uid
   e.pending.append(job)
  def consume_pair(h,indices,refs):
   # Called once both newly generated nodes are captured, not once their taps drain.
   assert indices[0]%2==0 and indices[1]==indices[0]+1
   if h==height-1:
    sequence.append(('root',h,indices[0]));hcount[0]+=1
    j=Job([self.task([])]);j.task().fn=self.node(kind,height,0);j.refs=refs
    enqueue(j,[0]);return
   assert stored[h] is not None
   old=stored[h];assert old[0]%4==0 and indices[0]==old[0]+2
   sequence.append(('merge',h,old[0]));stored[h]=None
   produce_h_pair(h+1,[old[0]//2,indices[0]//2],[at('R',h,0),at('R',h,1)],refs)
  def produce_h_pair(h,indices,old_inputs,refs,new_inputs=None):
   hcount[0]+=2
   hold=(h==height-1 or stored[h] is not None)
   captured=[];done=[0];jobs=[]
   def oncap(j):
    captured.append(j)
    if len(captured)==2:consume_pair(h,indices,jobs)
   def ondone():
    done[0]+=1
    if done[0]==2:
     stored[h]=indices;peak[h]=2;sequence.append(('store',h,indices[0]));start_leaves()
   for k in range(2):
    actions=tap(h,indices[k]);sigflag=bool(actions)
    if not hold:actions += [at('W',h,k)]
    j=Job([self.task(old_inputs if k==0 else (new_inputs or []),actions)]);j.pin=hold;j.signature_tap=sigflag
    j.task().fn=self.node(kind,h,indices[k])
    if k==1:j.refs=refs
    jobs.append(j)
   for k,j in enumerate(jobs):enqueue(j,[k],None if hold else ondone,(lambda j=j:oncap(j)) if hold else None)
  def start_leaves():
   nonlocal current_leaf,pending_pair
   if current_leaf>=1<<height:return
   if kind!='fors':
    start_single_leaf();return
   indices=[current_leaf,current_leaf+1];current_leaf+=2
   hold=stored[0] is not None or height==1
   captured=[];jobs=[];done=[0]
   def cap(j):
    captured.append(j)
    if len(captured)==2:consume_pair(0,indices,jobs)
   def finish_stored():
    done[0]+=1
    if done[0]==2:
     stored[0]=indices;peak[0]=2;sequence.append(('store',0,indices[0]));start_leaves()
   def leaf_job(k):
    i=indices[k];actions=tap(0,i);sigflag=bool(actions)
    if not hold:actions += [at('W',0,k)]
    if kind=='fors':
     tasks=[self.task([],[self.sig(base)] if base is not None and i==selected else []),self.task([self.fb()],actions)]
     tasks[0].fn=self.primitive(6,self.idx,0,(self.f<<height)+i,True);tasks[1].fn=self.node(kind,0,i)
     j=Job(tasks)
     # pin/capture only the final task, not PRF intermediate result.
     j.pin=False;j.final_pin=hold;j.signature_tap=sigflag
     def captured_final():
      if j.index==len(j.tasks)-1:
       leafcount[0]+=1
       if hold:cap(j)
     jobs.append(j);enqueue(j,[k],None if hold else finish_stored,captured_final)
    else:
     wots_leaf(i,actions,hold,sigflag,lambda j:leaf_capture(j,k),lambda:leaf_complete(k))
   def leaf_capture(j,k):
    jobs.append(j);leafcount[0]+=1
    if hold:cap(j)
    if k==0:leaf_job(1)
   def leaf_complete(k):
    if not hold:finish_stored()
   if kind=='fors':leaf_job(0);leaf_job(1)
   else:leaf_job(0)
  def start_single_leaf():
   nonlocal current_leaf
   i=current_leaf;current_leaf+=1
   last=(i%4==3 or (height==1 and i==1))
   slot=i%4
   def leaf_at(k,j):
    return at(k,0,j) if j<2 else self.ws(k,2,1104)
   actions=tap(0,i);sigflag=bool(actions)
   if not last:actions += [leaf_at('W',slot)]
   def captured(j):
    leafcount[0]+=1
    if not last:return
    if height==1:
     hcount[0]+=1;sequence.append(('root_single',0,0))
     consumer=Job([self.task([leaf_at('R',0)])]);consumer.refs=[j]
     enqueue(consumer,[0]);return
    sequence.append(('merge_three_sram',0,i-3))
    produce_h_pair(1,[(i-3)//2,(i-1)//2],
                   [leaf_at('R',0),leaf_at('R',1)],[j],[leaf_at('R',2)])
   def completed():
    if not last:
     peak[0]=max(peak[0],slot+1)
     sequence.append(('store_leaf',0,i))
     start_leaves()
   wots_leaf(i,actions,last,sigflag,captured,completed)
  def wots_leaf(i,actions,hold,sigflag,capture,done):
   # No extra leaf-pair buffer: a held output really excludes that core from the next WOTS.
   allowed=[ci for ci,c in enumerate(e.cores) if not(c.out and c.out.get('pin',False))]
   assert allowed
   if len(allowed)<e.p:e.count['wots_leaf_with_held_output']+=1
   digits=[int(v,16) for v in self.z.hex()];cs=sum(15-v for v in digits);digits += [(cs>>8)&15,(cs>>4)&15,cs&15]
   remaining=[self.l]
   def chain_done():
    remaining[0]-=1
    if not remaining[0]:compress()
   for j,digit in enumerate(digits):
    tasks=[self.task([])]+[self.task([self.fb()]) for _ in range(15)]
    tasks[0].fn=self.primitive(5,i,j,0,True)
    for step in range(15):tasks[step+1].fn=self.primitive(0,i,j,step)
    if base is not None and i==selected:tasks[digit].outputs.append(self.sig(base+j*self.n))
    tasks[-1].outputs.append(self.endpoint('W',j));enqueue(Job(tasks),allowed,chain_done)
   def compress():
    core=allowed[-1];token=('stream',i);e.locks[core]=token
    rem=self.l*self.n;si=so=0;prefix=self.n+32;tasks=[]
    sources=[self.endpoint('R',j) for j in range(self.l)]
    for b in range((prefix+rem)//136+1):
     take=min(rem,136-prefix if b==0 else 136);rem-=take;inp=[]
     while take:
      k,bank,addr,size=sources[si];piece=min(take,size-so)
      inp.append(src(k,bank,addr+so//8,piece));so+=piece;take-=piece
      if so==size:si+=1;so=0
     tasks.append(self.task(inp,cached=b==0))
    sponge=self.sponge(1,i)
    for t in tasks:t.fn=sponge
    def launch(b):
     if b<len(tasks):
      j=Job([tasks[b]]);j.token=token;j.exclusive_start=(b==0);enqueue(j,[core],lambda:launch(b+1))
     else:
      j=Job([self.task([],actions,cycles=0,cached=False)]);j.task().fn=lambda _:sponge(b'');j.token=token;j.pin=hold;j.signature_tap=sigflag
      def oncap():del e.locks[core];capture(j)
      enqueue(j,[core],done,oncap)
    launch(0)
  e.pending=collections.deque();start_leaves();initial=list(e.pending);e.run(initial)
  assert hcount[0]==(1<<height)-1 and leafcount[0]==1<<height,(hcount,leafcount)
  assert all(x is None for x in stored),stored
  assert not e.locks and all(not c.out for c in e.cores)
  self.records.append(dict(kind=kind,height=height,selected=selected,cycles=e.t-before,sequence=sequence if height<=4 else [],layer_peak=peak,counters=dict(e.count-beforecnt)))
 def run(self,mode='sign'):
  # Direct writes are allowed to jump signature offsets; staged writes remain ordered.
  r=super().run(mode);r.update(pair_schedule=True,xmss_three_leaf_slots=True,records=self.records)
  return r
