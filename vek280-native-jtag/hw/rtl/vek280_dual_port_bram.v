// Versal-friendly XPM dual-port BRAM for VEK280 (replacing legacy blk_mem_gen 8.4).
//
// Vivado 2024.2 does not support blk_mem_gen for xcve2802, but XPM_MEMORY is
// synthesized from source and works on Versal. This module presents the same
// BRAM port shape expected by axi_bram_ctrl and avp_ibex_pcov_mvp:
//   port A : 256-bit, 256 deep, clock/reset from the AXI BRAM controller
//   port B : 256-bit, 256 deep, clock/reset from the Ibex PCOV reference
//
// X_INTERFACE_INFO annotations group the flat ports into the
// xilinx.com:interface:bram_rtl:1.0 BRAM_PORTA / BRAM_PORTB interfaces expected
// by axi_bram_ctrl and the VEK280 BD connections.
//
// ADDR is a BYTE address on both ports (equivalent to Enable_32bit_Address=true): axi_bram_ctrl drives bram_addr_a as a byte address
// (C_S_AXI_ADDR_WIDTH bits) and the Ibex MVP drives cmd_bram_addr_o /
// resp_bram_addr_o as byte addresses (copy_base + copy_line*32, {dump_line,5'd0}).
// Declaring the ports 32 bits wide matches the BMG and keeps the whole 8 KB
// window reachable; the 256-bit line index is addr[12:5]. Feeding a byte address
// into a word-address port aliases every 256 bytes, which silently corrupted the
// command image and the response block.
module vek280_dual_port_bram (
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTA CLK" *)
  (* X_INTERFACE_PARAMETER = "MASTER_TYPE BRAM_CTRL, MEM_WIDTH 256, READ_WRITE_MODE READ_WRITE" *)
  input  wire         clka,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTA RST" *)
  input  wire         rsta,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTA EN" *)
  input  wire         ena,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTA WE" *)
  input  wire [31:0]  wea,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTA ADDR" *)
  input  wire [31:0]  addra,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTA DIN" *)
  input  wire [255:0] dina,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTA DOUT" *)
  output wire [255:0] douta,

  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTB CLK" *)
  input  wire         clkb,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTB RST" *)
  input  wire         rstb,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTB EN" *)
  input  wire         enb,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTB WE" *)
  input  wire [31:0]  web,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTB ADDR" *)
  input  wire [31:0]  addrb,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTB DIN" *)
  input  wire [255:0] dinb,
  (* X_INTERFACE_INFO = "xilinx.com:interface:bram_rtl:1.0 BRAM_PORTB DOUT" *)
  output wire [255:0] doutb
);
  xpm_memory_tdpram #(
    .MEMORY_SIZE(65536),
    .MEMORY_PRIMITIVE("block"),
    .CLOCKING_MODE("independent_clock"),
    .ECC_MODE("no_ecc"),
    .MEMORY_INIT_FILE("none"),
    .USE_MEM_INIT(0),
    .WAKEUP_TIME("disable_sleep"),
    .MESSAGE_CONTROL(0),
    .WRITE_DATA_WIDTH_A(256), .READ_DATA_WIDTH_A(256), .BYTE_WRITE_WIDTH_A(8),
    .ADDR_WIDTH_A(8), .READ_LATENCY_A(1), .WRITE_MODE_A("write_first"),
    .WRITE_DATA_WIDTH_B(256), .READ_DATA_WIDTH_B(256), .BYTE_WRITE_WIDTH_B(8),
    .ADDR_WIDTH_B(8), .READ_LATENCY_B(1), .WRITE_MODE_B("write_first")
  ) mem_i (
    .sleep(1'b0), .clka(clka), .rsta(rsta), .ena(ena), .regcea(1'b1),
    .wea(wea), .addra(addra[12:5]), .dina(dina),
    .injectsbiterra(1'b0), .injectdbiterra(1'b0), .douta(douta),
    .sbiterra(), .dbiterra(),
    .clkb(clkb), .rstb(rstb), .enb(enb), .regceb(1'b1),
    .web(web), .addrb(addrb[12:5]), .dinb(dinb),
    .injectsbiterrb(1'b0), .injectdbiterrb(1'b0), .doutb(doutb),
    .sbiterrb(), .dbiterrb()
  );
endmodule
