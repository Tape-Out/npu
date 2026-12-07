"""npu 的行为测试台：INT8xINT8 脉动矩阵乘（正负数混合）、双 Tile 累加与 acc_clr、ReLU 截断/透传、算术右移量化、周期计数与 IRQ_SET。"""
import json
import pathlib
import sys

out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
out.mkdir(parents=True, exist_ok=True)
cfg = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
label = cfg.get("label", "")
k = cfg.get("knobs", {})
dim = int(k.get("dim", 4))
relu = bool(k.get("relu", True))
quant = bool(k.get("quant", True))
cap_val = (dim << 2) | (int(quant) << 1) | int(relu)
klen = 4


def s8(v):
    v &= 0xFF
    return v - 256 if v >= 128 else v


# Deterministic signed INT8 matrices A (dim x klen) and B (klen x dim)
A = [[((i * 5 + kk * 3 - 7) % 15) - 7 for kk in range(klen)] for i in range(dim)]
B = [[((kk * 7 - j * 4 + 2) % 15) - 7 for j in range(dim)] for kk in range(klen)]
# Force row 0 col 0 negative and row 1 col 1 positive so both ReLU clamp and passthrough are tested
A[0] = [-4, -3, -2, -1]
for kk in range(klen):
    B[kk][0] = 3

raw_c = [[sum(A[i][kk] * B[kk][j] for kk in range(klen)) for j in range(dim)] for i in range(dim)]
# 2nd tile doubles raw_c before acc_clr; apply ReLU + quant(shift=2) on tile 2
tile2_c = [[2 * raw_c[i][j] for j in range(dim)] for i in range(dim)]
if relu:
    tile2_c = [[max(0, tile2_c[i][j]) for j in range(dim)] for i in range(dim)]
if quant:
    tile2_c = [[tile2_c[i][j] >> 2 for j in range(dim)] for i in range(dim)]

load_lines = []
for i in range(dim):
    for kk in range(klen):
        idx = i * klen + kk
        load_lines.append(f"    wr(12'h{0x100 + idx * 4:03X}, 32'h{A[i][kk] & 0xFF:08X});")
for kk in range(klen):
    for j in range(dim):
        idx = kk * dim + j
        load_lines.append(f"    wr(12'h{0x200 + idx * 4:03X}, 32'h{B[kk][j] & 0xFF:08X});")

chk1_lines = []
for i in range(dim):
    for j in range(dim):
        idx = i * dim + j
        chk1_lines.append(
            f'    rd(12\'h{0x300 + idx * 4:03X}); chk("t1_{i}_{j}", rv, 32\'h{raw_c[i][j] & 0xFFFFFFFF:08X});'
        )

chk2_lines = []
for i in range(dim):
    for j in range(dim):
        idx = i * dim + j
        chk2_lines.append(
            f'    rd(12\'h{0x300 + idx * 4:03X}); chk("t2_{i}_{j}", rv, 32\'h{tile2_c[i][j] & 0xFFFFFFFF:08X});'
        )

txt = f'''package Npu{label}Tb;

import StmtFSM::*;
import RegIf::*;
import Npu::*;

(* synthesize *)
module mkNpu{label}Tb(Empty);
  NpuIfc#(12, 32, {dim}) dut <- mkNpu(NpuCfg {{
    relu: {str(relu).title()},
    quant: {str(quant).title()}
  }});

  Reg#(Bit#(32)) rv  <- mkReg(0);
  Reg#(Bool)     bad <- mkReg(False);
  Reg#(Bit#(32)) cyc <- mkReg(0);

  function Action wr(Bit#(12) a, Bit#(32) v) = action
    let _ <- dut.regs.access(RegReq {{ addr: a, write: True, wdata: v, wstrb: 4'hF }});
  endaction;
  function Action rd(Bit#(12) a) = action
    let x <- dut.regs.access(RegReq {{ addr: a, write: False, wdata: 0, wstrb: 4'hF }});
    rv <= x.rdata;
  endaction;
  function Action chk(String what, Bit#(32) got, Bit#(32) want) = action
    if (got != want) begin
      $display("FAIL %s: got %08h want %08h", what, got, want);
      bad <= True;
    end
  endaction;

  Stmt test = seq
    rd(12'h0F4); chk("arch_id", rv, 32'h0800_0003);
    rd(12'h0F8); chk("cap", rv, 32'h{cap_val:08X});
    rd(12'h0FC); chk("version", rv, 32'h0001_0000);

    // Load A and B matrices
{chr(10).join(load_lines)}
    wr(12'h004, 32'h0000_0402); // k_len=4, shift=2

    // Tile 1: raw signed MAC (relu_en=0, quant_en=0)
    wr(12'h000, 32'h0000_0008); // acc_clr=1
    wr(12'h008, 2);
    wr(12'h000, 32'h0000_0003); // start=1, irq_en=1
    rd(12'h008);
    while ((rv & 2) == 0) action
      rd(12'h008);
    endaction
    chk("cycles", (rv >> 16) & 32'hFFFF, {klen});
{chr(10).join(chk1_lines)}

    // Tile 2: accumulate onto Tile 1 + ReLU + shift=2 quant
    wr(12'h008, 2);
    wr(12'h000, 32'h0000_0017); // quant_en=1, relu_en=1, irq_en=1, start=1
    rd(12'h008);
    while ((rv & 2) == 0) action
      rd(12'h008);
    endaction
{chr(10).join(chk2_lines)}

    // acc_clr check
    wr(12'h000, 32'h0000_0008);
    delay(1);
    rd(12'h300); chk("acc_clr_out0", rv, 0);

    // IRQ_SET + irq_en=0 masking
    wr(12'h008, 2);
    wr(12'h000, 32'h0000_0000);
    chk("irq low", zeroExtend(pack(dut.irq)), 0);
    wr(12'h00C, 1);
    delay(1);
    chk("irq masked", zeroExtend(pack(dut.irq)), 0);
    wr(12'h000, 32'h0000_0002);
    chk("irq high", zeroExtend(pack(dut.irq)), 1);
    wr(12'h008, 2);
    chk("irq cleared", zeroExtend(pack(dut.irq)), 0);
  endseq;

  FSM fsm <- mkFSM(test);
  Reg#(Bool) started <- mkReg(False);

  rule go (!started);
    started <= True;
    fsm.start;
  endrule

  rule tick;
    cyc <= cyc + 1;
    if (cyc > 50000) begin
      $display("TIMEOUT");
      $finish(1);
    end
  endrule

  rule fin (started && fsm.done);
    if (bad) $display("FAILED");
    else $display("PASS npu dim={dim} relu={relu} quant={quant}");
    $finish(bad ? 1 : 0);
  endrule
endmodule

endpackage
'''
(out / f"Npu{label}Tb.bsv").write_text(txt, encoding="utf-8")
print(f"  npu 行为测试台就位：dim={dim} relu={relu} quant={quant}")
