"""Inject a bit flip into first actual tree SRAM read; expected: end-to-end test fails."""
import run_real
from base_model import Engine
orig=Engine.reserve
flips=[]
def reserve(self,banks,used,label):
 ok=orig(self,banks,used,label)
 if ok and not flips and label=='workspace_read' and self.phase=='fors':
  bank=next(iter(banks));self.ram[bank][1040*12]^=1;flips.append(self.t)
 return ok
Engine.reserve=reserve
try:run_real.test('128f')
except AssertionError:
 assert len(flips)==1
 print("Injected tree SRAM fault detected; injection cycle:",flips[0])
else:raise RuntimeError("Fault escaped detection")
