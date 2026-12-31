// Ibex PCOV FPGA MVP.
//
// This module deliberately keeps the existing P1 module-reference boundary so
// the XDMA/SmartConnect/AXI-BRAM topology can be reused.  The command BRAM is
// a host staging window; on a doorbell the image is copied into a local
// bounded shared instruction/data RAM.  Ibex then runs with boot_addr=0, which
// matches the direct Agent harness in pcov_project.  The response BRAM gets a
// compact execution header followed by the 0x800c0 semantic-observation
// window and a generated-core PCOV covered bitmap.  The bitmap is a separate
// tail so the existing observation ABI remains at the front of the response.
module avp_ibex_pcov_mvp #(
    parameter integer CMD_BYTES       = 8192,
    parameter integer MEM_WORDS       = 16384,
    parameter integer TIMEOUT_CYCLES  = 1000000,
    parameter integer PCOV_POINTS     = 1168,
    parameter logic [31:0] IMAGE_BUILD = 32'h2026_0919
) (
    input wire clk, input wire rst_n,
    input wire [11:0] s_axi_awaddr, input wire s_axi_awvalid, output wire s_axi_awready,
    input wire [31:0] s_axi_wdata, input wire [3:0] s_axi_wstrb, input wire s_axi_wvalid, output wire s_axi_wready,
    output wire [1:0] s_axi_bresp, output wire s_axi_bvalid, input wire s_axi_bready,
    input wire [11:0] s_axi_araddr, input wire s_axi_arvalid, output wire s_axi_arready,
    output wire [31:0] s_axi_rdata, output wire [1:0] s_axi_rresp, output wire s_axi_rvalid, input wire s_axi_rready,
    output wire cmd_bram_en_o, output wire [31:0] cmd_bram_addr_o, output wire [31:0] cmd_bram_we_o,
    output wire [255:0] cmd_bram_din_o, input wire [255:0] cmd_bram_dout_i,
    output wire cmd_bram_clk_o, output wire cmd_bram_rst_o,
    output wire resp_bram_en_o, output wire [31:0] resp_bram_addr_o, output wire [31:0] resp_bram_we_o,
    output wire [255:0] resp_bram_din_o,
    output wire resp_bram_clk_o, output wire resp_bram_rst_o,
    output wire busy_o, output wire done_o, output wire error_valid_o, output wire [31:0] error_code_o,
    output wire [31:0] header_error_code_o, output wire [31:0] expected_payload_crc_o,
    output wire [63:0] csr_run_seq_o, output wire [31:0] csr_cmd_addr_o, output wire batch_soft_reset_o,
    output wire [31:0] last_record_index_o, output wire [31:0] batch_txn_count_o,
    output wire [31:0] response_record_count_o, output wire [31:0] response_bytes_o
);
    localparam integer LINE_BYTES = 32;
    localparam integer LINE_WORDS = 8;
    localparam integer OBS_WORD   = 32'h0008_00c0 >> 2;
    localparam [31:0] TERMINATOR  = 32'h0000_0033;
    localparam [31:0] ERR_LENGTH  = 32'h0000_0101;
    localparam [31:0] ERR_BUSY    = 32'h0000_0102;
    localparam [31:0] ERR_TIMEOUT = 32'h0000_0103;
    localparam [31:0] ERR_BUS     = 32'h0000_0104;
    localparam [31:0] ERR_CTRL    = 32'h0000_0105;

    // State 0 is idle; reset/copy are kept separate so the core cannot see a
    // partially copied image.  Dump writes three legacy lines plus five
    // 32-byte bitmap lines before done.
    localparam [3:0] ST_IDLE  = 4'd0;
    localparam [3:0] ST_CLEAR = 4'd1;
    localparam [3:0] ST_ISSUE = 4'd2;
    localparam [3:0] ST_COPY  = 4'd3;
    localparam [3:0] ST_RUN   = 4'd4;
    localparam [3:0] ST_DUMP  = 4'd5;
    localparam [3:0] ST_DONE  = 4'd6;
    localparam [3:0] ST_ERROR = 4'd7;
    localparam [3:0] ST_STOP  = 4'd8;

    reg [3:0] state;
    reg [31:0] clear_index;
    reg [8:0] copy_line;
    reg [8:0] copy_lines;
    reg [31:0] copy_base;
    reg [31:0] copy_len;
    reg [2:0] dump_line;
    reg [31:0] cycle_count;
    reg [31:0] error_code;
    reg error_valid;
    reg sim_finish_pending;
    reg [1:0] terminator_count;
    reg [31:0] terminator_prev_pc;
    reg [10:0] covsum_latched;
    reg [PCOV_POINTS-1:0] pcov_bitmap_latched;
    reg [31:0] resp_header_status;

    // A bounded local BRAM covers the direct test image.  The original
    // harness has a 1 MiB byte-addressed space; this MVP uses 64 KiB of
    // true-dual-port BRAM, an independent 0x80000..0x800bf scratch window,
    // and the 0x800c0..0x800ff observation window below.
    reg [31:0] scratch_ram [0:47];
    reg [31:0] obs_ram [0:15];
    reg [2:0] copy_word;
    reg instr_req_d, data_req_d, instr_err_d, data_err_d;
    reg data_obs_d, data_scratch_d;
    reg [3:0] data_obs_addr_d;
    reg [31:0] instr_addr_d, instr_addr_q;
    // Declare the core bus wires before the BRAM address expressions.  Vivado
    // accepts declarations-after-use, but xsim's SystemVerilog front end
    // rejects that ordering and drops the module from simulation.
    wire [31:0] instr_word_index;
    wire [31:0] data_word_index;
    wire instr_req, instr_gnt, instr_rvalid;
    wire [31:0] instr_addr_raw, instr_addr, instr_rdata;
    wire instr_err;
    wire data_req, data_gnt, data_rvalid, data_we_raw, data_we;
    wire [3:0] data_be_raw, data_be;
    wire [31:0] data_addr_raw, data_addr, data_wdata_raw, data_wdata, data_rdata;
    wire data_err;
    wire instr_wait_allow, data_wait_allow, instr_grant_fire, data_grant_fire;
    wire instr_err_request, data_err_request;
    wire event_trigger_ready, event_window_active, external_event_window_active;
    wire [31:0] event_base_cycle;
    // The direct ModelSim harness assigns dut_cycle_counter=1 before its
    // first RUN iteration.  cycle_count is the completed-cycle counter, so
    // combinational requests in the current interval observe count+1.
    wire [31:0] cycle_now = cycle_count + 32'd1;
    // Keep inactive Ibex bus fields deterministic.  They are not consumed by
    // the memory enables outside ST_RUN, but X values here can contaminate
    // PCOV metadata during a cycle with no outstanding request.
    assign instr_addr = instr_req ? instr_addr_raw : 32'd0;
    assign data_addr = data_req ? data_addr_raw : 32'd0;
    assign data_wdata = data_req ? data_wdata_raw : 32'd0;
    assign data_be = data_req ? data_be_raw : 4'd0;
    assign data_we = data_req ? data_we_raw : 1'b0;
    // Check the complete byte address before narrowing a BRAM index. Invalid
    // high addresses must neither alias nor modify low program memory.
    assign instr_word_index = instr_addr[31:2];
    assign data_word_index = data_addr[31:2];
    wire data_in_program = data_word_index < MEM_WORDS;
    wire data_in_scratch = (data_addr >= 32'h0008_0000) && (data_addr < 32'h0008_00c0);
    wire data_in_observation = (data_addr >= 32'h0008_00c0) && (data_addr < 32'h0008_0100);
    wire [13:0] mem_a_addr = (state == ST_CLEAR) ? clear_index[13:0] :
                             (state == ST_COPY) ? ((copy_line * LINE_WORDS) + copy_word) :
                             instr_word_index[13:0];
    wire mem_a_en = (state == ST_CLEAR) || (state == ST_COPY) ||
                    ((state == ST_RUN) && instr_req && (instr_word_index < MEM_WORDS));
    wire [3:0] mem_a_we = ((state == ST_CLEAR) || (state == ST_COPY)) ? 4'hf : 4'h0;
    wire [31:0] mem_a_din = (state == ST_COPY) ?
                             cmd_bram_dout_i[copy_word*32 +: 32] : 32'd0;
    wire [13:0] mem_b_addr = data_word_index[13:0];
    wire mem_b_en = (state == ST_RUN) && data_req && data_in_program;
    wire sim_finish_write = data_req && data_gnt && data_we &&
        (data_addr == 32'h0002_0008) && data_be[0] && data_wdata[0];
    wire [3:0] mem_b_we = (mem_b_en && data_grant_fire && data_we) ? data_be : 4'h0;
    wire [31:0] mem_b_din = data_wdata;
    wire [31:0] mem_a_dout, mem_b_dout;
    // The generated ibex_top keeps the retirement-valid and ID-stage PC as
    // internal nets.  Use the same pair as the ModelSim harness for mode-3
    // event triggering instead of treating an instruction response as a
    // retirement event.
    wire core_retire_valid = dut.u_ibex_core._wb_stage_i_perf_instr_ret_wb_o;
    wire [31:0] core_retire_pc = dut.u_ibex_core._if_stage_i_pc_id_o;
    // Declared here because the event-window error injectors are driven
    // before the sampled-control register block below.
    reg [31:0] active_misc_enable;
    assign instr_err_request = instr_grant_fire && event_window_active && active_misc_enable[0];
    assign data_err_request = data_grant_fire && event_window_active && active_misc_enable[1];

    xpm_memory_tdpram #(.MEMORY_SIZE(524288), .MEMORY_PRIMITIVE("block"),
        .CLOCKING_MODE("common_clock"), .ECC_MODE("no_ecc"),
        .MEMORY_INIT_FILE("none"), .USE_MEM_INIT(0),
        .WRITE_DATA_WIDTH_A(32), .READ_DATA_WIDTH_A(32), .BYTE_WRITE_WIDTH_A(8),
        .ADDR_WIDTH_A(14), .READ_LATENCY_A(1), .WRITE_MODE_A("no_change"),
        .WRITE_DATA_WIDTH_B(32), .READ_DATA_WIDTH_B(32), .BYTE_WRITE_WIDTH_B(8),
        .ADDR_WIDTH_B(14), .READ_LATENCY_B(1), .WRITE_MODE_B("no_change"))
    shared_mem_i (
        .sleep(1'b0), .clka(clk), .rsta(!rst_n), .ena(mem_a_en), .regcea(1'b1),
        .wea(mem_a_we), .addra(mem_a_addr), .dina(mem_a_din),
        .injectsbiterra(1'b0), .injectdbiterra(1'b0), .douta(mem_a_dout),
        .sbiterra(), .dbiterra(), .clkb(clk), .rstb(!rst_n), .enb(mem_b_en),
        .regceb(1'b1), .web(mem_b_we), .addrb(mem_b_addr), .dinb(mem_b_din),
        .injectsbiterrb(1'b0), .injectdbiterrb(1'b0), .doutb(mem_b_dout),
        .sbiterrb(), .dbiterrb());

    wire [63:0] csr_run_seq;
    wire [63:0] csr_cmd_addr;
    wire [31:0] csr_cmd_len;
    wire [31:0] csr_cmd_crc;
    wire [31:0] csr_ctrl_common_wait;
    wire [31:0] csr_ctrl_instr_wait;
    wire [31:0] csr_ctrl_data_wait;
    wire [31:0] csr_ctrl_instr_latency;
    wire [31:0] csr_ctrl_irq_enable;
    wire [31:0] csr_ctrl_irq_fast_mask;
    wire [31:0] csr_ctrl_misc_enable;
    wire [31:0] csr_ctrl_event_mode;
    wire [31:0] csr_ctrl_event_count;
    wire [31:0] csr_ctrl_event_cycle;
    wire [31:0] csr_ctrl_event_length;
    wire [31:0] csr_ctrl_echo_crc;
    wire [31:0] csr_ctrl_version;
    wire [10:0] csr_ctrl_written_mask;
    wire csr_ctrl_commit;
    wire csr_doorbell;
    wire csr_soft_reset;
    wire [95:0] device_dna;
    wire device_dna_valid;
    wire device_dna_simulated;
    wire [10:0] pcov_covsum;
    wire [PCOV_POINTS-1:0] pcov_covered_live;
    wire pcov_meta_reset_done;

    // Controls are sampled exactly once per doorbell.  This keeps an image's
    // execution semantics stable even if the host rewrites the staging CSRs
    // while the core is running.
    reg [31:0] active_common_wait, active_instr_wait, active_data_wait;
    // The CSR ABI keeps the controls at 32 bits, but the accepted wait range
    // is 0..64.  Register the selected narrow values once at doorbell time so
    // the per-cycle grant path does not carry a 32-bit reduction/mux from the
    // staging registers into the Ibex LSU/BRAM enable path.
    reg [6:0] active_instr_wait_effective, active_data_wait_effective;
    reg [31:0] active_instr_latency, active_irq_enable, active_irq_fast_mask;
    reg [31:0] active_event_mode, active_event_count;
    reg [31:0] active_event_cycle, active_event_length;
    reg event_trigger_seen;
    reg [31:0] event_trigger_cycle, event_trigger_progress;
    reg [31:0] irq_observed, debug_observed, instr_err_observed;
    reg [31:0] data_err_observed, fetch_off_observed;
    reg [31:0] instr_wait_observed, data_wait_observed, instr_latency_observed;
    reg [31:0] ctrl_error_code;
    reg control_commit_valid;
    reg control_commit_seen;
    reg [31:0] control_commit_crc;

    // Wait values are restricted to 0..64 by the CSR gate.  Keep the
    // selected value narrow and schedule grants with a small phase counter;
    // a variable-width '%' operator synthesizes into a very deep divider and
    // can either collapse to a non-zero flag or fail timing catastrophically.
    wire [6:0] effective_instr_wait = active_instr_wait_effective;
    wire [6:0] effective_data_wait = active_data_wait_effective;
    reg [6:0] instr_wait_phase;
    reg [6:0] data_wait_phase;
    assign event_trigger_ready = (active_event_mode == 0) || event_trigger_seen;
    assign event_base_cycle = (active_event_mode == 0) ? active_event_cycle :
                              (event_trigger_cycle + active_event_cycle);
    assign event_window_active = event_trigger_ready && (active_event_length != 0) &&
                                 (cycle_now >= event_base_cycle) &&
                                 (cycle_now < event_base_cycle + active_event_length);
    assign external_event_window_active = event_trigger_ready && (active_event_length != 0) &&
                                 (cycle_now >= event_base_cycle + 32'd20) &&
                                 (cycle_now < event_base_cycle + 32'd20 + active_event_length);

    // This is the reflected CRC-32 used by the host ABI (zlib.crc32).  The
    // words are ordered by canonical control field name and each word is
    // consumed little-endian, so a staged register change cannot be hidden by
    // a different packing order.
    function automatic [31:0] control_crc32;
        input [31:0] common_wait;
        input [31:0] instr_wait;
        input [31:0] data_wait;
        input [31:0] instr_latency;
        input [31:0] irq_enable;
        input [31:0] irq_mask;
        input [31:0] misc_enable;
        input [31:0] event_mode;
        input [31:0] event_count;
        input [31:0] event_cycle;
        input [31:0] event_length;
        // This vector must match sorted(CONTROL_SCHEMA) in the host ABI.
        // There are 18 fields; omitting data_wait_cycles makes every valid
        // host commit fail its echo CRC.
        reg [31:0] words [0:17];
        reg [31:0] crc;
        reg [7:0] byte_value;
        integer word_index;
        integer byte_index;
        integer bit_index;
        begin
            words[0]  = {31'd0, misc_enable[1]}; // data_err_enable
            words[1]  = data_wait;
            words[2]  = {31'd0, misc_enable[2]}; // debug_req_enable
            words[3]  = event_cycle;
            words[4]  = event_length;
            words[5]  = event_count;
            words[6]  = event_mode;
            words[7]  = {31'd0, misc_enable[3]}; // fetch_disable_enable
            words[8]  = {31'd0, misc_enable[0]}; // instr_err_enable
            words[9]  = instr_latency;
            words[10] = instr_wait;
            words[11] = {31'd0, irq_enable[2]}; // irq_external_enable
            words[12] = {31'd0, irq_enable[3]}; // irq_fast_enable
            words[13] = irq_mask;
            words[14] = {31'd0, irq_enable[4]}; // irq_nm_enable
            words[15] = {31'd0, irq_enable[0]}; // irq_software_enable
            words[16] = {31'd0, irq_enable[1]}; // irq_timer_enable
            words[17] = common_wait;
            crc = 32'hffff_ffff;
            for (word_index = 0; word_index < 18; word_index = word_index + 1) begin
                for (byte_index = 0; byte_index < 4; byte_index = byte_index + 1) begin
                    byte_value = words[word_index] >> (byte_index * 8);
                    for (bit_index = 0; bit_index < 8; bit_index = bit_index + 1) begin
                        if (crc[0] ^ byte_value[bit_index])
                            crc = (crc >> 1) ^ 32'hedb8_8320;
                        else
                            crc = crc >> 1;
                    end
                end
            end
            control_crc32 = ~crc;
        end
    endfunction

    wire [31:0] staged_control_crc = control_crc32(
        csr_ctrl_common_wait, csr_ctrl_instr_wait, csr_ctrl_data_wait,
        csr_ctrl_instr_latency, csr_ctrl_irq_enable, csr_ctrl_irq_fast_mask,
        csr_ctrl_misc_enable, csr_ctrl_event_mode, csr_ctrl_event_count,
        csr_ctrl_event_cycle, csr_ctrl_event_length);
    wire controls_nonzero =
        (csr_ctrl_common_wait != 0) || (csr_ctrl_instr_wait != 0) ||
        (csr_ctrl_data_wait != 0) || (csr_ctrl_instr_latency != 0) ||
        (csr_ctrl_irq_enable != 0) || (csr_ctrl_irq_fast_mask != 1) ||
        (csr_ctrl_misc_enable != 0) || (csr_ctrl_event_mode != 0) ||
        (csr_ctrl_event_count != 0) || (csr_ctrl_event_cycle != 120) ||
        (csr_ctrl_event_length != 12);

    // Keep the core alive for one extra cycle after detecting completion so
    // the final fetch/retire can update the PCOV counters before sampling.
    wire core_rst_n = rst_n && ((state == ST_RUN) || (state == ST_STOP));
    wire [31:0] status_word = {
        24'h0,
        (state == ST_ERROR),
        (state == ST_DUMP),
        (state == ST_DONE),
        (state == ST_RUN || state == ST_STOP),
        (state == ST_COPY || state == ST_ISSUE || state == ST_CLEAR),
        pcov_meta_reset_done,
        (state != ST_IDLE),
        1'b1
    };
    wire [31:0] ctrl_status_word = {
        24'h0,
        (active_misc_enable[3] && event_window_active), // fetch disabled
        (active_misc_enable[2] && event_window_active), // debug request
        ((active_irq_enable[4:0] != 0) && event_window_active),
        event_window_active,
        event_trigger_seen,
        (active_event_mode <= 3),
        (active_instr_latency <= 64),
        (active_data_wait != 0 || active_instr_wait != 0 || active_common_wait != 0)
    };

    avp_device_identity device_identity_i (
        .clk(clk), .rst_n(rst_n), .dna_o(device_dna),
        .valid_o(device_dna_valid), .simulated_o(device_dna_simulated)
    );

    avp_csr #(.IMAGE_BUILD(IMAGE_BUILD)) csr_i (
        .S_AXI_ACLK(clk), .S_AXI_ARESETN(rst_n),
        .S_AXI_AWADDR(s_axi_awaddr), .S_AXI_AWVALID(s_axi_awvalid), .S_AXI_AWREADY(s_axi_awready),
        .S_AXI_WDATA(s_axi_wdata), .S_AXI_WSTRB(s_axi_wstrb), .S_AXI_WVALID(s_axi_wvalid), .S_AXI_WREADY(s_axi_wready),
        .S_AXI_BRESP(s_axi_bresp), .S_AXI_BVALID(s_axi_bvalid), .S_AXI_BREADY(s_axi_bready),
        .S_AXI_ARADDR(s_axi_araddr), .S_AXI_ARVALID(s_axi_arvalid), .S_AXI_ARREADY(s_axi_arready),
        .S_AXI_RDATA(s_axi_rdata), .S_AXI_RRESP(s_axi_rresp), .S_AXI_RVALID(s_axi_rvalid), .S_AXI_RREADY(s_axi_rready),
        .status_i(status_word), .error_code_i(error_code),
        .resp_len_i(32'd256), .resp_crc_i(32'd0),
        .resp_count_i({21'd0, covsum_latched}),
        .first_fail_valid_i(1'b0), .first_fail_index_i(31'd0),
        .dut_cycle_i(cycle_count), .dna_i(device_dna),
        .dna_valid_i(device_dna_valid), .dna_simulated_i(device_dna_simulated),
        .ctrl_status_i(ctrl_status_word),
        .ctrl_error_i(ctrl_error_code),
        .irq_observed_i(irq_observed), .debug_observed_i(debug_observed),
        .instr_err_observed_i(instr_err_observed), .data_err_observed_i(data_err_observed),
        .fetch_off_observed_i(fetch_off_observed),
        .instr_wait_observed_i(instr_wait_observed), .data_wait_observed_i(data_wait_observed),
        .instr_latency_observed_i(instr_latency_observed),
        .run_seq_o(csr_run_seq), .cmd_addr_o(csr_cmd_addr), .cmd_len_o(csr_cmd_len),
        .cmd_crc_o(csr_cmd_crc), .doorbell_pulse_o(csr_doorbell),
        .soft_reset_pulse_o(csr_soft_reset),
        .ctrl_common_wait_o(csr_ctrl_common_wait), .ctrl_instr_wait_o(csr_ctrl_instr_wait),
        .ctrl_data_wait_o(csr_ctrl_data_wait), .ctrl_instr_latency_o(csr_ctrl_instr_latency),
        .ctrl_irq_enable_o(csr_ctrl_irq_enable), .ctrl_irq_fast_mask_o(csr_ctrl_irq_fast_mask),
        .ctrl_misc_enable_o(csr_ctrl_misc_enable), .ctrl_event_mode_o(csr_ctrl_event_mode),
        .ctrl_event_count_o(csr_ctrl_event_count), .ctrl_event_cycle_o(csr_ctrl_event_cycle),
        .ctrl_event_length_o(csr_ctrl_event_length), .ctrl_echo_crc_o(csr_ctrl_echo_crc),
        .ctrl_version_o(csr_ctrl_version), .ctrl_written_mask_o(csr_ctrl_written_mask),
        .ctrl_commit_pulse_o(csr_ctrl_commit)
    );

    assign cmd_bram_clk_o = clk;
    assign cmd_bram_rst_o = !rst_n;
    assign cmd_bram_din_o = 256'h0;
    assign cmd_bram_we_o = 32'h0;
    assign cmd_bram_en_o = (state == ST_ISSUE);
    assign cmd_bram_addr_o = copy_base + (copy_line * LINE_BYTES);

    assign resp_bram_clk_o = clk;
    assign resp_bram_rst_o = !rst_n;
    assign resp_bram_en_o = (state == ST_DUMP);
    assign resp_bram_we_o = resp_bram_en_o ? 32'hffff_ffff : 32'h0;
    assign resp_bram_addr_o = {29'd0, dump_line, 5'd0};

    // Line 0 is an execution header; lines 1 and 2 mirror the 16-word
    // semantic observation window used by evaluate_execution.py.
    wire [255:0] dump_line0 = {
        32'h0000_0000, 32'h0000_0000,
        error_code, cycle_count, {21'd0, covsum_latched},
        resp_header_status, 32'h5542_584D, 32'h0000_0002
    };
    wire [255:0] dump_line1 = {
        obs_ram[7], obs_ram[6], obs_ram[5], obs_ram[4],
        obs_ram[3], obs_ram[2], obs_ram[1], obs_ram[0]
    };
    wire [255:0] dump_line2 = {
        obs_ram[15], obs_ram[14], obs_ram[13], obs_ram[12],
        obs_ram[11], obs_ram[10], obs_ram[9], obs_ram[8]
    };
    reg [255:0] dump_bitmap_line;
    integer bitmap_bit;
    always @* begin
        dump_bitmap_line = 256'd0;
        if (dump_line >= 3 && dump_line <= 7) begin
            for (bitmap_bit = 0; bitmap_bit < 256; bitmap_bit = bitmap_bit + 1)
                if (((dump_line - 3) * 256 + bitmap_bit) < PCOV_POINTS)
                    dump_bitmap_line[bitmap_bit] =
                        pcov_bitmap_latched[(dump_line - 3) * 256 + bitmap_bit];
        end
    end
    assign resp_bram_din_o = (dump_line == 3'd0) ? dump_line0 :
                             (dump_line == 3'd1) ? dump_line1 :
                             (dump_line == 3'd2) ? dump_line2 : dump_bitmap_line;

    // Ibex bus signals.  Instruction and data responses are one cycle after a
    // request, matching the pcov_project direct harness.
    reg instr_rvalid_q, data_rvalid_q;
    reg [31:0] instr_rdata_q, data_rdata_q;
    reg data_err_q, instr_err_q;
    // The host/ModelSim ABI accepts 0..64 cycles, while the ModelSim direct
    // harness intentionally saturates instruction latency at 16 cycles.  Use
    // the same bounded depth in hardware; the raw CSR value remains readable,
    // but the sampled execution value is clamped at doorbell time.
    localparam integer INSTR_LATENCY_DEPTH = 16;
    localparam integer INSTR_LATENCY_INPUT_MAX = 64;
    reg [INSTR_LATENCY_DEPTH-1:0] instr_latency_valid_q;
    reg [31:0] instr_latency_data_q [0:INSTR_LATENCY_DEPTH-1];
    reg [31:0] instr_latency_addr_q [0:INSTR_LATENCY_DEPTH-1];
    reg instr_latency_err_q [0:INSTR_LATENCY_DEPTH-1];
    integer latency_index;
    // Completion sampling in ST_STOP keeps the core clocked for one cycle but
    // prevents it from launching a new request without a matching BRAM phase.
    // Wait controls use the same absolute-cycle modulo contract as ModelSim;
    // a request remains asserted until the selected grant cycle.
    // phase is cycle_now modulo (wait + 1), represented as 0..wait.  The
    // first run cycle starts at phase 0, so wait=2 grants on cycles 3, 6,
    // 9, ... exactly as the ModelSim absolute-cycle contract requires.
    assign instr_wait_allow = (effective_instr_wait == 0) ||
                              (instr_wait_phase == effective_instr_wait);
    assign data_wait_allow = (effective_data_wait == 0) ||
                             (data_wait_phase == effective_data_wait);
    assign instr_grant_fire = (state == ST_RUN) && instr_req && instr_wait_allow;
    assign data_grant_fire = (state == ST_RUN) && data_req && data_wait_allow;
    assign instr_gnt = instr_grant_fire;
    assign data_gnt = data_grant_fire;
    assign instr_rvalid = instr_rvalid_q;
    // XPM READ_LATENCY=1 makes mem_a_dout valid in the cycle after a granted
    // request.  Latency zero consumes that direct BRAM output; every non-zero
    // latency uses the registered payload so the response cannot be changed
    // by the following fetch address.
    assign instr_rdata = (active_instr_latency == 0) ? mem_a_dout : instr_rdata_q;
    assign instr_err = instr_err_q;
    assign data_rvalid = data_rvalid_q;
    // Scratch and observation reads share the registered one-cycle response;
    // low program-memory data reads use the one-cycle XPM output.
    assign data_rdata = (data_obs_d || data_scratch_d) ? data_rdata_q : mem_b_dout;
    assign data_err = data_err_q;

    // Match the pcov_project ibex_simple_system_pcov configuration.  The
    // generated top-level defaults are SingleCycle/Full, which add a long
    // single-cycle DSP path and enable the bit-manipulation datapath.  The
    // ModelSim contract uses the timing-friendlier Fast/None configuration;
    // keeping that configuration here preserves the ISA behavior expected by
    // the existing testcase queue while making the U200 MVP implementable.
    ibex_top #(
        .RV32M(ibex_pkg::RV32MFast),
        .RV32B(ibex_pkg::RV32BNone)
    ) dut (
        .clk_i(clk), .rst_ni(core_rst_n), .test_en_i(1'b1),
        .ram_cfg_i(prim_ram_1p_pkg::RAM_1P_CFG_DEFAULT),
        .hart_id_i(32'd0), .boot_addr_i(32'd0),
        .instr_req_o(instr_req), .instr_gnt_i(instr_gnt), .instr_rvalid_i(instr_rvalid),
        .instr_addr_o(instr_addr_raw), .instr_rdata_i(instr_rdata), .instr_rdata_intg_i(7'd0),
        .instr_err_i(instr_err), .data_req_o(data_req), .data_gnt_i(data_gnt),
        .data_rvalid_i(data_rvalid), .data_we_o(data_we_raw), .data_be_o(data_be_raw),
        .data_addr_o(data_addr_raw), .data_wdata_o(data_wdata_raw), .data_rdata_i(data_rdata),
        .data_rdata_intg_i(7'd0), .data_err_i(data_err),
        .irq_software_i(event_window_active && active_irq_enable[0]),
        .irq_timer_i(event_window_active && active_irq_enable[1]),
        .irq_external_i(external_event_window_active && active_irq_enable[2]),
        .irq_fast_i((event_window_active && active_irq_enable[3]) ? active_irq_fast_mask[14:0] : 15'd0),
        .irq_nm_i(event_window_active && active_irq_enable[4]), .scramble_key_valid_i(1'b0),
        .scramble_key_i('0), .scramble_nonce_i('0), .scramble_req_o(),
        .debug_req_i(event_window_active && active_misc_enable[2]), .crash_dump_o(), .double_fault_seen_o(),
        .fetch_enable_i((event_window_active && active_misc_enable[3]) ? ibex_pkg::IbexMuBiOff : ibex_pkg::IbexMuBiOn), .alert_minor_o(),
        .alert_major_internal_o(), .alert_major_bus_o(), .core_sleep_o(),
        .pcov_meta_reset_i(!core_rst_n), .pcov_meta_reset_done_o(pcov_meta_reset_done),
        .pcov_control_path_covsum_o(pcov_covsum), .pcov_covered_o(pcov_covered_live),
        .scan_rst_ni(1'b1)
    );

    assign busy_o = (state != ST_IDLE) && (state != ST_DONE) && (state != ST_ERROR);
    assign done_o = (state == ST_DONE);
    assign error_valid_o = error_valid;
    assign error_code_o = error_code;
    assign header_error_code_o = 32'd0;
    assign expected_payload_crc_o = csr_cmd_crc;
    assign csr_run_seq_o = csr_run_seq;
    assign csr_cmd_addr_o = csr_cmd_addr[31:0];
    assign batch_soft_reset_o = csr_soft_reset;
    assign last_record_index_o = 32'd0;
    assign batch_txn_count_o = 32'd1;
    assign response_record_count_o = {21'd0, covsum_latched};
    assign response_bytes_o = 32'd256;

    integer k;
        always @(posedge clk) begin
        if (!rst_n) begin
            state <= ST_IDLE;
            clear_index <= 0;
            copy_line <= 0;
            copy_lines <= 0;
            copy_word <= 0;
            copy_base <= 0;
            copy_len <= 0;
            dump_line <= 0;
            cycle_count <= 0;
            error_code <= 0;
            ctrl_error_code <= 0;
            control_commit_valid <= 1'b0;
            control_commit_seen <= 1'b0;
            control_commit_crc <= 32'd0;
            error_valid <= 0;
            sim_finish_pending <= 1'b0;
            terminator_count <= 0;
            terminator_prev_pc <= 0;
            covsum_latched <= 0;
            pcov_bitmap_latched <= '0;
            resp_header_status <= 0;
            instr_rvalid_q <= 0;
            data_rvalid_q <= 0;
            instr_req_d <= 0;
            data_req_d <= 0;
            instr_err_d <= 0;
            data_err_d <= 0;
            data_obs_d <= 1'b0;
            data_scratch_d <= 1'b0;
            data_obs_addr_d <= 4'd0;
            instr_addr_d <= 0;
            instr_addr_q <= 0;
            for (k = 0; k < 16; k = k + 1) obs_ram[k] <= 0;
            for (k = 0; k < 48; k = k + 1) scratch_ram[k] <= 0;
            instr_rdata_q <= 0;
            data_rdata_q <= 0;
            instr_err_q <= 0;
            data_err_q <= 0;
            active_common_wait <= 0;
            active_instr_wait <= 0;
            active_data_wait <= 0;
            active_instr_wait_effective <= 0;
            active_data_wait_effective <= 0;
            active_instr_latency <= 0;
            active_irq_enable <= 0;
            active_irq_fast_mask <= 0;
            active_misc_enable <= 0;
            active_event_mode <= 0;
            active_event_count <= 0;
            active_event_cycle <= 0;
            active_event_length <= 0;
            event_trigger_seen <= 1'b0;
            event_trigger_cycle <= 0;
            event_trigger_progress <= 0;
            irq_observed <= 0;
            debug_observed <= 0;
            instr_err_observed <= 0;
            data_err_observed <= 0;
            fetch_off_observed <= 0;
            instr_wait_observed <= 0;
            data_wait_observed <= 0;
            instr_latency_observed <= 0;
            instr_latency_valid_q <= 0;
            instr_wait_phase <= 0;
            data_wait_phase <= 0;
            for (latency_index = 0; latency_index < INSTR_LATENCY_DEPTH; latency_index = latency_index + 1) begin
                instr_latency_data_q[latency_index] <= 0;
                instr_latency_addr_q[latency_index] <= 0;
                instr_latency_err_q[latency_index] <= 1'b0;
            end
        end else if (csr_soft_reset) begin
            state <= ST_IDLE;
            cycle_count <= 0;
            error_code <= 0;
            ctrl_error_code <= 0;
            control_commit_valid <= 1'b0;
            control_commit_seen <= 1'b0;
            control_commit_crc <= 32'd0;
            error_valid <= 0;
            sim_finish_pending <= 1'b0;
            terminator_count <= 0;
            terminator_prev_pc <= 0;
            covsum_latched <= 0;
            pcov_bitmap_latched <= '0;
            resp_header_status <= 0;
            dump_line <= 0;
            instr_rvalid_q <= 0;
            data_rvalid_q <= 0;
            instr_req_d <= 0;
            data_req_d <= 0;
            instr_err_d <= 0;
            data_err_d <= 0;
            data_obs_d <= 1'b0;
            data_scratch_d <= 1'b0;
            data_obs_addr_d <= 4'd0;
            instr_addr_d <= 0;
            instr_addr_q <= 0;
            for (k = 0; k < 16; k = k + 1) obs_ram[k] <= 0;
            for (k = 0; k < 48; k = k + 1) scratch_ram[k] <= 0;
            active_common_wait <= 0;
            active_instr_wait <= 0;
            active_data_wait <= 0;
            active_instr_wait_effective <= 0;
            active_data_wait_effective <= 0;
            active_instr_latency <= 0;
            active_irq_enable <= 0;
            active_irq_fast_mask <= 0;
            active_misc_enable <= 0;
            active_event_mode <= 0;
            active_event_count <= 0;
            active_event_cycle <= 0;
            active_event_length <= 0;
            event_trigger_seen <= 1'b0;
            event_trigger_cycle <= 0;
            event_trigger_progress <= 0;
            irq_observed <= 0;
            debug_observed <= 0;
            instr_err_observed <= 0;
            data_err_observed <= 0;
            fetch_off_observed <= 0;
            instr_wait_observed <= 0;
            data_wait_observed <= 0;
            instr_latency_observed <= 0;
            instr_latency_valid_q <= 0;
            instr_wait_phase <= 0;
            data_wait_phase <= 0;
            for (latency_index = 0; latency_index < INSTR_LATENCY_DEPTH; latency_index = latency_index + 1) begin
                instr_latency_data_q[latency_index] <= 0;
                instr_latency_addr_q[latency_index] <= 0;
                instr_latency_err_q[latency_index] <= 1'b0;
            end
        end else begin
            instr_rvalid_q <= 1'b0;
            data_rvalid_q <= 1'b0;
            instr_err_q <= 1'b0;
            data_err_q <= 1'b0;
            if (csr_ctrl_commit) begin
                control_commit_seen <= 1'b1;
                if (csr_ctrl_written_mask != 11'h7ff ||
                    csr_ctrl_version != 1 || csr_ctrl_echo_crc != staged_control_crc) begin
                    ctrl_error_code <= ERR_CTRL;
                    control_commit_valid <= 1'b0;
                end else begin
                    ctrl_error_code <= 0;
                    control_commit_valid <= 1'b1;
                    control_commit_crc <= staged_control_crc;
                end
            end
            if (state != ST_RUN) begin
                instr_req_d <= 1'b0; data_req_d <= 1'b0;
                instr_err_d <= 1'b0; data_err_d <= 1'b0;
                data_obs_d <= 1'b0;
                data_scratch_d <= 1'b0;
                instr_addr_d <= 0;
                sim_finish_pending <= 1'b0;
                instr_wait_phase <= 0;
                data_wait_phase <= 0;
                instr_latency_valid_q <= 0;
                for (latency_index = 0; latency_index < INSTR_LATENCY_DEPTH; latency_index = latency_index + 1) begin
                    instr_latency_data_q[latency_index] <= 0;
                    instr_latency_addr_q[latency_index] <= 0;
                    instr_latency_err_q[latency_index] <= 1'b0;
                end
            end
            case (state)
                ST_IDLE: begin
                    if (csr_doorbell) begin
                        if (csr_cmd_len == 0 || csr_cmd_len > CMD_BYTES ||
                            csr_cmd_addr[63:32] != 0 || csr_cmd_addr[31:13] != 0 ||
                            csr_cmd_addr[12:0] > (CMD_BYTES - csr_cmd_len) ||
                            csr_cmd_addr[4:0] != 0 || csr_cmd_len[4:0] != 0 ||
                            csr_ctrl_event_mode > 3 || csr_ctrl_instr_latency > INSTR_LATENCY_INPUT_MAX ||
                            csr_ctrl_common_wait > 64 || csr_ctrl_instr_wait > 64 || csr_ctrl_data_wait > 64 ||
                            csr_ctrl_event_count > 1024 || csr_ctrl_event_cycle < 1 ||
                            csr_ctrl_event_cycle > 100000 || csr_ctrl_event_length < 1 ||
                            csr_ctrl_event_length > 10000 ||
                            ((csr_ctrl_event_mode != 3) && (csr_ctrl_event_count != 0)) ||
                            (csr_ctrl_irq_enable & 32'hffffffe0) != 0 ||
                            (csr_ctrl_misc_enable & 32'hfffffff0) != 0 ||
                            (csr_ctrl_irq_fast_mask & 32'hffff8000) != 0 ||
                            ((csr_ctrl_irq_enable[4:0] != 0 || csr_ctrl_misc_enable[3:0] != 0) &&
                             csr_ctrl_event_length == 0) ||
                            (csr_ctrl_event_mode != 0 && csr_ctrl_event_length == 0) ||
                            ((control_commit_seen && (!control_commit_valid || ctrl_error_code != 0 ||
                              csr_ctrl_echo_crc != staged_control_crc ||
                              staged_control_crc != control_commit_crc)) ||
                             (controls_nonzero && !control_commit_seen))) begin
                            state <= ST_ERROR;
                            error_valid <= 1'b1;
                            error_code <= (csr_cmd_len == 0 || csr_cmd_len > CMD_BYTES ||
                                csr_cmd_addr[63:32] != 0 || csr_cmd_addr[31:13] != 0 ||
                                csr_cmd_addr[12:0] > (CMD_BYTES - csr_cmd_len) ||
                                csr_cmd_addr[4:0] != 0 || csr_cmd_len[4:0] != 0) ? ERR_LENGTH : ERR_CTRL;
                        end else begin
                            clear_index <= 0;
                            copy_line <= 0;
                            copy_word <= 0;
                            copy_lines <= (csr_cmd_len + LINE_BYTES - 1) >> 5;
                            copy_base <= csr_cmd_addr[31:0];
                            copy_len <= csr_cmd_len;
                            cycle_count <= 0;
                            error_valid <= 1'b0;
                            error_code <= 0;
                            terminator_count <= 0;
                            active_common_wait <= csr_ctrl_common_wait;
                            active_instr_wait <= csr_ctrl_instr_wait;
                            active_data_wait <= csr_ctrl_data_wait;
                            active_instr_wait_effective <= (csr_ctrl_instr_wait != 0) ?
                                csr_ctrl_instr_wait[6:0] : csr_ctrl_common_wait[6:0];
                            active_data_wait_effective <= (csr_ctrl_data_wait != 0) ?
                                csr_ctrl_data_wait[6:0] : csr_ctrl_common_wait[6:0];
                            active_instr_latency <= (csr_ctrl_instr_latency > INSTR_LATENCY_DEPTH) ?
                                INSTR_LATENCY_DEPTH : csr_ctrl_instr_latency;
                            active_irq_enable <= csr_ctrl_irq_enable;
                            active_irq_fast_mask <= csr_ctrl_irq_fast_mask;
                            active_misc_enable <= csr_ctrl_misc_enable;
                            active_event_mode <= csr_ctrl_event_mode;
                            active_event_count <= csr_ctrl_event_count;
                            active_event_cycle <= csr_ctrl_event_cycle;
                            active_event_length <= csr_ctrl_event_length;
                            instr_wait_phase <= 0;
                            data_wait_phase <= 0;
                            event_trigger_seen <= (csr_ctrl_event_mode == 0);
                            event_trigger_cycle <= 0;
                            event_trigger_progress <= 0;
                            irq_observed <= 0;
                            debug_observed <= 0;
                            instr_err_observed <= 0;
                            data_err_observed <= 0;
                            fetch_off_observed <= 0;
                            instr_wait_observed <= 0;
                            data_wait_observed <= 0;
                            instr_latency_observed <= 0;
                            instr_latency_valid_q <= 0;
                            state <= ST_CLEAR;
                        end
                    end
                end
                ST_CLEAR: begin
                    if (clear_index < 48)
                        scratch_ram[clear_index[5:0]] <= 0;
                    if (clear_index == MEM_WORDS-1) begin
                        state <= ST_ISSUE;
                    end else begin
                        clear_index <= clear_index + 1;
                    end
                end
                ST_ISSUE: state <= ST_COPY;
                ST_COPY: begin
                    if (copy_word == LINE_WORDS-1) begin
                        if (copy_line + 1 >= copy_lines) begin
                            state <= ST_RUN;
                            copy_word <= 0;
                        end else begin
                            copy_line <= copy_line + 1;
                            copy_word <= 0;
                            state <= ST_ISSUE;
                        end
                    end else begin
                        copy_word <= copy_word + 1;
                    end
                end
                ST_RUN: begin
                    cycle_count <= cycle_count + 1;
                    if (effective_instr_wait == 0 || instr_wait_phase >= effective_instr_wait)
                        instr_wait_phase <= 0;
                    else
                        instr_wait_phase <= instr_wait_phase + 7'd1;
                    if (effective_data_wait == 0 || data_wait_phase >= effective_data_wait)
                        data_wait_phase <= 0;
                    else
                        data_wait_phase <= data_wait_phase + 7'd1;
                    if (active_event_mode != 0 && !event_trigger_seen) begin
                        case (active_event_mode)
                            1: if (instr_req) begin
                                event_trigger_cycle <= cycle_now;
                                event_trigger_seen <= 1'b1;
                            end
                            2: if (data_req) begin
                                event_trigger_cycle <= cycle_now;
                                event_trigger_seen <= 1'b1;
                            end
                            3: if (event_trigger_progress >= active_event_count) begin
                                event_trigger_cycle <= cycle_now;
                                event_trigger_seen <= 1'b1;
                            end else if (core_retire_valid && (core_retire_pc >= 32'h0000_0200)) begin
                                event_trigger_progress <= event_trigger_progress + 1;
                            end
                            default: ;
                        endcase
                    end
                    if (event_window_active && (active_irq_enable[4:0] != 0))
                        irq_observed <= irq_observed + 1;
                    if (event_window_active && active_misc_enable[2])
                        debug_observed <= debug_observed + 1;
                    if (event_window_active && active_misc_enable[0] && instr_grant_fire)
                        instr_err_observed <= instr_err_observed + 1;
                    if (event_window_active && active_misc_enable[1] && data_grant_fire)
                        data_err_observed <= data_err_observed + 1;
                    if (event_window_active && active_misc_enable[3])
                        fetch_off_observed <= fetch_off_observed + 1;
                    if (instr_req && !instr_gnt)
                        instr_wait_observed <= instr_wait_observed + 1;
                    if (data_req && !data_gnt)
                        data_wait_observed <= data_wait_observed + 1;
                    // The XPM BRAM payload for a granted fetch is available
                    // one edge later, when instr_req_d is set.  Latency one
                    // returns that payload directly; larger values retain it
                    // in a fixed 16-stage shift queue.  Entries move toward
                    // q0, so q[active_instr_latency-2] is the response slot
                    // without a variable-index write or a modulo operator.
                    instr_rvalid_q <= 1'b0;
                    instr_err_q <= 1'b0;
                    for (latency_index = INSTR_LATENCY_DEPTH-1; latency_index > 0; latency_index = latency_index - 1) begin
                        instr_latency_valid_q[latency_index] <= instr_latency_valid_q[latency_index-1];
                        instr_latency_data_q[latency_index] <= instr_latency_data_q[latency_index-1];
                        instr_latency_addr_q[latency_index] <= instr_latency_addr_q[latency_index-1];
                        instr_latency_err_q[latency_index] <= instr_latency_err_q[latency_index-1];
                    end
                    instr_latency_valid_q[0] <= 1'b0;
                    instr_latency_data_q[0] <= 32'd0;
                    instr_latency_addr_q[0] <= 32'd0;
                    instr_latency_err_q[0] <= 1'b0;
                    if (active_instr_latency == 0) begin
                        instr_rvalid_q <= instr_grant_fire;
                        instr_err_q <= instr_err_request ||
                                       (instr_grant_fire && (instr_word_index >= MEM_WORDS));
                        if (instr_grant_fire)
                            instr_addr_q <= instr_addr;
                    end else if (active_instr_latency == 1) begin
                        instr_rvalid_q <= instr_req_d;
                        instr_rdata_q <= mem_a_dout;
                        instr_err_q <= instr_err_d;
                        if (instr_req_d)
                            instr_addr_q <= instr_addr_d;
                    end else if (instr_latency_valid_q[active_instr_latency-2]) begin
                        instr_rvalid_q <= 1'b1;
                        instr_rdata_q <= instr_latency_data_q[active_instr_latency-2];
                        instr_err_q <= instr_latency_err_q[active_instr_latency-2];
                        instr_addr_q <= instr_latency_addr_q[active_instr_latency-2];
                    end
                    if (instr_req_d && active_instr_latency != 0)
                        instr_latency_observed <= instr_latency_observed + 1;
                    if (instr_req_d && active_instr_latency > 1) begin
                        instr_latency_valid_q[0] <= 1'b1;
                        instr_latency_data_q[0] <= mem_a_dout;
                        instr_latency_addr_q[0] <= instr_addr_d;
                        instr_latency_err_q[0] <= instr_err_d;
                    end
                    instr_req_d <= instr_grant_fire;
                    instr_addr_d <= instr_addr;
                    instr_err_d <= instr_err_request || (instr_grant_fire && (instr_word_index >= MEM_WORDS));
                    data_rvalid_q <= data_grant_fire;
                    data_err_q <= data_err_request || (data_grant_fire && !data_in_program &&
                                  !data_in_scratch && !data_in_observation && !sim_finish_write);
                    data_req_d <= data_grant_fire;
                    data_obs_d <= data_grant_fire && data_in_observation;
                    data_scratch_d <= data_grant_fire && data_in_scratch;
                    if (data_grant_fire && data_in_scratch)
                        data_rdata_q <= scratch_ram[data_addr[7:2]];
                    if (data_grant_fire && data_we && data_in_scratch) begin
                        for (k = 0; k < 4; k = k + 1)
                            if (data_be[k]) scratch_ram[data_addr[7:2]][k*8 +: 8] <= data_wdata[k*8 +: 8];
                    end
                    if (data_grant_fire && data_in_observation) begin
                        data_obs_addr_d <= (data_addr - 32'h0008_00c0) >> 2;
                        data_rdata_q <= obs_ram[(data_addr - 32'h0008_00c0) >> 2];
                    end
                    if (data_grant_fire && data_we && data_in_observation) begin
                        for (k = 0; k < 4; k = k + 1)
                            if (data_be[k]) obs_ram[(data_addr - 32'h0008_00c0) >> 2][k*8 +: 8] <= data_wdata[k*8 +: 8];
                    end
                    if (instr_rvalid_q && !instr_err_q &&
                        ((active_instr_latency == 0) ? mem_a_dout : instr_rdata_q) == TERMINATOR) begin
                        if (terminator_count != 0 && instr_addr_q != terminator_prev_pc + 4) begin
                            terminator_count <= 1;
                            terminator_prev_pc <= instr_addr_q;
                        end else if (terminator_count == 2) begin
                            resp_header_status <= 32'h0000_0001;
                            state <= ST_STOP;
                        end else begin
                            terminator_count <= terminator_count + 1;
                            terminator_prev_pc <= instr_addr_q;
                        end
                    end else if (instr_rvalid_q) begin
                        terminator_count <= 0;
                    end
                    if (sim_finish_pending) begin
                        resp_header_status <= 32'h0000_0002;
                        sim_finish_pending <= 1'b0;
                        state <= ST_STOP;
                    end else if (sim_finish_write) begin
                        // Keep RUN for one extra cycle so the finish store gets
                        // its normal one-cycle data response before dumping.
                        sim_finish_pending <= 1'b1;
                    end else if (cycle_count >= TIMEOUT_CYCLES-1) begin
                        resp_header_status <= 32'h0000_0003;
                        error_valid <= 1'b1;
                        error_code <= ERR_TIMEOUT;
                        state <= ST_STOP;
                    end
                end
                ST_STOP: begin
                    // One final active-core cycle has elapsed since the stop
                    // condition was observed; now sample the generated PCOV
                    // sum and point bitmap before beginning the response dump.
                    covsum_latched <= pcov_covsum;
                    pcov_bitmap_latched <= pcov_covered_live;
                    dump_line <= 0;
                    state <= ST_DUMP;
                end
                ST_DUMP: begin
                    if (dump_line == 7) state <= ST_DONE;
                    else dump_line <= dump_line + 1;
                end
                ST_DONE: begin
                    // A new doorbell requires an explicit soft reset so the
                    // host cannot accidentally run stale memory/counters.
                    if (csr_doorbell) begin
                        error_valid <= 1'b1;
                        error_code <= ERR_BUSY;
                    end
                end
                ST_ERROR: begin
                    if (csr_doorbell) begin
                        error_valid <= 1'b1;
                        error_code <= ERR_BUSY;
                    end
                end
                default: state <= ST_IDLE;
            endcase
        end
    end
endmodule
