// AXI4-Lite CSR boundary for the P1 BatchController.
//
// The block owns transport/configuration registers and exposes only typed
// command pulses to the controller. It does not parse packet payloads or make
// a DUT verdict. All multi-word values are little-endian low/high registers.
module avp_csr #(
    parameter logic [31:0] CAPS0 = 32'h0000_0001,
    // Bit 9 advertises the v2 bitmap response.  Bit 10 advertises the
    // versioned non-zero control ABI (wait/latency/IRQ/error/debug/fetch and
    // event controls) and is required before a host may write non-zero values.
    parameter logic [31:0] CAPS1 = 32'h0000_0600,
    // Read-only image provenance. These values identify the loaded image
    // profile; they are deliberately not presented as an immutable board DNA.
    parameter logic [31:0] IMAGE_TAG = 32'h5532_3030,       // ASCII "U200"
    parameter logic [31:0] IMAGE_PROFILE = 32'h0001_0001,  // H2C=1, C2H=1
    parameter logic [31:0] IMAGE_BUILD = 32'h2026_0919
) (
    input  wire        S_AXI_ACLK,
    input  wire        S_AXI_ARESETN,
    input  wire [11:0] S_AXI_AWADDR,
    input  wire        S_AXI_AWVALID,
    output wire        S_AXI_AWREADY,
    input  wire [31:0] S_AXI_WDATA,
    input  wire [3:0]  S_AXI_WSTRB,
    input  wire        S_AXI_WVALID,
    output wire        S_AXI_WREADY,
    output reg  [1:0]  S_AXI_BRESP,
    output reg         S_AXI_BVALID,
    input  wire        S_AXI_BREADY,
    input  wire [11:0] S_AXI_ARADDR,
    input  wire        S_AXI_ARVALID,
    output wire        S_AXI_ARREADY,
    output reg  [31:0] S_AXI_RDATA,
    output reg  [1:0]  S_AXI_RRESP,
    output reg         S_AXI_RVALID,
    input  wire        S_AXI_RREADY,

    input  wire [31:0] status_i,
    input  wire [31:0] error_code_i,
    input  wire [31:0] resp_len_i,
    input  wire [31:0] resp_crc_i,
    input  wire [31:0] resp_count_i,
    input  wire        first_fail_valid_i,
    input  wire [30:0] first_fail_index_i,
    input  wire [31:0] dut_cycle_i,
    input  wire [95:0] dna_i,
    input  wire        dna_valid_i,
    input  wire        dna_simulated_i,

    // Versioned control ABI.  Values are written before A_DOORBELL and are
    // sampled by the controller on that pulse.  Keeping these as full-width
    // registers makes the image contract canonical and leaves validation to
    // the controller (which can report a typed ERR_CTRL response).
    input  wire [31:0] ctrl_status_i,
    input  wire [31:0] irq_observed_i,
    input  wire [31:0] debug_observed_i,
    input  wire [31:0] instr_err_observed_i,
    input  wire [31:0] data_err_observed_i,
    input  wire [31:0] fetch_off_observed_i,
    input  wire [31:0] instr_wait_observed_i,
    input  wire [31:0] data_wait_observed_i,
    input  wire [31:0] instr_latency_observed_i,
    input  wire [31:0] ctrl_error_i,

    output reg  [63:0] run_seq_o,
    output reg  [63:0] cmd_addr_o,
    output reg  [31:0] cmd_len_o,
    output reg  [31:0] cmd_crc_o,
    output reg  [31:0] ctrl_common_wait_o,
    output reg  [31:0] ctrl_instr_wait_o,
    output reg  [31:0] ctrl_data_wait_o,
    output reg  [31:0] ctrl_instr_latency_o,
    output reg  [31:0] ctrl_irq_enable_o,
    output reg  [31:0] ctrl_irq_fast_mask_o,
    output reg  [31:0] ctrl_misc_enable_o,
    output reg  [31:0] ctrl_event_mode_o,
    output reg  [31:0] ctrl_event_count_o,
    output reg  [31:0] ctrl_event_cycle_o,
    output reg  [31:0] ctrl_event_length_o,
    output reg  [31:0] ctrl_echo_crc_o,
    output reg  [31:0] ctrl_version_o,
    // One bit per staged control CSR, in address order 0x070..0x098.
    // A commit is valid only after all eleven bits have observed a write.
    output reg  [10:0] ctrl_written_mask_o,
    output reg         ctrl_commit_pulse_o,
    output reg         doorbell_pulse_o,
    output reg         soft_reset_pulse_o
);
    localparam [11:0] A_ID         = 12'h000;
    localparam [11:0] A_PROTOCOL   = 12'h004;
    localparam [11:0] A_CAPS0      = 12'h008;
    localparam [11:0] A_CAPS1      = 12'h00c;
    localparam [11:0] A_IMAGE_TAG  = 12'h010;
    localparam [11:0] A_IMAGE_PROFILE = 12'h014;
    localparam [11:0] A_IMAGE_BUILD = 12'h018;
    localparam [11:0] A_IDENTITY_FLAGS = 12'h01c;
    localparam [11:0] A_STATUS     = 12'h020;
    localparam [11:0] A_ERROR      = 12'h024;
    localparam [11:0] A_RUN_LO     = 12'h028;
    localparam [11:0] A_RUN_HI     = 12'h02c;
    localparam [11:0] A_CMD_LO     = 12'h030;
    localparam [11:0] A_CMD_HI     = 12'h034;
    localparam [11:0] A_CMD_LEN    = 12'h038;
    localparam [11:0] A_CMD_CRC    = 12'h03c;
    localparam [11:0] A_DOORBELL   = 12'h040;
    localparam [11:0] A_RESP_LEN   = 12'h04c;
    localparam [11:0] A_RESP_CRC   = 12'h050;
    localparam [11:0] A_RESP_COUNT = 12'h054;
    localparam [11:0] A_FIRST_FAIL = 12'h058;
    localparam [11:0] A_DUT_CYCLE  = 12'h05c;
    localparam [11:0] A_DNA_LO     = 12'h060;
    localparam [11:0] A_DNA_MID    = 12'h064;
    localparam [11:0] A_DNA_HI     = 12'h068;
    localparam [11:0] A_CTRL_COMMON_WAIT = 12'h070;
    localparam [11:0] A_CTRL_INSTR_WAIT  = 12'h074;
    localparam [11:0] A_CTRL_DATA_WAIT   = 12'h078;
    localparam [11:0] A_CTRL_INSTR_LAT   = 12'h07c;
    localparam [11:0] A_CTRL_IRQ_ENABLE  = 12'h080;
    localparam [11:0] A_CTRL_IRQ_MASK    = 12'h084;
    localparam [11:0] A_CTRL_MISC        = 12'h088;
    localparam [11:0] A_CTRL_EVENT_MODE  = 12'h08c;
    localparam [11:0] A_CTRL_EVENT_COUNT = 12'h090;
    localparam [11:0] A_CTRL_EVENT_CYCLE = 12'h094;
    localparam [11:0] A_CTRL_EVENT_LENGTH= 12'h098;
    localparam [11:0] A_CTRL_STATUS      = 12'h0a0;
    localparam [11:0] A_IRQ_OBS          = 12'h0a4;
    localparam [11:0] A_DEBUG_OBS        = 12'h0a8;
    localparam [11:0] A_INSTR_ERR_OBS    = 12'h0ac;
    localparam [11:0] A_DATA_ERR_OBS     = 12'h0b0;
    localparam [11:0] A_FETCH_OFF_OBS    = 12'h0b4;
    localparam [11:0] A_INSTR_WAIT_OBS   = 12'h0b8;
    localparam [11:0] A_DATA_WAIT_OBS    = 12'h0bc;
    localparam [11:0] A_INSTR_LAT_OBS    = 12'h0c0;
    localparam [11:0] A_CTRL_COMMIT      = 12'h0c4;
    localparam [11:0] A_CTRL_ERROR       = 12'h0c8;
    localparam [11:0] A_CTRL_ECHO_CRC    = 12'h0cc;
    localparam [11:0] A_CTRL_VERSION     = 12'h0d0;
    localparam [11:0] A_SOFT_RESET = 12'h100;

    reg aw_hold, w_hold;
    reg [11:0] awaddr_hold;
    reg [31:0] wdata_hold;
    reg [3:0]  wstrb_hold;

    assign S_AXI_AWREADY = !aw_hold && !S_AXI_BVALID;
    assign S_AXI_WREADY  = !w_hold  && !S_AXI_BVALID;
    assign S_AXI_ARREADY = !S_AXI_RVALID;

    function automatic [31:0] merge32;
        input [31:0] old_value;
        input [31:0] new_value;
        input [3:0]  strobe;
        integer byte_index;
        begin
            merge32 = old_value;
            for (byte_index = 0; byte_index < 4; byte_index = byte_index + 1)
                if (strobe[byte_index])
                    merge32[byte_index*8 +: 8] = new_value[byte_index*8 +: 8];
        end
    endfunction

    function automatic [31:0] read_mux;
        input [11:0] address;
        begin
            case (address)
                A_ID:         read_mux = 32'h4156_5031; // AVP1
                A_PROTOCOL:   read_mux = 32'h0000_0001;
                A_CAPS0:      read_mux = CAPS0;
                A_CAPS1:      read_mux = CAPS1;
                A_IMAGE_TAG: read_mux = IMAGE_TAG;
                A_IMAGE_PROFILE: read_mux = IMAGE_PROFILE;
                A_IMAGE_BUILD: read_mux = IMAGE_BUILD;
                // Bit 0: image fingerprint valid; bit 1: DNA capture complete;
                // bit 2: simulation source. Hardware binding requires bit 2=0.
                A_IDENTITY_FLAGS: read_mux = {29'h0, dna_simulated_i, dna_valid_i, 1'b1};
                A_STATUS:     read_mux = status_i;
                A_ERROR:      read_mux = error_code_i;
                A_RUN_LO:     read_mux = run_seq_o[31:0];
                A_RUN_HI:     read_mux = run_seq_o[63:32];
                A_CMD_LO:     read_mux = cmd_addr_o[31:0];
                A_CMD_HI:     read_mux = cmd_addr_o[63:32];
                A_CMD_LEN:    read_mux = cmd_len_o;
                A_CMD_CRC:    read_mux = cmd_crc_o;
                A_RESP_LEN:   read_mux = resp_len_i;
                A_RESP_CRC:   read_mux = resp_crc_i;
                A_RESP_COUNT: read_mux = resp_count_i;
                A_FIRST_FAIL: read_mux = first_fail_valid_i ? {1'b1, first_fail_index_i} : 32'hffff_ffff;
                A_DUT_CYCLE:  read_mux = dut_cycle_i;
                A_DNA_LO:     read_mux = dna_valid_i ? dna_i[31:0] : 32'h0;
                A_DNA_MID:    read_mux = dna_valid_i ? dna_i[63:32] : 32'h0;
                A_DNA_HI:     read_mux = dna_valid_i ? dna_i[95:64] : 32'h0;
                A_CTRL_COMMON_WAIT: read_mux = ctrl_common_wait_o;
                A_CTRL_INSTR_WAIT:  read_mux = ctrl_instr_wait_o;
                A_CTRL_DATA_WAIT:   read_mux = ctrl_data_wait_o;
                A_CTRL_INSTR_LAT:   read_mux = ctrl_instr_latency_o;
                A_CTRL_IRQ_ENABLE:  read_mux = ctrl_irq_enable_o;
                A_CTRL_IRQ_MASK:    read_mux = ctrl_irq_fast_mask_o;
                A_CTRL_MISC:        read_mux = ctrl_misc_enable_o;
                A_CTRL_EVENT_MODE:  read_mux = ctrl_event_mode_o;
                A_CTRL_EVENT_COUNT: read_mux = ctrl_event_count_o;
                A_CTRL_EVENT_CYCLE: read_mux = ctrl_event_cycle_o;
                A_CTRL_EVENT_LENGTH:read_mux = ctrl_event_length_o;
                A_CTRL_STATUS:      read_mux = ctrl_status_i;
                A_CTRL_COMMIT:     read_mux = 32'h0;
                A_CTRL_ERROR:      read_mux = ctrl_error_i;
                A_CTRL_ECHO_CRC:   read_mux = ctrl_echo_crc_o;
                A_CTRL_VERSION:    read_mux = ctrl_version_o;
                A_IRQ_OBS:          read_mux = irq_observed_i;
                A_DEBUG_OBS:        read_mux = debug_observed_i;
                A_INSTR_ERR_OBS:    read_mux = instr_err_observed_i;
                A_DATA_ERR_OBS:     read_mux = data_err_observed_i;
                A_FETCH_OFF_OBS:    read_mux = fetch_off_observed_i;
                A_INSTR_WAIT_OBS:   read_mux = instr_wait_observed_i;
                A_DATA_WAIT_OBS:    read_mux = data_wait_observed_i;
                A_INSTR_LAT_OBS:    read_mux = instr_latency_observed_i;
                default:      read_mux = 32'h0000_0000;
            endcase
        end
    endfunction

    always @(posedge S_AXI_ACLK) begin
        if (!S_AXI_ARESETN) begin
            aw_hold            <= 1'b0;
            w_hold             <= 1'b0;
            awaddr_hold        <= 12'h0;
            wdata_hold         <= 32'h0;
            wstrb_hold         <= 4'h0;
            S_AXI_BVALID       <= 1'b0;
            S_AXI_BRESP        <= 2'b00;
            S_AXI_RVALID       <= 1'b0;
            S_AXI_RRESP        <= 2'b00;
            S_AXI_RDATA        <= 32'h0;
            run_seq_o          <= 64'h0;
            cmd_addr_o         <= 64'h0;
            cmd_len_o          <= 32'h0;
            cmd_crc_o          <= 32'h0;
            ctrl_common_wait_o <= 32'h0;
            ctrl_instr_wait_o  <= 32'h0;
            ctrl_data_wait_o   <= 32'h0;
            ctrl_instr_latency_o <= 32'h0;
            ctrl_irq_enable_o  <= 32'h0;
            // Match the direct ModelSim harness reset ABI.  A missing
            // control file therefore reads back as irq_fast_mask=1 rather
            // than acquiring a hardware-only zero default.
            ctrl_irq_fast_mask_o <= 32'h1;
            ctrl_misc_enable_o <= 32'h0;
            ctrl_event_mode_o  <= 32'h0;
            ctrl_event_count_o <= 32'h0;
            ctrl_event_cycle_o <= 32'h78;
            // Match the ModelSim harness reset defaults.  The controller
            // still samples the complete vector on each doorbell.
            ctrl_event_length_o <= 32'hc;
            ctrl_echo_crc_o    <= 32'h0;
            ctrl_version_o     <= 32'h0;
            ctrl_written_mask_o <= 11'h000;
            ctrl_commit_pulse_o <= 1'b0;
            doorbell_pulse_o   <= 1'b0;
            soft_reset_pulse_o <= 1'b0;
        end else begin
            doorbell_pulse_o   <= 1'b0;
            soft_reset_pulse_o <= 1'b0;
            ctrl_commit_pulse_o <= 1'b0;

            if (S_AXI_AWVALID && S_AXI_AWREADY) begin
                aw_hold     <= 1'b1;
                awaddr_hold <= S_AXI_AWADDR;
            end
            if (S_AXI_WVALID && S_AXI_WREADY) begin
                w_hold     <= 1'b1;
                wdata_hold <= S_AXI_WDATA;
                wstrb_hold <= S_AXI_WSTRB;
            end
            if (aw_hold && w_hold && !S_AXI_BVALID) begin
                aw_hold      <= 1'b0;
                w_hold       <= 1'b0;
                S_AXI_BVALID <= 1'b1;
                // The host-visible XDMA AXI-Lite bridge does not reliably
                // complete an AXI error response back to a BAR write.  Keep
                // reserved writes side-effect free but complete them as
                // OKAY, just as reserved reads below.  Unsupported control
                // values are rejected by the software capability gate and
                // by the typed control commit path, not by AXI transport
                // errors.
                S_AXI_BRESP  <= 2'b00;
                case (awaddr_hold)
                    A_RUN_LO: begin S_AXI_BRESP <= 2'b00; run_seq_o[31:0] <= merge32(run_seq_o[31:0], wdata_hold, wstrb_hold); end
                    A_RUN_HI: begin S_AXI_BRESP <= 2'b00; run_seq_o[63:32] <= merge32(run_seq_o[63:32], wdata_hold, wstrb_hold); end
                    A_CMD_LO: begin S_AXI_BRESP <= 2'b00; cmd_addr_o[31:0] <= merge32(cmd_addr_o[31:0], wdata_hold, wstrb_hold); end
                    A_CMD_HI: begin S_AXI_BRESP <= 2'b00; cmd_addr_o[63:32] <= merge32(cmd_addr_o[63:32], wdata_hold, wstrb_hold); end
                    A_CMD_LEN: begin S_AXI_BRESP <= 2'b00; cmd_len_o <= merge32(cmd_len_o, wdata_hold, wstrb_hold); end
                    A_CMD_CRC: begin S_AXI_BRESP <= 2'b00; cmd_crc_o <= merge32(cmd_crc_o, wdata_hold, wstrb_hold); end
                    A_CTRL_COMMON_WAIT: begin S_AXI_BRESP <= 2'b00; ctrl_common_wait_o <= merge32(ctrl_common_wait_o, wdata_hold, wstrb_hold); end
                    A_CTRL_INSTR_WAIT:  begin S_AXI_BRESP <= 2'b00; ctrl_instr_wait_o <= merge32(ctrl_instr_wait_o, wdata_hold, wstrb_hold); end
                    A_CTRL_DATA_WAIT:   begin S_AXI_BRESP <= 2'b00; ctrl_data_wait_o <= merge32(ctrl_data_wait_o, wdata_hold, wstrb_hold); end
                    A_CTRL_INSTR_LAT:   begin S_AXI_BRESP <= 2'b00; ctrl_instr_latency_o <= merge32(ctrl_instr_latency_o, wdata_hold, wstrb_hold); end
                    A_CTRL_IRQ_ENABLE:  begin S_AXI_BRESP <= 2'b00; ctrl_irq_enable_o <= merge32(ctrl_irq_enable_o, wdata_hold, wstrb_hold); end
                    A_CTRL_IRQ_MASK:    begin S_AXI_BRESP <= 2'b00; ctrl_irq_fast_mask_o <= merge32(ctrl_irq_fast_mask_o, wdata_hold, wstrb_hold); end
                    A_CTRL_MISC:        begin S_AXI_BRESP <= 2'b00; ctrl_misc_enable_o <= merge32(ctrl_misc_enable_o, wdata_hold, wstrb_hold); end
                    A_CTRL_EVENT_MODE:  begin S_AXI_BRESP <= 2'b00; ctrl_event_mode_o <= merge32(ctrl_event_mode_o, wdata_hold, wstrb_hold); end
                    A_CTRL_EVENT_COUNT: begin S_AXI_BRESP <= 2'b00; ctrl_event_count_o <= merge32(ctrl_event_count_o, wdata_hold, wstrb_hold); end
                    A_CTRL_EVENT_CYCLE: begin S_AXI_BRESP <= 2'b00; ctrl_event_cycle_o <= merge32(ctrl_event_cycle_o, wdata_hold, wstrb_hold); end
                    A_CTRL_EVENT_LENGTH:begin S_AXI_BRESP <= 2'b00; ctrl_event_length_o <= merge32(ctrl_event_length_o, wdata_hold, wstrb_hold); end
                    A_CTRL_ECHO_CRC: begin S_AXI_BRESP <= 2'b00; ctrl_echo_crc_o <= merge32(ctrl_echo_crc_o, wdata_hold, wstrb_hold); end
                    A_CTRL_VERSION: begin S_AXI_BRESP <= 2'b00; ctrl_version_o <= merge32(ctrl_version_o, wdata_hold, wstrb_hold); end
                    A_CTRL_COMMIT: begin S_AXI_BRESP <= 2'b00; if (wdata_hold[0] && wstrb_hold[0]) ctrl_commit_pulse_o <= 1'b1; end
                    A_DOORBELL: begin S_AXI_BRESP <= 2'b00; if (wdata_hold[0] && wstrb_hold[0]) doorbell_pulse_o <= 1'b1; end
                    A_SOFT_RESET: begin S_AXI_BRESP <= 2'b00; if (wdata_hold[0] && wstrb_hold[0]) soft_reset_pulse_o <= 1'b1; end
                    default: ;
                endcase
                // Track writes independently of the value.  In particular,
                // writing a legal zero/default value must still satisfy the
                // complete-vector commit contract.
                if (|wstrb_hold) begin
                    case (awaddr_hold)
                        A_CTRL_COMMON_WAIT: ctrl_written_mask_o[0] <= 1'b1;
                        A_CTRL_INSTR_WAIT:  ctrl_written_mask_o[1] <= 1'b1;
                        A_CTRL_DATA_WAIT:   ctrl_written_mask_o[2] <= 1'b1;
                        A_CTRL_INSTR_LAT:   ctrl_written_mask_o[3] <= 1'b1;
                        A_CTRL_IRQ_ENABLE:  ctrl_written_mask_o[4] <= 1'b1;
                        A_CTRL_IRQ_MASK:    ctrl_written_mask_o[5] <= 1'b1;
                        A_CTRL_MISC:        ctrl_written_mask_o[6] <= 1'b1;
                        A_CTRL_EVENT_MODE:  ctrl_written_mask_o[7] <= 1'b1;
                        A_CTRL_EVENT_COUNT: ctrl_written_mask_o[8] <= 1'b1;
                        A_CTRL_EVENT_CYCLE: ctrl_written_mask_o[9] <= 1'b1;
                        A_CTRL_EVENT_LENGTH:ctrl_written_mask_o[10] <= 1'b1;
                        default: ;
                    endcase
                end
                if (awaddr_hold == A_SOFT_RESET && wdata_hold[0] && wstrb_hold[0])
                    ctrl_written_mask_o <= 11'h000;
            end
            if (S_AXI_BVALID && S_AXI_BREADY)
                S_AXI_BVALID <= 1'b0;

            if (S_AXI_ARVALID && S_AXI_ARREADY) begin
                S_AXI_RDATA  <= read_mux(S_AXI_ARADDR);
                case (S_AXI_ARADDR)
                    A_ID, A_PROTOCOL, A_CAPS0, A_CAPS1, A_IMAGE_TAG,
                    A_IMAGE_PROFILE, A_IMAGE_BUILD, A_IDENTITY_FLAGS,
                    A_STATUS, A_ERROR,
                    A_RUN_LO, A_RUN_HI, A_CMD_LO, A_CMD_HI, A_CMD_LEN, A_CMD_CRC,
                    A_DOORBELL,
                    A_RESP_LEN, A_RESP_CRC, A_RESP_COUNT, A_FIRST_FAIL, A_DUT_CYCLE,
                    A_DNA_LO, A_DNA_MID, A_DNA_HI:
                        S_AXI_RRESP <= 2'b00;
                    A_CTRL_COMMON_WAIT, A_CTRL_INSTR_WAIT, A_CTRL_DATA_WAIT,
                    A_CTRL_INSTR_LAT, A_CTRL_IRQ_ENABLE, A_CTRL_IRQ_MASK,
                    A_CTRL_MISC, A_CTRL_EVENT_MODE, A_CTRL_EVENT_COUNT,
                    A_CTRL_EVENT_CYCLE, A_CTRL_EVENT_LENGTH, A_CTRL_STATUS,
                    A_IRQ_OBS, A_DEBUG_OBS, A_INSTR_ERR_OBS, A_DATA_ERR_OBS,
                    A_FETCH_OFF_OBS, A_INSTR_WAIT_OBS, A_DATA_WAIT_OBS,
                    A_INSTR_LAT_OBS, A_CTRL_COMMIT, A_CTRL_ERROR,
                    A_CTRL_ECHO_CRC, A_CTRL_VERSION:
                        S_AXI_RRESP <= 2'b00;
                    // Returning DECERR here leaves the XDMA BAR read
                    // outstanding on this design (ERRC_DEC_EN is disabled
                    // in the generated XDMA core).  A CSR aperture must
                    // complete every host transaction; reserved addresses
                    // therefore read as zero with an OKAY response.
                    default: S_AXI_RRESP <= 2'b00;
                endcase
                S_AXI_RVALID <= 1'b1;
            end
            if (S_AXI_RVALID && S_AXI_RREADY)
                S_AXI_RVALID <= 1'b0;
        end
    end
endmodule
