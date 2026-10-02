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
Dual-socket Neoverse V2 full-system example.

Boots Linux on two sockets of Neoverse V2 cores (configs/common/cores/arm/
neoverse_v2.py), coherent over one CHI Ruby domain shaped like two
locality domains: each socket gets its own address-partitioned LLC/home
node (HNF) group and its own DRAM channels, joined by a mesh whose
cross-socket links are slower than intra-socket links (see
configs/ruby/CHI_dual_socket.py and
configs/example/noc_config/dual_socket_2x8.py). The device tree marks
each CPU and memory range with a NUMA node id and a distance-map, so
Linux reports two real NUMA nodes.

With --elastic-trace-en, every core is actually built *twice*: a fast
NonCachingSimpleCPU used to boot Linux, and a NeoverseV2 (switched_out at
config time) that is swapped in only once the workload's region of
interest (ROI) begins. This is the standard gem5 "fast-forward, then
switch to a detailed model" pattern (see configs/common/Simulation.py's
switch_cpus construction), reused here so that:
  - boot code is never traced (a switched_out CPU never ticks, so the
    ElasticTrace probe attached to the detailed cores never sees boot
    instructions)
  - each core gets its own uniquely-named data dependency trace, fixing
    the same-file-for-all-cpus limitation in configs/common/CpuConfig.py's
    config_etrace() helper, which was never meant for >1 O3 CPU.
The ROI boundary itself is the workload's own m5_work_begin()/
m5_work_end() magic instructions (e.g. GAPBS's gem5-aware builds), which
raise plain "workbegin"/"workend" exit events (src/sim/pseudo_inst.cc) --
this is a low-level mechanism independent of the gem5 standard library, so
it works fine with this classic (non-stdlib) system.

Usage
-----

```
scons build/ARM/gem5.opt

# Dual-socket boot only (no tracing):
./build/ARM/gem5.opt \\
    configs/example/arm/dual_socket_neoverse_v2.py \\
    --kernel=<vmlinux> --disk-image=<disk.img> \\
    --chi-config=configs/example/noc_config/dual_socket_2x8.py \\
    --topology=CustomMesh

# With per-CPU elastic trace / data dependence graph capture over an
# ROI-annotated HPC workload (e.g. GAPBS), boot code excluded:
./build/ARM/gem5.opt \\
    configs/example/arm/dual_socket_neoverse_v2.py \\
    --kernel=<vmlinux> --disk-image=<disk.img> --bootloader=<bootloader> \\
    --script=<readfile_contents.txt> \\
    --chi-config=configs/example/noc_config/dual_socket_2x8.py \\
    --topology=CustomMesh --elastic-trace-en

# Decode a per-cpu data dependency trace to the ASCII dependence graph:
util/decode_inst_dep_trace.py \\
    <outdir>/data_dep_trace.socket0.cpu0.proto.gz dep_graph.socket0.cpu0.txt
```
"""

import argparse
import os
import sys
import time

import m5
from m5.objects import *
from m5.util import addToPath

m5.util.addToPath("../..")

import devices
from common import (
    MemConfig,
    ObjectList,
    SysPaths,
)
from common.cores.arm import neoverse_v2
from network import Network
from ruby import CHI_dual_socket

default_kernel = "vmlinux.arm64"
default_disk = "linaro-minimal-aarch64.img"
default_root_device = "/dev/vda1"


def create_cow_image(name):
    """Helper function to create a Copy-on-Write disk image"""
    image = CowDiskImage()
    image.child.image_file = SysPaths.disk(name)
    return image


def split_mem_ranges(mem_ranges, num_sockets):
    """
    Split a flat list of contiguous AddrRanges into num_sockets equal,
    contiguous, adjacent AddrRanges. Only a single input range is
    supported, which is what the default ArmRubySystem platform provides
    for the memory sizes this script targets.
    """
    assert (
        len(mem_ranges) == 1
    ), "dual-socket split only supports a single platform memory region"
    total = mem_ranges[0]
    assert total.size() % num_sockets == 0
    per_socket = total.size() // num_sockets
    ranges = []
    start = total.start
    for _ in range(num_sockets):
        ranges.append(AddrRange(start, size=per_socket))
        start = start + per_socket
    return ranges


def config_dual_socket_ruby(
    system, cpus_per_socket, mem_ranges_per_socket, args
):
    system.ruby = RubySystem()
    ruby = system.ruby

    (network, IntLinkClass, ExtLinkClass, RouterClass, InterfaceClass) = (
        Network.create_network(args, ruby)
    )
    ruby.network = network

    (cpu_sequencers, dram_ctrls, topology) = CHI_dual_socket.create_system(
        args,
        True,
        system,
        system._dma_ports,
        system.realview.bootmem,
        ruby,
        cpus_per_socket,
        mem_ranges_per_socket,
        args.num_l3caches_per_socket,
        args.mem_channels_per_socket,
    )

    topology.makeTopology(
        args, network, IntLinkClass, ExtLinkClass, RouterClass
    )
    Network.init_network(args, network, InterfaceClass)

    sys_port_proxy = RubyPortProxy(ruby_system=ruby)
    sys_port_proxy.pio_request_port = system.iobus.cpu_side_ports
    system.sys_port_proxy = sys_port_proxy
    system.system_port = system.sys_port_proxy.in_ports

    ruby.clk_domain = SrcClockDomain(
        clock=args.ruby_clock, voltage_domain=system.voltage_domain
    )

    ruby.number_of_virtual_networks = ruby.network.number_of_virtual_networks
    ruby._cpu_ports = cpu_sequencers
    ruby.num_of_sequencers = len(cpu_sequencers)
    system.mem_ctrls = dram_ctrls
    if args.access_backing_store:
        # Ruby only models timing; phys_mem (outside the address map, own
        # backing store) holds the data. Needed for KVM, whose vCPUs read
        # and write guest RAM directly, bypassing the caches: DMA writes
        # must reach the same store. CHI_dual_socket sets kvm_map=False on
        # the DRAM controllers so phys_mem is the only KVM-mapped copy.
        ruby.access_backing_store = True
        ruby.phys_mem = SimpleMemory(
            range=AddrRange(
                mem_ranges_per_socket[0].start,
                end=mem_ranges_per_socket[-1].end,
            ),
            in_addr_map=False,
        )
    if getattr(args, "bank_hash", False):
        for ctrl in dram_ctrls:
            if hasattr(ctrl, "dram"):
                ctrl.dram.bank_xor_hash = True
    if getattr(args, "dram_static_latency", None) is not None:
        for ctrl in dram_ctrls:
            if hasattr(ctrl, "dram"):
                ctrl.static_frontend_latency = args.dram_static_latency
                ctrl.static_backend_latency = args.dram_static_latency
    if getattr(args, "dram_page_policy", None):
        for ctrl in dram_ctrls:
            if hasattr(ctrl, "dram"):
                ctrl.dram.page_policy = args.dram_page_policy

    # Switched-out (detailed, --elastic-trace-en) CPUs must be left with
    # dangling memory ports: at switchCpus() time, BaseCPU::takeOverFrom()
    # (src/cpu/base.cc) and BaseMMU::takeOverFrom() move the active fast
    # CPU's icache/dcache/table-walker bindings over to them, and
    # Port::takeOverFrom() asserts the new port is not already connected.
    # So each detailed core runs on its fast counterpart's sequencer/RNF
    # after the switch; its own RNF stays idle. Port bindings are not
    # serialized, so this doesn't affect checkpoint compatibility.
    all_cpus = cpus_per_socket[0] + cpus_per_socket[1]
    for i, cpu in enumerate(all_cpus):
        if not cpu.switched_out:
            ruby._cpu_ports[i].connectCpuPorts(cpu)

    # This script bypasses configs/ruby/Ruby.py's create_system() wrapper
    # entirely (see CHI_dual_socket.py's docstring for why), so it must
    # redo this one piece of that wrapper itself: without it, every
    # sequencer's PIO passthrough port (used for non-memory addresses,
    # e.g. GIC/UART accesses) is left unconnected, and gem5 aborts the
    # first time a CPU touches a device address
    # (RubyPort::MemResponsePort::recvTimingReq:
    # 'owner.memRequestPort.isConnected()' assertion).
    for cpu_seq in cpu_sequencers:
        cpu_seq.connectIOPorts(system.iobus)


def use_switch_pairs(args):
    """True if every core is built as a fast (boot) + detailed pair."""
    return args.elastic_trace_en or args.fast_detailed or args.kvm_boot


def make_socket_clusters(system, socket_idx, args):
    """
    Build the CPU cluster(s) for one socket.

    Without --elastic-trace-en: a single NeoverseV2 cluster, active from
    the start (previous, simpler behavior of this script).

    With --elastic-trace-en: *two* clusters -- a NonCachingSimpleCPU
    cluster (active, used to boot Linux) and a NeoverseV2 cluster
    (switched_out=True at config time, swapped in only at the workload's
    ROI). The detailed cluster's cpu_id/socket_id are overwritten to
    match their fast-cluster counterparts 1:1, so MPIDR affinity and the
    DTB cpu reg encoding stay identical across the switch -- Linux never
    sees the underlying CPU model change.

    Returns (rnf_cpus, switch_pairs) where rnf_cpus is every cpu object
    that needs a CHI_RNF node on this socket, and switch_pairs is a list
    of (active_cpu, switched_out_cpu) tuples (empty if tracing is off).
    """
    if not use_switch_pairs(args):
        detailed = devices.ArmCpuCluster(
            system,
            args.cores_per_socket,
            args.cpu_freq,
            "1.0V",
            neoverse_v2.NeoverseV2,
            None,
            None,
            None,
        )
        for cpu in detailed.cpus:
            cpu.numa_node_id = socket_idx
        return (list(detailed.cpus), [])

    fast = devices.ArmCpuCluster(
        system,
        args.cores_per_socket,
        args.cpu_freq,
        "1.0V",
        ObjectList.cpu_list.get("ArmV8KvmCPU")
        if args.kvm_boot
        else NonCachingSimpleCPU,
        None,
        None,
        None,
    )
    detailed = devices.ArmCpuCluster(
        system,
        args.cores_per_socket,
        args.cpu_freq,
        "1.0V",
        neoverse_v2.NeoverseV2,
        None,
        None,
        None,
    )

    switch_pairs = []
    for core_idx, (fcpu, dcpu) in enumerate(zip(fast.cpus, detailed.cpus)):
        # Keep MPIDR affinity / DTB reg identical across the switch: the
        # detailed cpu replaces the fast one in place, so it must claim
        # the exact same architectural identity.
        #
        # With --kvm-boot the MPIDR also has to fit the host GICv3's SGI
        # target list (no RSS under KVM): affinity 1 = socket, affinity 0
        # = core within the socket (< 16), rather than the global cpu
        # numbering CpuCluster hands out (aff0 = 16.. for socket 1).
        if args.kvm_boot or args.fast_detailed:
            fcpu.cpu_id = core_idx
            fcpu.socket_id = socket_idx
        dcpu.cpu_id = fcpu.cpu_id
        dcpu.socket_id = fcpu.socket_id
        fcpu.numa_node_id = socket_idx
        dcpu.numa_node_id = socket_idx
        dcpu.switched_out = True

        if args.elastic_trace_en:
            dcpu.traceListener = ElasticTrace(
                instFetchTraceFile=(
                    f"inst_fetch_trace.socket{socket_idx}.cpu{core_idx}.proto.gz"
                ),
                dataDepTraceFile=(
                    f"data_dep_trace.socket{socket_idx}.cpu{core_idx}.proto.gz"
                ),
                depWindowSize=3 * dcpu.numROBEntries,
                traceVirtAddr=args.trace_virt_addr,
            )

        switch_pairs.append((fcpu, dcpu))

    if args.kvm_boot:
        # Interleave fast/detailed so the active (fast) cores' RNFs spread
        # over all four core routers of the socket (both mesh rows), instead
        # of the first 8 RNF slots (= only the first two routers).
        rnf = [c for pair in zip(fast.cpus, detailed.cpus) for c in pair]
        return (rnf, switch_pairs)
    return (list(fast.cpus) + list(detailed.cpus), switch_pairs)


def create(args):
    """Create and configure the system object."""
    from ruby import CHI_config

    if args.clean_evict_nodata:
        CHI_config.CLEAN_EVICT_NODATA = True
    CHI_config.L1_TBES = args.l1_tbes
    CHI_config.L2_TBES = args.l2_tbes
    CHI_config.SEQ_OUTSTANDING = args.seq_outstanding

    if args.script and not os.path.isfile(args.script):
        print(f"Error: Bootscript {args.script} does not exist")
        sys.exit(1)

    platform = ObjectList.platform_list.get(args.machine_type)

    # With --elastic-trace-en, the initially-active cluster is the fast
    # NonCachingSimpleCPU, which requires 'atomic_noncaching'
    # (src/cpu/simple/noncaching.cc's verifyMemoryMode() fatals otherwise).
    # m5.switchCpus() re-derives and flips mem_mode itself at the ROI
    # switch (src/python/m5/simulate.py:switchCpus), based on the
    # switched-in NeoverseV2 cluster's own memory_mode() -- so only this
    # initial value needs to track which cluster boots first.
    mem_mode = "atomic_noncaching" if use_switch_pairs(args) else "timing"

    system = devices.ArmRubySystem(
        args.mem_size,
        platform=platform(),
        mem_mode=mem_mode,
        workload=ArmFsLinux(object_file=SysPaths.binary(args.kernel)),
        readfile=args.script,
    )
    # Without this, m5_work_begin()/m5_work_end() (called by the workload
    # around its ROI) never produce a "workbegin"/"workend" exit-event
    # cause -- run()'s switchCpus() call at the ROI would silently never
    # fire (src/sim/System.py's exit_on_work_items, default False).
    system.exit_on_work_items = True

    # KVM's vGICv3 only accepts a multiple of 32 (<= 1024) interrupt lines,
    # gem5's default of 1020 is rejected. Use the same value on boot and
    # restore so the GIC checkpoint section is identical.
    if args.kvm_boot or args.fast_detailed:
        system.realview.gic.it_lines = 992

    if args.kvm_boot:
        assert args.access_backing_store, "--kvm-boot needs --access-backing-store"
        system.kvm_vm = KvmVM()
        system.release = ArmDefaultRelease.for_kvm()
        # The guest uses the host's in-kernel vGICv3 (a userspace GICv3
        # cannot serve the ICC_* system registers under KVM).
        # MuxingKvmGic syncs its state into the gem5 Gicv3 when draining,
        # so checkpoints restore into the plain (non-KVM) config.

    # Two sockets. Each contributes one (or, with --elastic-trace-en, two)
    # ArmCpuCluster(s) to system.cpu_cluster. CHI needs one flat cpu list
    # per socket (fast+detailed cpus both need a CHI_RNF node -- see
    # CHI_dual_socket.py) plus, when tracing, the (active, switched_out)
    # pairs to hand to m5.switchCpus() at the workload's ROI.
    cpus_per_socket = []
    switch_cpu_list = []
    for socket_idx in range(2):
        rnf_cpus, switch_pairs = make_socket_clusters(system, socket_idx, args)
        cpus_per_socket.append(rnf_cpus)
        switch_cpu_list += switch_pairs
    # ArmCpuCluster.__init__ only records each cluster in system._clusters
    # (plain bookkeeping, see devices.ClusterSystem.addCpuCluster). This
    # assignment is what actually makes every cluster a SimObject child of
    # system so it gets instantiated/simulated.
    #
    # With --kvm-boot the thread (= GIC redistributor frame) order must match
    # KVM's vCPU order, or the guest's per-CPU redistributor addresses point
    # at the wrong (duplicate-affinity) frames once the sim GIC takes over
    # after the switch: list every fast cluster first, then the detailed
    # ones (creation order is fast0, detailed0, fast1, detailed1).
    clusters = list(system._clusters)
    if args.kvm_boot and len(clusters) == 4:
        clusters = [clusters[0], clusters[2], clusters[1], clusters[3]]
    system.cpu_cluster = clusters

    system.pci_devices = [
        PciVirtIO(vio=VirtIOBlock(image=create_cow_image(args.disk_image)))
    ]
    for dev in system.pci_devices:
        system.attach_pci(dev)

    system.connect()

    # Replace the single platform memory range with two adjacent
    # per-socket ranges. This is what actually makes the DTB emit two
    # "memory@" nodes (one per socket) instead of one -- CHI's address
    # partitioning alone would not do this, since it only consumes these
    # ranges internally.
    mem_ranges_per_socket = split_mem_ranges(system.mem_ranges, 2)
    system.mem_ranges = mem_ranges_per_socket
    # Opt-in per-range NUMA ids consumed by ArmSystem.generateDeviceTree
    # (see src/arch/arm/ArmSystem.py), parallel to system.mem_ranges.
    # This also drives the /distance-map node once 2+ distinct ids are
    # in use.
    system.mem_ranges_numa_ids = [0, 1]

    # Optionally shrink socket 1's *effective* (Linux-usable) memory
    # without changing anything about the actual gem5-simulated physical
    # memory layout, CHI address partitioning, or backing store -- so this
    # has zero effect on checkpoint compatibility across different
    # --socket1-effective-gib values. Only the kernel command line
    # differs, and per src/python/m5/simulate.py's instantiate() it is
    # only consumed by initState(), which restore skips in favor of
    # loadState(); it therefore has to be set on the checkpointing boot.
    #
    # This uses the kernel's mem= limit, which arm64 honors by keeping only
    # the lowest N bytes of RAM in ascending address order
    # (arch/arm64/mm/init.c, memblock_mem_limit_remove_map()). Socket 0's
    # range sits below socket 1's, so mem=<socket0 size + effective size>
    # trims exactly the top of socket 1. (x86's memmap=<size>$<addr> was
    # used here originally, but arm64 does not implement it: the kernel
    # logs it as an unknown parameter and ignores it.)
    mem_limit = args.mem_size
    if args.socket1_effective_gib is not None:
        socket0_range, socket1_range = mem_ranges_per_socket
        effective_bytes = args.socket1_effective_gib * (1024**3)
        assert 0 < effective_bytes <= socket1_range.size(), (
            f"--socket1-effective-gib ({args.socket1_effective_gib} GiB) "
            f"must be > 0 and <= socket 1's actual physical size "
            f"({socket1_range.size() // (1024**3)} GiB)"
        )
        assert int(socket0_range.end) == int(socket1_range.start)
        mem_limit = str(int(socket0_range.size()) + effective_bytes)

    config_dual_socket_ruby(
        system, cpus_per_socket, mem_ranges_per_socket, args
    )

    if args.kvm_boot:
        # One event queue (host thread) per vCPU; devices, Ruby and
        # everything below a cpu stay on queue 0. Must come after all
        # child objects (ports, caches, sequencers) exist.
        for i, (fcpu, _) in enumerate(switch_cpu_list):
            for obj in fcpu.descendants():
                obj.eventq_index = 0
            fcpu.eventq_index = 1 + i

    system.realview.setupBootLoader(
        system, SysPaths.binary, args.bootloader if args.bootloader else None
    )

    if args.dtb:
        system.workload.dtb_filename = args.dtb
    else:
        system.workload.dtb_filename = os.path.join(
            m5.options.outdir, "system.dtb"
        )
        system.generateDtb(system.workload.dtb_filename)

    kernel_cmd = [
        "console=ttyAMA0",
        "lpj=19988480",
        "norandmaps",
        f"root={args.root_device}",
        "rw",
        f"mem={mem_limit}",
        # gem5 provides no hardware RNG/timing jitter, so
        # systemd-random-seed.service's entropy wait can stall for a
        # 10-minute (guest-time) job timeout that is effectively
        # unreachable at this configuration's simulated boot rate. Mask
        # it for the guest boot via the standard systemd kernel-cmdline
        # mechanism rather than modifying the shared disk image.
        "systemd.mask=systemd-random-seed.service",
    ]
    if args.extra_kernel_cmdline:
        kernel_cmd.append(args.extra_kernel_cmdline)
    system.workload.command_line = " ".join(kernel_cmd)

    return system, switch_cpu_list


def run(args, system, switch_cpu_list):
    cptdir = m5.options.outdir
    if args.checkpoint:
        print(f"Checkpoint directory: {cptdir}")

    # When restoring, the detailed NeoverseV2 cluster is already switched
    # in immediately after m5.instantiate() (see main()) so it gets a real
    # (Ruby-cache-backed) warmup period across whatever the workload does
    # before its ROI, instead of starting the ROI cache-cold. workbegin
    # must not switch again in that case -- only reset stats so the ROI's
    # measurement window excludes that warmup.
    never_switch = args.restore_no_switch
    already_switched = (
        args.restore is not None and not args.switch_at_roi and not never_switch
    )

    in_roi = False
    workends = 0
    while True:
        if args.progress_ticks and in_roi:
            event = m5.simulate(args.progress_ticks)
            if event.getCause() == "simulate() limit reached":
                print(
                    f"PROGRESS tick {m5.curTick()} host {time.time():.1f}",
                    flush=True,
                )
                m5.stats.dump()
                continue
        else:
            event = m5.simulate()
        cause = event.getCause()

        # gem5-bridge builds of workloads (e.g. the GAPBS in the gem5
        # resources disk images) mark their ROI with m5_hypercall(4/5)
        # rather than the classic m5_work_begin/end pseudo-ops. Map those
        # ids to the same handling (ids from gem5.simulate.exit_handler:
        # 4 = WorkBegin, 5 = WorkEnd).
        if cause == "m5_hypercall instruction encountered":
            hid = event.getHypercallId()
            if hid == 4:
                cause = "workbegin"
            elif hid == 5:
                cause = "workend"
            else:
                print(f"Hypercall {hid} @ {m5.curTick()} (continuing)")
                continue

        if cause == "checkpoint":
            # This script's checkpoints are meant to be resumed via
            # --restore, not continued in the same run: gem5's own
            # memWriteback() is explicitly documented as experimental for
            # continuing simulation afterwards
            # (src/mem/ruby/system/RubySystem.cc). Stop here.
            print("Dropping checkpoint at tick %d" % m5.curTick())
            cpt_dir = os.path.join(m5.options.outdir, "cpt.%d" % m5.curTick())
            m5.checkpoint(os.path.join(cpt_dir))
            print("Checkpoint done. Exiting (restore separately to continue).")
            sys.exit(0)
        elif cause == "workbegin":
            if never_switch:
                print(
                    f"ROI begin @ tick {m5.curTick()}: --restore-no-switch, "
                    f"staying on the fast cores -- resetting stats only"
                )
            elif already_switched:
                print(
                    f"ROI begin @ tick {m5.curTick()}: already on detailed "
                    f"NeoverseV2 cores (switched at restore) -- "
                    f"resetting stats only"
                )
            else:
                print(
                    f"ROI begin @ tick {m5.curTick()}: switching to "
                    f"detailed NeoverseV2 cores"
                    f"{' (elastic trace active from here)' if args.elastic_trace_en else ''}"
                )
                m5.switchCpus(system, switch_cpu_list)
            m5.stats.reset()
            in_roi = True
        elif cause == "workend":
            workends += 1
            if workends < args.workend_count:
                print(
                    f"ROI end @ tick {m5.curTick()}: dumping stats, continuing "
                    f"until workend #{args.workend_count}"
                )
                m5.stats.dump()
                continue
            print(f"ROI end @ tick {m5.curTick()}: dumping stats and exiting")
            m5.stats.dump()
            break
        else:
            print(f"Exit event: {cause} @ {m5.curTick()} (continuing)")

    sys.exit(event.getCode())


def main():
    parser = argparse.ArgumentParser(
        description="Dual-socket Neoverse V2 full-system example (CHI Ruby)"
    )

    parser.add_argument(
        "--dtb", type=str, default=None, help="DTB file to load"
    )
    parser.add_argument("--kernel", type=str, default=default_kernel)
    parser.add_argument("--disk-image", type=str, default=default_disk)
    parser.add_argument("--bootloader", type=str, default=None)
    parser.add_argument("--root-device", type=str, default=default_root_device)
    parser.add_argument(
        "--socket1-effective-gib",
        type=int,
        default=None,
        help="Shrink socket 1's effective (Linux-usable) memory to this "
        "many GiB via the kernel mem= limit, while leaving the "
        "actual gem5-simulated physical memory size/CHI partitioning "
        "for both sockets untouched. Must be <= the socket's actual "
        "size (--mem-size / 2, evenly split).",
    )
    parser.add_argument(
        "--extra-kernel-cmdline",
        type=str,
        default="",
        help="Extra, single-token kernel command-line parameter appended "
        "verbatim.",
    )
    parser.add_argument("--script", type=str, default="")
    parser.add_argument("--cpu-freq", type=str, default="3GHz")
    parser.add_argument("--cores-per-socket", type=int, default=8)
    parser.add_argument("--checkpoint", action="store_true")
    parser.add_argument("--restore", type=str, default=None)
    parser.add_argument(
        "--switch-at-roi",
        action="store_true",
        help="With --restore: stay on the fast cores until the workload's "
        "ROI begins, then switch to NeoverseV2 (cold caches at ROI, but no "
        "detailed simulation of setup such as loading the input).",
    )
    parser.add_argument(
        "--restore-no-switch",
        action="store_true",
        help="Diagnostic: with --restore, stay on the fast cores for the "
        "whole run (never switch to NeoverseV2, not even at the ROI). The "
        "SimObject tree is unchanged, so the same checkpoints load.",
    )
    parser.add_argument(
        "--machine-type",
        type=str,
        choices=ObjectList.platform_list.get_names(),
        default="VExpress_GEM5_Foundation",
    )

    parser.add_argument(
        "--elastic-trace-en",
        action="store_true",
        help="Boot with fast NonCachingSimpleCPU cores, then switch every "
        "core to NeoverseV2 with a per-cpu elastic trace (data dependence "
        "graph) attached once the workload's ROI (m5_work_begin) begins. "
        "Exits at m5_work_end.",
    )
    parser.add_argument(
        "--fast-detailed",
        action="store_true",
        help="Build the fast (boot) + detailed NeoverseV2 cluster pair "
        "(as --elastic-trace-en does) but attach no ElasticTrace "
        "listeners. Use with --switch-at-roi to boot/load on the fast "
        "cores and time only the ROI on the detailed ones.",
    )
    parser.add_argument(
        "--kvm-boot",
        action="store_true",
        help="Use ArmV8KvmCPU (host KVM) as the fast boot cluster instead "
        "of NonCachingSimpleCPU. Implies --fast-detailed and requires "
        "--access-backing-store; uses the host in-kernel GICv3 (state is synced "
        "to the gem5 GIC at checkpoint). Restore WITHOUT --kvm-boot but "
        "with --fast-detailed --access-backing-store.",
    )
    parser.add_argument(
        "--workend-count",
        type=int,
        default=1,
        help="Exit at the Nth workend hypercall (earlier ones dump the ROI "
        "stats and continue), e.g. 2 to let the guest copy out a log file "
        "after the ROI.",
    )
    parser.add_argument(
        "--progress-ticks",
        type=int,
        default=0,
        help="Debug: inside the ROI, simulate in slices of this many "
        "ticks, dumping stats and printing tick/host time per slice.",
    )
    parser.add_argument(
        "--sim-quantum",
        type=str,
        default="1ms",
        help="PDES quantum for --kvm-boot (one event queue per vCPU).",
    )
    parser.add_argument(
        "--trace-virt-addr",
        action="store_true",
        help="With --elastic-trace-en, trace virtual (rather than only "
        "physical) addresses for memory ops in the per-cpu elastic trace.",
    )

    parser.add_argument(
        "--mem-type",
        default="DDR4_2400_16x4",
        choices=ObjectList.mem_list.get_names(),
        help="type of memory to use (per channel)",
    )
    parser.add_argument("--mem-channels-per-socket", type=int, default=4)
    parser.add_argument(
        "--mem-size",
        action="store",
        type=str,
        default="32GiB",
        help="Total physical memory size, split evenly across 2 sockets",
    )
    parser.add_argument("--enable-dram-powerdown", action="store_true")
    parser.add_argument("--access-backing-store", action="store_true")
    parser.add_argument("--l1-tbes", type=int, default=0)
    parser.add_argument("--l2-tbes", type=int, default=0)
    parser.add_argument("--seq-outstanding", type=int, default=0)
    parser.add_argument(
        "--clean-evict-nodata",
        action="store_true",
        help="Private L2s evict clean-Unique lines with a dataless Evict "
        "(not WriteEvictFull), so clean victims do not cross to the home "
        "node's HNF (e.g. over the socket link).",
    )
    parser.add_argument(
        "--dram-static-latency",
        default=None,
        help="Memory controller static front/back-end latency each "
        "(default 10ns), e.g. 12.8ns.",
    )
    parser.add_argument(
        "--dram-page-policy",
        default=None,
        choices=["open", "open_adaptive", "close", "close_adaptive"],
        help="Override the DRAM page policy (DDR5 classes default to "
        "close_adaptive).",
    )

    parser.add_argument("--num-l3caches-per-socket", type=int, default=4)
    parser.add_argument("--l1d_size", type=str, default="64KiB")
    parser.add_argument("--l1i_size", type=str, default="64KiB")
    parser.add_argument("--l2_size", type=str, default="2MiB")
    parser.add_argument("--l3_size", type=str, default="16MiB")
    parser.add_argument("--l1d_assoc", type=int, default=8)
    parser.add_argument("--l1i_assoc", type=int, default=8)
    parser.add_argument("--l2_assoc", type=int, default=8)
    parser.add_argument("--l3_assoc", type=int, default=16)
    parser.add_argument("--cacheline_size", type=int, default=64)
    parser.add_argument("--xor_low_bit", type=int, default=20)
    parser.add_argument("--ruby-clock", type=str, default="2GHz")
    parser.add_argument(
        "--bank-hash",
        action="store_true",
        help="XOR bank hashing in every DRAM controller (DRAMInterface.bank_xor_hash)",
    )
    parser.add_argument(
        "--ss-clear",
        type=int,
        default=0,
        help="O3 store-set clear period (0 = gem5 default)",
    )

    CHI_dual_socket.define_options(parser)
    Network.define_options(parser)
    args = parser.parse_args()

    root = Root(full_system=True)
    system, switch_cpu_list = create(args)
    root.system = system
    if getattr(args, "ss_clear", 0):
        from m5.objects import BaseO3CPU

        for obj in system.descendants():
            if isinstance(obj, BaseO3CPU):
                obj.store_set_clear_period = args.ss_clear

    if args.kvm_boot:
        # the global tick frequency (1 THz default) is only fixed later
        from m5.util import convert

        root.sim_quantum = int(convert.toLatency(args.sim_quantum) * 1e12)

    if args.restore is not None:
        m5.instantiate(args.restore)
        if args.restore_no_switch or args.switch_at_roi:
            print(
                f"Restored @ tick {m5.curTick()}: staying on the fast cores "
                f"({'--switch-at-roi: switching at ROI begin' if args.switch_at_roi else '--restore-no-switch'})"
            )
        elif use_switch_pairs(args) and switch_cpu_list:
            # Switch to the detailed NeoverseV2 cluster right away rather
            # than waiting for the workload's ROI (m5_work_begin): this
            # gives the CPUs' real, Ruby-cache-backed timing model a
            # genuine warmup period across whatever the workload does
            # before the ROI (e.g. GAPBS's graph generation), instead of
            # entering the ROI on a cold cache. Checkpoints from this
            # script are always taken on the fast NonCachingSimpleCPU
            # cluster (see run()'s "checkpoint" cause), so every restore
            # needs this same switch.
            #
            # The first m5.simulate() call is what runs startup() on every
            # SimObject (src/python/m5/simulate.py), and O3's
            # Fetch::startupStage() asserts no thread is active yet. So
            # simulate one tick on the fast cores first (as
            # configs/common/Simulation.py always does before switching),
            # letting startup() run while the O3 cores are still switched
            # out, and only then switch.
            event = m5.simulate(1)
            if event.getCause() != "simulate() limit reached":
                print(
                    f"Warning: pre-switch 1-tick simulate exited with "
                    f"'{event.getCause()}' @ {m5.curTick()}"
                )
            print(
                f"Restored @ tick {m5.curTick()}: switching to detailed "
                f"NeoverseV2 cores now for a warmup period before the ROI"
            )
            m5.switchCpus(system, switch_cpu_list)
    else:
        m5.instantiate()

    run(args, system, switch_cpu_list)


if __name__ == "__m5_main__":
    main()
