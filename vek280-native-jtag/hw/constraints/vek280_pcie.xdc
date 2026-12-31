# VEK280 project constraints for the Versal Ibex-PCOV platform.
#
# On Versal VEK280, the PCIe endpoint is the on-device CPM5 hard block
# configured through QDMA 5.0. There are no PEX_* pins, no PCIe REFCLK, and no
# PERST input in the PL shell. QDMA/CPM owns those resources and ships its own
# generated constraints, so this file deliberately contains no PACKAGE_PIN /
# IOSTANDARD assignments.
#
# This first-cut port runs the whole PL design on qdma_0/axi_aclk (one clock
# domain). QDMA's generated XDC defines that clock; do not duplicate it here.
# No DNA serial shift generated clock is needed either: the Versal identity
# module reports a constant build fingerprint.
#
# TODO before a production bitstream:
#   - Review QDMA/CPM generated constraints for the PCIe link width/speed.
#   - If the 125 MHz Ibex domain is reintroduced via a supported CDC, add the
#     corresponding generated clock and bus-skew exceptions here.

# Nothing to constrain at the PL package boundary for the CPM PCIe path.
