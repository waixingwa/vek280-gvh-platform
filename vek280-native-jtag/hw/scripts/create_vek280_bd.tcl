# VEK280 Native Block Design Builder (JTAG-first, QDMA/PCIe preserved as optional mode)
#
# Supported modes via env AVP_VEK280_MODE (default: "jtag"):
#   - jtag      : Pure USB-JTAG bring-up/production fabric. No QDMA/PCIe IP,
#                 1-master SmartConnect driven by MicroBlaze 11.0 + MDM 3.2,
#                 clocked at 50 MHz from minimal Versal CIPS (also stitches MDM
#                 into the PMC Debug Hub).
#   - dual-qdma : Preserves PCIe QDMA 5.0 (S00_AXI) + JTAG MicroBlaze (S01_AXI)
#                 2-master SmartConnect for future PCIe-attached hosts.
#
# Four Versal hardware guardrails enforced in both modes:
#   1. In pure jtag mode, versal_cips:3.4 MUST remain instantiated so Vivado
#      stitches the PL MDM core into the JTAG scan chain and supplies pl0_ref_clk.
#   2. Fabric reset MUST come from self-clearing vek280_pl_reset (never CIPS
#      pl0_resetn or QDMA axi_aresetn, which stay asserted without PS/PCIe).
#   3. MicroBlaze I-LMB MUST use level-ready vek280_mb_lmb_rom (`bri 0; nop`),
#      never lmb_bram_if_cntlr (prevents "Stalled on instruction fetch" on stop).
#   4. Dual-port BRAM address ports MUST preserve full byte-address width.
#
# Required environment variables:
#   AVP_NATIVE_ROOT    root of vek280-native-jtag (contains hw/rtl, hw/rtl/ibex_mvp, hw/constraints)
#   AVP_IBEX_SRC_ROOT  path supplying upstream lowRISC Ibex vendor primitives (pcov_project/ibex)
#   AVP_PROBE_DIR      empty output directory for Vivado project/reports

foreach name {AVP_NATIVE_ROOT AVP_PROBE_DIR} {
  if {![info exists ::env($name)]} { error "$name must be set" }
}
if {[info exists ::env(AVP_IBEX_SRC_ROOT)] && $::env(AVP_IBEX_SRC_ROOT) ne ""} {
  set ibex_src_root [file normalize $::env(AVP_IBEX_SRC_ROOT)]
} elseif {[info exists ::env(AVP_REPO_ROOT)] && $::env(AVP_REPO_ROOT) ne ""} {
  set ibex_src_root [file normalize $::env(AVP_REPO_ROOT)]
} else {
  error "AVP_IBEX_SRC_ROOT must be set (pointing to lowRISC Ibex vendor RTL root)"
}

set native_root  [file normalize $::env(AVP_NATIVE_ROOT)]
set probe_dir    [file normalize $::env(AVP_PROBE_DIR)]
set hw_root      [file join $native_root hw]
set mvp_rtl_root [file join $hw_root rtl ibex_mvp]
if {[file isdirectory [file join $ibex_src_root pcov_project ibex]]} {
  set pcov_root [file join $ibex_src_root pcov_project]
} else {
  set pcov_root $ibex_src_root
}

set mode "jtag"
if {[info exists ::env(AVP_VEK280_MODE)] && $::env(AVP_VEK280_MODE) ne ""} {
  set mode [string tolower $::env(AVP_VEK280_MODE)]
}
if {$mode ne "jtag" && $mode ne "dual-qdma"} {
  error "unsupported AVP_VEK280_MODE='$mode' (expected 'jtag' or 'dual-qdma')"
}

set jtag_only [expr {$mode eq "jtag"}]
set part       xcve2802-vsvh1760-2MP-e-S
set board_part xilinx.com:vek280:part0:1.2
set project_name [expr {$jtag_only ? "vek280_ibex_jtag" : "vek280_ibex_dual_qdma"}]

file mkdir $probe_dir
create_project -force $project_name $probe_dir -part $part
set_property BOARD_PART $board_part [current_project]

if {!$jtag_only} {
  set pcie_xdc [file join $hw_root constraints vek280_pcie.xdc]
  if {![file isfile $pcie_xdc]} { error "missing PCIe XDC for dual-qdma mode: $pcie_xdc" }
  add_files -fileset constrs_1 -norecurse $pcie_xdc
}

# ---------------------------------------------------------------------------
# Self-contained VEK280 Ibex-MVP RTL + lowRISC Ibex primitives
# ---------------------------------------------------------------------------
set ibex_top_src  [file join $mvp_rtl_root ibex_top_pcov_bitmap.sv]
set ibex_core_src [file join $mvp_rtl_root ibex_core_pcov_bitmap.sv]
set mvp_src       [file join $mvp_rtl_root avp_ibex_pcov_mvp.sv]
if {[info exists ::env(AVP_IBEX_TOP_SRC)]}  { set ibex_top_src  [file normalize $::env(AVP_IBEX_TOP_SRC)] }
if {[info exists ::env(AVP_IBEX_CORE_SRC)]} { set ibex_core_src [file normalize $::env(AVP_IBEX_CORE_SRC)] }
if {[info exists ::env(AVP_MVP_SRC)]}       { set mvp_src       [file normalize $::env(AVP_MVP_SRC)] }

set rtl_files [list \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_util_pkg.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_cipher_pkg.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_count_pkg.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_mubi_pkg.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_ram_1p_pkg.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_ram_2p_pkg.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_secded_pkg.sv] \
  [file join $pcov_root ibex rtl ibex_pkg.sv] \
  [file join $pcov_root ibex rtl ibex_tracer_pkg.sv] \
  [file join $pcov_root ibex rtl ibex_register_file_ff.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_assert.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_assert_dummy_macros.svh] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_assert_sec_cm.svh] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_assert_standard_macros.svh] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_assert_yosys_macros.svh] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_flop_macros.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_util_get_scramble_params.svh] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_subst_perm.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_ram_1p_adv.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_ram_1p_scr.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_prince.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_present.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl prim_secded_inv_39_32_dec.sv] \
  [file join $pcov_root sim ibex prim_generic_wrappers.sv] \
  $ibex_top_src $ibex_core_src \
  [file join $mvp_rtl_root avp_csr.sv] \
  [file join $hw_root rtl avp_device_identity.sv] \
  $mvp_src \
  [file join $mvp_rtl_root avp_ibex_bd_wrapper.v] \
  [file join $hw_root rtl vek280_dual_port_bram.v] \
  [file join $hw_root rtl vek280_mb_lmb_rom.v] \
  [file join $hw_root rtl vek280_pl_reset.v]]

foreach generic_file [list \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim_generic rtl prim_generic_and2.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim_generic rtl prim_generic_buf.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim_generic rtl prim_generic_clock_gating.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim_generic rtl prim_generic_flop.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim_generic rtl prim_generic_flop_en.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim_generic rtl prim_generic_ram_1p.sv] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim_generic rtl prim_generic_ram_2p.sv]] {
  lappend rtl_files $generic_file
}

foreach source $rtl_files {
  if {![file isfile $source]} { error "missing RTL source: $source" }
}
add_files -norecurse $rtl_files
set_property include_dirs [list \
  [file join $pcov_root ibex rtl] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim rtl] \
  [file join $pcov_root ibex vendor lowrisc_ip ip prim_generic rtl] \
  $mvp_rtl_root] [current_fileset]
update_compile_order -fileset sources_1

# ---------------------------------------------------------------------------
# Block Design (mode = jtag vs dual-qdma)
# ---------------------------------------------------------------------------
create_bd_design $project_name

if {$jtag_only} {
  # Guardrail #1: Minimal Versal CIPS provides PMC Debug Hub for MDM stitching
  # and a timing-safe 50 MHz pl0_ref_clk without any PCIe/QDMA dependency.
  create_bd_cell -type ip -vlnv xilinx.com:ip:versal_cips:3.4 -name cips
  set_property -dict [list \
    CONFIG.DESIGN_MODE {1} \
    CONFIG.PS_PMC_CONFIG { \
      DESIGN_MODE {1} \
      PS_PL_CONNECTIVITY_MODE {Custom} \
      PMC_CRP_PL0_REF_CTRL_FREQMHZ {50} \
      PS_NUM_FABRIC_RESETS {1} \
      PS_USE_PMCPL_CLK0 {1} \
    }] [get_bd_cells cips]
  set fabric_clk [get_bd_pins cips/pl0_ref_clk]
  set num_si 1
} else {
  # Preserved PCIe/QDMA dual-master path for future PCIe-attached hosts.
  create_bd_cell -type ip -vlnv xilinx.com:ip:qdma:5.0 -name qdma_0
  set_property -dict [list \
    CONFIG.mode_selection {Basic} \
    CONFIG.functional_mode {QDMA} \
    CONFIG.en_axi_mm_qdma {true} \
    CONFIG.pf0_bar0_type_qdma {DMA}] [get_bd_cells qdma_0]
  set fabric_clk [get_bd_pins qdma_0/axi_aclk]
  set num_si 2
}

create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect:1.0 -name smartconnect_0
set_property -dict [list CONFIG.NUM_SI $num_si CONFIG.NUM_MI {3}] [get_bd_cells smartconnect_0]

# JTAG->AXI master: MicroBlaze 11.0 + MDM 3.2 + level-ready ROM (`bri 0; nop`)
create_bd_cell -type ip -vlnv xilinx.com:ip:microblaze:11.0 -name jtag_mb
set_property -dict [list \
  CONFIG.C_D_AXI {1} CONFIG.C_I_AXI {0} \
  CONFIG.C_D_LMB {0} CONFIG.C_I_LMB {1} \
  CONFIG.C_DEBUG_ENABLED {1} CONFIG.C_FREQ [expr {$jtag_only ? 50000000 : 250000000}] \
] [get_bd_cells jtag_mb]
create_bd_cell -type ip -vlnv xilinx.com:ip:mdm:3.2 -name jtag_mdm
set_property -dict [list CONFIG.C_MB_DBG_PORTS {1} CONFIG.C_USE_UART {0}] [get_bd_cells jtag_mdm]
connect_bd_intf_net [get_bd_intf_pins jtag_mb/DEBUG] [get_bd_intf_pins jtag_mdm/MBDEBUG_0]

# Guardrail #3: level-ready I-LMB ROM avoids fetch deadlock on XSDB stop
create_bd_cell -type module -reference vek280_mb_lmb_rom -name jtag_ilmb
connect_bd_intf_net [get_bd_intf_pins jtag_mb/ILMB] [get_bd_intf_pins jtag_ilmb/SLMB]

foreach index {0 1} {
  create_bd_cell -type ip -vlnv xilinx.com:ip:axi_bram_ctrl:4.1 -name axi_bram_ctrl_$index
  set_property -dict [list CONFIG.DATA_WIDTH {256} CONFIG.SINGLE_PORT_BRAM {1}] [get_bd_cells axi_bram_ctrl_$index]
  create_bd_cell -type module -reference vek280_dual_port_bram -name vek280_bram_$index
  connect_bd_intf_net [get_bd_intf_pins axi_bram_ctrl_$index/BRAM_PORTA] [get_bd_intf_pins vek280_bram_$index/BRAM_PORTA]
}

create_bd_cell -type module -reference avp_ibex_bd_wrapper -name ibex_top

if {$jtag_only} {
  connect_bd_intf_net [get_bd_intf_pins jtag_mb/M_AXI_DP] [get_bd_intf_pins smartconnect_0/S00_AXI]
} else {
  connect_bd_intf_net [get_bd_intf_pins qdma_0/M_AXI]     [get_bd_intf_pins smartconnect_0/S00_AXI]
  connect_bd_intf_net [get_bd_intf_pins jtag_mb/M_AXI_DP] [get_bd_intf_pins smartconnect_0/S01_AXI]
}
connect_bd_intf_net [get_bd_intf_pins smartconnect_0/M00_AXI] [get_bd_intf_pins axi_bram_ctrl_0/S_AXI]
connect_bd_intf_net [get_bd_intf_pins smartconnect_0/M01_AXI] [get_bd_intf_pins axi_bram_ctrl_1/S_AXI]
connect_bd_intf_net [get_bd_intf_pins smartconnect_0/M02_AXI] [get_bd_intf_pins ibex_top/s_axi]

foreach {index prefix} {0 cmd 1 resp} {
  foreach pair {
    {addr_o addrb} {clk_o clkb} {din_o dinb} {dout_i doutb}
    {en_o enb} {rst_o rstb} {we_o web}
  } {
    lassign $pair bd_suffix mod_suffix
    if {$index == 1 && $bd_suffix eq {dout_i}} { continue }
    connect_bd_net [get_bd_pins ibex_top/${prefix}_bram_${bd_suffix}] [get_bd_pins vek280_bram_$index/${mod_suffix}]
  }
}

# Guardrail #4: fail build if BRAM byte-address ports would be truncated
foreach {slave_pin master_pin} {
  vek280_bram_0/addra axi_bram_ctrl_0/bram_addr_a
  vek280_bram_0/addrb ibex_top/cmd_bram_addr_o
  vek280_bram_1/addra axi_bram_ctrl_1/bram_addr_a
  vek280_bram_1/addrb ibex_top/resp_bram_addr_o
} {
  set slave_w  [expr {[get_property LEFT [get_bd_pins $slave_pin]] + 1}]
  set master_w [expr {[get_property LEFT [get_bd_pins $master_pin]] + 1}]
  if {$slave_w < $master_w} {
    error "BRAM address port $slave_pin is $slave_w bits < $master_pin ($master_w bits)"
  }
}

# Guardrail #2: self-generated POR reset (never CIPS pl0_resetn or QDMA reset)
create_bd_cell -type module -reference vek280_pl_reset -name pl_rst
create_bd_cell -type ip -vlnv xilinx.com:ip:util_vector_logic:2.0 -name jtag_rst_inv
set_property -dict [list CONFIG.C_SIZE {1} CONFIG.C_OPERATION {not}] [get_bd_cells jtag_rst_inv]

set clk_pins [list $fabric_clk]
foreach pin_path {
  qdma_0/user_clk_sd
  smartconnect_0/aclk smartconnect_0/s01_axi_aclk
  axi_bram_ctrl_0/s_axi_aclk axi_bram_ctrl_1/s_axi_aclk
  ibex_top/clk jtag_mb/Clk jtag_ilmb/LMB_Clk pl_rst/clk
} {
  set pin [get_bd_pins -quiet $pin_path]
  if {$pin ne ""} { lappend clk_pins $pin }
}
connect_bd_net {*}$clk_pins

set rst_pins [list [get_bd_pins pl_rst/resetn] [get_bd_pins jtag_rst_inv/Op1]]
foreach pin_path {
  smartconnect_0/aresetn smartconnect_0/s01_axi_aresetn
  axi_bram_ctrl_0/s_axi_aresetn axi_bram_ctrl_1/s_axi_aresetn
  ibex_top/rst_n
} {
  set pin [get_bd_pins -quiet $pin_path]
  if {$pin ne ""} { lappend rst_pins $pin }
}
connect_bd_net {*}$rst_pins
connect_bd_net [get_bd_pins jtag_rst_inv/Res] [get_bd_pins jtag_mb/Reset] [get_bd_pins jtag_ilmb/LMB_Rst]

# Preserve frozen 3-window AXI map so both JTAG and XDMA/QDMA share one ABI
assign_bd_address
assign_bd_address -offset 0xC0000000 -range 0x00002000 [get_bd_addr_segs axi_bram_ctrl_0/S_AXI/Mem0]
assign_bd_address -offset 0xC0002000 -range 0x00002000 [get_bd_addr_segs axi_bram_ctrl_1/S_AXI/Mem0]
assign_bd_address -offset 0xC0004000 -range 0x00001000 [get_bd_addr_segs ibex_top/s_axi/reg0]

validate_bd_design
save_bd_design

puts "AVP_VEK280_MODE=$mode"
foreach space [get_bd_addr_spaces -quiet] {
  if {[string match "*jtag_mb*" $space]} {
    puts "AVP_VEK280_JTAG_ADDRSPACE=$space"
    foreach seg [get_bd_addr_segs -quiet -of_objects $space] {
      puts "AVP_VEK280_JTAG_SEG=[get_property NAME $seg] [get_property OFFSET $seg] [get_property RANGE $seg]"
    }
  }
}

if {[info exists ::env(AVP_BD_VALIDATE_ONLY)] && $::env(AVP_BD_VALIDATE_ONLY) eq "1"} {
  puts "AVP_BD_VALIDATE_ONLY=1: block design validated cleanly."
  exit 0
}

set root_bd [get_files -quiet -filter {FILE_TYPE == "Block Designs" && IS_GENERATED == 0}]
if {[llength $root_bd] != 1} { error "expected one root BD: $root_bd" }
generate_target all $root_bd
set wrapper_file [make_wrapper -files $root_bd -top]
add_files -norecurse $wrapper_file
update_compile_order -fileset sources_1

set_property top ${project_name}_wrapper [current_fileset]
file mkdir [file join $probe_dir reports]

set run_synth [expr {[info exists ::env(AVP_RUN_SYNTH)] && $::env(AVP_RUN_SYNTH) eq "1"}]
set run_impl  [expr {[info exists ::env(AVP_RUN_IMPL)]  && $::env(AVP_RUN_IMPL)  eq "1"}]
set run_bit   [expr {[info exists ::env(AVP_RUN_BITSTREAM)] && $::env(AVP_RUN_BITSTREAM) eq "1"}]

if {$run_synth || $run_impl || $run_bit} {
  launch_runs synth_1 -jobs 4
  wait_on_run synth_1
  if {[get_property STATUS [get_runs synth_1]] ne "synth_design Complete!"} {
    error "synthesis failed: [get_property STATUS [get_runs synth_1]]"
  }
  open_run synth_1
  report_utilization    -file [file join $probe_dir reports utilization_synth.rpt]
  report_timing_summary -file [file join $probe_dir reports timing_synth.rpt]
  puts "AVP_VEK280_SYNTHESIS=passed"
}

if {$run_impl || $run_bit} {
  launch_runs impl_1 -to_step route_design -jobs 4
  wait_on_run impl_1
  if {[get_property STATUS [get_runs impl_1]] ne "route_design Complete!"} {
    error "implementation failed: [get_property STATUS [get_runs impl_1]]"
  }
  open_run impl_1
  report_utilization    -file [file join $probe_dir reports utilization_impl.rpt]
  report_timing_summary -file [file join $probe_dir reports timing_impl.rpt]
  puts "AVP_VEK280_IMPLEMENTATION=passed"
}

if {$run_bit} {
  launch_runs impl_1 -to_step write_bitstream -jobs 4
  wait_on_run impl_1
  set bit_status [get_property STATUS [get_runs impl_1]]
  if {![string match "*Complete!*" $bit_status] || [string match "*Failed*" $bit_status]} {
    error "device image generation failed: $bit_status"
  }
  set bit_dir [get_property DIRECTORY [get_runs impl_1]]
  set pdi_candidates [glob -nocomplain -directory $bit_dir *.pdi]
  if {[llength $pdi_candidates] != 1} {
    error "expected exactly one .pdi in $bit_dir, found: $pdi_candidates"
  }
  puts "AVP_VEK280_BITSTREAM=[lindex $pdi_candidates 0]"
}

puts "AVP_VEK280_DONE=1"
