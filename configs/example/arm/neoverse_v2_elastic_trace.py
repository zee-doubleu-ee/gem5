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
Data dependence graph generation from a Neoverse V2 core, via gem5's
elastic trace probe.

This runs a single NeoverseV2 core (configs/common/cores/arm/neoverse_v2.py)
in SE mode with m5.objects.ElasticTrace attached, which records two
protobuf traces to the output directory:
  - the instruction fetch trace (--inst-trace-file)
  - the data dependency trace (--data-trace-file), which *is* the data
    dependence graph: one record per committed instruction, with edges to
    earlier instructions via program-order (ROB) and register
    dependencies.

Unlike the CpuConfig.config_etrace() helper used by
configs/deprecated/example/se.py, this does not inflate numROBEntries /
LQEntries / SQEntries to oversized values -- that hack exists to avoid
resource-limited stalls polluting the trace when the trace is meant to be
*replayed* with TraceCPU. Here we only want to inspect the dependence
graph of the real Neoverse V2 pipeline, so we keep its authentic ROB/LQ/SQ
sizes.

SE mode is cross-ISA: build/ARM/gem5.opt runs ARM64 binaries in SE mode
regardless of host ISA (gem5 is a functional/syscall emulator, not tied to
the host instruction set) -- see configs/example/arm/fdp_neoverse_v2.py
for another example of this on the same core model.

Usage
-----

```
scons build/ARM/gem5.opt
./build/ARM/gem5.opt \\
    configs/example/arm/neoverse_v2_elastic_trace.py \\
    --workload=hello

# The data dependency trace is written to <outdir>/data_dep_trace.proto.gz
# by default. Decode it to the ASCII dependence graph format (one line per
# instruction, with rob_dep/reg_dep edges to earlier seq_nums):
util/decode_inst_dep_trace.py <outdir>/data_dep_trace.proto.gz dep_graph.txt
```
"""

import argparse

import m5
from m5.objects import ElasticTrace
from m5.util import addToPath

m5.util.addToPath("../..")

from common.cores.arm import neoverse_v2

from gem5.components.boards.simple_board import SimpleBoard
from gem5.components.cachehierarchies.classic.private_l1_private_l2_cache_hierarchy import (
    PrivateL1PrivateL2CacheHierarchy,
)
from gem5.components.memory import SingleChannelDDR3_1600
from gem5.components.processors.base_cpu_core import BaseCPUCore
from gem5.components.processors.base_cpu_processor import BaseCPUProcessor
from gem5.isas import ISA
from gem5.resources.resource import obtain_resource
from gem5.simulate.simulator import Simulator
from gem5.utils.requires import requires

workloads = {
    "hello": "arm-hello64-static",
}

parser = argparse.ArgumentParser(
    description="Generate a Neoverse V2 data dependence graph via elastic "
    "trace."
)
parser.add_argument(
    "--workload",
    type=str,
    default="hello",
    choices=workloads.keys(),
    help="The workload to simulate.",
)
parser.add_argument(
    "--inst-trace-file",
    type=str,
    default="inst_fetch_trace.proto.gz",
    help="Protobuf instruction fetch trace output file name (relative to "
    "the run's output directory).",
)
parser.add_argument(
    "--data-trace-file",
    type=str,
    default="data_dep_trace.proto.gz",
    help="Protobuf data dependency trace output file name -- this is the "
    "data dependence graph (relative to the run's output directory).",
)
parser.add_argument(
    "--start-trace-inst",
    type=int,
    default=0,
    help="Number of committed instructions to skip before tracing starts.",
)
parser.add_argument(
    "--trace-virt-addr",
    action="store_true",
    help="Trace virtual (rather than physical) addresses for memory ops.",
)
args = parser.parse_args()

requires(isa_required=ISA.ARM)

memory = SingleChannelDDR3_1600(size="256MiB")
cache_hierarchy = PrivateL1PrivateL2CacheHierarchy(
    l1d_size="64KiB", l1i_size="64KiB", l2_size="2MiB"
)

neoverse_core = neoverse_v2.NeoverseV2()
neoverse_core.traceListener = ElasticTrace(
    instFetchTraceFile=args.inst_trace_file,
    dataDepTraceFile=args.data_trace_file,
    depWindowSize=3 * neoverse_core.numROBEntries,
    startTraceInst=args.start_trace_inst,
    traceVirtAddr=args.trace_virt_addr,
)

processor = BaseCPUProcessor(cores=[BaseCPUCore(neoverse_core, isa=ISA.ARM)])

board = SimpleBoard(
    clk_freq="3GHz",
    processor=processor,
    memory=memory,
    cache_hierarchy=cache_hierarchy,
)

board.set_se_binary_workload(obtain_resource(workloads[args.workload]))

print(
    f"Running {args.workload} on NeoverseV2 with elastic trace enabled.\n"
    f"Data dependency trace: {args.data_trace_file}"
)

simulator = Simulator(board=board)
simulator.run()

print("Simulation done.")
