// Ibex PCOV module-reference boundary for the existing U200 XDMA topology.
// The port shape intentionally matches avp_p1_bd_wrapper so the BD address
// map and generated BRAM connections remain stable while the implementation
// moves from the P1 transaction engine to the Ibex executor MVP.
module avp_ibex_bd_wrapper (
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
    avp_ibex_pcov_mvp ibex_mvp_i (
        .clk(clk), .rst_n(rst_n),
        .s_axi_awaddr(s_axi_awaddr), .s_axi_awvalid(s_axi_awvalid), .s_axi_awready(s_axi_awready),
        .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb), .s_axi_wvalid(s_axi_wvalid), .s_axi_wready(s_axi_wready),
        .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid), .s_axi_bready(s_axi_bready),
        .s_axi_araddr(s_axi_araddr), .s_axi_arvalid(s_axi_arvalid), .s_axi_arready(s_axi_arready),
        .s_axi_rdata(s_axi_rdata), .s_axi_rresp(s_axi_rresp), .s_axi_rvalid(s_axi_rvalid), .s_axi_rready(s_axi_rready),
        .cmd_bram_en_o(cmd_bram_en_o), .cmd_bram_addr_o(cmd_bram_addr_o), .cmd_bram_we_o(cmd_bram_we_o), .cmd_bram_din_o(cmd_bram_din_o), .cmd_bram_dout_i(cmd_bram_dout_i),
        .cmd_bram_clk_o(cmd_bram_clk_o), .cmd_bram_rst_o(cmd_bram_rst_o),
        .resp_bram_en_o(resp_bram_en_o), .resp_bram_addr_o(resp_bram_addr_o), .resp_bram_we_o(resp_bram_we_o), .resp_bram_din_o(resp_bram_din_o),
        .resp_bram_clk_o(resp_bram_clk_o), .resp_bram_rst_o(resp_bram_rst_o),
        .busy_o(busy_o), .done_o(done_o), .error_valid_o(error_valid_o), .error_code_o(error_code_o),
        .header_error_code_o(header_error_code_o), .expected_payload_crc_o(expected_payload_crc_o),
        .csr_run_seq_o(csr_run_seq_o), .csr_cmd_addr_o(csr_cmd_addr_o), .batch_soft_reset_o(batch_soft_reset_o),
        .last_record_index_o(last_record_index_o), .batch_txn_count_o(batch_txn_count_o),
        .response_record_count_o(response_record_count_o), .response_bytes_o(response_bytes_o)
    );
endmodule
