// Self-generated power-on reset for the Versal PL fabric.
//
// The CIPS PL-only configuration used here leaves `pl0_resetn` deasserted
// forever (verified in behavioral simulation: pl0_ref_clk runs, but
// pl0_resetn stays 0), which holds the MicroBlaze and the whole AXI fabric in
// reset. A PL-only bitstream is fully reconfigured by the PLM, so every
// register starts from its initial value: a short counter is therefore a
// reliable POR for the fabric, independent of the PMC reset outputs.
//
// Only the ACTIVE_LOW output is exported. AXI `aresetn` inputs are ACTIVE_LOW
// and can be driven directly; the MicroBlaze / LMB controller resets are
// ACTIVE_HIGH and must be produced with a util_vector_logic inverter, because
// Vivado infers ACTIVE_LOW for any module-reference pin whose name contains
// "reset".
//
// `resetn` is asserted (low) for 256 clock cycles after configuration, then
// released for the rest of the session.
module vek280_pl_reset (
  input  wire clk,
  output wire resetn
);
  reg [7:0] count = 8'h00;
  reg       rst   = 1'b1;

  always @(posedge clk) begin
    if (&count) begin
      rst <= 1'b0;
    end else begin
      count <= count + 8'h01;
      rst   <= 1'b1;
    end
  end

  assign resetn = ~rst;
endmodule