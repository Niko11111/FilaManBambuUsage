"""Printer listeners.

One listener per active printer with driver_key "bambulab". This is the only
module that knows where print events come from. Should the Bambu Lab driver ever
publish a print_complete event on FilaMan's event bus, this module is the single
one that gets replaced. See docs/01_Design.md, section 4.

What runs these listeners, and in which of the four worker processes, is
supervisor.py, and what a report actually means is report.py. This module is the
connection and what it does about what report.py decided.

**The paho callback runs in paho's thread, not in ours.** Every message is
handed over to the tracker's own event loop with ``run_coroutine_threadsafe``,
and everything after that point is ordinary asyncio.

Because the listeners live in one process while the plugin page is answered by
any of the four, their state is written to ``bambu_usage_printer_status`` rather
than kept in memory. The database is the only place all four can see.

Every import that needs SQLAlchemy, Pydantic or the printer library sits inside
the function that uses it, for the same reason as in service.py: the pure parts
of this module, the ones that decide what a report means, stay testable without
a database, without FilaMan and without a printer.

May import: report, service, settings, store, models, threemf, filaman,
diagnostics, bambulabs_api. Must not import router, supervisor or app. Enforced by
tools/check_architecture.py.

"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import rules
from .report import (
    ACTIVE_STATES,
    STATE_FINISH,
    TRANSITION_ENDED_UNSEEN,
    TRANSITION_STARTED,
    Transition,
    active_tray,
    completed_fraction,
    describe_job,
    error_code,
    detect_transition,
    file_to_fetch,
    forget_job,
    left_a_job,
    gcode_state_of,
    is_fault,
    layer_of,
    merge_report,
    progress_of,
    remaining_minutes_of,
    subtask_of,
    total_layers_of,
    tray_now_of,
    tray_tags,
)

if TYPE_CHECKING:  # imported for annotations only
    from .filaman import BambuPrinter

logger = logging.getLogger(__name__)


class TrackerError(RuntimeError):
    """A listener could not be brought up or kept alive."""

# Reconnecting is paho's own job: connect_async plus loop_start retries with a
# growing delay by itself, and one unreachable printer therefore never stalls
# the others. Nothing in this plugin has to schedule that.

# An error message goes into a column of this width, so it is cut to fit rather
# than failing the insert.
MAX_ERROR_LENGTH = 500
# The file an error is about, in a column of this width.
MAX_ERROR_SUBJECT_LENGTH = 255

# Codes for the failures that are not about a 3MF, see threemf.ERROR_INTERNAL_STORAGE
# and its neighbours for the rest. The page says each in the reader's language.
ERROR_REPORT_FAILED = "reportFailed"
ERROR_ASSIGNMENT_FAILED = "assignmentFailed"
ERROR_START_FAILED = "startFailed"
# A print the printer named no file for: its project_file never arrived.
ERROR_NO_FILE = "noFile"

# The failures of the listener itself rather than of one print's file. A 3MF
# fetched afterwards says nothing about them, so it leaves them standing.
LISTENER_ERRORS = frozenset({ERROR_REPORT_FAILED, ERROR_ASSIGNMENT_FAILED, ERROR_START_FAILED})

# How often the slot assignment of a running print is compared against what was
# recorded at its start. A spool that runs empty is swapped in minutes, not in
# seconds, and this costs one small query per slot.
ASSIGNMENT_CHECK_INTERVAL_SECONDS = 30

# A filament backup seen once is confirmed only by a check that follows soon
# after. One that comes much later, after a failed check or a pause in the
# reports, starts over, so a share taken long ago is never split on.
REFILL_CONFIRM_WITHIN_SECONDS = 3 * ASSIGNMENT_CHECK_INTERVAL_SECONDS

# The one request sent on connect, asking the printer for its full state.
# bambulabs_api would send pushall, get_version and upgrade.get_history as one
# bundle, and firmware with Authorization Control answers that bundle with
# HMS_0500-0500-0001-0007 ("MQTT command verification failed") on the printer's
# screen, while a lone pushall passes. The Bambu Lab driver went the same way in
# 2.12.1 (FilaMan issue #258).
PUSHALL_REQUEST = {"pushing": {"command": "pushall"}}

# A printer writes the file of a job a moment after it reports the job, so a
# fetch right at the start can miss a file that is there seconds later. Tried
# this often, this far apart, before the print is recorded without it. The
# numbers are the ones HaspelSync settled on (its issue #179). Only a file not
# found is tried again: a refused connection, a cloud link or the printer's
# internal storage do not mend with a wait, and the print stays unrecorded
# while it waits.
FETCH_ATTEMPTS = 3
FETCH_RETRY_SECONDS = 30

# gcode_state values that matter. PREPARE -> RUNNING marks a local print start.

@dataclass
class PrinterListener:
    """The connection to one printer, and what it has told us so far.

    The printer sends partial updates, so the reported state has to be carried
    along and merged; a single message is rarely complete. Keeping that state on
    the object rather than in a module level dict is the lesson from
    OpenSpoolMan, where PRINTER_STATE and friends are globals mutated from MQTT
    callbacks.
    """

    printer_id: int
    printer_name: str
    host: str
    serial: str
    access_code: str
    sessions: Any
    loop: asyncio.AbstractEventLoop
    connected: bool = False
    last_error: str | None = None
    last_error_code: str | None = None
    last_error_subject: str | None = None
    current_print_id: int | None = None
    current_file_name: str | None = None
    state: dict = field(default_factory=dict)
    client: Any = None
    last_assignment_check: datetime | None = None
    # Each tray_now the running print reported, see diagnostics.TRAYS_SEEN_KEY.
    trays_seen: list[list[Any]] = field(default_factory=list)
    # A filament backup seen once and waiting for the next check to confirm it:
    # row id, the slot moved to, the share of that row's filament at first
    # sight, and when. See _confirmed_refill.
    refill_seen: tuple[int, str, float | None, datetime] | None = None
    # Every report runs as its own task, and acting on one can take a minute
    # (the 3MF download). Without this, the end of a print cancelled within
    # seconds would overtake its own start and leave it "running" for good.
    acting: asyncio.Lock = field(default_factory=asyncio.Lock)

    def describes(self, printer: BambuPrinter) -> bool:
        """Whether this listener still matches how FilaMan knows the printer.

        A changed host or access code means the connection has to be rebuilt,
        not merely relabelled.
        """
        return (self.printer_name, self.host, self.serial, self.access_code) == (
            printer.name,
            printer.host,
            printer.serial,
            printer.access_code,
        )

    async def start(self) -> None:
        """Connect and begin consuming reports.

        bambulabs_api brings the parts that are tedious to get right: implicit
        TLS, the credentials and the subscription to device/<serial>/report. Its
        own request on connect is switched off; _on_connect sends a lone pushall
        instead, see PUSHALL_REQUEST.
        """
        from bambulabs_api import PrinterMQTTClient

        client = PrinterMQTTClient(self.host, self.access_code, self.serial, pushall_on_connect=False)
        client.on_message_handler = self._on_message
        client.on_connect_handler = self._on_connect
        client.on_disconnect_handler = self._on_disconnect

        self.client = client
        client.connect()
        client.start()

        logger.info("printer %s: listener started for %s", self.printer_id, self.host)
        await self.publish_status()

    async def stop(self) -> None:
        """Disconnect and release the connection."""
        if self.client is not None:
            self._disconnect(self.client)

        self.client = None
        self.connected = False
        logger.info("printer %s: listener stopped", self.printer_id)
        await self.publish_status()

    def _disconnect(self, client: Any) -> None:
        """Close the connection to the printer, then end paho's loop.

        bambulabs_api's own stop() only ends the loop and leaves the socket open
        (2.6.6), so every stopped listener would keep a connection at the
        printer, which accepts only a few at a time. Its paho client is reached
        through a private attribute for that reason, with the dependency pinned
        below 3.0.0. Should the name move, the warning says so.
        """
        paho_client = getattr(client, "_client", None)
        if paho_client is None:
            logger.warning("printer %s: cannot reach the MQTT connection to close it", self.printer_id)
        else:
            with contextlib.suppress(OSError, RuntimeError):
                paho_client.disconnect()

        with contextlib.suppress(OSError, RuntimeError):
            client.stop()

    def _on_message(self, mqtt_client: Any, client: Any, userdata: Any, msg: Any) -> None:
        """Hand one report over to our loop. Runs in paho's thread.

        Nothing but parsing happens here. Everything that touches the database
        or the network belongs in the loop, and getting that wrong would block
        paho's thread and stall the connection.
        """
        try:
            payload = json.loads(msg.payload)
        except (TypeError, ValueError):
            logger.warning("printer %s sent a report that is not JSON", self.printer_id)
            return

        if not isinstance(payload, dict):
            return

        asyncio.run_coroutine_threadsafe(self.handle_message(payload), self.loop)

    def note_error(self, exc: BaseException, code: str, subject: str | None = None) -> None:
        """Keep *exc* as the last error: in English for whoever reads the
        diagnostics, as *code* for the page, which says it in its own language.

        A ThreeMFError carries its own code and the file it is about; any other
        failure takes *code* and *subject*.
        """
        from . import threemf

        self.last_error = str(exc)[:MAX_ERROR_LENGTH]
        if isinstance(exc, threemf.ThreeMFError):
            code, subject = exc.code, exc.subject
        self.last_error_code = code
        self.last_error_subject = subject[:MAX_ERROR_SUBJECT_LENGTH] if subject else None

    def _forget_file_error(self) -> None:
        """Clear a failed fetch from the printer line once a later one worked.

        It stood there until the next reconnect, so a print booked normally
        today still showed yesterday's failure. LISTENER_ERRORS stay.
        """
        if self.last_error_code in LISTENER_ERRORS:
            return
        self.last_error = self.last_error_code = self.last_error_subject = None

    def _on_connect(self, printer_client: Any, mqtt_client: Any, *details: Any) -> None:
        """Runs in paho's thread when the printer answered a connection attempt.

        bambulabs_api calls this for a refused attempt too. *details* are paho's
        userdata, flags, reason code and properties; only the reason code is
        read, so a refused attempt sends no request into a closed connection.
        """
        self.connected = True
        self.last_error = self.last_error_code = self.last_error_subject = None
        asyncio.run_coroutine_threadsafe(self.publish_status(), self.loop)

        reason_code = details[2] if len(details) > 2 else None
        if getattr(reason_code, "is_failure", False):
            return
        self._request_full_state(printer_client, mqtt_client)

    def _request_full_state(self, printer_client: Any, mqtt_client: Any) -> None:
        """Ask the printer for its full state, without which we stay blind until
        the next change. Runs in paho's thread.

        A request that does not go out costs nothing but the wait for the next
        report, so it is logged and the connection carries on.
        """
        try:
            outcome = mqtt_client.publish(printer_client.command_topic, json.dumps(PUSHALL_REQUEST))
        except (OSError, RuntimeError, ValueError) as error:
            logger.warning("printer %s: pushall not sent: %s", self.printer_id, error)
            return

        if getattr(outcome, "rc", 0) != 0:
            logger.warning("printer %s: pushall not sent, paho rc %s", self.printer_id, outcome.rc)

    def _on_disconnect(self, *_arguments: Any) -> None:
        """Runs in paho's thread when the connection drops. paho reconnects."""
        self.connected = False
        asyncio.run_coroutine_threadsafe(self.publish_status(), self.loop)

    async def handle_message(self, payload: dict, received_at: datetime | None = None) -> None:
        """Merge one report into the state and act on any transition.

        Catches everything on purpose. This runs detached in the loop, nobody
        awaits the future, and an exception would vanish into it and take this
        printer silently out of service. One printer must never take the others
        down, and it must not disappear quietly either.
        """
        moment = received_at or datetime.now(timezone.utc)

        # Whether a state was ever known, not whether a message was ever seen.
        # The first message can be an unrelated reply that carries no
        # gcode_state, and treating the print that follows as a normal start
        # would book a print this plugin only saw the tail of.
        joined_mid_print = gcode_state_of(self.state) is None

        merged = merge_report(self.state, payload)
        transition = detect_transition(self.state, merged)
        # Here, at merge time, and not once the end is handled: the next job's
        # project_file may arrive while that still runs.
        if left_a_job(self.state, merged):
            merged = forget_job(merged)
        elif transition is not None and transition.kind == TRANSITION_ENDED_UNSEEN:
            # The first state this listener sees. A project_file it got just
            # before belongs to the job about to start, so only what this
            # report itself says about a job is dropped.
            merged = forget_job(merged, carried_by=payload)
        self.state = merged

        # Merging stays outside the lock, so the state always follows the order
        # the reports arrived in. Acting on them waits its turn, in that order.
        async with self.acting:
            await self._act_on(
                transition, joined_mid_print=joined_mid_print, moment=moment, reported=merged
            )

    async def _act_on(
        self,
        transition: Transition | None,
        *,
        joined_mid_print: bool,
        moment: datetime,
        reported: dict,
    ) -> None:
        """Do what one report calls for. Catches everything, see handle_message.

        *reported* is the state as of this report. A start reads its job from
        it, not from self.state, which an end merged while the start waited
        for the lock has already stripped of the job's link and slots.
        """
        if transition is None:
            try:
                await self._watch_assignments(moment)
            except Exception as exc:
                logger.exception("printer %s: watching the assignment failed", self.printer_id)
                self.note_error(exc, ERROR_ASSIGNMENT_FAILED)
            await self._note_tray()
            return

        try:
            if transition.kind == TRANSITION_STARTED:
                await self._begin_print(joined_mid_print, at=moment, reported=reported)
            elif transition.kind == TRANSITION_ENDED_UNSEEN:
                await self._end_unseen_print(transition.gcode_state, at=moment)
            else:
                await self._end_print(transition.gcode_state, at=moment)
        except Exception as exc:
            logger.exception("printer %s: handling a report failed", self.printer_id)
            self.note_error(exc, ERROR_REPORT_FAILED)
            with contextlib.suppress(Exception):
                await self.publish_status()

    async def _begin_print(self, joined_mid_print: bool, at: datetime, reported: dict) -> None:
        """Record a print that is starting, with whatever the 3MF gives us."""
        from . import service, settings
        from .models import STATUS_INCOMPLETE

        job = describe_job(reported)

        async with self.sessions() as db:
            config = await settings.load_settings(db, self.printer_id)

        if not config.tracking_enabled:
            return

        # Fetched outside a session: this reaches over the network and can take
        # the better part of a minute, and holding a database connection open
        # for that would be felt by every other worker on SQLite.
        metadata, status = await self._metadata_for(job)

        if joined_mid_print:
            # The plugin attached in the middle of this print. It is recorded so
            # it does not vanish, and never booked, because how much of it ran
            # before we were listening is unknowable. docs/01_Design.md, 7.
            status = STATUS_INCOMPLETE

        async with self.sessions() as db:
            print_id = await service.start_print(
                db,
                printer_id=self.printer_id,
                file_name=job.file_name,
                print_type=job.print_type,
                metadata=metadata,
                ams_mapping=job.ams_mapping,
                ams_mapping2=job.ams_mapping2,
                subtask_id=job.subtask_id,
                started_at=at,
                status=status,
                tray_tags=self._tray_tags(),
                start_report=self._start_report(reported),
            )

        self.current_print_id = print_id
        self.current_file_name = job.file_name
        self.last_assignment_check = None
        self.trays_seen = []
        self.refill_seen = None
        logger.info(
            "printer %s: print %s started, %s, %d filaments",
            self.printer_id,
            print_id,
            job.file_name,
            len(metadata.filaments),
        )
        await self.publish_status()

    def _start_report(self, reported: dict) -> dict[str, Any] | None:
        """What of the starting report is kept for the diagnostics text.

        Broad on purpose: the report is only ever read back for a question, so
        a shape the snapshot does not expect must cost that text a line and
        never the print, which is recorded in the same step and is what gets
        booked.
        """
        from . import diagnostics

        try:
            return diagnostics.snapshot_of(reported)
        except Exception:
            logger.exception("printer %s: keeping the start report failed", self.printer_id)
            return None

    async def _note_tray(self) -> None:
        """Keep each new tray_now of the running print for the diagnostics text.

        Broad for the same reason as _start_report: this only ever answers a
        question later, so it must never cost the print or the booking.
        """
        if self.current_print_id is None or gcode_state_of(self.state) not in ACTIVE_STATES:
            return
        from . import diagnostics

        tray, slot = tray_now_of(self.state), self._active_slot_index()
        noted = diagnostics.with_tray_seen(self.trays_seen, tray, slot)
        if noted is None:
            return
        # Marked before the write, so a write that keeps failing is tried once
        # per value and not again with every report behind the lock.
        self.trays_seen = noted
        try:
            await self._store_tray_seen(tray, slot)
        except Exception:
            logger.exception("printer %s: keeping the tray in use failed", self.printer_id)

    async def _store_tray_seen(self, tray: int | None, slot: str | None) -> None:
        """Add one tray to what the database holds for the running print.

        Merged with the stored list rather than replaced by the one in memory:
        after a restart in the middle of a print, memory starts empty again.
        """
        from . import diagnostics, store

        async with self.sessions() as db:
            stored = await store.read_start_report(db, self.current_print_id)
            seen = diagnostics.with_tray_seen(diagnostics.trays_seen_in(stored), tray, slot)
            if seen is None:
                return
            await store.add_to_start_report(
                db, self.current_print_id, {diagnostics.TRAYS_SEEN_KEY: seen}
            )
            await db.commit()

    def _active_slot_index(self) -> str | None:
        """Which slot the printer is drawing from, named the way FilaMan does.

        Converted here rather than in report.py, which may not import rules.
        """
        tray = active_tray(self.state)
        return None if tray is None else rules.tray_to_slot_index(tray)

    def _tray_tags(self) -> dict[str, str]:
        """What tag sits in which slot, as the printer last reported it.

        Read out of the state that is merged anyway, so no extra subscription
        and no state of its own. The ids become a slot_index here, where both
        report and rules may be imported; report may not import rules.
        """
        return {
            rules.slot_index(tag.ams_id, tag.tray_id): tag.uuid
            for tag in tray_tags(self.state)
        }

    async def _metadata_for(self, job: PrintJob) -> tuple[Any, str | None]:
        """The 3MF numbers for *job*, fetched only for a print not yet recorded."""
        if await self._already_recorded(job):
            from .threemf import PrintMetadata

            return PrintMetadata(), None
        return await self._fetch_3mf(job)

    async def _already_recorded(self, job: PrintJob) -> bool:
        """Whether *job* is an open print, recorded before this listener existed.

        Taking such a print over needs nothing from its 3MF, the numbers were
        stored when it started. Fetching it again would only fail where the file
        is gone by now, as with a cloud print, and leave a false error behind.
        """
        from . import store

        if not job.subtask_id:
            return False
        async with self.sessions() as db:
            known = await store.find_print_by_subtask(db, self.printer_id, job.subtask_id)
        return known is not None and known.finished_at is None

    async def _fetch_3mf(self, job: PrintJob) -> tuple[Any, str | None]:
        """Fetch and read the 3MF of *job*.

        Returns the metadata and the status to record with it: None for the
        normal case, no_3mf when the file could not be had. A print without its
        numbers still belongs in the history, so this never raises.
        """
        from . import threemf
        from .models import STATUS_NO_3MF

        location = file_to_fetch(job)
        if not location:
            message = f"the printer named no 3MF for '{job.file_name}'"
            logger.warning("printer %s: %s", self.printer_id, message)
            self.note_error(RuntimeError(message), ERROR_NO_FILE, job.file_name)
            return threemf.PrintMetadata(), STATUS_NO_3MF

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "job.3mf"

            try:
                await self._download(location, destination)
                metadata = threemf.parse(destination)
                self._forget_file_error()
                return metadata, None

            except threemf.ThreeMFError as exc:
                logger.warning("printer %s: %s", self.printer_id, exc)
                self.note_error(exc, exc.code)
                return threemf.PrintMetadata(), STATUS_NO_3MF

    async def _download(self, location: str, destination: Path) -> None:
        """Fetch the 3MF, trying again where a later try can succeed.

        Runs while the listener holds its lock, so an end reported meanwhile
        waits for it, as it already waits for a single slow download; it cannot
        overtake the start. See FETCH_ATTEMPTS.
        """
        from . import threemf

        for attempt in range(1, FETCH_ATTEMPTS + 1):
            try:
                await threemf.download(self.host, self.access_code, location, destination)
                return
            except threemf.ThreeMFNotFoundError as exc:
                if attempt == FETCH_ATTEMPTS:
                    raise
                logger.info(
                    "printer %s: 3MF not there yet, trying again in %d s: %s",
                    self.printer_id, FETCH_RETRY_SECONDS, exc,
                )
                await asyncio.sleep(FETCH_RETRY_SECONDS)

    async def _end_print(self, gcode_state: str | None, at: datetime) -> None:
        """Close the running print and let the service decide about booking."""
        from . import service, settings, store
        from .models import STATUS_CANCELLED, STATUS_FAILED, STATUS_FINISHED

        # A fault leaves a code behind, a print somebody stopped does not, or
        # only the one a cancel leaves, see report.is_fault. The code itself is
        # stored with the print either way.
        code = error_code(self.state)
        if gcode_state == STATE_FINISH:
            status = STATUS_FINISHED
        else:
            status = STATUS_FAILED if is_fault(code) else STATUS_CANCELLED

        async with self.sessions() as db:
            print_id = self.current_print_id
            if print_id is None:
                # FilaMan may have restarted in the middle of this print.
                record = await store.find_open_print(db, self.printer_id)
                print_id = int(record.id) if record is not None else None

            if print_id is None:
                logger.info(
                    "printer %s: a print ended that this plugin never saw start", self.printer_id
                )
                return

            config = await settings.load_settings(db, self.printer_id)
            await service.finish_print(
                db,
                print_id,
                status,
                config,
                at,
                completed_fraction=completed_fraction(self.state),
                stopped_at_layer=layer_of(self.state),
                printer_error_code=code,
                total_layers=total_layers_of(self.state),
            )

        logger.info("printer %s: print %s ended as %s", self.printer_id, print_id, status)
        self.current_print_id = None
        self.current_file_name = None
        await self.publish_status()

    async def _end_unseen_print(self, gcode_state: str | None, at: datetime) -> None:
        """Close a print of ours that ended while nobody was listening.

        The plugin was switched off, or FilaMan restarted, while the print ran,
        and the first thing this listener hears is that it is over. The printer
        still reports the job's subtask id, and only a print recorded under that
        id and still open is closed, through the same path as an end that was
        seen: the filament was used either way. Anything else, a print of
        yesterday that was booked long ago or one this plugin never recorded, is
        left alone.

        The end time is when we heard of it, since the printer does not say
        when it finished. docs/01_Design.md, section 7.
        """
        from . import store
        from .models import OPEN_STATUSES

        subtask_id = subtask_of(self.state)
        if subtask_id is None:
            return

        async with self.sessions() as db:
            record = await store.find_print_by_subtask(db, self.printer_id, subtask_id)

        if record is None or record.status not in OPEN_STATUSES or record.finished_at is not None:
            return

        logger.info(
            "printer %s: print %s ended while the plugin was not listening",
            self.printer_id,
            record.id,
        )
        self.current_print_id = int(record.id)
        await self._end_print(gcode_state, at=at)

    async def _watch_assignments(self, at: datetime) -> None:
        """Notice a spool being swapped while the print is running.

        A spool that runs empty gets replaced, and from that moment the print
        draws from a different one. Charging the whole print to either of them is
        wrong, so the filament row is split where the change happened and each
        spool is charged its share.

        Three rules, and each of them is there because of a case that would
        otherwise be got wrong:

        * A slot that currently resolves to nothing is ignored. During a swap the
          tray is briefly empty, and splitting on that would invent a stretch of
          print with no spool at all.
        * A row that had no spool to begin with adopts the one that turned up.
          The assignment usually reaches FilaMan a moment after the print
          started, and that is a late arrival, not a change.
        * A row that was already closed off by an earlier split is left alone.
          It belongs to a part of the print that is over.

        Without a usable progress figure nothing is split. The result would land
        on two spools, and a guess is expensive twice over.
        """
        if self.current_print_id is None:
            return

        # A print that has ended but could not be closed (the booking failed)
        # is still current, and a spool swapped after it must not be charged.
        if gcode_state_of(self.state) not in ACTIVE_STATES:
            return

        if self.last_assignment_check is not None:
            since = (at - self.last_assignment_check).total_seconds()
            if since < ASSIGNMENT_CHECK_INTERVAL_SECONDS:
                return
        self.last_assignment_check = at

        from . import filaman, rules, service, store

        fraction = completed_fraction(self.state)
        layer = layer_of(self.state)
        # Kept apart, because the loop below reuses the name for a share.
        checked_at = at

        async with self.sessions() as db:
            record = await store.get_print(db, self.current_print_id)
            curves = store.decode_layer_shares(record.layer_shares) if record else {}
            # Collected on the way for _watch_refill, which needs the same
            # lookups and would otherwise repeat them.
            open_rows: list[Any] = []
            empty_slots: set[str] = set()

            for row in await store.list_filaments(db, self.current_print_id):
                if row.spent_at is not None or row.to_fraction is not None:
                    continue
                open_rows.append(row)
                if row.slot_index is None:
                    continue

                current = await filaman.resolve_spool_for_slot(
                    db, self.printer_id, row.slot_index
                )
                if current is None:
                    empty_slots.add(row.slot_index)
                    continue
                if current == row.spool_id:
                    continue

                if row.spool_id is None:
                    await store.set_filament_spool(db, int(row.id), current, manual=False)
                    await db.commit()
                    logger.info(
                        "printer %s: slot %s resolved to spool %s after the print had started",
                        self.printer_id,
                        row.slot_index,
                        current,
                    )
                    continue

                # What the print had laid down of this filament, from the
                # gcode where there is a curve and linearly otherwise.
                exact = rules.share_at_layer(curves.get(int(row.filament_id)), layer)
                at = fraction if exact is None else exact

                if at is None:
                    logger.warning(
                        "printer %s: slot %s changed from spool %s to %s, but the progress "
                        "is unknown, so nothing was split",
                        self.printer_id,
                        row.slot_index,
                        row.spool_id,
                        current,
                    )
                    continue

                if await service.split_filament_row(db, int(row.id), at, current):
                    logger.info(
                        "printer %s: slot %s changed from spool %s to %s at %.0f%% of its filament",
                        self.printer_id,
                        row.slot_index,
                        row.spool_id,
                        current,
                        at * 100,
                    )

            refill = self._confirmed_refill(
                open_rows, empty_slots, curves, (fraction, layer), checked_at
            )
            if refill is not None:
                await self._follow_refill(db, *refill)

    def _confirmed_refill(
        self,
        open_rows: list[Any],
        empty_slots: set[str],
        curves: dict[int, list[float]],
        progress: tuple[float | None, int | None],
        checked_at: datetime,
    ) -> tuple[int, str, float | None] | None:
        """A filament backup seen on this check and the one before it, if any.

        _watch_assignments rightly ignores a slot that has run empty, because
        during a swap by hand it is empty for a moment. When the printer's AMS
        backup takes over instead, that slot stays empty and the rest of the
        print draws from another one, which nothing else would ever notice. Left
        alone, the whole print is booked to the empty spool.

        Whether that happened is rules.refilled_row's call. It rests on FilaMan's
        Bambu Lab driver dropping the assignment of a tray that ran out, which it
        did on the X1C on 2026-12-15. Seen once, the finding waits for the next
        check, so a report caught mid change splits nothing; confirmed, it comes
        back as (row id, the slot moved to, the share at first sight).
        """
        fraction, layer = progress
        active = self._active_slot_index()
        row_id = rules.refilled_row(
            [(int(row.id), row.slot_index, row.spool_id is not None) for row in open_rows],
            active,
            empty_slots,
        )
        if row_id is None or active is None:
            self.refill_seen = None
            return None

        seen = self.refill_seen
        if (
            seen is not None
            and seen[:2] == (row_id, active)
            and (checked_at - seen[3]).total_seconds() <= REFILL_CONFIRM_WITHIN_SECONDS
        ):
            self.refill_seen = None
            return row_id, active, seen[2]

        row = next(row for row in open_rows if int(row.id) == row_id)
        exact = rules.share_at_layer(curves.get(int(row.filament_id)), layer)
        self.refill_seen = (row_id, active, fraction if exact is None else exact, checked_at)
        return None

    async def _follow_refill(
        self, db: Any, row_id: int, slot: str, share: float | None
    ) -> None:
        """Split a row where the filament backup took over, onto its new slot.

        The second part takes whatever spool FilaMan has in that slot, or none
        yet, which is then picked up like any late assignment.
        """
        from . import filaman, service

        if share is None:
            logger.warning(
                "printer %s: the filament backup moved row %s to slot %s, but the "
                "progress is unknown, so nothing was split",
                self.printer_id,
                row_id,
                slot,
            )
            return

        spool = await filaman.resolve_spool_for_slot(db, self.printer_id, slot)
        if await service.split_filament_row(db, row_id, share, spool, new_slot_index=slot):
            logger.info(
                "printer %s: the filament backup moved row %s to slot %s, spool %s, "
                "at %.0f%% of its filament",
                self.printer_id,
                row_id,
                slot,
                spool,
                share * 100,
            )

    async def publish_status(self) -> None:
        """Write what this listener knows into the table the page reads."""
        from . import store

        async with self.sessions() as db:
            await store.upsert_printer_status(
                db,
                printer_id=self.printer_id,
                printer_name=self.printer_name,
                connected=self.connected,
                tracking_enabled=True,
                updated_at=datetime.now(timezone.utc),
                current_print_id=self.current_print_id,
                current_file_name=self.current_file_name,
                progress_percent=progress_of(self.state),
                layer_num=layer_of(self.state),
                total_layer_num=total_layers_of(self.state),
                remaining_minutes=remaining_minutes_of(self.state),
                active_slot_index=self._active_slot_index(),
                last_error=self.last_error,
                last_error_code=self.last_error_code,
                last_error_subject=self.last_error_subject,
            )
            await db.commit()
