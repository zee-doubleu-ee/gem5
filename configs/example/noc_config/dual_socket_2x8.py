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
CustomMesh NoC config for a dual-socket system: two 2x4 mesh halves
(mirroring configs/example/noc_config/2x4.py) placed side by side to form
one 2-row x 8-column mesh:

 0 --- 1 --- 2 --- 3   ||   4 --- 5 --- 6 --- 7
 |     |     |     |   ||   |     |     |     |
 8 --- 9 --- 10--- 11  ||   12--- 13--- 14--- 15

Columns 0-3 (routers 0,1,2,3,8,9,10,11) are socket 0. Columns 4-7
(routers 4,5,6,7,12,13,14,15) are socket 1. The only links crossing
between column 3 and column 4 (routers 3<->4 and 11<->12) are marked as
'cross_links' and given an elevated 'cross_link_latency' representing the
physical inter-socket link, which is what makes remote-socket accesses
slower than local ones.

Used with configs/ruby/CHI_dual_socket.py, which builds its node lists
with socket 0's nodes first and socket 1's second for every node type, to
match the router_list orderings below (see CHI_config.NoC_Params /
topologies/CustomMesh.py:distributeNodes for how 'num_nodes_per_router'
partitions a node list contiguously across a router_list).
"""

from ruby import CHI_config


class NoC_Params(CHI_config.NoC_Params):
    num_rows = 2
    num_cols = 8
    # Links crossing the socket 0 / socket 1 boundary (col 3 <-> col 4)
    cross_links = [(3, 4), (4, 3), (11, 12), (12, 11)]
    # Elevated latency (in NoC cycles) for the inter-socket link, versus
    # the default intra-socket router_link_latency of 1 cycle.
    # Calibrated to AWS Graviton4 (dual-socket Neoverse V2, Chips and Cheese 2024):
    # remote-DRAM penalty +142.5 ns -> ~71 ns per boundary crossing = 142 cycles
    # of the 2 GHz (500 ps) Ruby network; cross-socket read bandwidth ~77 GB/s
    # per direction -> 2 cross links x 19 B/cycle x 2 GHz = 76 GB/s.
    # (Was 30 cycles / default 16 B/cycle = +30 ns, 64 GB/s.)
    cross_link_latency = 142
    cross_link_bandwidth_factor = 19


# Per-socket router groups, mirroring the [1, 2, 5, 6] sharing pattern in
# configs/example/noc_config/2x4.py (RNF and HNF share routers; each RNF
# still gets its own zero-latency proxy router, see
# CustomMesh._createRNFRouter).
_socket0_core_routers = [1, 2, 9, 10]
_socket1_core_routers = [5, 6, 13, 14]


class CHI_RNF(CHI_config.CHI_RNF):
    class NoC_Params(CHI_config.CHI_RNF.NoC_Params):
        router_list = _socket0_core_routers + _socket1_core_routers
        # 16 RNFs total (8 cores/socket), 8 routers -> 2 RNFs/router
        num_nodes_per_router = 2


class CHI_HNF(CHI_config.CHI_HNF):
    class NoC_Params(CHI_config.CHI_HNF.NoC_Params):
        router_list = _socket0_core_routers + _socket1_core_routers
        # 8 HNFs total (4/socket), 8 routers -> 1 HNF/router
        num_nodes_per_router = 1


class CHI_MN(CHI_config.CHI_MN):
    class NoC_Params(CHI_config.CHI_MN.NoC_Params):
        # A single, global Misc Node (see CHI_dual_socket.py) placed in
        # socket 0.
        router_list = [8]
        num_nodes_per_router = 1


class CHI_SNF_MainMem(CHI_config.CHI_SNF_MainMem):
    class NoC_Params(CHI_config.CHI_SNF_MainMem.NoC_Params):
        router_list = [0, 8] + [4, 12]
        # 8 main-memory SNFs total (4 channels/socket), 4 routers ->
        # 2 SNFs/router
        num_nodes_per_router = 2


class CHI_SNF_BootMem(CHI_config.CHI_SNF_BootMem):
    class NoC_Params(CHI_config.CHI_SNF_BootMem.NoC_Params):
        # Boot ROM is only served out of socket 0 (see CHI_dual_socket.py).
        router_list = [3]
        num_nodes_per_router = 1


class CHI_RNI_DMA(CHI_config.CHI_RNI_DMA):
    class NoC_Params(CHI_config.CHI_RNI_DMA.NoC_Params):
        router_list = [11]


class CHI_RNI_IO(CHI_config.CHI_RNI_IO):
    class NoC_Params(CHI_config.CHI_RNI_IO.NoC_Params):
        router_list = [15]
