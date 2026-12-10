"""Two-core real-data sign. Python 3 + OpenSSL 3.5+. Run python run_real.py 128f."""
from model import *
from hashlib import shake_256,sha256
import struct,subprocess,tempfile,sys
from pathlib import Path
class Real(Workload):
 def prefix(self,t,key,x=0,y=0):
  return self.pk+struct.pack('>I',self.layer)+self.tr.to_bytes(12,'big')+struct.pack('>IIII',t,key,x,y)
 def primitive(self,t,key,x,y,secret=False):
  p=self.prefix(t,key,x,y)+(self.sk if secret else b'')
  return lambda data:shake_256(p+data).digest(self.n)
 def node(self,kind,h,i):
  fn=self.primitive(3,self.idx,h,(self.f<<(self.a-h))+i) if kind=='fors' else self.primitive(2,0,h,i)
  def calc(data):
   assert len(data)==self.n*(1 if h==0 else 2)
   z=fn(data)
   if h==(self.a if kind=='fors' else self.hp):self.z=z
   return z
  return calc
 def sponge(self,t,key):
  ctx=shake_256(self.prefix(t,key))
  def add(data):ctx.update(data);return ctx.digest(self.n)
  return add
 def one(self,t,fn):t.fn=fn;self.e.run([Job([t])])
 def absorb(self,prefix,srcs,outlen):
  ctx=shake_256(prefix);room=136-len(prefix);parts=[]
  def block():
   def fn(data):ctx.update(data);return ctx.digest(self.n)
   self.one(self.task(parts,cached=first[0]),fn);first[0]=False;parts.clear()
  first=[True]
  for k,b,addr,size in srcs:
   off=0
   while off<size:
    take=min(room,size-off);parts.append(src(k,b,addr+(off if k=='S' else off//8),take));off+=take;room-=take
    if not room:block();room=136
  block();return ctx.digest(outlen)
 def message(self,mode):
  self.layer=self.tr=self.idx=0
  for i in range(0,len(self.msg),48):
   for b in range(4):
    pos=(1040+i//48)*12;self.e.ram[b][pos:pos+12]=self.msg[i+b*12:i+b*12+12].ljust(12,bytes(1))
  ss=[src('S',0,MSGOFF,len(self.msg))]
  R=self.absorb(self.prf+self.pk,ss,self.n);self.one(self.task([],[self.sig(0)],cycles=0,cached=False),lambda _:R)
  u=(self.a*self.k+7)//8;v=(self.h-self.hp+7)//8;w=(self.hp+7)//8
  dig=self.absorb(R+self.pk+self.rootkey,ss,u+v+w);self.md=int.from_bytes(dig[:u],'big');self.tr=int.from_bytes(dig[u:u+v],'big')%2**(self.h-self.hp);self.idx=int.from_bytes(dig[-w:],'big')%2**self.hp
 def fors(self,mode):
  u=(self.a*self.k+7)//8
  for self.f in range(self.k):
   self.tree(self.a,'fors',self.n*(1+self.f*(1+self.a)),(self.md>>(8*u-(self.f+1)*self.a))%2**self.a)
   self.one(self.task([],[self.root('W',self.f)],cycles=0,cached=False),lambda _:self.z)
  self.z=self.absorb(self.prefix(4,self.idx),[self.root('R',i) for i in range(self.k)],self.n)
 def ht(self,mode):
  for self.layer in range(self.d):
   self.tree(self.hp,'xmss',self.n*(1+self.k*(self.a+1)+self.layer*(self.l+self.hp)),self.idx)
   self.idx=self.tr%2**self.hp;self.tr>>=self.hp
def test(name):
 import os
 with tempfile.TemporaryDirectory() as td:
  def cli(*a,check=True):return subprocess.run(['openssl',*a],cwd=td,check=check,capture_output=True)
  def path(f):return Path(td,f)
  w=Real(next(x for x in PARAMS if x[0]==name),2);n=w.n
  cli('genpkey','-algorithm','SLH-DSA-SHAKE-'+name,'-outform','DER','-out','sk');raw=path('sk').read_bytes()[-4*n:];w.sk,w.prf,w.pk,w.rootkey=[raw[i:i+n] for i in range(0,4*n,n)]
  msg=bytes(range(256))*40;path('msg').write_bytes(msg);w.msg=b'\x00\x06PQCore'+msg
  w.e.result_data=lambda t:t.fn(t.payload)
  r=w.run();out=b''.join(w.e.stripe_read(i) for i in range(1040))[:r['signature_bytes']]
  cli('pkeyutl','-sign','-inkey','sk','-rawin','-in','msg','-pkeyopt','deterministic:1','-pkeyopt','context-string:PQCore','-out','ref')
  assert w.z==w.rootkey and out==path('ref').read_bytes()
  r.pop('records');r['reference_match']=True;r['sha256']=sha256(out).hexdigest();print(json.dumps(r),flush=True)
if __name__=='__main__':test(sys.argv[1])
