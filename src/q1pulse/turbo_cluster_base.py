"""Implementation of TurboCluster that is shared by all qblox-instruments versions."""
import json
import logging
from typing import Any

from qblox_instruments import Cluster, SequencerStatus
from qblox_instruments.ieee488_2 import Ieee488_2


logger = logging.getLogger(__name__)


class _TurboClusterBase(Cluster):
    """
    `TurboCluster` is modified version of `qblox_instruments.Cluster` that speeds up communication
    with a factor 2 to 10.

    TurboCluster is compatible with qblox_instruments v0.17+ and can be used as a drop-in
    replacement for Cluster when Q1Pulse is used.

    Other control code only needs some minor modifications.
    TurboCluster a TCP connection per module and therefore `get_num_system_error(slot)` should be called for
    every module. Or better, `get_system_errors()` should be called to collect the errors for
    all connections with a concurrent operation.
    The status of many sequencers can be requested with the fast concurrent call `get_sequencer_status_multiple`.

    The speedup is realized by:
        * Using a TCP/IP connection per module allowing commands to be sent to multiple modules concurrently.
        * Sending batches of commands and requests to a module and then read the batch of responses.
        * Caching module and sequencer configuration.

    Note:
        `TurboCluster` refers to `TurboClusterLegacy` (turbo_cluster_legacy.py) for qblox-instruments < v1.3.0
        and to `TurboClusterV13` (turbo_cluster_v13.py) for qblox-instruments >= v1.3.0.
    """

    use_configuration_cache = True
    """If true use configuration cache. This makes configuration changes must
    faster, but could fail in scenarios where other Cluster objects can modify the configuration.
    """

    @staticmethod
    def _pop_connection_kwargs(kwargs: dict) -> tuple[Any, Any, Any]:
        """Removes and returns optional arguments debug, port and ports from kwargs.

        Note:
            Optional (positional) arguments port, ports and debug are handled via kwargs.
            There has been changes in the API. This is the easy way to handle it.
        """
        debug = kwargs.pop("debug", None)
        port = kwargs.pop("port", None)
        ports = kwargs.pop("ports", None)
        if port is not None and ports is not None:
            raise ValueError("received conflicting arguments: 'port' and 'ports'")
        return debug, port, ports

    @staticmethod
    def _check_ip_protocol(addr_info) -> None:
        if addr_info.protocol != "ip":
            raise RuntimeError(
                f"Instrument cannot be reached due to invalid IP configuration. "
                f"Use qblox-pnp tool to rectify; serial number is {addr_info.address}"
            )

    def _finish_init(self):
        self._remove_slow_validators()

        # Disable continuous error checking
        self._debug = 2 # Has minimal effect for > v1.1.0. Requires calls to get_system_errors!
        self._init_configuration_cache()

    def _remove_slow_validators(self):
        # TODO: this might not be needed anymore for version >= 0.18
        for slot in range(1, 21):
            module = self.modules[slot-1]
            if module.present():
                for seq in module.sequencers:
                    # remove slow validators
                    seq.sequence._vals = []

    # ----------------------------------------------------------------
    # System error is a state per connection. Therefore TurboCluster has added the optional
    # slot argument to get the error count and message per connection.
    # ----------------------------------------------------------------

    def get_system_error(self, slot: int | None = None) -> str:
        """
        Get system error from queue (see `SCPI <https://www.ivifoundation.org/downloads/SCPI/scpi-99.pdf>`_).

        Parameters
        ----------
        slot : Optional[int]
            Slot number

        Returns
        -------
        str
            System error description string.

        """
        if slot is None:
            return super().get_system_error()
        else:
            return f"slot{slot}: " + self._connections[slot]._read("SYSTem:ERRor:NEXT?")

    def get_num_system_error(self, slot: int | None = None) -> int:
        """
        Get number of system errors (see `SCPI <https://www.ivifoundation.org/downloads/SCPI/scpi-99.pdf>`_).

        Parameters
        ----------
        slot : Optional[int]
            Slot number

        Returns
        -------
        int
            Current number of system errors.

        """
        if slot is None:
            cmm = self._connections.get(None, super())
            return cmm.get_num_system_error()
        else:
            return int(self._connections[slot]._read("SYSTem:ERRor:COUNt?"))

    def _get_error_check_slots(self) -> list[int]:
        """Returns slots to check for errors. 0 is used for the CMM."""
        raise NotImplementedError()

    def _readline(self, conn: Ieee488_2) -> str:
        """Reads a response line without writing a command."""
        raise NotImplementedError()

    def _set_checked(self, slot: int) -> None:
        """Called when all errors of slot have been read."""
        pass

    def get_system_errors(self, exclude: list[int] = []) -> list[str]:
        """
        Returns all the system errors for all connections.
        Error counts are requested simultaneously on all connections to speed up communication.
        Error messages are requested sequentially, because there is no need to hurry when there are errors.

        Note:
            The simultaneous requests save ~1 ms per module
        """
        errors = []
        slots = self._get_error_check_slots()

        for slot in exclude:
            try:
                slots.remove(slot)
            except Exception:
                pass
        cmm = self._connections.get(None, self)

        err_count_request = "SYSTem:ERRor:COUNt?"
        get_error = "SYSTem:ERRor:NEXT?"

        # write all requests
        for slot in slots:
            conn = self._connections.get(slot, cmm)
            conn._write(err_count_request)
        # read all responses
        for slot in slots:
            conn = self._connections.get(slot, cmm)
            # read without writing command.
            response = self._readline(conn).rstrip()
            num_err = int(response)
            for _ in range(num_err):
                error = conn._read(get_error)
                if slot:
                    error = f"slot {slot}: " + error
                errors.append(error)
            self._set_checked(slot)

        return errors

    # ----------------------------------------------------------------
    # Polling the sequencer status for every sequencer in a sequential way takes a lot of time.
    # The method get_sequencer_status_multiple sends all the status requests for all the sequencers and
    # then reads all the responses.
    # ----------------------------------------------------------------

    def get_sequencer_status_multiple(self, sequencers: dict[int, list[int]]) -> tuple[int, int, object]:
        """
        Returns the status for multiple sequencers using parallel requests.
        Parameters
        ----------
        sequencers : dict[int, list[int]]
            Per slot a list with sequencers to request status from.

        Note:
            The simultaneous requests save ~1 ms per sequencer
        """
        results = []
        # write all requests
        for slot, seq_nums in sequencers.items():
            if len(seq_nums) == 0:
                continue
            conn = self._connections[slot]
            for sequencer in seq_nums:
                conn._write(f"SEQuencer{sequencer}:STATE?")

        # read all responses
        for slot, seq_nums in sequencers.items():
            if len(seq_nums) == 0:
                continue
            conn = self._connections[slot]
            for sequencer, status in zip(seq_nums, self._read_sequencer_statuses(conn, len(seq_nums))):
                results.append((slot, sequencer, status))
        return results

    def _read_sequencer_statuses(self, conn: Ieee488_2, n: int) -> list[SequencerStatus]:
        """Reads n sequencer status responses from connection."""
        raise NotImplementedError()

    # --------------------------------------------------------------------------------
    # The following methods are added to cache the sequencer configuration and
    # reduce the amount of configuration requests every time a setting is changed.
    # --------------------------------------------------------------------------------

    def _init_configuration_cache(self):
        self._clear_cache()

    def reset(self):
        self._clear_cache()
        super().reset()

    def _clear_cache(self):
        self._channel_map_cache: dict[tuple[int, int], str] = {}
        self._sequencer_config_cache: dict[tuple[int, int], str] = {}
        self._slot_predistortion_cache: dict[int, str] = {}

    def _set_sequencer_channel_map(
        self, slot: int, sequencer: int, sequencer_channel_map: Any
    ) -> None:
        """
        Set channel map of the indexed sequencer. The channel map consists of a list with two elements representing
        the components of the complex signal to be acquired, each mapping to a list of DAC indices.
        Index i maps to output i+1. If an invalid sequencer index is given or the channel map is not valid,
        an error is set in system error.

        Parameters
        ----------
        slot : int
            slot index.
        sequencer : int
            Sequencer index.
        sequencer_channel_map : Any
            Current Sequencer index Any.

        Returns
        -------
        None

        Raises
        ------
        Exception
            Invalid input parameter type.
        Exception
            An error is reported in system error and debug <= 1.
            All errors are read from system error and listed in the exception.
        """
        if self.use_configuration_cache:
            self._channel_map_cache[(slot, sequencer)] = json.dumps(sequencer_channel_map)
        self._get_scpi()._set_sequencer_channel_map(slot, sequencer, sequencer_channel_map)

    def _get_sequencer_channel_map(self, slot: int, sequencer: int) -> Any:
        """
        Get channel map of the indexed sequencer. The channel map consists of a list with two elements representing
        the components of the complex signal to be acquired, each mapping to a list of DAC indices.
        Index i maps to output i+1. If an invalid sequencer index is given or the channel map is not valid,
        an error is set in system error.

        Parameters
        ----------
        slot : int
            slot index.
        sequencer : int
            Sequencer index.

        Returns
        -------
        Any
            Current Sequencer index.

        Raises
        ------
        Exception
            Invalid input parameter type.
        Exception
            An error is reported in system error and debug <= 1.
            All errors are read from system error and listed in the exception.
        """
        if self.use_configuration_cache:
            try:
                cached_str = self._channel_map_cache[(slot, sequencer)]
                return json.loads(cached_str)
            except KeyError:
                logger.info(f"cache miss channel_map {slot}, {sequencer}")
                pass

            result = self._get_scpi()._get_sequencer_channel_map(slot, sequencer)

            if self.use_configuration_cache:
                self._channel_map_cache[(slot, sequencer)] = json.dumps(result)
            return result
        else:
            return self._get_scpi()._get_sequencer_channel_map(slot, sequencer)

    def _set_sequencer_config(
        self, slot: int, sequencer: int, sequencer_config: Any
    ) -> None:
        """
        Set configuration of the indexed sequencer. The configuration consists of multiple parameters in a JSON format.
        If an invalid sequencer index is given, an error is set in system error.

        Parameters
        ----------
        slot : int
            slot index.
        sequencer : int
            Sequencer index.
        sequencer_config : Any
            Current Configuration struct Any.

        Returns
        -------
        None

        Raises
        ------
        Exception
            Invalid input parameter type.
        Exception
            An error is reported in system error and debug <= 1.
            All errors are read from system error and listed in the exception.
        """

        if self.use_configuration_cache:
            self._sequencer_config_cache[(slot, sequencer)] = json.dumps(sequencer_config)

        self._get_scpi()._set_sequencer_config(slot, sequencer, sequencer_config)

    def _get_sequencer_config(self, slot: int, sequencer: int) -> Any:
        """
        Get configuration of the indexed sequencer. The configuration consists of multiple parameters in a JSON format.
        If an invalid sequencer index is given, an error is set in system error.

        Parameters
        ----------
        slot : int
            slot index.
        sequencer : int
            Sequencer index.

        Returns
        -------
        Any
            Current Configuration struct.

        Raises
        ------
        Exception
            Invalid input parameter type.
        Exception
            An error is reported in system error and debug <= 1.
            All errors are read from system error and listed in the exception.
        """
        if self.use_configuration_cache:
            try:
                cached_str = self._sequencer_config_cache[(slot, sequencer)]
                return json.loads(cached_str)
            except KeyError:
                logger.info(f"cache miss sequencer_config {slot}, {sequencer}")
                pass
            result = self._get_scpi()._get_sequencer_config(slot, sequencer)
            self._sequencer_config_cache[(slot, sequencer)] = json.dumps(result)
            return result
        else:
            return self._get_scpi()._get_sequencer_config(slot, sequencer)

    def _set_pre_distortion_config(self, slot: int, pre_distortion_config: Any) -> None:
        """
        Set pre-distortion configuration. The configuration consists of multiple parameters in a JSON format.
        If the configation does not have the correct format, an error is set in system error..

        Parameters
        ----------
        slot : int
            slot index.
        pre_distortion_config : Any
            Current pre-distortion config Any.

        Returns
        -------
        None

        Raises
        ------
        Exception
            Invalid input parameter type.
        Exception
            An error is reported in system error and debug <= 1.
            All errors are read from system error and listed in the exception.
        """
        if self.use_configuration_cache:
            self._slot_predistortion_cache[slot] = json.dumps(pre_distortion_config)
        self._get_scpi()._set_pre_distortion_config(slot, pre_distortion_config)

    def _get_pre_distortion_config(self, slot: int) -> Any:
        """
        Get pre-distortion configuration. The configuration consists of multiple parameters in a JSON format.
        If the configation does not have the correct format, an error is set in system error..

        Parameters
        ----------
        slot : int
            slot index.

        Returns
        -------
        Any
            Current pre-distortion config.

        Raises
        ------
        Exception
            Invalid input parameter type.
        Exception
            An error is reported in system error and debug <= 1.
            All errors are read from system error and listed in the exception.
        """
        if self.use_configuration_cache:
            try:
                cached_str = self._slot_predistortion_cache[slot]
                return json.loads(cached_str)
            except KeyError:
                logger.info(f"cache miss predistortion {slot}")
                pass
            result = self._get_scpi()._get_pre_distortion_config(slot)
            self._slot_predistortion_cache[slot] = json.dumps(result)
            return result
        else:
            return self._get_scpi()._get_pre_distortion_config(slot)
