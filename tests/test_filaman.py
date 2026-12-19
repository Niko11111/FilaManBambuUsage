"""Tests for the pure parts of the seam to FilaMan.

filaman.py imports FilaMan and SQLAlchemy inside the functions that need them,
which is what makes these two testable here at all: the module itself imports
nothing but the standard library.

Both functions under test are private, and that is on purpose. They are the two
places where data from another plugin enters this one, so what they do with
nonsense is exactly what deserves a test.
"""

from __future__ import annotations

import unittest

from bambu_usage.filaman import BambuPrinter, _slot_index_of, _to_bambu_printer, price_per_gram


class FakePrinter:
    """The three attributes _to_bambu_printer reads off a Printer record."""

    def __init__(self, driver_config, printer_id=7, name="X1C"):
        self.id = printer_id
        self.name = name
        self.driver_config = driver_config


class FakeSlot:
    """The one attribute _slot_index_of reads off a PrinterSlot."""

    def __init__(self, custom_fields):
        self.custom_fields = custom_fields


COMPLETE_CONFIG = {
    "host": "192.168.4.50",
    "serial": "01P00A000000000",
    "access_code": "12345678",
    "printer_model": "X1C",
}


class ToBambuPrinterTest(unittest.TestCase):
    def test_a_complete_config_becomes_a_dataclass(self):
        printer = _to_bambu_printer(FakePrinter(COMPLETE_CONFIG))
        self.assertEqual(
            printer,
            BambuPrinter(
                printer_id=7,
                name="X1C",
                host="192.168.4.50",
                serial="01P00A000000000",
                access_code="12345678",
            ),
        )

    def test_an_unknown_extra_key_is_ignored(self):
        # driver_config belongs to the Bambu Lab driver and may grow keys.
        config = dict(COMPLETE_CONFIG, some_future_option=True)
        self.assertIsNotNone(_to_bambu_printer(FakePrinter(config)))

    def test_no_config_at_all_is_skipped(self):
        # Skipping quietly would leave the user wondering why one printer is
        # never tracked, so every skip says so in the log.
        with self.assertLogs("bambu_usage.filaman", level="WARNING"):
            self.assertIsNone(_to_bambu_printer(FakePrinter(None)))

    def test_a_config_that_is_not_an_object_is_skipped(self):
        with self.assertLogs("bambu_usage.filaman", level="WARNING"):
            self.assertIsNone(_to_bambu_printer(FakePrinter("192.168.4.50")))

    def test_every_missing_credential_is_skipped(self):
        for key in ("host", "serial", "access_code"):
            with self.subTest(missing=key):
                config = {k: v for k, v in COMPLETE_CONFIG.items() if k != key}
                with self.assertLogs("bambu_usage.filaman", level="WARNING"):
                    self.assertIsNone(_to_bambu_printer(FakePrinter(config)))

    def test_an_empty_credential_counts_as_missing(self):
        # A half configured printer is worse than an unconfigured one, because
        # the connection attempt would fail on every reconnect.
        config = dict(COMPLETE_CONFIG, access_code="")
        with self.assertLogs("bambu_usage.filaman", level="WARNING"):
            self.assertIsNone(_to_bambu_printer(FakePrinter(config)))

    def test_a_numeric_access_code_survives_as_a_string(self):
        # JSON keeps 12345678 as a number if it was ever written as one.
        config = dict(COMPLETE_CONFIG, access_code=12345678)
        printer = _to_bambu_printer(FakePrinter(config))
        self.assertEqual(printer.access_code, "12345678")


class SlotIndexTest(unittest.TestCase):
    def test_the_field_is_read(self):
        self.assertEqual(_slot_index_of(FakeSlot({"slot_index": "1-2"})), "1-2")

    def test_other_custom_fields_do_not_disturb(self):
        slot = FakeSlot({"slot_index": "0-0", "nozzle": "0.4"})
        self.assertEqual(_slot_index_of(slot), "0-0")

    def test_a_slot_without_the_field_has_no_index(self):
        self.assertIsNone(_slot_index_of(FakeSlot({"nozzle": "0.4"})))

    def test_no_custom_fields_at_all(self):
        self.assertIsNone(_slot_index_of(FakeSlot(None)))

    def test_custom_fields_that_are_not_an_object(self):
        self.assertIsNone(_slot_index_of(FakeSlot("1-2")))

    def test_the_external_spool_is_just_another_index(self):
        self.assertEqual(_slot_index_of(FakeSlot({"slot_index": "255-254"})), "255-254")


class FakeFilament:
    """The two numbers a filament's own price per gram is worked out from."""

    def __init__(self, price=20.0, raw_material_weight_g=1000.0):
        self.price = price
        self.raw_material_weight_g = raw_material_weight_g


class FakeSpool:
    """The numbers a price per gram is worked out from."""

    def __init__(
        self,
        purchase_price=25.0,
        initial_total_weight_g=1250.0,
        empty_spool_weight_g=250.0,
        filament=None,
    ):
        self.purchase_price = purchase_price
        self.initial_total_weight_g = initial_total_weight_g
        self.empty_spool_weight_g = empty_spool_weight_g
        self.filament = filament


class PricePerGramTest(unittest.TestCase):
    """FilaMan's own rule for what a gram costs, ported rather than invented."""

    def test_a_spool_with_everything(self):
        # 25 currency for a kilo of material on a 250 g spool.
        self.assertAlmostEqual(price_per_gram(FakeSpool()), 0.025)

    def test_the_spool_price_wins_over_the_filament_price(self):
        self.assertAlmostEqual(price_per_gram(FakeSpool(filament=FakeFilament())), 0.025)

    def test_no_empty_spool_weight_counts_the_whole_start_weight(self):
        self.assertAlmostEqual(price_per_gram(FakeSpool(empty_spool_weight_g=None)), 0.02)

    def test_no_start_weight_takes_the_filament_net_weight(self):
        spool = FakeSpool(initial_total_weight_g=None, filament=FakeFilament())
        self.assertAlmostEqual(price_per_gram(spool), 0.025)

    def test_a_spool_that_weighs_less_than_its_core_takes_the_filament_net_weight(self):
        # Dividing by zero or by a negative net weight would put an absurd price
        # on every gram of a print.
        for start in (200.0, 250.0):
            with self.subTest(start=start):
                spool = FakeSpool(initial_total_weight_g=start, filament=FakeFilament())
                self.assertAlmostEqual(price_per_gram(spool), 0.025)

    def test_no_purchase_price_takes_the_filament_price(self):
        # The case of a spool the Bambu Lab driver created from an RFID tag.
        spool = FakeSpool(purchase_price=None, filament=FakeFilament())
        self.assertAlmostEqual(price_per_gram(spool), 0.02)

    def test_nothing_to_go_on_means_no_price(self):
        cases = {
            "no prices": FakeSpool(purchase_price=None, filament=FakeFilament(price=None)),
            "no filament": FakeSpool(purchase_price=None),
            "no weights": FakeSpool(initial_total_weight_g=None),
            "filament net zero": FakeSpool(
                purchase_price=None, filament=FakeFilament(raw_material_weight_g=0.0)
            ),
        }
        for name, spool in cases.items():
            with self.subTest(name):
                self.assertIsNone(price_per_gram(spool))

    def test_a_free_spool_is_still_a_price(self):
        # Zero is a number, not a missing one.
        self.assertEqual(price_per_gram(FakeSpool(purchase_price=0.0)), 0.0)


def _filaman_price_per_gram():
    """FilaMan's own function where FilaMan is importable, else None."""
    try:
        from app.services.print_job_service import price_per_gram as filamans
    except ImportError:
        return None
    return filamans


@unittest.skipUnless(_filaman_price_per_gram(), "FilaMan 3.x is not importable here")
class SameAsFilaManTest(unittest.TestCase):
    """The port stays what it ports: every combination against the original."""

    def test_every_combination_prices_like_filaman(self):
        filamans = _filaman_price_per_gram()
        filaments = [None, FakeFilament(), FakeFilament(price=None), FakeFilament(raw_material_weight_g=0.0)]
        for price in (None, 0.0, 25.0):
            for start in (None, 0.0, 200.0, 1250.0):
                for empty in (None, 250.0):
                    for filament in filaments:
                        spool = FakeSpool(price, start, empty, filament)
                        with self.subTest(price=price, start=start, empty=empty, filament=vars(filament) if filament else None):
                            expected = filamans(spool)
                            actual = price_per_gram(spool)
                            if expected is None:
                                self.assertIsNone(actual)
                            else:
                                self.assertAlmostEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
