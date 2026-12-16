"""TurboCluster for qblox-instruments < v1.3.0."""
import io
import re

try:
    # qblox-instruments < v1.1.0
    from qblox_instruments.scpi import Cluster as ClusterScpi
except ImportError:
    # Qblox-instruments v1.1+
    from qblox_instruments.scpi import Scpi
try:
    from qblox_instruments.native.helpers import Ieee488_2Connection
    _ieee_connection_defined = True
except ImportError:
    _ieee_connection_defined = False

from qblox_instruments import (
    SequencerStatus,
    SequencerStatuses,
    SequencerStates,
    SequencerStatusFlags,
    )
from qblox_instruments.ieee488_2 import Ieee488_2, IpTransport
from qblox_instruments.pnp import resolve

from q1pulse.turbo_cluster_base import _TurboClusterBase
from q1pulse.util.qblox_version import check_qblox_instrument_version, qblox_version, Version


class TurboClusterLegacy(_TurboClusterBase):
    """TurboCluster for qblox-instruments < v1.3.0.

    TurboCluster opens a TCP/IP connection per module and redirects all module commands
    to these connections.
    """

    def __init__(
            self,
            name: str,
            identifier: str | None = None,
            **kwargs,  # forwards optional arguments independent of version.
    ):
        check_qblox_instrument_version()
        self._identifier = identifier
        debug, port, _ = self._pop_connection_kwargs(kwargs)

        addr_info = resolve(identifier)
        self._check_ip_protocol(addr_info)
        self._ip_address = addr_info.address
        self._connections: dict[int | None, Ieee488_2] = {}
        self._needs_check: dict[int, bool] = {}
        self._clear_cache()
        for slot in range(1, 21):
            ip_config = resolve(f"{self._ip_address}/{slot}")
            transport = IpTransport(ip_config.address, ip_config.scpi_port, timeout=5.0)
            self._connections[slot] = Ieee488_2(transport)

        super().__init__(name, identifier, port, debug=debug, **kwargs)

        self._override_transport_calls()
        # SCPI transaction map is added in v0.18 and used for commands with multiple reads like get_acquistion_data
        if hasattr(self, "_scpi_transaction_connection_map"):
            for slot, conn in self._connections.items():
                self._scpi_transaction_connection_map[slot] = Ieee488_2Connection(conn)

        self._finish_init()

    def _override_transport_calls(self):
        if qblox_version >= Version("1.1.0"):
            # qblox-instruments v1.1.0 Cluster has attribute _scpi.
            scpi = self._scpi
            self._connections[None] = super(Scpi, scpi)
            scpi._write = self._write
            scpi._write_bin = self._write_bin
            scpi._read = self._read
            scpi._read_bin = self._read_bin
        else:
            # Cluster version < v1.1.0 and legacy are subclasses Ieee488_2
            self._connections[None] = super(ClusterScpi, self)

    def _write(self, cmd_str):
        conn, cmd = self._get_connection_and_remove_slot(cmd_str)
        conn._write(cmd)
        # logger.debug(f"write {cmd_str}")

    def _write_bin(self, cmd_str, bin_block):
        conn, cmd = self._get_connection_and_remove_slot(cmd_str)
        conn._write_bin(cmd, bin_block)
        # logger.debug(f"write_bin {cmd_str}")

    def _read_bin(self, cmd_str, flush_line_end=True):
        conn, cmd = self._get_connection_and_remove_slot(cmd_str)
        res = conn._read_bin(cmd, flush_line_end)
        # logger.debug(f"read_bin {cmd_str}")
        return res

    def _read(self, cmd_str: str) -> str:
        conn, cmd = self._get_connection_and_remove_slot(cmd_str)
        res = conn._read(cmd)
        # logger.debug(f"read {cmd_str}")
        return res

    def _get_connection_and_remove_slot(self, cmd: str) -> tuple[Ieee488_2, str]:
        if cmd.startswith("SLOT"):
            slot_str, module_cmd = cmd.split(":", maxsplit=1)
            if len(slot_str) > 4:
                try:
                    slot = int(slot_str[4:])
                except ValueError:
                    raise Exception(f"Connect extract slot index from '{cmd}'")
                self._needs_check[slot] = True
                return self._connections[slot], module_cmd

        if None in self._connections:
            # Send to CMM without slot
            return self._connections[None], cmd
        # Cluster version < v1.1.0 and legacy are subclasses of Ieee488_2
        # There are calls to _read in __init__!
        return super(_TurboClusterBase, self), cmd

    def get_num_system_error(self, slot: int | None = None) -> int:
        if slot is not None and not self._needs_check.get(slot, False):
            return 0
        cnt = super().get_num_system_error(slot)
        if slot is not None and cnt == 0:
            self._needs_check[slot] = False
        return cnt

    def _get_error_check_slots(self) -> list[int]:
        return [0] + [slot for slot, check in self._needs_check.items() if check]

    def _readline(self, conn: Ieee488_2) -> str:
        return conn._transport.readline()

    def _set_checked(self, slot: int) -> None:
        self._needs_check[slot] = False

    def _read_sequencer_statuses(self, conn: Ieee488_2, n: int) -> list[SequencerStatus]:
        # Note: makefile creates a buffer. So all responses should be read using the same buffer.
        filereader = conn._transport._socket.makefile()
        statuses = []
        for _ in range(n):
            status_str = filereader.readline()
            if qblox_version < Version("1.2.0"):
                statuses.append(_convert_sequencer_status(status_str))
            else:
                statuses.append(SequencerStatus.from_scpi_str(status_str))
        filereader.close()
        return statuses

    def _get_scpi(self):
        if qblox_version >= Version("1.1.0"):
            return self._scpi
        else:
            return super(_TurboClusterBase, self)


if qblox_version < Version("1.2.0"):
    def _convert_sequencer_status(state_str: str):
        status, state, info_flags, warn_flags, err_flags, log = _parse_sequencer_status(state_str)

        state_tuple = SequencerStatus(
            SequencerStatuses[status],
            SequencerStates[state],
            [SequencerStatusFlags[flag] for flag in info_flags],
            [SequencerStatusFlags[flag] for flag in warn_flags],
            [SequencerStatusFlags[flag] for flag in err_flags],
            log,
        )
        return state_tuple

    def _parse_sequencer_status(full_status_str: str) -> tuple[str, str, list, list, list, list]:
        full_status_list = re.sub(" |-", "_", full_status_str).split(";")

        # STATUS;STATE;INFO_FLAGS;WARN_FLAGS;ERR_FLAGS;LOG
        status = full_status_list[0]  # They are always present
        state = full_status_list[1]  # They are always present

        if full_status_list[2] != "":
            info_flag_list = full_status_list[2].split(",")[:-1]
        else:
            info_flag_list = []

        if full_status_list[3] != "":
            warn_flag_list = full_status_list[3].split(",")[:-1]
        else:
            warn_flag_list = []

        if full_status_list[4] != "":
            err_flag_list = full_status_list[4].split(",")[:-1]
        else:
            err_flag_list = []

        if full_status_list[5] != "":
            log = full_status_list[5]
        else:
            log = []

        return status, state, info_flag_list, warn_flag_list, err_flag_list, log

if not _ieee_connection_defined:

    class Ieee488_2Connection:  # noqa: N801
        """
        Connection class to only expose public read/read_bin/write/write_bin methods.
        """

        def __init__(self, interface: Ieee488_2) -> None:
            if not isinstance(interface, Ieee488_2):
                raise Exception("Oops! Incompatible classes in TurboCluster")
            self._interface = interface

        def read(self, cmd_str: str) -> str:
            return self._interface._read(cmd_str)

        def read_bin(self, cmd_str: str, flush_line_end: bool = True) -> bytes:
            return self._interface._read_bin(cmd_str, flush_line_end)

        def write(self, cmd_str: str) -> None:
            self._interface._write(cmd_str)

        def write_bin(self, cmd_str: str, bin_block: bytes) -> None:
            self._interface._write_bin(cmd_str, bin_block)

        def flush_line_end(self) -> None:
            self._interface._flush_line_end()
