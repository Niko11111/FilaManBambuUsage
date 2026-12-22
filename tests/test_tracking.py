"""Whole print courses through supervisor, tracker and service, on a real database.

What is faked is only what lives outside this plugin: the MQTT client, the 3MF
download and FilaMan's spool service. Everything in between runs for real on
SQLite, which is what these tests are for: the plugin switch and an end that
nobody saw are about how the parts work together, not about any one of them.

The scaffolding follows the tests akira69 wrote for pull request #2.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bambu_usage import filaman, supervisor
from bambu_usage.threemf import FilamentInfo, PrintMetadata, ThreeMFError, ThreeMFNotFoundError
from bambu_usage import threemf, tracker
from bambu_usage.tracker import PrinterListener

from ._support import HAS_TEST_DEPENDENCIES

if HAS_TEST_DEPENDENCIES:
    from sqlalchemy import Boolean, Column, MetaData, String, Table, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from bambu_usage import models, settings, store, views
    from bambu_usage.schemas import PluginSettings

    # The one FilaMan table the plugin reads here, reduced to the two columns
    # filaman.is_plugin_active touches.
    host_metadata = MetaData()
    installed_plugins = Table(
        "installed_plugins",
        host_metadata,
        Column("plugin_key", String, primary_key=True),
        Column("is_active", Boolean, nullable=False),
    )

PRINTER_ID = 1
SPOOL_BY_SLOT = {"0-0": 7, "0-1": 8}
GRAMS_BY_SPOOL = [(7, 10.0), (8, 20.0)]


class FakePaho:
    """The paho client inside, recording what is done to the connection."""

    def __init__(self):
        self.calls = []
        self.published = []

    def publish(self, topic, payload):
        self.published.append((topic, json.loads(payload)))
        return SimpleNamespace(rc=0)

    def disconnect(self):
        self.calls.append("disconnect")

    def loop_stop(self):
        self.calls.append("loop_stop")


class FakeMQTT:
    """Stands in for bambulabs_api.PrinterMQTTClient. Reports are fed by hand."""

    def __init__(self, host, access_code, serial, **options):
        self.running = False
        self.options = options
        self.command_topic = f"device/{serial}/request"
        self._client = FakePaho()

    def connect(self):
        pass

    def start(self):
        self.running = True

    def stop(self):
        # What bambulabs_api 2.6.6 does: the loop ends, the socket stays open.
        self._client.loop_stop()
        self.running = False


@unittest.skipUnless(HAS_TEST_DEPENDENCIES, "needs sqlalchemy, aiosqlite and pydantic")
class TrackingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{directory}/test.sqlite")
        self.addAsyncCleanup(self.engine.dispose)
        await models.ensure_tables(self.engine)
        async with self.engine.begin() as db:
            await db.run_sync(host_metadata.create_all)
            await db.execute(
                installed_plugins.insert().values(plugin_key=filaman.PLUGIN_KEY, is_active=True)
            )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as db:
            await settings.save_settings(
                db, PluginSettings(printer_id=PRINTER_ID, tracking_enabled=True)
            )
            await db.commit()

        self.owner = supervisor._Supervisor()
        self.owner.sessions = self.sessions
        self.owner.loop = asyncio.get_running_loop()
        self.consumptions = []
        self.fetched = []

        printer = filaman.BambuPrinter(PRINTER_ID, "X1C", "printer.local", "serial", "code")
        for patch in (
            mock.patch.object(supervisor, "_supervisor", self.owner),
            mock.patch.dict(sys.modules, {
                "app.models.plugin": SimpleNamespace(InstalledPlugin=installed_plugins.c),
                "bambulabs_api": SimpleNamespace(PrinterMQTTClient=FakeMQTT),
            }),
            mock.patch.object(filaman, "list_bambu_printers", return_value=[printer]),
            mock.patch.object(filaman, "resolve_spool_for_slot", side_effect=self.resolve_spool),
            mock.patch.object(filaman, "load_spool", side_effect=self.load_spool),
            mock.patch.object(filaman, "record_consumption", side_effect=self.record_consumption),
            mock.patch.object(PrinterListener, "_fetch_3mf", side_effect=self.fetch_3mf),
        ):
            stack.enter_context(patch)

    async def resolve_spool(self, db, printer_id, slot_index):
        return SPOOL_BY_SLOT.get(slot_index)

    async def load_spool(self, db, spool_id):
        return SimpleNamespace(id=spool_id)

    async def record_consumption(self, db, spool, grams, at, note=None):
        await db.commit()
        self.consumptions.append((spool.id, grams))

    async def fetch_3mf(self, job):
        self.fetched.append(job)
        return PrintMetadata(filaments=[
            FilamentInfo(filament_id=1, material="PLA", used_g=10),
            FilamentInfo(filament_id=2, material="PLA", used_g=20),
        ]), None

    async def switch_plugin(self, active):
        """Flip FilaMan's switch and let one reconciliation round see it."""
        async with self.sessions() as db:
            await db.execute(installed_plugins.update().values(is_active=active))
            await db.commit()
        await supervisor.refresh_printers()

    async def report(self, state, subtask_id="job-1", **fields):
        """Feed one printer report to the current listener."""
        listener = self.owner.listeners[PRINTER_ID]
        await listener.handle_message({"print": {
            "gcode_state": state,
            "subtask_id": subtask_id,
            "subtask_name": f"{subtask_id}.3mf",
            "ams_mapping": [0, 1],
            **fields,
        }})

    async def start_print(self):
        await supervisor.refresh_printers()
        await self.report("IDLE")
        await self.report("RUNNING")

    async def prints(self):
        async with self.sessions() as db:
            return (await db.execute(select(models.prints_table))).all()

    async def test_a_start_keeps_the_report_the_diagnostics_text_shows(self):
        await supervisor.refresh_printers()
        await self.report("IDLE")
        await self.report(
            "RUNNING",
            url="https://cdn.example.invalid/Cube.3mf?Signature=secret",
            ams_mapping2=[{"ams_id": 0, "slot_id": 0}, {"ams_id": 0, "slot_id": 1}],
        )
        print_id = (await self.prints())[0].id

        with mock.patch.object(filaman, "installed_versions", return_value=("2.7.0", "2.13.0")):
            async with self.sessions() as db:
                text = await views.print_diagnostics(db, print_id)
                overview = await views.overview_diagnostics(db)
                missing = await views.print_diagnostics(db, print_id + 1)

        self.assertIn("3MF from     https://cdn.example.invalid/Cube.3mf", text)
        self.assertIn('ams_mapping2 [{"ams_id":0,"slot_id":0},{"ams_id":0,"slot_id":1}]', text)
        self.assertIn("Filament 1   PLA", text)
        self.assertNotIn("secret", text)
        self.assertIn("Printer X1C (id 1)", overview)
        self.assertIn(f"#{print_id} ", overview)
        self.assertIsNone(missing)

    async def test_each_tray_of_a_running_print_reaches_the_diagnostics(self):
        # The X1C of print #30 (2026-12-02): 255 while loading, then 128 for
        # the AMS HT. Repeats are kept once, the start report stays whole.
        await supervisor.refresh_printers()
        await self.report("IDLE")
        await self.report("RUNNING", ams={"tray_now": "255"})
        for tray in ("255", "128", "128"):
            await self.report("RUNNING", ams={"tray_now": tray})
        print_id = (await self.prints())[0].id

        with mock.patch.object(filaman, "installed_versions", return_value=("2.7.0", "2.13.0")):
            async with self.sessions() as db:
                text = await views.print_diagnostics(db, print_id)

        self.assertIn("trays seen   255 -> 255-254, 128 -> 128-0", text)
        self.assertIn("tray_now     255\n", text)

    async def test_a_restart_mid_print_keeps_the_trays_already_seen(self):
        await supervisor.refresh_printers()
        await self.report("IDLE")
        await self.report("RUNNING", ams={"tray_now": "255"})
        await self.report("RUNNING", ams={"tray_now": "255"})
        await self.report("RUNNING", ams={"tray_now": "128"})
        # What a restart leaves in memory: nothing.
        self.owner.listeners[PRINTER_ID].trays_seen = []
        await self.report("RUNNING", ams={"tray_now": "129"})
        print_id = (await self.prints())[0].id

        async with self.sessions() as db:
            stored = await store.read_start_report(db, print_id)

        self.assertEqual(
            stored["trays_seen"], [[255, "255-254"], [128, "128-0"], [129, "129-0"]]
        )

    async def test_an_ams_ht_in_the_flat_mapping_alone_reaches_its_slot(self):
        # An X1C without ams_mapping2 names the AMS HT 128 in the flat list.
        await supervisor.refresh_printers()
        await self.report("IDLE")
        await self.report("RUNNING", ams_mapping=[0, 128])

        async with self.sessions() as db:
            rows = (await db.execute(
                select(models.filament_table.c.slot_index).order_by(models.filament_table.c.filament_id)
            )).scalars().all()

        self.assertEqual(rows, ["0-0", "128-0"])

    async def test_an_ams_ht_slot_reaches_the_filament_rows(self):
        # The listener has to hand ams_mapping2 on. The flat mapping is left
        # without the AMS HT here, so only ams_mapping2 can name its slot.
        await supervisor.refresh_printers()
        await self.report("IDLE")
        await self.report(
            "RUNNING",
            ams_mapping=[0, -1],
            ams_mapping2=[{"ams_id": 0, "slot_id": 0}, {"ams_id": 128, "slot_id": 0}],
        )

        async with self.sessions() as db:
            rows = (await db.execute(
                select(models.filament_table.c.slot_index).order_by(models.filament_table.c.filament_id)
            )).scalars().all()

        self.assertEqual(rows, ["0-0", "128-0"])

    async def report_at(self, at, **fields):
        """Feed one running report at a moment of the test's choosing."""
        listener = self.owner.listeners[PRINTER_ID]
        await listener.handle_message({"print": {
            "gcode_state": "RUNNING",
            "subtask_id": "job-1",
            "subtask_name": "job-1.3mf",
            "ams_mapping": [0, 1],
            **fields,
        }}, received_at=at)

    async def filament_rows(self):
        async with self.sessions() as db:
            return (await db.execute(
                select(models.filament_table).order_by(models.filament_table.c.id)
            )).all()

    async def test_the_filament_backup_moves_the_rest_to_the_tray_it_took(self):
        # Print #37 (2026-12-15) in short: slot 0-0 runs out at 40 per cent and
        # the printer carries on from the AMS HT, where FilaMan knows spool 9.
        await self.start_print()
        start = datetime.now(timezone.utc)
        await self.report_at(start, ams={"tray_now": "0"}, mc_percent=10)

        with mock.patch.dict(SPOOL_BY_SLOT, {"0-0": None, "128-0": 9}):
            await self.report_at(start + timedelta(seconds=40), ams={"tray_now": "128"}, mc_percent=40)
            await self.report_at(start + timedelta(seconds=80), ams={"tray_now": "128"}, mc_percent=41)

        first = [row for row in await self.filament_rows() if row.filament_id == 1]
        self.assertEqual([row.slot_index for row in first], ["0-0", "128-0"])
        self.assertEqual([row.spool_id for row in first], [7, 9])
        # Split where the change was first seen, not where it was confirmed.
        self.assertEqual([row.to_fraction for row in first], [0.4, None])
        self.assertAlmostEqual(first[0].estimated_grams + first[1].estimated_grams, 10.0)

    async def test_a_backup_tray_without_a_spool_still_takes_the_rest(self):
        # The empty spool must stop being charged even where FilaMan knows no
        # spool in the new slot yet; that one is assigned later or by hand.
        await self.start_print()
        start = datetime.now(timezone.utc)
        await self.report_at(start, ams={"tray_now": "0"}, mc_percent=10)

        with mock.patch.dict(SPOOL_BY_SLOT, {"0-0": None}):
            await self.report_at(start + timedelta(seconds=40), ams={"tray_now": "128"}, mc_percent=40)
            await self.report_at(start + timedelta(seconds=80), ams={"tray_now": "128"}, mc_percent=41)

        first = [row for row in await self.filament_rows() if row.filament_id == 1]
        self.assertEqual([row.slot_index for row in first], ["0-0", "128-0"])
        self.assertEqual([row.spool_id for row in first], [7, None])

    async def test_one_report_of_a_foreign_tray_splits_nothing(self):
        # The slot stays empty throughout; only the tray goes back.
        await self.start_print()
        start = datetime.now(timezone.utc)
        await self.report_at(start, ams={"tray_now": "0"}, mc_percent=10)

        with mock.patch.dict(SPOOL_BY_SLOT, {"0-0": None, "128-0": 9}):
            await self.report_at(start + timedelta(seconds=40), ams={"tray_now": "128"}, mc_percent=40)
            await self.report_at(start + timedelta(seconds=80), ams={"tray_now": "0"}, mc_percent=41)
            await self.report_at(start + timedelta(seconds=120), ams={"tray_now": "128"}, mc_percent=42)

        self.assertEqual(len(await self.filament_rows()), 2)

    async def test_a_sighting_long_ago_is_not_confirmed(self):
        # A gap in the checks starts over, and the split lands at the sighting
        # that was confirmed, not at the stale one.
        await self.start_print()
        start = datetime.now(timezone.utc)
        await self.report_at(start, ams={"tray_now": "0"}, mc_percent=10)

        with mock.patch.dict(SPOOL_BY_SLOT, {"0-0": None, "128-0": 9}):
            await self.report_at(start + timedelta(seconds=40), ams={"tray_now": "128"}, mc_percent=40)
            await self.report_at(start + timedelta(seconds=240), ams={"tray_now": "128"}, mc_percent=50)
            self.assertEqual(len(await self.filament_rows()), 2)
            await self.report_at(start + timedelta(seconds=280), ams={"tray_now": "128"}, mc_percent=51)

        first = [row for row in await self.filament_rows() if row.filament_id == 1]
        self.assertEqual([row.to_fraction for row in first], [0.5, None])

    async def test_a_tray_number_that_names_no_tray_splits_nothing(self):
        # 254 is no AMS tray; translated blindly it would be slot "63-2".
        await self.start_print()
        start = datetime.now(timezone.utc)
        with mock.patch.dict(SPOOL_BY_SLOT, {"0-0": None}):
            for step in range(3):
                await self.report_at(
                    start + timedelta(seconds=40 * step), ams={"tray_now": "254"}, mc_percent=10 + step
                )

        self.assertEqual(len(await self.filament_rows()), 2)

    async def test_a_multicolour_print_changing_trays_splits_nothing(self):
        # One of its slots reads empty meanwhile, so only the rule that the
        # print's own slots are never foreign keeps it whole.
        await self.start_print()
        start = datetime.now(timezone.utc)
        with mock.patch.dict(SPOOL_BY_SLOT, {"0-0": None}):
            for step, tray in enumerate(("0", "1", "1", "1")):
                await self.report_at(
                    start + timedelta(seconds=40 * step), ams={"tray_now": tray}, mc_percent=10 + step
                )

        self.assertEqual(len(await self.filament_rows()), 2)

    async def test_a_report_the_snapshot_cannot_read_still_records_the_print(self):
        with mock.patch("bambu_usage.diagnostics.snapshot_of", side_effect=ValueError("odd")):
            with self.assertLogs("bambu_usage.tracker", level="ERROR"):
                await self.start_print()

        prints = await self.prints()
        self.assertEqual(len(prints), 1)
        self.assertIsNone(prints[0].start_report)

    async def test_a_switched_off_plugin_starts_no_listener(self):
        await self.switch_plugin(False)
        self.assertEqual(supervisor.watched_printers(), 0)

    async def test_switching_off_closes_the_listener_and_keeps_the_settings(self):
        await supervisor.refresh_printers()
        self.assertEqual(supervisor.watched_printers(), 1)

        await self.switch_plugin(False)

        self.assertEqual(supervisor.watched_printers(), 0)
        async with self.sessions() as db:
            self.assertTrue((await settings.load_settings(db, PRINTER_ID)).tracking_enabled)

    async def test_a_plugin_without_a_row_counts_as_switched_on(self):
        # A hand copied development install has no row. Never tracking there
        # without a word would be the harder fault to find.
        async with self.sessions() as db:
            await db.execute(installed_plugins.delete())
            await db.commit()
        await supervisor.refresh_printers()
        self.assertEqual(supervisor.watched_printers(), 1)

    async def test_a_print_running_across_off_and_on_is_booked_once_at_its_end(self):
        await self.start_print()
        await self.switch_plugin(False)
        await self.switch_plugin(True)

        # The new listener joins the print in the middle and takes it over.
        await self.report("RUNNING", mc_percent=70)
        await self.report("FINISH", mc_percent=100)

        prints = await self.prints()
        self.assertEqual(len(prints), 1)
        self.assertEqual(prints[0].status, models.STATUS_FINISHED)
        self.assertEqual(self.consumptions, GRAMS_BY_SPOOL)

    async def test_a_closed_listener_disconnects_before_its_loop_ends(self):
        # Seen on the X1C: switched off, the old connection stayed open with
        # 146 KB nobody read. Every off and on would leave one more behind.
        await supervisor.refresh_printers()
        client = self.owner.listeners[PRINTER_ID].client

        await self.switch_plugin(False)

        self.assertEqual(client._client.calls, ["disconnect", "loop_stop"])

    async def test_connecting_sends_a_lone_pushall(self):
        # The library's bundle of pushall, get_version and upgrade.get_history
        # put HMS_0500-0500-0001-0007 on an X1C's screen at every connect.
        await supervisor.refresh_printers()
        listener = self.owner.listeners[PRINTER_ID]
        client = listener.client

        # The status write _on_connect schedules is not what this is about, and
        # left running it would outlive the test's database.
        with mock.patch.object(listener, "publish_status", new=mock.AsyncMock()):
            listener._on_connect(client, client._client, None, None, 0, None)
            await asyncio.sleep(0)

        self.assertEqual(client.options, {"pushall_on_connect": False})
        self.assertEqual(
            client._client.published,
            [("device/serial/request", {"pushing": {"command": "pushall"}})],
        )

    async def test_a_refused_connection_sends_nothing(self):
        await supervisor.refresh_printers()
        listener = self.owner.listeners[PRINTER_ID]
        client = listener.client
        refused = SimpleNamespace(is_failure=True)

        with mock.patch.object(listener, "publish_status", new=mock.AsyncMock()):
            listener._on_connect(client, client._client, None, None, refused, None)
            await asyncio.sleep(0)

        self.assertEqual(client._client.published, [])

    async def test_taking_a_print_over_fetches_no_3mf(self):
        # A cloud print's file is gone from the printer by then, and the failed
        # fetch showed as an error on a print that was perfectly fine.
        await self.start_print()
        await self.switch_plugin(False)
        await self.switch_plugin(True)

        await self.report("RUNNING", mc_percent=70)

        self.assertEqual(PrinterListener._fetch_3mf.call_count, 1)
        self.assertIsNone(self.owner.listeners[PRINTER_ID].last_error)

    async def test_a_print_that_ended_while_switched_off_is_booked_on_return(self):
        await self.start_print()
        await self.switch_plugin(False)
        await self.switch_plugin(True)

        await self.report("FINISH", mc_percent=100)

        prints = await self.prints()
        self.assertEqual(prints[0].status, models.STATUS_FINISHED)
        self.assertIsNotNone(prints[0].finished_at)
        self.assertEqual(self.consumptions, GRAMS_BY_SPOOL)

    async def test_a_print_that_ended_during_a_restart_is_booked(self):
        # A fresh listener, as after a FilaMan restart, whose first report
        # already says the print is over. Before 1.0.0 the print stayed
        # "running" for good and could not even be booked by hand.
        await self.start_print()
        await supervisor._drop_listener(PRINTER_ID)
        await supervisor.refresh_printers()

        await self.report("FINISH", mc_percent=100)

        self.assertEqual((await self.prints())[0].status, models.STATUS_FINISHED)
        self.assertEqual(self.consumptions, GRAMS_BY_SPOOL)

    async def test_a_print_cancelled_while_switched_off_ends_as_cancelled(self):
        # Whether it is then booked is the spend_on_cancel setting's business,
        # exactly as for a cancel somebody saw.
        await self.start_print()
        await self.switch_plugin(False)
        await self.switch_plugin(True)

        await self.report("FAILED", mc_percent=40)

        self.assertEqual((await self.prints())[0].status, models.STATUS_CANCELLED)

    async def test_a_cancel_on_the_display_is_no_fault(self):
        # Print #51 on 2026-12-19: cancelled on the X1C a minute in, and the
        # printer left 0300400C behind. Before 1.2.0 that read as "failed".
        await self.start_print()

        await self.report("FAILED", print_error=50348044)

        ended = (await self.prints())[0]
        self.assertEqual(ended.status, models.STATUS_CANCELLED)
        self.assertEqual(ended.printer_error_code, 50348044)

    async def test_a_print_without_its_3mf_keeps_how_it_ended(self):
        # Filling it in afterwards has to know whether it ran to the end, and
        # its status keeps saying that the 3MF was missing.
        PrinterListener._fetch_3mf.side_effect = None
        PrinterListener._fetch_3mf.return_value = (PrintMetadata(), models.STATUS_NO_3MF)
        await self.start_print()

        await self.report("FINISH", layer_num=395, total_layer_num=395, mc_percent=100)

        ended = (await self.prints())[0]
        self.assertEqual(ended.status, models.STATUS_NO_3MF)
        self.assertEqual(ended.ended_as, models.STATUS_FINISHED)
        self.assertEqual(ended.total_layers, 395)
        self.assertIsNotNone(ended.finished_at)
        self.assertEqual(self.consumptions, [])

    async def test_a_print_booked_long_ago_is_not_booked_again(self):
        # After every restart the printer still reports yesterday's job as
        # finished, under the same subtask id.
        await self.start_print()
        await self.report("FINISH")
        self.assertEqual(self.consumptions, GRAMS_BY_SPOOL)

        await self.switch_plugin(False)
        await self.switch_plugin(True)
        await self.report("FINISH")

        self.assertEqual(self.consumptions, GRAMS_BY_SPOOL)

    async def test_a_print_superseded_while_nobody_listened_is_closed(self):
        # Job 1 ended while the plugin was off, and job 2 already runs when it
        # is back. Job 1 must not stay "running" for good.
        await self.start_print()
        await self.switch_plugin(False)
        await self.switch_plugin(True)

        await self.report("RUNNING", subtask_id="job-2")

        by_job = {row.subtask_id: row for row in await self.prints()}
        self.assertEqual(by_job["job-1"].status, models.STATUS_END_UNSEEN)
        self.assertIsNotNone(by_job["job-1"].finished_at)
        self.assertEqual(by_job["job-2"].status, models.STATUS_INCOMPLETE)
        self.assertEqual(self.consumptions, [])

    async def test_expired_history_is_deleted_once_a_day(self):
        now = datetime.now(timezone.utc)
        await self.start_print()
        await self.report("FINISH")
        async with self.sessions() as db:
            await db.execute(
                models.prints_table.update().values(started_at=now - timedelta(days=400))
            )
            await db.commit()

        self.assertEqual(await supervisor.purge_history_if_due(now), 1)
        self.assertEqual(await self.prints(), [])
        # Booked stays booked: tidying the history does not refill a spool.
        self.assertEqual(self.consumptions, GRAMS_BY_SPOOL)

        await self.start_print()
        async with self.sessions() as db:
            await db.execute(
                models.prints_table.update().values(started_at=now - timedelta(days=400))
            )
            await db.commit()
        self.assertEqual(await supervisor.purge_history_if_due(now + timedelta(hours=1)), 0)
        self.assertEqual(len(await self.prints()), 1)

    async def test_an_end_does_not_overtake_its_own_start(self):
        # Cancelled within seconds, while the 3MF is still on its way. Each
        # report is its own task, and the end must wait for the start.
        download_done = asyncio.Event()
        fetch = self.fetch_3mf

        async def slow_fetch(job):
            await download_done.wait()
            return await fetch(job)

        await supervisor.refresh_printers()
        await self.report("IDLE")
        with mock.patch.object(PrinterListener, "_fetch_3mf", side_effect=slow_fetch):
            start = asyncio.create_task(self.report("RUNNING"))
            end = asyncio.create_task(self.report("FINISH"))
            await asyncio.sleep(0)
            download_done.set()
            await asyncio.gather(start, end)

        prints = await self.prints()
        self.assertEqual(len(prints), 1)
        self.assertEqual(prints[0].status, models.STATUS_FINISHED)
        self.assertEqual(self.consumptions, GRAMS_BY_SPOOL)

    async def raw(self, **fields):
        """Feed a report as it is, without the fields self.report adds."""
        await self.owner.listeners[PRINTER_ID].handle_message({"print": fields})

    async def test_a_job_whose_announcement_never_came_takes_nothing_from_the_last(self):
        # Prints #16 and #17 of a user's X1C, 2026-12-20/21: #17 came from Bambu
        # Studio, but its project_file never reached the plugin. It was recorded
        # with #16's expired link and #16's slot 0-2, and printed from 0-1.
        await supervisor.refresh_printers()
        await self.report("IDLE")
        await self.report(
            "RUNNING",
            url="https://cdn.example.invalid/16.3mf",
            ams_mapping2=[{"ams_id": 0, "slot_id": 2}],
        )
        await self.report("FINISH")

        await self.raw(gcode_state="RUNNING", subtask_id="17", subtask_name="LED-Lamp-Boden")

        job = self.fetched[-1]
        self.assertEqual(job.file_name, "LED-Lamp-Boden")
        self.assertIsNone(job.url)
        self.assertEqual(job.ams_mapping, [])
        self.assertEqual(job.ams_mapping2, [])

    async def test_every_way_out_of_a_print_forgets_its_job(self):
        # FAILED, and a printer switched off mid-print that comes back IDLE.
        for way_out in ("FAILED", "IDLE"):
            with self.subTest(way_out=way_out):
                await self.start_print()
                await self.report(way_out, url="https://cdn.example.invalid/old.3mf")
                listener = self.owner.listeners[PRINTER_ID]

                self.assertNotIn("url", listener.state["print"])
                self.assertNotIn("ams_mapping", listener.state["print"])

    async def test_an_announcement_just_before_an_unseen_end_is_kept(self):
        # A listener that has only just connected gets the next job's
        # announcement, then a first report that still shows the last end.
        await supervisor.refresh_printers()
        await self.raw(command="project_file", url="https://cdn.example.invalid/2.3mf", ams_mapping=[1])
        await self.raw(gcode_state="FINISH", subtask_id="job-1")
        await self.raw(gcode_state="PREPARE", subtask_id="job-2")

        self.assertEqual(self.fetched[-1].url, "https://cdn.example.invalid/2.3mf")
        self.assertEqual(self.fetched[-1].ams_mapping, [1])

    async def test_an_announcement_between_two_prints_belongs_to_the_next(self):
        await self.start_print()
        await self.report("FINISH")

        await self.raw(command="project_file", url="https://cdn.example.invalid/2.3mf", ams_mapping=[1])
        await self.raw(gcode_state="RUNNING", subtask_id="job-2")

        self.assertEqual(self.fetched[-1].url, "https://cdn.example.invalid/2.3mf")
        self.assertEqual(self.fetched[-1].ams_mapping, [1])

    async def test_a_start_waiting_its_turn_keeps_what_it_was_announced_with(self):
        # The end arrives while the start still waits for the lock, and strips
        # the state of the job's link. The start reads what it was sent with.
        await supervisor.refresh_printers()
        await self.report("IDLE")
        listener = self.owner.listeners[PRINTER_ID]

        async with listener.acting:
            start = asyncio.create_task(
                self.report("RUNNING", url="https://cdn.example.invalid/1.3mf")
            )
            end = asyncio.create_task(self.report("FINISH"))
            await asyncio.sleep(0)
        await asyncio.gather(start, end)

        self.assertEqual(self.fetched[-1].url, "https://cdn.example.invalid/1.3mf")
        self.assertEqual(self.fetched[-1].ams_mapping, [0, 1])
        self.assertEqual(self.consumptions, GRAMS_BY_SPOOL)

    async def test_an_unseen_end_of_a_job_never_recorded_is_ignored(self):
        await supervisor.refresh_printers()
        await self.report("FINISH", subtask_id="somebody-elses")

        self.assertEqual(await self.prints(), [])
        self.assertEqual(self.consumptions, [])


class StartupTest(unittest.IsolatedAsyncioTestCase):
    """The parts of starting up that need neither a database nor a printer."""

    async def test_a_failed_start_is_tried_again(self):
        # FilaMan still migrating on a slow machine. Giving up would leave this
        # worker holding the lock with nothing running behind it.
        start = mock.AsyncMock(side_effect=[RuntimeError("database is locked"), None])
        with (
            mock.patch.object(supervisor, "start_tracking", start),
            mock.patch.object(supervisor, "stop_tracking", mock.AsyncMock()),
            mock.patch.object(supervisor.asyncio, "sleep", mock.AsyncMock()),
            self.assertLogs("bambu_usage.supervisor", level="ERROR"),
        ):
            await supervisor._start_until_it_works()

        self.assertEqual(start.await_count, 2)

    async def test_an_unreadable_switch_counts_as_on(self):
        unreadable = mock.AsyncMock(side_effect=filaman.FilaManUnavailableError("moved"))
        with (
            mock.patch.object(filaman, "is_plugin_active", unreadable),
            self.assertLogs("bambu_usage.supervisor", level="WARNING"),
        ):
            self.assertTrue(await supervisor._plugin_switched_on(None))



class FetchRetryTest(unittest.IsolatedAsyncioTestCase):
    """How often the 3MF is asked for before a print is recorded without it.

    Needs nothing installed: only the download is faked, the listener's own
    loop around it runs as it is.
    """

    async def asyncSetUp(self):
        self.listener = PrinterListener(
            printer_id=PRINTER_ID,
            printer_name="X1C",
            host="printer.local",
            serial="serial",
            access_code="code",
            sessions=None,
            loop=asyncio.get_running_loop(),
        )
        self.attempts = 0
        for patch in (
            mock.patch("bambu_usage.tracker.FETCH_RETRY_SECONDS", 0),
            mock.patch("bambu_usage.threemf.download", side_effect=self.download),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.missing_until = 0
        self.refused = False

    async def download(self, host, access_code, location, destination):
        self.attempts += 1
        if self.refused:
            raise ThreeMFError("refused")
        if self.attempts <= self.missing_until:
            raise ThreeMFNotFoundError("not there yet")

    async def test_a_file_written_a_moment_late_is_found(self):
        self.missing_until = 2

        await self.listener._download("ftp:///job.3mf", Path("job.3mf"))

        self.assertEqual(self.attempts, 3)

    async def test_after_the_last_attempt_it_gives_up(self):
        self.missing_until = 99

        with self.assertRaises(ThreeMFError):
            await self.listener._download("ftp:///job.3mf", Path("job.3mf"))
        self.assertEqual(self.attempts, 3)

    async def test_a_failure_a_wait_cannot_mend_is_not_tried_again(self):
        # A refused connection, a cloud link, the internal storage: the print
        # would only stay unrecorded for a minute longer.
        self.refused = True

        with self.assertRaises(ThreeMFError):
            await self.listener._download("file:///userdata/project_file.gcode.3mf", Path("x"))
        self.assertEqual(self.attempts, 1)


class FetchOutcomeTest(unittest.IsolatedAsyncioTestCase):
    """What the printer line says after a fetch, and when there is none."""

    async def asyncSetUp(self):
        self.listener = PrinterListener(
            printer_id=PRINTER_ID,
            printer_name="X1C",
            host="printer.local",
            serial="serial",
            access_code="code",
            sessions=None,
            loop=asyncio.get_running_loop(),
        )
        self.downloads = []

        async def download(host, access_code, location, destination):
            self.downloads.append(location)

        for patch in (
            mock.patch("bambu_usage.threemf.download", side_effect=download),
            mock.patch("bambu_usage.threemf.parse", return_value=PrintMetadata()),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def job(self, **fields):
        from bambu_usage.report import describe_job

        return describe_job({"print": {"subtask_name": "LED-Lamp-Boden", **fields}})

    async def test_a_job_naming_only_the_gcode_inside_its_3mf_fetches_nothing(self):
        metadata, status = await self.listener._fetch_3mf(
            self.job(gcode_file="/data/Metadata/plate_1.gcode")
        )

        self.assertEqual(self.downloads, [])
        self.assertEqual(status, "no_3mf")
        self.assertEqual(metadata.filaments, [])
        self.assertEqual(self.listener.last_error_code, tracker.ERROR_NO_FILE)
        self.assertEqual(self.listener.last_error_subject, "LED-Lamp-Boden")

    async def test_a_3mf_fetched_clears_the_failed_fetch_before_it(self):
        self.listener.note_error(
            ThreeMFError("HTTP Error 403", threemf.ERROR_DOWNLOAD_FAILED), ""
        )

        _, status = await self.listener._fetch_3mf(self.job(url="https://cdn.example.invalid/19.3mf"))

        self.assertIsNone(status)
        self.assertIsNone(self.listener.last_error)
        self.assertIsNone(self.listener.last_error_code)

    async def test_a_3mf_fetched_leaves_a_failure_of_the_listener_standing(self):
        self.listener.note_error(RuntimeError("database is locked"), tracker.ERROR_REPORT_FAILED)

        await self.listener._fetch_3mf(self.job(url="https://cdn.example.invalid/19.3mf"))

        self.assertEqual(self.listener.last_error_code, tracker.ERROR_REPORT_FAILED)


class NoteErrorTest(unittest.TestCase):
    """What the printer line on the page gets to say about the last failure."""

    def setUp(self):
        self.listener = PrinterListener(
            printer_id=PRINTER_ID,
            printer_name="X1C",
            host="printer.local",
            serial="serial",
            access_code="code",
            sessions=None,
            loop=None,
        )

    def test_a_3mf_failure_keeps_its_own_code_and_file(self):
        failure = ThreeMFError(
            "'project_file.gcode.3mf' was started from the printer's internal storage",
            threemf.ERROR_INTERNAL_STORAGE,
            "project_file.gcode.3mf",
        )

        self.listener.note_error(failure, tracker.ERROR_REPORT_FAILED)

        self.assertEqual(self.listener.last_error_code, threemf.ERROR_INTERNAL_STORAGE)
        self.assertEqual(self.listener.last_error_subject, "project_file.gcode.3mf")
        # The English original stays, for the diagnostics.
        self.assertIn("internal storage", self.listener.last_error)

    def test_any_other_failure_takes_the_code_of_where_it_happened(self):
        self.listener.note_error(ThreeMFError("x", threemf.ERROR_NOT_FOUND, "a.3mf"), "")
        self.listener.note_error(RuntimeError("database is locked"), tracker.ERROR_REPORT_FAILED)

        self.assertEqual(self.listener.last_error_code, tracker.ERROR_REPORT_FAILED)
        # Not the file of the failure before.
        self.assertIsNone(self.listener.last_error_subject)
        self.assertEqual(self.listener.last_error, "database is locked")

    def test_a_long_message_is_cut_to_its_column(self):
        self.listener.note_error(RuntimeError("x" * 2000), tracker.ERROR_START_FAILED)

        self.assertEqual(len(self.listener.last_error), tracker.MAX_ERROR_LENGTH)


if __name__ == "__main__":
    unittest.main()
