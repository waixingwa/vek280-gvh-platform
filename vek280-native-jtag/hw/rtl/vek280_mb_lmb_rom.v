// Read-only instruction LMB slave for the JTAG->AXI MicroBlaze.
//
// The MicroBlaze needs a valid instruction stream so that `stop` can halt it;
// XSDB refuses `mrd`/`mwr` while the core is running or stalled on instruction
// fetch. Word 0 holds `bri 0` (0xB8000000, branch to PC+0) and every other
// address holds `nop` (0x80000000, `or r0,r0,r0`). MicroBlaze does not permit a
// branch in a delay slot, so a uniform `bri 0` image (0x4 also a branch) raises
// an instruction exception at the 0x8 vector and stalls the core.
//
// Why not `lmb_bram_if_cntlr`? That IP asserts BRAM_EN_A and Sl_Ready from
// LMB_AddrStrobe, which MicroBlaze pulses once per fetch while holding IFetch
// high until IReady returns. The two sides then wait for each other forever
// ("Cannot stop MicroBlaze. Stalled on instruction fetch. PC=0x0"). Here
// Sl_Ready is level-sensitive on LMB_ReadStrobe, so every fetch completes as
// long as the core keeps requesting.
//
// The `lmb` interface annotations let IP Integrator connect this module to a
// MicroBlaze ILMB master directly.
module vek280_mb_lmb_rom (
  (* x_interface_info = "xilinx.com:signal:clock:1.0 CLK.LMB_Clk CLK" *)
  (* x_interface_mode = "slave CLK.LMB_Clk" *)
  (* x_interface_parameter = "XIL_INTERFACENAME CLK.LMB_Clk, ASSOCIATED_BUSIF SLMB, ASSOCIATED_RESET LMB_Rst, INSERT_VIP 0" *)
  input  wire        LMB_Clk,
  (* x_interface_info = "xilinx.com:signal:reset:1.0 RST.LMB_Rst RST" *)
  (* x_interface_mode = "slave RST.LMB_Rst" *)
  (* x_interface_parameter = "XIL_INTERFACENAME RST.LMB_Rst, POLARITY ACTIVE_HIGH, TYPE INTERCONNECT, INSERT_VIP 0" *)
  input  wire        LMB_Rst,
  (* x_interface_info = "xilinx.com:interface:lmb:1.0 SLMB ABUS" *)
  (* x_interface_mode = "slave SLMB" *)
  (* x_interface_parameter = "XIL_INTERFACENAME SLMB, ADDR_WIDTH 32, DATA_WIDTH 32, READ_WRITE_MODE READ_ONLY, PROTOCOL STANDARD" *)
  input  wire [0:31] LMB_ABus,
  (* x_interface_info = "xilinx.com:interface:lmb:1.0 SLMB ADDRSTROBE" *)
  input  wire        LMB_AddrStrobe,
  (* x_interface_info = "xilinx.com:interface:lmb:1.0 SLMB READSTROBE" *)
  input  wire        LMB_ReadStrobe,
  (* x_interface_info = "xilinx.com:interface:lmb:1.0 SLMB READDBUS" *)
  output wire [0:31] Sl_DBus,
  (* x_interface_info = "xilinx.com:interface:lmb:1.0 SLMB READY" *)
  output wire        Sl_Ready,
  (* x_interface_info = "xilinx.com:interface:lmb:1.0 SLMB WAIT" *)
  output wire        Sl_Wait,
  (* x_interface_info = "xilinx.com:interface:lmb:1.0 SLMB UE" *)
  output wire        Sl_UE,
  (* x_interface_info = "xilinx.com:interface:lmb:1.0 SLMB CE" *)
  output wire        Sl_CE
);
  // LMB is byte-addressed and its ports are declared MSB-first ([0] is bit 31),
  // so address bits [12:0] live in LMB_ABus[19:31].
  wire at_word0 = ~(|LMB_ABus[19:31]);

  assign Sl_DBus  = at_word0 ? 32'hB8000000 : 32'h80000000;
  assign Sl_Ready = LMB_ReadStrobe;
  assign Sl_Wait  = 1'b0;
  assign Sl_UE    = 1'b0;
  assign Sl_CE    = 1'b1;
endmodule