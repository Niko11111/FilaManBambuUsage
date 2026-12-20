"""Tests for filling in a print that was recorded without its 3MF.

The same setup as test_booking.py: a real in-memory database built by
ensure_tables(), and FilaMan replaced by the fakes defined there, borrowed
rather than copied so the two cannot drift apart. The case is print #50 on the
test instance: "Teabox v25_Inserts" started again on the X1C from its own
storage, after #49 had printed the same file from the cloud.

Needs the optional test dependencies, see tests/_support.py.
"""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bambu_usage import filling, service, views
from bambu_usage.threemf import FilamentInfo, PrintMetadata

from . import test_booking
from ._support import FIXTURES_DIR, HAS_TEST_DEPENDENCIES

# The module, never the class: a TestCase class bound anywhere in this module's
# namespace, whatever its name, is collected and run a second time from here.
AUTO, NOW = test_booking.AUTO, test_booking.NOW

if HAS_TEST_DEPENDENCIES:
    from bambu_usage import models, store

FILE_NAME = "Teabox v25_Inserts"
UNUSED = {"ams_id": 255, "slot_id": 255}

# What #49 and #50 kept of their start. The seventh filament is the only one
# used, on AMS 2 slot 3 for #49 and AMS 2 slot 1 for #50.
START_OF_49 = {
    "ams_mapping": [-1, -1, -1, -1, -1, -1, 6, -1],
    "ams_mapping2": [UNUSED] * 6 + [{"ams_id": 1, "slot_id": 2}, UNUSED],
    "gcode_file": "/data/Metadata/plate_2.gcode",
}
START_OF_50 = {
    "ams_mapping": [-1, -1, -1, -1, -1, -1, 4],
    "ams_mapping2": [UNUSED] * 6 + [{"ams_id": 1, "slot_id": 0}],
    "gcode_file": "/data/Metadata/plate_2.gcode",
    "url": "file:///userdata/project_file.gcode.3mf",
}

LAYERS = 4
CURVE = [0.1, 0.5, 0.75, 1.0]
GRAMS = 146.36
SPOOL_OF_49, SPOOL_OF_50 = 297, 71


def teabox():
    return PrintMetadata(
        plate_id=2,
        filaments=[FilamentInfo(filament_id=7, material="PLA", used_g=GRAMS, used_m=46.1)],
        estimated_seconds=16294,
        thumbnail=b"PNGDATA",
        thumbnail_mime="image/png",
        layer_shares={7: CURVE},
    )


@unittest.skipUnless(HAS_TEST_DEPENDENCIES, "needs sqlalchemy, aiosqlite and pydantic")
class FillTest(unittest.IsolatedAsyncioTestCase):
    # The fakes for FilaMan, borrowed from the booking tests.
    asyncSetUp = test_booking.BookingTest.asyncSetUp
    fake_resolve_spool = test_booking.BookingTest.fake_resolve_spool
    fake_find_by_rfid = test_booking.BookingTest.fake_find_by_rfid
    fake_load_spool = test_booking.BookingTest.fake_load_spool
    fake_record_consumption = test_booking.BookingTest.fake_record_consumption
    fake_record_adjustment = test_booking.BookingTest.fake_record_adjustment
    fake_load_spool_prices = test_booking.BookingTest.fake_load_spool_prices
    have_spools = test_booking.BookingTest.have_spools

    async def earlier(self, db, *, file_name=FILE_NAME, printer_id=1, days=1, metadata=None):
        """#49: the same file from the cloud, finished and booked."""
        self.slots["1-2"] = SPOOL_OF_49
        self.have_spools(SPOOL_OF_49)
        print_id = await service.start_print(
            db,
            printer_id=printer_id,
            file_name=file_name,
            print_type="cloud",
            metadata=metadata or teabox(),
            ams_mapping=START_OF_49["ams_mapping"],
            ams_mapping2=[None] * 6 + [(1, 2), None],
            subtask_id=f"cloud-{file_name}-{printer_id}-{days}",
            started_at=NOW - timedelta(days=days),
            start_report=START_OF_49,
        )
        await service.finish_print(db, print_id, models.STATUS_FINISHED, AUTO, NOW, total_layers=LAYERS)
        return print_id

    async def without_3mf(self, db, *, ended="finished", **end):
        """#50: started on the printer, recorded without its 3MF, and ended.

        *ended* is spelled out, not models.STATUS_FINISHED: models needs
        SQLAlchemy, and this module has to import without it to skip.
        """
        self.slots["1-0"] = SPOOL_OF_50
        self.have_spools(SPOOL_OF_50)
        print_id = await service.start_print(
            db,
            printer_id=1,
            file_name=FILE_NAME,
            print_type="local",
            metadata=PrintMetadata(),
            ams_mapping=START_OF_50["ams_mapping"],
            started_at=NOW,
            status=models.STATUS_NO_3MF,
            start_report=START_OF_50,
        )
        if ended is not None:
            await service.finish_print(db, print_id, ended, AUTO, NOW, **end)
        return print_id

    def consumed(self):
        return [(spool, grams) for spool, grams, _ in self.consumptions]

    async def test_a_reprint_is_filled_in_from_the_print_before(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            self.consumptions.clear()
            print_id = await self.without_3mf(db, total_layers=LAYERS)

            source = await filling.earlier_print_as_source(db, print_id, earlier)
            booked = await filling.fill_print(db, print_id, source)
            record = await store.get_print(db, print_id)
            rows = await store.list_filaments(db, print_id)

        self.assertEqual(booked, {SPOOL_OF_50: GRAMS})
        self.assertEqual(self.consumed(), [(SPOOL_OF_50, GRAMS)])
        self.assertEqual(record.status, models.STATUS_FINISHED)
        self.assertTrue(record.spent)
        self.assertEqual(record.thumbnail, b"PNGDATA")
        self.assertEqual(record.plate_id, 2)
        self.assertEqual(store.decode_layer_shares(record.layer_shares), {7: CURVE})
        self.assertEqual([(row.slot_index, row.spool_id) for row in rows], [("1-0", SPOOL_OF_50)])

    async def test_the_preview_names_the_spool_and_writes_nothing(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            self.consumptions.clear()
            print_id = await self.without_3mf(db, total_layers=LAYERS)

            source = await filling.earlier_print_as_source(db, print_id, earlier)
            answer = await filling.preview_fill(db, print_id, source)
            record = await store.get_print(db, print_id)

        self.assertEqual(answer.warnings, [])
        self.assertEqual(answer.ended_as, models.STATUS_FINISHED)
        self.assertEqual(
            [(f.filament_id, f.slot_index, f.spool_id, f.grams) for f in answer.filaments],
            [(7, "1-0", SPOOL_OF_50, GRAMS)],
        )
        self.assertEqual(record.status, models.STATUS_NO_3MF)
        self.assertEqual(self.consumptions, [])

    async def test_a_source_with_other_layers_is_named_not_refused(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            print_id = await self.without_3mf(db, total_layers=LAYERS + 1)

            source = await filling.earlier_print_as_source(db, print_id, earlier)
            answer = await filling.preview_fill(db, print_id, source)

        self.assertEqual(answer.warnings, ["layers"])

    async def test_a_print_is_filled_in_only_once(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            self.consumptions.clear()
            print_id = await self.without_3mf(db)
            source = await filling.earlier_print_as_source(db, print_id, earlier)
            await filling.fill_print(db, print_id, source)

            with self.assertRaises(service.UsageError):
                await filling.fill_print(db, print_id, source)
            rows = await store.list_filaments(db, print_id)

        self.assertEqual(len(rows), 1)
        self.assertEqual(self.consumed(), [(SPOOL_OF_50, GRAMS)])

    async def test_a_print_with_its_3mf_is_not_filled_in(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            other = await self.earlier(db, days=2)

            with self.assertRaises(service.UsageError):
                await filling.earlier_print_as_source(db, earlier, other)

    async def test_a_running_print_is_not_filled_in(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            print_id = await self.without_3mf(db, ended=None)

            with self.assertRaises(service.UsageError):
                await filling.earlier_print_as_source(db, print_id, earlier)

    async def test_another_printers_print_is_no_source(self):
        async with self.sessions() as db:
            foreign = await self.earlier(db, printer_id=2)
            print_id = await self.without_3mf(db)

            with self.assertRaises(service.UsageError):
                await filling.earlier_print_as_source(db, print_id, foreign)

    async def test_a_cancelled_print_books_the_share_it_reached(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            self.consumptions.clear()
            print_id = await self.without_3mf(
                db, ended=models.STATUS_CANCELLED, completed_fraction=0.5, stopped_at_layer=3
            )

            source = await filling.earlier_print_as_source(db, print_id, earlier)
            await filling.fill_print(db, print_id, source)
            record = await store.get_print(db, print_id)

        # The curve at layer 3, not the linear half.
        self.assertEqual(self.consumed(), [(SPOOL_OF_50, round(GRAMS * 0.75, 3))])
        self.assertEqual(record.status, models.STATUS_CANCELLED)

    async def test_an_end_from_before_1_2_0_has_to_be_told(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            print_id = await self.without_3mf(db)
            await db.execute(
                models.prints_table.update()
                .where(models.prints_table.c.id == print_id)
                .values(ended_as=None)
            )
            await db.commit()
            source = await filling.earlier_print_as_source(db, print_id, earlier)

            self.assertIsNone((await filling.preview_fill(db, print_id, source)).ended_as)
            with self.assertRaises(service.UsageError):
                await filling.fill_print(db, print_id, source)

    async def test_told_it_did_not_finish_it_is_filled_in_but_not_booked(self):
        # The share it reached is unknown, and an invented one on a spool is
        # worse than a row to correct by hand.
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            self.consumptions.clear()
            print_id = await self.without_3mf(db)
            await db.execute(
                models.prints_table.update()
                .where(models.prints_table.c.id == print_id)
                .values(ended_as=None)
            )
            await db.commit()
            source = await filling.earlier_print_as_source(db, print_id, earlier)

            booked = await filling.fill_print(db, print_id, source, finished=False)
            record = await store.get_print(db, print_id)

        self.assertEqual(booked, {})
        self.assertEqual(self.consumptions, [])
        self.assertEqual(record.status, models.STATUS_CANCELLED)

    async def test_filled_in_without_booking_it_waits_for_the_button(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            self.consumptions.clear()
            print_id = await self.without_3mf(db)
            source = await filling.earlier_print_as_source(db, print_id, earlier)

            self.assertEqual(await filling.fill_print(db, print_id, source, book=False), {})
            self.assertEqual(self.consumptions, [])
            booked = await service.spend_print(db, print_id)

        self.assertEqual(booked, {SPOOL_OF_50: GRAMS})

    async def test_a_late_booking_is_booked_under_the_time_of_booking(self):
        # Under the end of the print, FilaMan folded it into a later booking on
        # the same spool and moved that one's date back (#50 into #53).
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            self.consumption_times.clear()
            print_id = await self.without_3mf(db)
            source = await filling.earlier_print_as_source(db, print_id, earlier)

            before = datetime.now(timezone.utc)
            await filling.fill_print(db, print_id, source)

        self.assertEqual(len(self.consumption_times), 1)
        self.assertGreaterEqual(self.consumption_times[0], before)

    async def test_a_preview_unconfirmed_writes_nothing(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            self.consumptions.clear()
            print_id = await self.without_3mf(db)
            source = await filling.earlier_print_as_source(db, print_id, earlier)

            answer = await filling.answer_fill(db, print_id, source, filling.FillChoice())
            record = await store.get_print(db, print_id)

        self.assertFalse(answer.filled)
        self.assertEqual(record.status, models.STATUS_NO_3MF)
        self.assertEqual(self.consumptions, [])

    async def test_confirmed_it_answers_what_it_booked(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            print_id = await self.without_3mf(db)
            source = await filling.earlier_print_as_source(db, print_id, earlier)

            answer = await filling.answer_fill(
                db, print_id, source, filling.FillChoice(confirm=True)
            )

        self.assertTrue(answer.filled)
        self.assertEqual(answer.booked, {SPOOL_OF_50: GRAMS})
        self.assertIsNone(answer.not_booked)

    async def confirmed(self, *, slot_emptied=False, **end):
        """Fill #50 in from #49 with booking asked for, and the answer."""
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            print_id = await self.without_3mf(db, **end)
            if slot_emptied:
                del self.slots["1-0"]
            source = await filling.earlier_print_as_source(db, print_id, earlier)
            return await filling.answer_fill(db, print_id, source, filling.FillChoice(confirm=True))

    async def test_it_says_when_the_share_reached_is_unknown(self):
        answer = await self.confirmed(ended=models.STATUS_CANCELLED)

        self.assertEqual(answer.booked, {})
        self.assertEqual(answer.not_booked, "shareUnknown")

    async def test_it_says_when_no_spool_is_known(self):
        # The slot #50 ran from has no spool assigned any more.
        answer = await self.confirmed(slot_emptied=True)

        self.assertEqual(answer.booked, {})
        self.assertEqual(answer.not_booked, "noSpool")

    async def test_it_says_when_filaman_refused_the_booking(self):
        # Not "the share is unknown": the print finished, and the reason the
        # booking failed is on the print, where the history shows it.
        self.refuse = {SPOOL_OF_50}

        with self.assertLogs("bambu_usage.service", level="ERROR"):
            answer = await self.confirmed()

        self.assertEqual(answer.booked, {})
        self.assertEqual(answer.not_booked, filling.NOT_BOOKED_FAILED)

    async def test_a_running_print_is_refused_with_a_code(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            running = await self.without_3mf(db, ended=None)
            with self.assertRaises(filling.FillError) as refused:
                await filling.earlier_print_as_source(db, running, earlier)

        self.assertEqual(refused.exception.code, filling.FILL_STILL_RUNNING)

    async def test_filled_twice_is_refused_with_a_code(self):
        async with self.sessions() as db:
            earlier = await self.earlier(db)
            print_id = await self.without_3mf(db)
            source = await filling.earlier_print_as_source(db, print_id, earlier)
            await filling.fill_print(db, print_id, source)
            with self.assertRaises(filling.FillError) as refused:
                await filling.fill_print(db, print_id, source)

        self.assertEqual(refused.exception.code, filling.FILL_NOT_FILLABLE)

    async def test_the_earlier_prints_of_the_same_file_are_offered(self):
        async with self.sessions() as db:
            older = await self.earlier(db, days=2)
            newest = await self.earlier(db, days=1)
            await self.earlier(db, file_name="Teabox v25_Boxes", days=1)
            await self.earlier(db, printer_id=2, days=1)
            print_id = await self.without_3mf(db, total_layers=LAYERS)
            # A later one of the same file is no source.
            await self.earlier(db, days=-1)

            candidates = await views.fill_candidates(db, print_id)

        self.assertEqual([c.print_id for c in candidates], [newest, older])
        self.assertEqual(candidates[0].grams, GRAMS)
        self.assertEqual(candidates[0].layer_count, LAYERS)
        self.assertEqual(candidates[0].warnings, [])
        self.assertTrue(candidates[0].has_thumbnail)

    async def test_a_print_that_is_not_there_has_no_sources(self):
        async with self.sessions() as db:
            self.assertIsNone(await views.fill_candidates(db, 999))


class UploadTest(unittest.TestCase):
    """What an uploaded 3MF has to hold to fill a print in."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def archive(self, entries):
        path = self.root / "upload.3mf"
        with zipfile.ZipFile(path, "w") as bundle:
            for name, payload in entries.items():
                bundle.writestr(name, payload)
        return path

    def test_a_sliced_plate_is_read_like_a_fetched_one(self):
        slice_info = (FIXTURES_DIR / "slice_info.config").read_bytes()

        metadata = filling.upload_as_source(self.archive({"Metadata/slice_info.config": slice_info}))

        self.assertTrue(any(filament.used_g for filament in metadata.filaments))

    def test_a_project_never_sliced_is_refused(self):
        with self.assertRaises(service.UsageError):
            filling.upload_as_source(self.archive({"3D/3dmodel.model": "<model/>"}))

    def test_something_that_is_no_3mf_is_refused(self):
        path = self.root / "notes.txt"
        path.write_text("not a zip")

        with self.assertRaises(service.UsageError):
            filling.upload_as_source(path)


if __name__ == "__main__":
    unittest.main()
