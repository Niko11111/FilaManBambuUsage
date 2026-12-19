"""Tests for reading FilaMan's slot assignments.

resolve_spool_for_slot, loaded_spools and slot_names query two tables of FilaMan's own,
PrinterSlot and PrinterSlotAssignment. They are rebuilt here with only the
columns they read, in an SQLite file, and handed to filaman.py
where it expects FilaMan's models.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from bambu_usage import filaman, views

from ._support import HAS_TEST_DEPENDENCIES

if HAS_TEST_DEPENDENCIES:
    from sqlalchemy import JSON, Column, Integer, String
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.orm import declarative_base

    Base = declarative_base()

    class PrinterSlot(Base):
        __tablename__ = "printer_slots"
        id = Column(Integer, primary_key=True)
        printer_id = Column(Integer, nullable=False)
        name = Column(String(100), nullable=True)
        custom_fields = Column(JSON, nullable=True)

    class PrinterSlotAssignment(Base):
        __tablename__ = "printer_slot_assignments"
        id = Column(Integer, primary_key=True)
        slot_id = Column(Integer, nullable=False)
        spool_id = Column(Integer, nullable=True)


PRINTER_ID = 1
OTHER_PRINTER_ID = 2


@unittest.skipUnless(HAS_TEST_DEPENDENCIES, "needs SQLAlchemy and aiosqlite")
class SlotAssignmentTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{directory}/test.sqlite")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        models = SimpleNamespace(
            PrinterSlot=PrinterSlot, PrinterSlotAssignment=PrinterSlotAssignment
        )
        stack.enter_context(mock.patch.dict(sys.modules, {"app.models.printer": models}))

        # The X1C of 2026-12-15: the AMS slot 0-2 ran empty, the AMS HT holds
        # spool 283, one slot carries no index, and another printer's slot
        # shares an index with this one. Slot 0-0 has no name, the others carry
        # the names the Bambu Lab driver gives them.
        async with self.sessions() as db:
            db.add_all([
                PrinterSlot(id=1, printer_id=PRINTER_ID, custom_fields={"slot_index": "0-0"}),
                PrinterSlot(
                    id=2, printer_id=PRINTER_ID, name="AMS 1 - Slot 3",
                    custom_fields={"slot_index": "0-2"},
                ),
                PrinterSlot(
                    id=3, printer_id=PRINTER_ID, name="AMS HT 1 - Slot 1",
                    custom_fields={"slot_index": "128-0"},
                ),
                PrinterSlot(id=4, printer_id=PRINTER_ID, name="Spare", custom_fields=None),
                PrinterSlot(
                    id=5, printer_id=OTHER_PRINTER_ID, name="AMS 1 - Slot 1",
                    custom_fields={"slot_index": "0-0"},
                ),
                PrinterSlotAssignment(slot_id=1, spool_id=17),
                PrinterSlotAssignment(slot_id=2, spool_id=None),
                PrinterSlotAssignment(slot_id=3, spool_id=283),
                PrinterSlotAssignment(slot_id=4, spool_id=99),
                PrinterSlotAssignment(slot_id=5, spool_id=50),
            ])
            await db.commit()

    async def test_every_slot_holding_a_spool_by_its_index(self):
        async with self.sessions() as db:
            loaded = await filaman.loaded_spools(db, PRINTER_ID)

        self.assertEqual(loaded, {"0-0": 17, "128-0": 283})

    async def test_a_printer_without_slots_has_none_loaded(self):
        async with self.sessions() as db:
            self.assertEqual(await filaman.loaded_spools(db, 9), {})

    async def test_one_slot_resolves_to_its_spool(self):
        async with self.sessions() as db:
            self.assertEqual(await filaman.resolve_spool_for_slot(db, PRINTER_ID, "128-0"), 283)
            self.assertIsNone(await filaman.resolve_spool_for_slot(db, PRINTER_ID, "0-2"))
            self.assertIsNone(await filaman.resolve_spool_for_slot(db, PRINTER_ID, "1-0"))
            self.assertEqual(
                await filaman.resolve_spool_for_slot(db, OTHER_PRINTER_ID, "0-0"), 50
            )

    async def test_every_named_slot_by_its_index(self):
        # The names FilaMan's printer view shows. A slot without a name or
        # without an index is left out, and the page shows its index instead.
        async with self.sessions() as db:
            names = await filaman.slot_names(db, PRINTER_ID)

        self.assertEqual(names, {"0-2": "AMS 1 - Slot 3", "128-0": "AMS HT 1 - Slot 1"})

    async def test_an_idle_printer_has_its_slot_names_but_no_spools(self):
        # The names are shown on every finished print, the spools are only
        # asked for while one runs.
        idle = SimpleNamespace(printer_id=PRINTER_ID, current_print_id=None)
        printing = SimpleNamespace(printer_id=PRINTER_ID, current_print_id=37)

        async with self.sessions() as db:
            idle_loaded, idle_names = await views._slot_facts(db, idle)
            loaded, names = await views._slot_facts(db, printing)

        self.assertEqual(idle_loaded, {})
        self.assertEqual(idle_names, names)
        self.assertEqual(loaded, {"0-0": 17, "128-0": 283})

    async def test_slots_filaman_cannot_read_leave_the_page_with_indexes(self):
        printing = SimpleNamespace(printer_id=PRINTER_ID, current_print_id=37)
        broken = mock.AsyncMock(side_effect=filaman.FilaManUnavailableError("moved"))

        with mock.patch.object(filaman, "slot_names", broken), \
                self.assertLogs("bambu_usage.views", "WARNING"):
            async with self.sessions() as db:
                self.assertEqual(await views._slot_facts(db, printing), ({}, {}))


if __name__ == "__main__":
    unittest.main()
