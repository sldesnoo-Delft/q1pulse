"""TurboCluster for qblox-instruments >= v1.3.0."""
from qblox_instruments import SequencerStatus
from qblox_instruments.ieee488_2 import Ieee488_2
from qblox_instruments.pnp import resolve
from qblox_instruments.scpi import Scpi
try:
    # introduced in v1.4.2
    from qblox_instruments.pnp import PortsInfo
except ImportError:
    pass

from q1pulse.turbo_cluster_base import _TurboClusterBase
from q1pulse.util.qblox_version import check_qblox_instrument_version, qblox_version, Version


class TurboClusterV13(_TurboClusterBase):
    """TurboCluster for qblox-instruments >= v1.3.0.

    qblox-instruments v1.3+ already has a connection per module. TurboCluster uses these connections.
    """

    def __init__(
            self,
            name: str,
            identifier: str | None = None,
            **kwargs,  # forwards optional arguments independent of version.
    ):
        check_qblox_instrument_version()
        self._identifier = identifier
        debug, port, ports = self._pop_connection_kwargs(kwargs)

        if qblox_version >= Version("1.4.2"):
            if ports is None:
                ports = port
            match ports:
                case PortsInfo():
                    ports_info = ports
                case int():
                    ports_info = PortsInfo(scpi=ports)
                case None:
                    ports_info = PortsInfo()
                case _:
                    raise TypeError(
                        f"Expected 'ports' to be int, PortsInfo, or None, "
                        f"got {type(ports).__name__} ({ports!r})"
                    )
            addr_info = resolve(identifier, ports_info)
        else:
            addr_info = resolve(identifier)

        self._check_ip_protocol(addr_info)
        self._ip_address = addr_info.address
        self._connections: dict[int | None, Ieee488_2] = {}
        self._clear_cache()

        if qblox_version >= Version("1.4.2"):
            super().__init__(name, identifier, ports, debug=debug, **kwargs)
        else:
            super().__init__(name, identifier, port, debug=debug, **kwargs)

        scpi = self._scpi
        self._connections[None] = super(Scpi, scpi)
        for slot in range(1, 21):
            if self.modules[slot-1].present():
                self._connections[slot] = scpi._slot_connections[slot]

        self._finish_init()

    def _get_error_check_slots(self) -> list[int]:
        # Errors are not tracked per slot. System response is fast enough.
        return [0] + [slot for slot in self._connections.keys() if slot is not None]

    def _readline(self, conn: Ieee488_2) -> str:
        transport = conn._transport
        return transport._run_in_loop(transport.readline())

    def _read_sequencer_statuses(self, conn: Ieee488_2, n: int) -> list[SequencerStatus]:
        transport = conn._transport
        return [
            SequencerStatus.from_scpi_str(transport._run_in_loop(transport.readline()))
            for _ in range(n)
        ]

    def _get_scpi(self):
        return self._scpi
