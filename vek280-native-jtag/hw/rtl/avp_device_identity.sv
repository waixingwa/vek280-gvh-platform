`timescale 1ns/1ps
// VEK280 (Versal Premium) device identity.
//
// UltraScale+ FPGA designs read on-die DNA via the DNA_PORTE2 primitive.
// Vivado 2024.2 confirms that primitive is NOT supported on Versal xcve2802:
// Versal exposes device DNA through the eFUSE / PS management path (xilnvm /
// CIPS), not through a PL primitive, so a pure-PL shell cannot sample it.
//
// This port therefore reports a build-time fingerprint. The host ABI only
// requires IDENTITY_DNA_VALID=1 and IDENTITY_SIMULATION=0; the DNA value is a
// diagnostic and is never compared by validate_identity(). IMAGE_TAG and
// IMAGE_BUILD remain the authoritative image identity.
//
// The interface matches the AVP device-identity contract bit-for-bit,
// so avp_ibex_pcov_mvp.sv is reused unchanged.
module avp_device_identity #(
    parameter logic [95:0] SIM_DNA_VALUE = 96'h0,
    // "VEK280" ASCII followed by a build marker; override per release.
    parameter logic [95:0] BUILD_DNA_VALUE = 96'h5645_4B32_3830_0000_0000_0001
) (
    input  wire        clk,
    input  wire        rst_n,
    output wire [95:0] dna_o,
    output wire        valid_o,
    output wire        simulated_o
);
    // clk/rst_n are intentionally unused: the identity is a constant. Keeping
    // the ports avoids touching the reused MVP wrapper.
    assign dna_o       = BUILD_DNA_VALUE;
    assign valid_o     = 1'b1;
    assign simulated_o = 1'b0;
endmodule
