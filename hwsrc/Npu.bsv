package Npu;

import Vector::*;
import RegIf::*;
import NpuRegs::*;

typedef struct {
  Bool relu;
  Bool quant;
} NpuCfg;

interface NpuIfc#(numeric type aw, numeric type dw, numeric type dim);
  interface RegIf#(aw, dw) regs;
  (* always_ready *) method Bool irq;
endinterface

module mkNpu#(NpuCfg cfg)(NpuIfc#(aw, dw, dim))
    provisos (Mul#(TDiv#(dw, 8), 8, dw), Add#(_a, 12, aw),
              Add#(_b, 1, dw), Add#(_c, 5, dw), Add#(_d, 8, dw),
              Add#(_e, 16, dw), Add#(_f, 32, dw));

  NpuRegsIfc#(aw, dw) r <- mkNpuRegs;

  Integer d = valueOf(dim);

  Vector#(64, Reg#(Int#(32)))  acc  <- replicateM(mkReg(0));
  Vector#(64, Reg#(Bit#(32)))  outR <- replicateM(mkReg(0));
  Reg#(Bool)                   busy <- mkReg(False);
  Reg#(UInt#(8))               kIdx <- mkReg(0);
  Reg#(Bit#(16))               cycR <- mkReg(0);
  Reg#(Bool)                   doneEv <- mkReg(False);

  Reg#(Bool) startPend[2] <- mkCReg(2, False);
  Reg#(Bool) clrPend[2]   <- mkCReg(2, False);
  Reg#(Bool) injPend[2]   <- mkCReg(2, False);

  rule mark;
    if (r.ctrl_start_wr   && r.ctrl_start_wr_val   == 1) startPend[1] <= True;
    if (r.ctrl_acc_clr_wr && r.ctrl_acc_clr_wr_val == 1) clrPend[1]   <= True;
    if (r.irq_set_wr      && r.irq_set_wr_val      == 1) injPend[1]   <= True;
  endrule

  rule show;
    Bit#(8) dimB = fromInteger(d);
    r.out_in(readVReg(outR));
    r.sts_busy_in(pack(busy));
    r.sts_cycles_in(cycR);
    if (doneEv || injPend[0]) r.sts_done_set(1);
    r.arch_id_in(32'h0800_0003);
    r.cap_in({22'b0, dimB, pack(cfg.quant), pack(cfg.relu)});
    r.version_in(32'h0001_0000);
  endrule

  rule step;
    Bool nDone = False;

    if (clrPend[0]) begin
      for (Integer idx = 0; idx < 64; idx = idx + 1) begin
        acc[idx]  <= 0;
        outR[idx] <= 0;
      end
      busy <= False;
      kIdx <= 0;
      cycR <= 0;
    end else if (!busy && startPend[0]) begin
      busy <= True;
      kIdx <= 0;
      cycR <= 0;
    end else if (busy) begin
      UInt#(8) kLen = unpack(r.cfg_k_len);
      Bool lastK = (kIdx + 1 >= kLen);
      for (Integer i = 0; i < d; i = i + 1) begin
        for (Integer j = 0; j < d; j = j + 1) begin
          Integer oidx = i * d + j;
          UInt#(6) aIdx = truncate(fromInteger(i) * kLen + kIdx);
          UInt#(6) bIdx = truncate(kIdx * fromInteger(d) + fromInteger(j));
          Int#(8) a8 = unpack(r.act[aIdx][7:0]);
          Int#(8) b8 = unpack(r.wgt[bIdx][7:0]);
          Int#(32) nacc = acc[oidx] + signExtend(a8) * signExtend(b8);
          acc[oidx] <= nacc;
          if (lastK) begin
            Int#(32) res = nacc;
            if (cfg.relu && r.ctrl_relu_en == 1 && res < 0) res = 0;
            if (cfg.quant && r.ctrl_quant_en == 1) res = res >> r.cfg_shift;
            outR[oidx] <= pack(res);
          end
        end
      end
      cycR <= cycR + 1;
      if (lastK) begin
        busy  <= False;
        nDone  = True;
      end else begin
        kIdx <= kIdx + 1;
      end
    end

    doneEv       <= nDone;
    startPend[0] <= False;
    clrPend[0]   <= False;
    injPend[0]   <= False;
  endrule

  interface regs = r.regs;
  method Bool irq = (r.ctrl_irq_en == 1) && (r.sts_done == 1);
endmodule

endpackage
