"""Tests for the arithmetic of consumption.

Everything in rules.py can be decided without a printer, without FilaMan and
without a database, which is why the module exists and why these tests need no
setup at all.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from bambu_usage.rules import (
    EXTERNAL_SLOT_INDEX,
    booking_factor,
    is_ams_slot,
    print_cost,
    refilled_row,
    share_at_layer,
    EXTERNAL_SPOOL_AMS_ID,
    EXTERNAL_SPOOL_TRAY_ID,
    TRAYS_PER_AMS,
    mapped_slot_index,
    resolve_slot_indexes,
    should_spend,
    slot_index,
    share_within,
    split_share,
    sum_grams_per_spool,
    tray_to_slot_index,
)
from bambu_usage.threemf import FilamentInfo


class TrayToSlotIndexTest(unittest.TestCase):
    """Bambu numbers trays globally, FilaMan addresses them per AMS unit."""

    def test_first_unit(self):
        self.assertEqual(tray_to_slot_index(0), "0-0")
        self.assertEqual(tray_to_slot_index(3), "0-3")

    def test_crosses_into_the_second_unit(self):
        # The interesting boundary: tray 4 is the first slot of the second unit,
        # not the fifth slot of the first one.
        self.assertEqual(tray_to_slot_index(4), "1-0")
        self.assertEqual(tray_to_slot_index(5), "1-1")

    def test_third_unit(self):
        self.assertEqual(tray_to_slot_index(11), "2-3")

    def test_the_last_four_tray_unit(self):
        # Tray 15 is the end of the fourth unit, the last number before the AMS HT.
        self.assertEqual(tray_to_slot_index(15), "3-3")

    def test_an_ams_ht_by_its_unit_id(self):
        # An X1C reports the AMS HT as 128 in tray_now and in ams_mapping
        # (print #29 and #30, 2026-12-01 and 12-02), once read as "32-0".
        self.assertEqual(tray_to_slot_index(128), "128-0")
        self.assertEqual(tray_to_slot_index(135), "135-0")

    def test_an_ams_ht_counted_after_the_four_tray_units(self):
        # An H2C reports the same AMS HT as 16 in ams_mapping (diagnostics of
        # 2026-12-01), once read as "4-0".
        self.assertEqual(tray_to_slot_index(16), "128-0")
        self.assertEqual(tray_to_slot_index(23), "135-0")

    def test_negative_means_external_spool(self):
        # ams_mapping uses -1 for a filament that does not come from the AMS.
        self.assertEqual(tray_to_slot_index(-1), EXTERNAL_SLOT_INDEX)
        self.assertEqual(tray_to_slot_index(-99), EXTERNAL_SLOT_INDEX)

    def test_external_constant_matches_filaman_format(self):
        self.assertEqual(
            EXTERNAL_SLOT_INDEX,
            f"{EXTERNAL_SPOOL_AMS_ID}-{EXTERNAL_SPOOL_TRAY_ID}",
        )
        self.assertEqual(EXTERNAL_SLOT_INDEX, "255-254")

    def test_every_slot_of_a_unit_maps_back(self):
        for unit in range(3):
            for slot in range(TRAYS_PER_AMS):
                tray = unit * TRAYS_PER_AMS + slot
                self.assertEqual(tray_to_slot_index(tray), f"{unit}-{slot}")


class ResolveSlotIndexesTest(unittest.TestCase):
    """The slicer counts filaments from 1, ams_mapping is indexed from 0."""

    def filaments(self, *ids):
        return [FilamentInfo(filament_id=one_based) for one_based in ids]

    def test_the_mapping_is_read_one_off(self):
        # Filament 1 takes ams_mapping[0], filament 2 takes ams_mapping[1].
        # Reading it straight would charge every spool to its neighbour.
        resolved = resolve_slot_indexes(self.filaments(1, 2), [1, 0])
        self.assertEqual(resolved, {1: "0-1", 2: "0-0"})

    def test_a_filament_beyond_the_mapping_stays_open(self):
        resolved = resolve_slot_indexes(self.filaments(1, 2, 3), [0, 1])
        self.assertIsNone(resolved[3])

    def test_an_empty_mapping_leaves_everything_open(self):
        resolved = resolve_slot_indexes(self.filaments(1, 2), [])
        self.assertEqual(resolved, {1: None, 2: None})

    def test_minus_one_is_the_external_spool(self):
        resolved = resolve_slot_indexes(self.filaments(1), [-1])
        self.assertEqual(resolved[1], EXTERNAL_SLOT_INDEX)

    def test_a_tray_number_written_as_text_still_works(self):
        # The value comes out of JSON off a printer. A digit string is still a
        # tray number, and refusing it would lose a perfectly good assignment.
        resolved = resolve_slot_indexes(self.filaments(1), ["5"])
        self.assertEqual(resolved[1], "1-1")

    def test_nonsense_in_the_mapping_stays_open_rather_than_guessed(self):
        for value in (None, "left", {}, []):
            with self.subTest(value=value):
                self.assertIsNone(resolve_slot_indexes(self.filaments(1), [value])[1])

    def test_the_second_ams_unit(self):
        resolved = resolve_slot_indexes(self.filaments(1, 2), [4, 7])
        self.assertEqual(resolved, {1: "1-0", 2: "1-3"})


# What an H2C with two AMS and an AMS HT reported for a print from AMS 1 and
# the AMS HT (diagnostics of 2026-12-01). The flat mapping calls the AMS HT
# slot 16, ams_mapping2 names it (128, 0).
H2C_FLAT_MAPPING = [0, -1, -1, -1, -1, -1, -1, -1, 16]
H2C_MAPPING2 = [(0, 0)] + [(255, 255)] * 7 + [(128, 0)]


class ResolveWithMapping2Test(unittest.TestCase):
    """ams_mapping2 names unit and slot directly and wins where it can."""

    def filaments(self, *ids):
        return [FilamentInfo(filament_id=one_based) for one_based in ids]

    def test_the_ams_ht_lands_on_its_own_slot(self):
        resolved = resolve_slot_indexes(self.filaments(1, 9), H2C_FLAT_MAPPING, H2C_MAPPING2)
        self.assertEqual(resolved, {1: "0-0", 9: "128-0"})

    def test_an_ordinary_ams_slot_agrees_with_the_flat_mapping(self):
        # The same H2C, a print from AMS 2 slot 1 (diagnostics of 2026-11-28).
        resolved = resolve_slot_indexes(
            self.filaments(2), [-1, 4, -1], [(255, 255), (1, 0), (255, 255)]
        )
        self.assertEqual(resolved, {2: "1-0"})

    def test_without_mapping2_nothing_changes(self):
        resolved = resolve_slot_indexes(self.filaments(1, 2), [4, 7], [])
        self.assertEqual(resolved, {1: "1-0", 2: "1-3"})

    def test_unit_255_falls_back_to_the_flat_mapping(self):
        # The external holder: how its slot_id lines up with FilaMan's names is
        # unconfirmed, so it resolves as it did before ams_mapping2 was read.
        resolved = resolve_slot_indexes(self.filaments(1), [-1], [(255, 0)])
        self.assertEqual(resolved[1], EXTERNAL_SLOT_INDEX)

    def test_an_unusable_entry_falls_back_to_the_flat_mapping(self):
        resolved = resolve_slot_indexes(self.filaments(1, 2), [1, 5], [None, (0, 2)])
        self.assertEqual(resolved, {1: "0-1", 2: "0-2"})

    def test_a_shorter_mapping2_leaves_the_rest_to_the_flat_one(self):
        resolved = resolve_slot_indexes(self.filaments(1, 2), [1, 5], [(0, 2)])
        self.assertEqual(resolved, {1: "0-2", 2: "1-1"})

    def test_a_filament_neither_mapping_covers_stays_open(self):
        resolved = resolve_slot_indexes(self.filaments(3), [0], [(0, 0)])
        self.assertIsNone(resolved[3])


class MappedSlotIndexTest(unittest.TestCase):
    def test_an_ams_ht(self):
        self.assertEqual(mapped_slot_index((128, 0)), "128-0")

    def test_an_unused_filament_names_no_slot(self):
        self.assertIsNone(mapped_slot_index((255, 255)))

    def test_nothing_names_no_slot(self):
        self.assertIsNone(mapped_slot_index(None))


class SumGramsPerSpoolTest(unittest.TestCase):
    """One spool, one booking, however many filaments pointed at it."""

    def test_two_filaments_on_one_spool_are_summed(self):
        # The multi colour case from docs/04 section 6. Booking them apart would
        # hang two events off one spool and blur which print cost what.
        self.assertEqual(sum_grams_per_spool([(7, 41.2), (7, 12.5)]), {7: 53.7})

    def test_different_spools_stay_apart(self):
        self.assertEqual(sum_grams_per_spool([(7, 10.0), (8, 5.0)]), {7: 10.0, 8: 5.0})

    def test_a_row_without_a_spool_is_dropped(self):
        self.assertEqual(sum_grams_per_spool([(None, 10.0)]), {})

    def test_a_row_without_an_amount_is_dropped(self):
        self.assertEqual(sum_grams_per_spool([(7, None)]), {})

    def test_zero_and_negative_amounts_are_dropped(self):
        # A zero gram event is noise in the spool log, a negative one is wrong.
        self.assertEqual(sum_grams_per_spool([(7, 0.0), (7, -3.0)]), {})

    def test_nothing_at_all(self):
        self.assertEqual(sum_grams_per_spool([]), {})


class ShouldSpendTest(unittest.TestCase):
    """Booking happens at the end of a print, and only when allowed."""

    def test_a_finished_print_is_booked(self):
        self.assertTrue(should_spend(finished_normally=True, auto_spend=True, spend_on_cancel=False))

    def test_auto_spend_off_never_books(self):
        # The mode for watching along before trusting the plugin with the spools.
        self.assertFalse(should_spend(finished_normally=True, auto_spend=False, spend_on_cancel=True))

    def test_an_abort_is_not_booked_by_default(self):
        # An abort does not consume the full estimate. This is the case
        # OpenSpoolMan gets wrong by booking at the start.
        self.assertFalse(should_spend(finished_normally=False, auto_spend=True, spend_on_cancel=False))

    def test_an_abort_is_booked_when_asked_for(self):
        self.assertTrue(should_spend(finished_normally=False, auto_spend=True, spend_on_cancel=True))


class BookingFactorTest(unittest.TestCase):
    """What share of the estimate a print costs."""

    def test_a_print_that_ran_to_the_end_costs_all_of_it(self):
        self.assertEqual(booking_factor(was_stopped=False, completed_fraction=None), 1.0)
        # A share reported for a finished print changes nothing.
        self.assertEqual(booking_factor(was_stopped=False, completed_fraction=0.5), 1.0)

    def test_a_stopped_print_costs_its_share(self):
        self.assertEqual(booking_factor(was_stopped=True, completed_fraction=0.5), 0.5)

    def test_a_stopped_print_with_no_share_costs_nothing(self):
        # Not the full estimate. That is the mistake this exists to avoid.
        self.assertEqual(booking_factor(was_stopped=True, completed_fraction=None), 0.0)

    def test_a_share_outside_the_range_is_pulled_back_in(self):
        # A printer can report nonsense, and a factor above one would deduct
        # more than the print could possibly have used.
        self.assertEqual(booking_factor(was_stopped=True, completed_fraction=1.4), 1.0)
        self.assertEqual(booking_factor(was_stopped=True, completed_fraction=-0.2), 0.0)


class SplitShareTest(unittest.TestCase):
    """Dividing a filament row where the spool it draws from changed."""

    def test_a_whole_row_split_in_the_middle(self):
        # Both ends empty is the normal case: the row covers the whole print.
        self.assertEqual(split_share(None, None, 0.4), 0.4)

    def test_a_row_that_was_already_split_once(self):
        # The second half of a print, split again halfway through it. Compared
        # loosely because (0.7 - 0.4) / (1 - 0.4) is not exactly a half in binary,
        # and rounding a share to make a test happy would be the wrong fix.
        self.assertAlmostEqual(split_share(0.4, None, 0.7), 0.5)

    def test_a_row_that_ends_early(self):
        self.assertEqual(split_share(0.0, 0.4, 0.2), 0.5)

    def test_splitting_at_an_edge_would_leave_an_empty_row(self):
        for at in (0.0, 1.0):
            with self.subTest(at=at):
                self.assertIsNone(split_share(None, None, at))
        self.assertIsNone(split_share(0.4, None, 0.4))

    def test_a_moment_outside_the_span_belongs_to_another_row(self):
        # That part of the print is over, and its row was closed off already.
        self.assertIsNone(split_share(0.4, None, 0.2))
        self.assertIsNone(split_share(0.0, 0.4, 0.6))



class ShareWithinTest(unittest.TestCase):
    """How far a split row got, measured on its own span."""

    def test_a_whole_row_keeps_the_share_of_the_print(self):
        self.assertEqual(share_within(None, None, 0.6), 0.6)

    def test_a_first_part_that_is_over_is_whole(self):
        self.assertEqual(share_within(None, 0.4, 0.6), 1.0)

    def test_a_second_part_counts_from_its_start(self):
        self.assertEqual(share_within(0.5, None, 0.75), 0.5)

    def test_a_part_the_print_has_not_reached_is_untouched(self):
        self.assertEqual(share_within(0.4, None, 0.2), 0.0)

    def test_an_empty_span_is_never_charged(self):
        self.assertEqual(share_within(0.4, 0.4, 0.6), 0.0)


class RefilledRowTest(unittest.TestCase):
    """Telling the printer's filament backup from everything else."""

    # The X1C of print #37 (2026-12-15): ABS-GF in 0-2 ran out, the printer
    # carried on from the AMS HT, 128-0.
    ROWS = [(39, "0-2", True)]

    def test_an_empty_slot_and_a_tray_the_print_never_named(self):
        self.assertEqual(refilled_row(self.ROWS, "128-0", {"0-2"}), 39)

    def test_nothing_while_the_printer_still_draws_from_the_row(self):
        self.assertIsNone(refilled_row(self.ROWS, "0-2", {"0-2"}))

    def test_nothing_while_the_old_slot_still_holds_a_spool(self):
        # A tray the print never named, but nothing ran out: not a backup.
        self.assertIsNone(refilled_row(self.ROWS, "128-0", set()))

    def test_a_multicolour_print_changing_among_its_own_slots(self):
        rows = [(1, "0-0", True), (2, "0-1", True)]
        self.assertIsNone(refilled_row(rows, "0-1", {"0-0"}))

    def test_nothing_that_is_no_ams_tray_is_a_backup(self):
        # 254 comes out as "63-2", 255 as the external holder.
        for active in (EXTERNAL_SLOT_INDEX, tray_to_slot_index(254), None):
            with self.subTest(active=active):
                self.assertIsNone(refilled_row(self.ROWS, active, {"0-2"}))

    def test_a_row_that_never_had_a_spool_has_not_run_out(self):
        self.assertIsNone(refilled_row([(39, "0-2", False)], "128-0", {"0-2"}))

    def test_a_row_without_a_slot_leaves_no_slot_foreign(self):
        # The printer may well be drawing that row's tray.
        rows = [(1, "0-0", True), (2, None, True)]
        self.assertIsNone(refilled_row(rows, "1-0", {"0-0"}))

    def test_two_rows_run_empty_at_once_are_not_guessed(self):
        rows = [(1, "0-0", True), (2, "0-1", True)]
        self.assertIsNone(refilled_row(rows, "128-0", {"0-0", "0-1"}))

    def test_the_one_empty_row_among_several(self):
        rows = [(1, "0-0", True), (2, "0-1", True)]
        self.assertEqual(refilled_row(rows, "128-0", {"0-1"}), 2)


class IsAmsSlotTest(unittest.TestCase):
    def test_trays_of_the_four_units_and_the_ams_ht(self):
        for slot in ("0-0", "3-3", "128-0", "135-0"):
            with self.subTest(slot=slot):
                self.assertTrue(is_ams_slot(slot))

    def test_anything_else(self):
        for slot in ("4-0", "0-4", "63-2", "128-1", "136-0", EXTERNAL_SLOT_INDEX, "x-1", ""):
            with self.subTest(slot=slot):
                self.assertFalse(is_ams_slot(slot))


def usage(spool_id, estimated=None, spent=None):
    """One filament row, reduced to what a cost is worked out from."""
    return SimpleNamespace(spool_id=spool_id, estimated_grams=estimated, spent_grams=spent)


class PrintCostTest(unittest.TestCase):
    PRICES = {7: 0.025, 8: 0.04}

    def test_what_two_filaments_cost_together(self):
        rows = [usage(7, estimated=40.0), usage(8, estimated=10.0)]
        self.assertAlmostEqual(print_cost(rows, self.PRICES), 1.4)

    def test_a_booked_amount_beats_the_estimate(self):
        # Same rule the booking follows, so the money matches the grams.
        self.assertAlmostEqual(print_cost([usage(7, estimated=40.0, spent=20.0)], self.PRICES), 0.5)

    def test_a_spool_without_a_price_is_skipped_not_counted_as_free(self):
        rows = [usage(7, estimated=40.0), usage(99, estimated=10.0)]
        self.assertAlmostEqual(print_cost(rows, self.PRICES), 1.0)

    def test_nothing_priced_at_all_is_not_zero(self):
        # Zero would read as a print that cost nothing, which is a claim. None
        # says the question cannot be answered.
        self.assertIsNone(print_cost([usage(99, estimated=40.0)], self.PRICES))
        self.assertIsNone(print_cost([usage(None, estimated=40.0)], self.PRICES))

    def test_a_row_without_an_amount(self):
        self.assertIsNone(print_cost([usage(7)], self.PRICES))


class ShareAtLayerTest(unittest.TestCase):
    """Reading a filament's curve at the layer a print stopped on."""

    CURVE = [0.0, 0.0, 0.4, 1.0]

    def test_the_layer_that_was_reached(self):
        self.assertEqual(share_at_layer(self.CURVE, 3), 0.4)

    def test_a_filament_not_used_yet(self):
        # The case the whole exercise is for: two layers in, this filament has
        # had nothing, while the linear share would already charge half of it.
        self.assertEqual(share_at_layer(self.CURVE, 2), 0.0)

    def test_a_layer_past_the_end(self):
        # A printer can report a layer beyond what the gcode has. All of it is
        # the only sensible answer, and more than all of it is not one.
        self.assertEqual(share_at_layer(self.CURVE, 99), 1.0)

    def test_without_a_curve_or_a_layer(self):
        self.assertIsNone(share_at_layer(None, 3))
        self.assertIsNone(share_at_layer([], 3))
        self.assertIsNone(share_at_layer(self.CURVE, None))
        self.assertIsNone(share_at_layer(self.CURVE, 0))


class SlotIndexTest(unittest.TestCase):
    """The one format for naming a tray, used by two callers with different
    inputs: a global tray number, and a unit plus a tray from a report."""

    def test_it_joins_unit_and_tray(self):
        self.assertEqual(slot_index(1, 2), "1-2")

    def test_the_global_numbering_agrees_with_it(self):
        # Tray five is the second tray of the second unit.
        self.assertEqual(tray_to_slot_index(5), slot_index(1, 1))

    def test_the_external_holder_is_built_from_the_same_pair(self):
        self.assertEqual(
            EXTERNAL_SLOT_INDEX,
            slot_index(EXTERNAL_SPOOL_AMS_ID, EXTERNAL_SPOOL_TRAY_ID),
        )


if __name__ == "__main__":
    unittest.main()
