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
Same mesh as configs/example/noc_config/dual_socket_2x8.py, but for
--elastic-trace-en runs of configs/example/arm/dual_socket_neoverse_v2.py.

With tracing enabled, every core exists as *two* CPU objects (a fast
NonCachingSimpleCPU used to boot, and a NeoverseV2 swapped in at the
workload's ROI -- see dual_socket_neoverse_v2.py:make_socket_clusters),
so each socket contributes 2x cores_per_socket CHI_RNF nodes instead of
1x. Only CHI_RNF's num_nodes_per_router changes here (16 -> 32 RNFs
total over the same 8 routers/socket-pair); HNF/MN/SNF counts are
unaffected since they don't depend on how many CPU objects exist.
"""

from ruby import CHI_config


class NoC_Params(CHI_config.NoC_Params):
    num_rows = 2
    num_cols = 8
    cross_links = [(3, 4), (4, 3), (11, 12), (12, 11)]
    # Calibrated to AWS Graviton4 (dual-socket Neoverse V2, Chips and Cheese 2024):
    # remote-DRAM penalty +142.5 ns -> ~71 ns per boundary crossing = 142 cycles
    # of the 2 GHz (500 ps) Ruby network; cross-socket read bandwidth ~77 GB/s
    # per direction -> 2 cross links x 19 B/cycle x 2 GHz = 76 GB/s.
    # (Was 30 cycles / default 16 B/cycle = +30 ns, 64 GB/s.)
    # End-to-end remote target 114 + 142.5 = ~257 ns idle (incl. hops and
    # serialization): measured 288 ns with 142, so -37 cycles/crossing.
    cross_link_latency = 105
    # Graviton4 scaled per core (x8/96): 77 GB/s -> ~6.4 GB/s per direction;
    # 2 cross links x 2 B/cycle x 2 GHz = 8 GB/s (closest integer option).
    cross_link_bandwidth_factor = 2


_socket0_core_routers = [1, 2, 9, 10]
_socket1_core_routers = [5, 6, 13, 14]


class CHI_RNF(CHI_config.CHI_RNF):
    class NoC_Params(CHI_config.CHI_RNF.NoC_Params):
        router_list = _socket0_core_routers + _socket1_core_routers
        # 32 RNFs total (2x 8 cores/socket: fast + detailed), 8 routers
        # -> 4 RNFs/router
        num_nodes_per_router = 4


class CHI_HNF(CHI_config.CHI_HNF):
    class NoC_Params(CHI_config.CHI_HNF.NoC_Params):
        router_list = _socket0_core_routers + _socket1_core_routers
        num_nodes_per_router = 1


class CHI_MN(CHI_config.CHI_MN):
    class NoC_Params(CHI_config.CHI_MN.NoC_Params):
        router_list = [8]
        num_nodes_per_router = 1


class CHI_SNF_MainMem(CHI_config.CHI_SNF_MainMem):
    class NoC_Params(CHI_config.CHI_SNF_MainMem.NoC_Params):
        # 2 DDR5 sub-channels per socket (--mem-channels-per-socket 2)
        router_list = [0, 8] + [4, 12]
        num_nodes_per_router = 1


class CHI_SNF_BootMem(CHI_config.CHI_SNF_BootMem):
    class NoC_Params(CHI_config.CHI_SNF_BootMem.NoC_Params):
        router_list = [3]
        num_nodes_per_router = 1


class CHI_RNI_DMA(CHI_config.CHI_RNI_DMA):
    class NoC_Params(CHI_config.CHI_RNI_DMA.NoC_Params):
        router_list = [11]


class CHI_RNI_IO(CHI_config.CHI_RNI_IO):
    class NoC_Params(CHI_config.CHI_RNI_IO.NoC_Params):
        router_list = [15]
