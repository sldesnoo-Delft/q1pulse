"""
`TurboCluster` is modified version of `qblox_instruments.Cluster` that speeds up communication
with a factor 2 to 10 for qblox-instruments < v1.3.0.
For versions >= v1.3.0 the speed-up is ~10 t0 20%.

The implementation depends on the version of qblox-instruments:
    * qblox-instruments < v1.3.0: `TurboClusterLegacy` in turbo_cluster_legacy.py
    * qblox-instruments >= v1.3.0: `TurboClusterV13` in turbo_cluster_v13.py
Shared code is in `_TurboClusterBase` in turbo_cluster_base.py.
"""
from q1pulse.util.qblox_version import qblox_version, Version

if qblox_version >= Version("1.3.0"):
    from q1pulse.turbo_cluster_v13 import TurboClusterV13 as TurboCluster
else:
    from q1pulse.turbo_cluster_legacy import TurboClusterLegacy as TurboCluster

__all__ = ["TurboCluster"]
