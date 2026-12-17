import json
import logging
import os
import time
import traceback
from collections import defaultdict
from datetime import datetime

from q1pulse.program import Program
from q1pulse.lang.exceptions import Q1InputOverloaded, Q1InternalError
from q1pulse.sequencer.sequencer import SequenceBuilder
from q1pulse.sequencer.control import ControlBuilder
from q1pulse.sequencer.readout import ReadoutBuilder
from q1pulse.turbo_cluster import TurboCluster
from q1pulse.modules.modules import QcmModule, QrmModule, QbloxModule, Sequencer
from q1pulse.modules.sequencer_states import translate_seq_status
from q1pulse.util.delayedkeyboardinterrupt import DelayedKeyboardInterrupt
from q1pulse.util.qblox_version import check_qblox_instrument_version, qblox_version, Version
from q1pulse.util.reduce_snapshot import reduce_snapshot

if qblox_version >= Version("1.3.0"):
    from qblox_instruments.types import AcquisitionEncodingConfig


logger = logging.getLogger(__name__)


class ForcedStopError(Exception):
    """Raised when the only error is a FORCED STOP.
    The Cluster sometimes returns an unexpected FORCED STOP.
    The program can be retried after this error.
    """
    ...


class Q1Instrument:
    verbose = False
    concurrent_communication = True
    ignore_acq_binning_done = False
    retry_after_forced_stop = True
    cache_routing = True

    # Unfortunately the partial acquisition is slower than classical acquisition.
    use_partial_acquisition = False

    # Postpone error checking till the end to save communication overhead.
    # System errors are only reported for SCPI errors. It's higly unlikely to
    # get an error, because everything is already checked in qblox-instruments code.
    # Note since v0.16: Default cluster behavior is like _i_feel_lucky = True.
    _i_feel_lucky = True

    _exception_on_overload = True

    def __init__(self, path=None, add_traceback=True):
        check_qblox_instrument_version()
        self.path = path
        if path is not None:
            logger.info("Instrument upload dir: " + path)
        self.root_instruments = set()
        self.modules: dict[str, QbloxModule] = {}
        self.controllers: dict[str, Sequencer] = {}
        self.readouts: dict[str, Sequencer] = {}
        self._loaded_q1asm: dict[str, dict] = {}
        self._loaded_program: Program | None = None
        self._program_variables_initialized = False
        self._last_started = None
        self._running = False
        # dict[instrument_name, dict[event_id, list[tuple[slot_idx, seq_nr]]]]
        self._cached_routes: dict[str, dict[int, list[tuple[int, int]]]] | None = None
        SequenceBuilder.add_traceback_to_instructions = add_traceback
        self._cluster_debug_disabled = False

    def add_qcm(self, module):
        logger.info(f"Add {module.name}")
        self.modules[module.name] = QcmModule(module)
        self._add_root_instrument(module.root_instrument)

    def add_qrm(self, module):
        logger.info(f"Add {module.name}")
        self.modules[module.name] = QrmModule(module)
        self._add_root_instrument(module.root_instrument)

    def add_control(self, name, module_name, channels, nco_frequency=None, real_mode: bool = False):
        sequencer = self.modules[module_name].get_sequencer(channels)
        sequencer.nco_frequency = nco_frequency
        sequencer.label = name
        sequencer.real_mode = real_mode
        self.controllers[name] = sequencer

    def add_readout(self, name, module_name, out_channels=[],
                    nco_frequency=None, in_channels=[0, 1]):
        module = self.modules[module_name]
        if not isinstance(module, QrmModule):
            raise Exception(f"Module {module_name} is not a QRM")
        sequencer = module.get_sequencer(out_channels)
        sequencer.nco_frequency = nco_frequency
        sequencer.in_channels = in_channels
        sequencer.label = name
        self.readouts[name] = sequencer

    def _add_root_instrument(self, root_instrument):
        self.root_instruments.add(root_instrument)

    def new_program(self, prog_name):
        program_path = os.path.join(self.path, prog_name) if self.path is not None else None
        program = Program(path=program_path)
        for name, seq in self.controllers.items():
            seq_builder = ControlBuilder(name, seq.enabled_paths,
                                         seq.max_output_voltage,
                                         seq.nco_frequency,
                                         isa_version=seq.isa_version)
            program.add_sequence_builder(seq_builder)

        for name, seq in self.readouts.items():
            seq_builder = ReadoutBuilder(name, seq.enabled_paths,
                                         seq.max_output_voltage,
                                         seq.nco_frequency,
                                         isa_version=seq.isa_version)
            program.add_sequence_builder(seq_builder)

        return program

    def save_program(self, program: Program, path: str, save_snapshot: bool = False):
        """Stores program including current settings of the sequence builders,
        like nco_frequency.

        Args:
            program: program to save.
            path: path to store the program.
            save_snapshot: if True save the snapshot of Cluster.
        """
        os.makedirs(path, exist_ok=True)
        config = {}
        for builder in program.sequence_builders.values():
            name = builder.name
            q1asm = program.q1asm(name)
            if q1asm is not None:
                filename = f"q1seq_{name}.json"
                with open(os.path.join(path, filename), "w", encoding="utf-8") as f:
                    json.dump(q1asm, f, indent=1, separators=(",", ":"))
            else:
                filename = None
            sequencer = self.controllers.get(name)
            if sequencer is not None:
                seq_type = "controller"
            else:
                sequencer = self.readouts.get(name)
                seq_type = "readout"
                if sequencer is None:
                    raise Q1InternalError(f"Sequencer {name} not found in instrument")
            module = self.modules[sequencer.module_name]
            builder_config = {
                "instrument": module.root_instrument.name,
                "module": sequencer.module_name,
                "seq_nr": sequencer.seq_nr,
                "seq_type": seq_type,
                "out_channels": sequencer.channels,
                "nco": builder.nco_frequency,
                "real_mode": sequencer.real_mode,
                "paths": builder.enabled_paths,
                "sequence": filename,
                "duration": builder.end_time if q1asm is not None else None,
            }
            for trigger_counter in builder.trigger_counters:
                address = trigger_counter.trigger.address
                builder_config[f"trigger{address}_count_threshold"] = trigger_counter.threshold
                builder_config[f"trigger{address}_threshold_invert"] = trigger_counter.invert

            if seq_type == "readout":
                builder_config["in_channels"] = sequencer.in_channels
                builder_config["integration_length_acq"] = builder.integration_length_acq
                builder_config["thresholded_acq_rotation"] = builder.thresholded_acq_rotation
                builder_config["thresholded_acq_threshold"] = builder.thresholded_acq_threshold
                if builder.trigger:
                    builder_config["thresholded_acq_trigger_address"] = builder.trigger.address
                    builder_config["thresholded_acq_trigger_invert"] = builder.trigger.invert

            if builder.subscribed_event_ids:
                builder_config["fb_event_subscriptions"] = builder.subscribed_event_ids
            # TODO @@@@ add variable information with init info...
            # variables = program.variable_register_mapping.get(name)
            # if variables:
            #     builder_config["variables"] = variables

            config[name] = builder_config

        with open(os.path.join(path, "q1program.json"), "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)

        try:
            for instrument in self.root_instruments:
                filename = f"snapshot_{instrument.name}.json"
                with open(os.path.join(path, filename), "w", encoding="utf-8") as f:
                    snapshot = reduce_snapshot(instrument.snapshot())
                    json.dump(snapshot, f, indent=1, separators=(",", ":"))
        except Exception:
            logger.info("Failed to save snapshot", exc_info=True)

    def run_program(self, program):
        self.start_program(program)
        self.wait_stopped()

    def load_program(self, program):
        # TODO check for background upload else stop if not yet stopped.

        t_start = time.perf_counter()

        sequencers = {**self.controllers, **self.readouts}

        # sort on (seq_num, slot)
        sequencers = dict(sorted(sequencers.items(),
                                 key=lambda kv: (kv[1].seq_nr, self.modules[kv[1].module_name].slot_idx)))

        for name, seq in sequencers.items():
            module = self.modules[seq.module_name]
            with DelayedKeyboardInterrupt("upload sequences"):
                q1asm = program.q1asm(name)
                if q1asm is None:
                    continue
                module.upload(seq.seq_nr, q1asm)

        # TODO Check errors? This gives some delay!

        t = (time.perf_counter() - t_start) * 1000
        logger.info(f"Duration (async) upload: ({t:5.3f}ms)")

        self._loaded_program = program
        self._program_variables_initialized = False

    def _initialize_variables(self):
        if not self._program_variables_initialized:
            program = self._loaded_program
            all_variables = program.list_variables()
            mapping = program.variable_register_mapping
            sequencers = {**self.controllers, **self.readouts}
            for seq_name, seq in sequencers.items():
                init_vars = {
                    var_name: variable
                    for var_name, variable in (all_variables["program"] | all_variables[seq_name]).items()
                    if variable.init_scope == 'load' and variable.initial_value is not None
                }
                if seq_name in mapping:
                    seq_registers = mapping[seq_name]
                    registers = {}
                    for var_name, variable in init_vars.items():
                        reg_value = variable.value2q1asm(variable.initial_value)
                        registers[seq_registers[var_name]] = reg_value
                    if not registers:
                        continue
                    module = self.modules[seq.module_name]
                    with DelayedKeyboardInterrupt("write initial registers"):
                        module.set_sequencer_registers(seq.seq_nr, registers)
        self._program_variables_initialized = True

    def set_variables(self, variables: dict[str, float | int]):
        """Sets variables for the currently loaded program."""

        if self._running:
            self.dump_program(self._last_started, "stop", "Not properly stopped")
            self.stop_program()

        self._initialize_variables()

        # TODO Cleanup !!! => the complicating part is duplicate names in program and sequencer!
        program = self._loaded_program
        all_variables = program.list_variables()
        mapping = program.variable_register_mapping
        sequencers = {**self.controllers, **self.readouts}
        for seq_name, seq in sequencers.items():
            if seq_name in mapping:
                seq_registers = mapping[seq_name]
                registers = {}
                for var_name, value in variables.items():
                    variable = all_variables[seq_name].get(var_name)
                    if variable is None:
                        variable = all_variables["program"].get(var_name)
                    if variable is None:
                        continue
                    reg_value = variable.value2q1asm(value)
                    registers[seq_registers[var_name]] = reg_value

                if not registers:
                    continue
                module = self.modules[seq.module_name]
                with DelayedKeyboardInterrupt("write registers"):
                    module.set_sequencer_registers(seq.seq_nr, registers)

    def get_variables(self,
                      variables: list[str] | None = None,
                      program: Program | None = None,
                      ) -> dict[str, dict[str, float | int]]:
        """Returns the values for names variables per sequencer.
        If the program is not specified, then the currently loaded program is used.
        When background program loading is used, then the correct program should be passed
        as argument.
        """
        # TODO Cleanup !!!
        program = program or self._loaded_program
        all_variables = program.list_variables()
        if variables is None:
            variables = set()
            for seq_name, seq_variables in all_variables.items():
                variables |= seq_variables.keys()
            variables = sorted(variables)

        mapping = program.variable_register_mapping
        res: dict[str, dict[str, float | int]] = {}
        sequencers = {**self.controllers, **self.readouts}
        for seq_name, seq in sequencers.items():
            if seq_name in mapping:
                seq_registers = mapping[seq_name]
                registers = [
                    seq_registers[var_name]
                    for var_name in variables
                    if var_name in seq_registers
                ]
                res[seq_name] = {}
                if not registers:
                    continue
                module = self.modules[seq.module_name]
                with DelayedKeyboardInterrupt("read registers"):
                    reg_values = module.get_sequencer_registers(seq.seq_nr, registers)
                # convert uint to int/float.
                for var_name in variables:
                    variable = all_variables[seq_name].get(var_name)
                    if variable is None:
                        variable = all_variables["program"].get(var_name)
                    if variable is None:
                        continue
                    value = variable.value2python(reg_values[seq_registers[var_name]])
                    res[seq_name][var_name] = value

        return res

    def start_program(self, program):
        self._disable_cluster_debug()

        if self._running:
            self.dump_program(self._last_started, "stop", "Not properly stopped")
            self.stop_program()

        if self._loaded_program is None or program.uuid != self._loaded_program.uuid:
            self.load_program(program)

        self._initialize_variables()
        # Store for debugging / dumping and retries
        self._last_started = program

        t_start = time.perf_counter()

        for instrument in self.root_instruments:
            with DelayedKeyboardInterrupt("check status"):
                check_instrument_status(instrument)

        instruments_with_sequence = set()
        sequencers = {**self.controllers, **self.readouts}
        n_configured = 0

        # sort on (seq_num, slot) for optimal upload performance.
        sequencers = dict(sorted(sequencers.items(),
                                 key=lambda kv: (kv[1].seq_nr, self.modules[kv[1].module_name].slot_idx)))

        for name, seq in sequencers.items():
            t_start_seq = time.perf_counter()
            module = self.modules[seq.module_name]
            with DelayedKeyboardInterrupt("configure sequencers"):
                q1asm = program.q1asm(name)
                self._loaded_q1asm[name] = q1asm
                if q1asm is None:
                    module.disable_seq(seq)
                    module.set_awg_offsets(seq.seq_nr, 0.0, 0.0)
                    logger.debug(f"Sequencer {name} no sequence")
                    continue
                n_configured += 1
                instruments_with_sequence.add(module.root_instrument)
                module.set_label(seq.seq_nr, name)
                module.enable_seq(seq)
                prog_seq = program[name]
                module.set_nco(seq.seq_nr, prog_seq.nco_frequency)
                module.set_real_mode(seq.seq_nr, seq.real_mode)
                if prog_seq.mixer_gain_ratio is not None:
                    module.set_mixer_gain_ratio(seq.seq_nr, prog_seq.mixer_gain_ratio)
                if prog_seq.mixer_phase_offset_degree is not None:
                    module.set_mixer_phase_offset_degree(seq.seq_nr, prog_seq.mixer_phase_offset_degree)
                # configure trigger counters
                for counter in prog_seq.trigger_counters:
                    module.configure_trigger_counter(seq.seq_nr, counter.trigger.address,
                                                     counter.threshold, counter.invert)
            if Q1Instrument.verbose:
                duration = time.perf_counter() - t_start_seq
                logger.debug(f"Configured {name} in {duration*1000.0:3.1f} ms")

        module_scope = {}
        for name, seq in self.readouts.items():
            t_start_seq = time.perf_counter()
            module = self.modules[seq.module_name]
            if not module.enabled(seq.seq_nr):
                continue
            with DelayedKeyboardInterrupt("configure readout"):
                readout = program[name]
                module.thresholded_acq_rotation(seq.seq_nr, readout.thresholded_acq_rotation)
                module.thresholded_acq_threshold(seq.seq_nr, readout.thresholded_acq_threshold)
                module.integration_length_acq(seq.seq_nr, int(readout.integration_length_acq))
                module.nco_prop_delay(seq.seq_nr, int(readout.nco_prop_delay))
                module.delete_acquisition_data(seq.seq_nr)
                scope_mode = readout.scope_mode
                if scope_mode != 'off':
                    if module.name in module_scope:
                        raise Exception(
                            f"Only 1 scope can be configured per QRM. Got {name} and {module_scope[module.name]}.")
                    module_scope[module.name] = name
                    module.set_scope_acq(seq.seq_nr, scope_mode == "average")
                trigger = readout.trigger
                if trigger is not None:
                    module.set_trigger(seq.seq_nr, trigger.address, trigger.invert)
                else:
                    module.set_trigger(seq.seq_nr, None)
                module.set_ttl(
                    seq.seq_nr,
                    readout.ttl_acq_input_select,
                    readout.ttl_acq_threshold,
                    readout.ttl_acq_auto_bin_incr_en
                )

            if Q1Instrument.verbose:
                duration = time.perf_counter() - t_start_seq
                logger.debug(f"Configured QRM {name} in {duration*1000.0:3.1f} ms")

        if qblox_version >= Version("1.2.0"):
            with DelayedKeyboardInterrupt("routing"):
                # TODO handle multiple clusters
                if len(self.root_instruments) > 1:
                    logger.warning("Feedback routing is not yet supported for multiple instruments!!")

                # dict[instrument_name, dict[event_id, list[tuple[slot_idx, seq_nr]]]]
                routes: dict[str, dict[str, list[tuple, tuple]]] = {}
                for event_id, sequencer_names in program.feedback_routing.items():
                    for name in sequencer_names:
                        seq = sequencers[name]
                        module = self.modules[seq.module_name]
                        instrument = module.root_instrument
                        slot_seq = [module.slot_idx, seq.seq_nr]
                        inst_routes = routes.setdefault(instrument.name, {})
                        inst_routes.setdefault(event_id, []).append(slot_seq)

                if not self.cache_routing or self._cached_routes != routes:
                    for instrument in self.root_instruments:
                        instrument.clear_router()
                        inst_routes = routes.get(instrument.name)
                        if inst_routes is None:
                            continue
                        for event_id, seq_list in inst_routes.items():
                            qb_sequencers = []
                            for slot_idx, seq_num in seq_list:
                                qb_sequencer = instrument.modules[slot_idx-1].sequencers[seq_num]
                                qb_sequencers.append(qb_sequencer)
                            instrument.set_cmm_route(event_id, qb_sequencers)
                    self._cached_routes = routes

        try:
            with DelayedKeyboardInterrupt("arm and start"):
                t_start_arm = time.perf_counter()
                # Note: arm per sequencer. Arm on the cluster still gives red leds on the modules.
                for module in self.modules.values():
                    module.arm_sequencers()
                if Q1Instrument.verbose:
                    duration = time.perf_counter() - t_start_arm
                    logger.debug(f"Armed {n_configured} sequencers in {duration*1000.0:3.1f} ms")

                # Error check implicitly waits for the module to process all previous commands.
                # Exclude CMM (slot=0)
                self.check_system_errors(exclude=[0]) # @@@ Might not be needed. Start is per module after all cmds.

                for module in self.modules.values():
                    module.start_sequencers()
                self.check_system_errors()
                self._t_start = time.perf_counter()
                self._running = True
        except Exception as ex:
            self.dump_program(self._last_started, "q1error", "Exception in start", ex)
            raise

        t = (time.perf_counter() - t_start) * 1000
        logger.info(f"Duration upload/start: ({t:5.3f}ms)")

    def wait_stopped(self, timeout_minutes: float = 1):
        try:
            try:
                self._wait_stopped(timeout_minutes)
                retry = False
            except ForcedStopError:
                retry = self.retry_after_forced_stop
            if retry:
                logger.warning("Retrying execution after unexpected 'forced stop'.")
                self.start_program(self._last_started)
                self._wait_stopped(timeout_minutes)
        except KeyboardInterrupt:
            raise
        except Exception as ex:
            logger.error("Exception", exc_info=True)
            self.dump_program(self._last_started, "q1error", "Exception in stop", ex)
            raise
        finally:
            self.stop_program()

    def _wait_stopped(self, timeout_minutes: float = 1):
        # Wait for completion
        errors = {}
        has_critical_errors = False
        forced_stop = False
        active_sequencers: list[tuple[QbloxModule, Sequencer]] = []
        sequencers = {**self.controllers, **self.readouts}
        for name, seq in sequencers.items():
            module = self.modules[seq.module_name]
            if not module.enabled(seq.seq_nr):
                continue
            active_sequencers.append((module, seq))

        statuses = self._get_sequencer_status_multiple(active_sequencers, timeout_minutes)
        for (module, seq), status in zip(active_sequencers, statuses):
            if "ACQ BINNING DONE" in status.debug_msgs:
                module.mark_acq_ready(seq.seq_nr)
            logger.log(status.level, f"Status {module.slot_idx}:{seq.seq_nr} ({seq.label}): {status}")
            if status.state == "Q1_STOPPED":
                logger.warning("Sequencer didn't stop properly: "
                               f"Status {module.slot_idx}:{seq.seq_nr} ({seq.label}): {status}")
            if status.status == "OKAY" and status.state == "STOPPED" and status.errors == ["FORCED STOP"]:
                forced_stop = True
            else:
                has_critical_errors |= status.level >= logging.ERROR
            if status.status != "OKAY" or status.state != "STOPPED" or status.level >= logging.WARNING:
                errors[seq.label] = str(status)
            if status.input_overloaded:
                if Q1Instrument._exception_on_overload:
                    raise Q1InputOverloaded(
                        f"INPUT OVERLOAD on {seq.label}."
                        "\nException can be suppressed with q1pulse.set_exception_on_overload(False)")
                else:
                    print(f"WARNING: input overload on {seq.label}")

        duration = time.perf_counter() - self._t_start
        logger.debug(f"Ready after {duration*1000:.1f} ms")

        if has_critical_errors:
            logger.error("*** Program errors ***")
            for name, state in errors.items():
                logger.error(f"  {name}: {state}")
            raise Exception(f"Q1 failures (see logging):\n {errors}")
        if forced_stop:
            raise ForcedStopError()

    def stop_program(self) -> None:
        with DelayedKeyboardInterrupt("stop sequencers"):
            logger.debug("Stop sequencers")
            # for instrument in self.root_instruments:
            #     instrument.stop_sequencer()
            for module in self.modules.values():
                module.stop_sequencers()

        self._running = False

    def dump_program(
            self,
            program: Program,
            prefix: str = "dump",
            reason: str | None = None,
            exc: Exception | None = None,
    ) -> None:
        now = datetime.now().strftime("%Y%m%d_%H%M%S_%f")

        if isinstance(exc, KeyboardInterrupt):
            prefix = "interrupt"

        path = os.path.join(
            os.path.expanduser("~"),
            ".q1",
            f"{prefix}_{now}",
        )

        os.makedirs(path, exist_ok=True)
        print(f"Writing Cluster program dump to {path}.")
        logger.info(f"Writing Cluster program dump to {path}.")
        if reason is not None or exc is not None:
            with open(os.path.join(path, "dump_reason.txt"), "w") as fp:
                if reason is not None:
                    fp.write(f"{reason}\n")
                if exc is not None:
                    traceback.print_exception(exc, file=fp)

        self.save_program(self._last_started, path, save_snapshot=True)

    def _disable_cluster_debug(self):
        if not self._cluster_debug_disabled and Q1Instrument._i_feel_lucky:
            # Change the debug level to speed up communication.
            # Errors will be checked before start of the sequence.
            for instrument in self.root_instruments:
                if hasattr(instrument, "_debug"):
                    instrument._debug = 2
                if hasattr(instrument, "_scpi"):
                    # qblox-instruments v1.1.0: communication uses `_scpi`
                    instrument._scpi._debug = 2
            self._cluster_debug_disabled = True

    def _get_sequencer_status(self, module, seq_nr, timeout_minutes):
        """Get sequencer status in a interrupt safe way.
        Only intercept the keyboard interrupt during communication,
        not when sleeping.
        """
        expiration_time = time.perf_counter() + timeout_minutes*60.0
        # timeout_poll_res = 0.001
        with DelayedKeyboardInterrupt("check status"):
            status = module.get_sequencer_status(seq_nr, 0.0)
        while (status.state == "RUNNING"
                or status.state == "Q1_STOPPED"
                or status.state == "ARMED"
               ) and time.perf_counter() < expiration_time:
            # time.sleep(timeout_poll_res)
            with DelayedKeyboardInterrupt("check status"):
                status = module.get_sequencer_status(seq_nr, 0.0)
        return status

    def _get_sequencer_status_multiple(
            self,
            active_sequencers: list[tuple[QbloxModule, SequenceBuilder]],
            timeout_minutes):
        """Get sequencer status in a interrupt safe way.
        Only intercept the keyboard interrupt during communication,
        not when sleeping.
        """
        not_ready = ["ARMED", "RUNNING", "Q1_STOPPED"]
        statuses = []
        expiration_time = time.perf_counter() + timeout_minutes*60.0
        # timeout_poll_res = 0.001
        if not Q1Instrument.concurrent_communication:
            for module, seq in active_sequencers:
                statuses.append(self._get_sequencer_status(module, seq.seq_nr, timeout_minutes))
        else:
            statuses = [None]*len(active_sequencers)
            # reverse lookup in statuses
            index: dict[tuple[TurboCluster, int, int], int] = {}
            turbo_sequencers: dict[TurboCluster, dict[QbloxModule, list[int]]] = {}
            # group by instrument. Keep index in list.
            # if not TurboCluster use normal. sequential method.
            for idx, (module, seq) in enumerate(active_sequencers):
                instrument = module.root_instrument
                if not (isinstance(instrument, TurboCluster) or qblox_version >= Version("1.3.0")):
                    statuses[idx] = self._get_sequencer_status(module, seq.seq_nr, timeout_minutes)
                else:
                    module_sequencers = turbo_sequencers.setdefault(instrument, defaultdict(list))
                    module_sequencers[module].append(seq.seq_nr)
                    index[(instrument, module.slot_idx, seq.seq_nr)] = idx

            while any(status is None or status.state in not_ready for status in statuses):
                for instrument, mod_seqs in turbo_sequencers.items():
                    if isinstance(instrument, TurboCluster):
                        # collect sequencers that are not yet ready
                        sequencers = {}
                        for module, seqs in mod_seqs.items():
                            seq_nums = []
                            slot = module.slot_idx
                            for seq_num in seqs:
                                status = statuses[index[(instrument, slot, seq_num)]]
                                if status is None or status.state in not_ready:
                                    seq_nums.append(seq_num)
                            sequencers[slot] = seq_nums

                        try:
                            res = None
                            with DelayedKeyboardInterrupt("check status"):
                                res = instrument.get_sequencer_status_multiple(sequencers)
                        except KeyboardInterrupt:
                            logger.info(f"Interrupted during get_sequencer_status_multiple. Statusses: {res}")
                            raise
                        for slot, seq_num, status in res:
                            status = translate_seq_status(status)
                            statuses[index[(instrument, slot, seq_num)]] = status
                    else:
                        sequencers = []
                        for module, seqs in mod_seqs.items():
                            slot = module.slot_idx
                            for seq_num in seqs:
                                status = statuses[index[(instrument, slot, seq_num)]]
                                if status is None or status.state in not_ready:
                                    sequencers.append((slot, seq_num))

                        try:
                            res = None
                            with DelayedKeyboardInterrupt("check status"):
                                res = instrument.wait_for_sequencers(sequencers, timeout=timeout_minutes)
                        except KeyboardInterrupt:
                            logger.info(f"Interrupted during get_sequencer_status_multiple. Statusses: {res}")
                            raise
                        for (slot, seq_num), status in zip(sequencers, res):
                            status = translate_seq_status(status)
                            statuses[index[(instrument, slot, seq_num)]] = status

                if time.perf_counter() > expiration_time:
                    break
                # if any(status.state in not_ready for status in statuses):
                #     time.sleep(timeout_poll_res)

        return statuses

    def check_system_errors(self, exclude: list[int] = []):
        t_start_check = time.perf_counter()
        errors = []

        for instrument in self.root_instruments:
            if (
                Q1Instrument.concurrent_communication
                and (isinstance(instrument, TurboCluster) or qblox_version >= Version("1.3.0"))
            ):
                if isinstance(instrument, TurboCluster):
                    errors += instrument.get_system_errors(exclude)
                else:
                    # @@@ Unfortunately this misses the errors on the modules!!!
                    while instrument.get_num_system_error() != 0:
                        errors.append(instrument.get_system_error())
            else:
                while instrument.get_num_system_error() != 0:
                    errors.append(instrument.get_system_error())

        if not Q1Instrument.concurrent_communication:
            for module in self.modules.values():
                while module.get_num_system_error() != 0:
                    errors.append(module.get_system_error())

        if len(errors) > 0:
            if Q1Instrument._i_feel_lucky:
                logger.error("You're not lucky. One of the previous calls failed...")
            msg = instrument.name + ":" + "\n".join(errors)
            logger.error(msg)
            raise RuntimeError(msg)

        if Q1Instrument.verbose:
            duration = time.perf_counter() - t_start_check
            logger.debug(f"Checked errors in {duration*1000.0:3.1f} ms")

    def get_acquisition_bins(self, sequencer_name, acq_name):
        if qblox_version >= Version("1.3.0") and Q1Instrument.use_partial_acquisition:
            acq_encoding = AcquisitionEncodingConfig.iq_normalized_only()
            acq_data = self._get_acquisitions(sequencer_name, acq_name, acq_encoding)
        else:
            acq_data = self._get_acquisitions(sequencer_name, acq_name)
        if acq_data is None:
            return None
        return acq_data["acquisition"]["bins"]

    def get_scope_data(self, sequencer_name: str):
        acq_data = self._get_acquisitions(sequencer_name, "_scope", store_scope=True)
        if acq_data is None:
            return None
        return acq_data["acquisition"]["scope"]

    def _get_acquisitions(self, sequencer_name, acq_name, store_scope=False, acq_encoding=None):
        seq = self.readouts[sequencer_name]
        q1asm = self._loaded_q1asm[sequencer_name]
        if q1asm is None or len(q1asm["acquisitions"]) == 0:
            logger.warning(f"No acquisitions for {sequencer_name}")
            return None
        module = self.modules[seq.module_name]
        if self.ignore_acq_binning_done:
            finished = module.get_acquisition_status(seq.seq_nr, 0)
            if not finished:
                logger.info("Acquisition not finished (according to QRM)")
        else:
            # check if module is ready.
            timeout = 0.1  # wait max 6 s.
            finished = module.get_acquisition_status(seq.seq_nr, timeout)
            if not finished:
                logger.error("Acquisition not finished (according to QRM)")
        if store_scope:
            module.store_scope_data(seq.seq_nr, acq_name)
        with DelayedKeyboardInterrupt("get_acquisitions"):
            if qblox_version >= Version("1.3.0"):
                return module.get_acquisitions(seq.seq_nr, acq_name, acq_encoding)
            else:
                return module.get_acquisitions(seq.seq_nr, acq_name)

    def get_input_ranges(self, sequencer_name):
        """ Returns input range for both channels of sequencer.
        Value is in Vpp.

        NOTE:
            When demodulation is enabled the amplitude is internally divided by
            sqrt(2).
        """
        seq = self.readouts[sequencer_name]
        module = self.modules[seq.module_name]
        if module.pulsar.is_rf_type:
            att_db = module.pulsar.in0_att.cache()
            in_range = 1.0 * 10**(att_db/20)
            in_range = (in_range, in_range)
        else:
            in0_gain = module.pulsar.in0_gain.cache()
            in1_gain = module.pulsar.in1_gain.cache()
            in_range = tuple(
                1.0 * 10**(-dB/20)
                for dB in [in0_gain, in1_gain])
        return in_range


def set_exception_on_overload(enable: bool):
    """
    Setting set_exception_on_overload to False suppresses Exception
    when the QRM input is overloaded.
    """
    Q1Instrument._exception_on_overload = enable


def check_instrument_status(instrument, print_status=False):
    t = time.perf_counter()
    sys_state = instrument.get_system_status()
    if Q1Instrument.verbose:
        d = time.perf_counter() - t
        logger.debug(f"Status {sys_state.status} {d*1000:.1f} ms")

    if sys_state.status != "OKAY":
        if getattr(instrument, "is_dummy", False):
            print(f"Status (Dummy) {instrument.name}:", sys_state)
        elif instrument.get_idn()["serial_number"] == "whatever":
            # looks like dummy cluster
            print(f"Status (Dummy) {instrument.name}:", sys_state)
        else:
            raise Exception(f"{instrument.name} status not OKAY: {sys_state}")
