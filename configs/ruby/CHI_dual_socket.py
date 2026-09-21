# Copyright (c) 2026 The Regents of the University of California
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are
# met: redistributions of source code must retain the above copyright
# notice, this list of conditions and the following disclaimer;
# redistributions in binary form must reproduce the above copyright
# notice, this list of conditions and the following disclaimer in the
# documentation and/or other materials provided with the distribution;
# neither the name of the copyright holders nor the names of its
# contributors may be used to endorse or promote products derived from
# this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
# A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
# OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
# SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
# LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
# DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
# THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

"""
Dual-socket CHI system builder.

This is a fork of configs/ruby/CHI.py's create_system(), specialized to
build a *single* CHI coherence domain shaped like two locality domains
("sockets"): each socket gets its own address-partitioned HNF (LLC/home
node) group and its own DRAM channels, joined by a CustomMesh topology
whose cross-socket links are slower than intra-socket links (see
configs/example/noc_config/dual_socket_2x8.py).

Unlike CHI.py, this is *not* wired up through configs/ruby/Ruby.py's
create_system()/setup_memory_controllers() dispatch, because that helper
flatly interleaves memory across every directory with no notion of
socket locality -- exactly the behavior we don't want here. Callers
(see configs/example/arm/dual_socket_neoverse_v2.py) build the
RubySystem/network/sys_port_proxy plumbing directly instead of going
through Ruby.create_system().

All CHI node types (CHI_RNF, CHI_HNF, CHI_MN, CHI_SNF_MainMem,
CHI_SNF_BootMem, CHI_RNI_DMA, CHI_RNI_IO) are reused unmodified from
configs/ruby/CHI_config.py (or a --chi-config specialization of them,
same mechanism as CHI.py) -- only the orchestration differs.
"""

import math

from common import (
    MemConfig,
    ObjectList,
)

import m5
from m5.objects import *

from .Ruby import create_topology


def define_options(parser):
    parser.add_argument(
        "--chi-config",
        action="store",
        type=str,
        required=True,
        help="NoC config. parameters and bindings. Required: dual-socket "
        "topologies must specialize per-socket router bindings, e.g. "
        "configs/example/noc_config/dual_socket_2x8.py",
    )
    parser.add_argument("--enable-dvm", default=False, action="store_true")


def _read_config_file(file):
    """Read file as a module and return it"""
    import importlib.machinery
    import types

    loader = importlib.machinery.SourceFileLoader(
        "chi_dual_socket_configs", file
    )
    chi_configs = types.ModuleType(loader.name)
    loader.exec_module(chi_configs)
    return chi_configs


def create_system(
    options,
    full_system,
    system,
    dma_ports,
    bootmem,
    ruby_system,
    cpus_per_socket,
    mem_ranges_per_socket,
    num_l3caches_per_socket,
    mem_channels_per_socket,
):
    """
    cpus_per_socket: list of 2 lists of cpus, e.g. [[cpu0..7], [cpu8..15]]
    mem_ranges_per_socket: list of 2 AddrRange, one per socket's share of
        system memory
    num_l3caches_per_socket / mem_channels_per_socket: HNF count and DRAM
        channel count *per socket* (both sockets get the same count)
    """
    if buildEnv["PROTOCOL"] != "CHI":
        m5.panic("This script requires the CHI build")

    assert len(cpus_per_socket) == 2
    assert len(mem_ranges_per_socket) == 2
    assert (
        num_l3caches_per_socket & (num_l3caches_per_socket - 1) == 0
    ), "num_l3caches_per_socket must be a power of two"
    assert (
        mem_channels_per_socket & (mem_channels_per_socket - 1) == 0
    ), "mem_channels_per_socket must be a power of two"

    ruby_system.block_size_bytes = options.cacheline_size

    if full_system and options.enable_dvm:
        for cpus in cpus_per_socket:
            for cpu in cpus:
                for decoder in cpu.decoder:
                    decoder.dvm_enabled = True

    chi_defs = _read_config_file(options.chi_config)

    CHI_RNF = chi_defs.CHI_RNF
    CHI_HNF = chi_defs.CHI_HNF
    CHI_MN = chi_defs.CHI_MN
    CHI_SNF_MainMem = chi_defs.CHI_SNF_MainMem
    CHI_SNF_BootMem = chi_defs.CHI_SNF_BootMem
    CHI_RNI_DMA = chi_defs.CHI_RNI_DMA
    CHI_RNI_IO = chi_defs.CHI_RNI_IO

    class HNFCache(RubyCache):
        dataAccessLatency = 10
        tagAccessLatency = 2
        size = options.l3_size
        assoc = options.l3_assoc

    assert system.cache_line_size.value == options.cacheline_size

    all_cpus = cpus_per_socket[0] + cpus_per_socket[1]

    cpu_sequencers = []
    # The actual DRAM MemCtrl (or NVM/other AbstractMemory) objects, for
    # `system.mem_ctrls` -- distinct from the CHI protocol controllers
    # (SNF/HNF/etc.) tracked below in mem_dests/all_cntrls/network_cntrls.
    # Callers (e.g. NVM sweep scripts, or anything wanting the DRAM timing
    # model) expect system.mem_ctrls to hold these, matching the
    # convention set by configs/ruby/Ruby.py:setup_memory_controllers.
    dram_ctrls = []
    mem_dests = []
    network_nodes = []
    network_cntrls = []
    hnf_dests = []
    all_cntrls = []

    # --- Request nodes (RNF), built per socket, socket 0 first -----------
    # Built as a plain list and assigned once (not `ruby_system.rnf = []`
    # then mutated in place): SimObject.__setattr__ rejects an empty-list
    # assignment outright (isSimObjectSequence() treats [] as invalid),
    # and appending/`+=` onto a SimObject attribute doesn't go back through
    # __setattr__ anyway.
    rnf_list = []
    for cpus in cpus_per_socket:
        rnf_list += CHI_RNF.generate(options, ruby_system, cpus)
    ruby_system.rnf = rnf_list

    for rnf in ruby_system.rnf:
        cpu_sequencers.extend(rnf.getSequencers())
        all_cntrls.extend(rnf.getAllControllers())
        network_nodes.append(rnf)
        network_cntrls.extend(rnf.getNetworkSideControllers())

    # --- Misc node (DVM/TLBI): single, global -----------------------------
    # gem5's CHI protocol has no multi-MN support, so both sockets share
    # one DVM broadcast domain.
    ruby_system.mn = CHI_MN.generate(options, ruby_system, all_cpus)
    for mn in ruby_system.mn:
        all_cntrls.extend(mn.getAllControllers())
        network_nodes.append(mn)
        network_cntrls.extend(mn.getNetworkSideControllers())
        assert mn.getAllControllers() == mn.getNetworkSideControllers()

    # --- Other (non-main) memories: folded into socket 0 only ------------
    other_memories = []
    if bootmem:
        other_memories.append(bootmem)
    if getattr(system, "sram", None):
        other_memories.append(getattr(system, "sram", None))
    on_chip_mem_ports = getattr(system, "_on_chip_mem_ports", None)
    if on_chip_mem_ports:
        other_memories.extend([p.simobj for p in on_chip_mem_ports])

    # --- Home nodes (HNF): address-partitioned per socket -----------------
    # createAddrRanges is called once per socket, each with only that
    # socket's own memory range and its own HNF-id subset, so the two
    # groups never claim the same address. Socket 0's group also covers
    # bootmem/other small on-chip memories.
    assert num_l3caches_per_socket >= 1
    hnf_ids_per_socket = [
        list(range(0, num_l3caches_per_socket)),
        list(range(num_l3caches_per_socket, 2 * num_l3caches_per_socket)),
    ]

    socket0_hnf_ranges = [mem_ranges_per_socket[0]] + [
        m.range for m in other_memories
    ]
    CHI_HNF.createAddrRanges(
        socket0_hnf_ranges, system.cache_line_size.value, hnf_ids_per_socket[0]
    )
    CHI_HNF.createAddrRanges(
        [mem_ranges_per_socket[1]],
        system.cache_line_size.value,
        hnf_ids_per_socket[1],
    )

    ruby_system.hnf = [
        CHI_HNF(i, ruby_system, HNFCache, None)
        for i in hnf_ids_per_socket[0] + hnf_ids_per_socket[1]
    ]

    for hnf in ruby_system.hnf:
        network_nodes.append(hnf)
        network_cntrls.extend(hnf.getNetworkSideControllers())
        assert hnf.getAllControllers() == hnf.getNetworkSideControllers()
        all_cntrls.extend(hnf.getAllControllers())
        hnf_dests.extend(hnf.getAllControllers())

    # --- Main memory (SNF): real DRAM built and bound per socket ----------
    # We deliberately do NOT use ruby.Ruby.setup_memory_controllers here:
    # it interleaves addresses flatly across *all* directories with no
    # socket concept, which would scatter each socket's physical DRAM
    # across the whole address space instead of keeping it local.
    assert mem_channels_per_socket >= 1
    intlv_bits = int(math.log(mem_channels_per_socket, 2))
    mem_type = ObjectList.mem_list.get(options.mem_type)

    # Built as a plain list and assigned once, same reason as ruby_system.rnf
    # above.
    snf_list = []
    for socket_range in mem_ranges_per_socket:
        for ch in range(mem_channels_per_socket):
            dram_intf = MemConfig.create_mem_intf(
                mem_type,
                socket_range,
                ch,
                intlv_bits,
                options.cacheline_size,
                options.xor_low_bit,
            )
            if issubclass(mem_type, DRAMInterface):
                mem_ctrl = m5.objects.MemCtrl(dram=dram_intf)
                mem_ctrl.dram.enable_dram_powerdown = (
                    options.enable_dram_powerdown
                )
            else:
                mem_ctrl = dram_intf
            if options.access_backing_store:
                dram_intf.kvm_map = False
            dram_ctrls.append(mem_ctrl)
            snf_list.append(CHI_SNF_MainMem(ruby_system, None, mem_ctrl))
    ruby_system.snf = snf_list

    for snf in ruby_system.snf:
        network_nodes.append(snf)
        network_cntrls.extend(snf.getNetworkSideControllers())
        assert snf.getAllControllers() == snf.getNetworkSideControllers()
        all_cntrls.extend(snf.getAllControllers())
        mem_dests.extend(snf.getAllControllers())

    if len(other_memories) > 0:
        ruby_system.rom_snf = [
            CHI_SNF_BootMem(ruby_system, None, m) for m in other_memories
        ]
        for snf in ruby_system.rom_snf:
            network_nodes.append(snf)
            network_cntrls.extend(snf.getNetworkSideControllers())
            all_cntrls.extend(snf.getAllControllers())
            mem_dests.extend(snf.getAllControllers())

    # --- DMA / IO request nodes: global, not socket-partitioned -----------
    if len(dma_ports) > 0:
        ruby_system.dma_rni = [
            CHI_RNI_DMA(ruby_system, dma_port, None) for dma_port in dma_ports
        ]
        for rni in ruby_system.dma_rni:
            network_nodes.append(rni)
            network_cntrls.extend(rni.getNetworkSideControllers())
            all_cntrls.extend(rni.getAllControllers())

    if full_system:
        ruby_system.io_rni = CHI_RNI_IO(ruby_system, None)
        network_nodes.append(ruby_system.io_rni)
        network_cntrls.extend(ruby_system.io_rni.getNetworkSideControllers())
        all_cntrls.extend(ruby_system.io_rni.getAllControllers())

    # --- Downstream wiring: unchanged from CHI.py --------------------------
    # A request for a remote-socket address still resolves correctly; it
    # just crosses the slower cross-socket mesh link. This is what makes
    # the result genuine shared-memory NUMA behavior rather than two
    # disconnected islands.
    for rnf in ruby_system.rnf:
        rnf.setDownstream(hnf_dests)
    if len(dma_ports) > 0:
        for rni in ruby_system.dma_rni:
            rni.setDownstream(hnf_dests)
    if full_system:
        ruby_system.io_rni.setDownstream(hnf_dests)
    for hnf in ruby_system.hnf:
        hnf.setDownstream(mem_dests)

    params = chi_defs.NoC_Params
    for cntrl in all_cntrls:
        cntrl.data_channel_size = params.data_width

    ruby_system.network.number_of_virtual_networks = 4
    ruby_system.network.control_msg_size = params.cntrl_msg_size
    ruby_system.network.data_msg_size = params.data_width
    if options.network == "simple":
        ruby_system.network.buffer_size = params.router_buffer_size

    for k in dir(params):
        if not k.startswith("__"):
            setattr(options, k, getattr(params, k))

    if options.topology != "CustomMesh":
        m5.fatal(
            "CHI_dual_socket only supports --topology=CustomMesh "
            "(needs per-socket router placement)"
        )
    topology = create_topology(network_nodes, options)

    return (cpu_sequencers, dram_ctrls, topology)
