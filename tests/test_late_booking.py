"""Tests for judging a source for a print recorded without its 3MF.

Pure, so they need nothing installed. The numbers are those of print #50 on the
test instance, "Teabox v25_Inserts" started again on the X1C from its own
storage on 2026-12-19, and of #49, the same file sent from the cloud before it.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from bambu_usage import late_booking
from bambu_usage.late_booking import (
    MISMATCH_FILAMENTS,
    MISMATCH_LAYERS,
    MISMATCH_PLATE,
    PrintShape,
)
from bambu_usage.threemf import FilamentInfo, PrintMetadata

UNUSED = {"ams_id": 255, "slot_id": 255}

# What #50 kept of its start: six unused filaments and the seventh on tray 4.
START_OF_50 = {
    "ams_mapping": [-1, -1, -1, -1, -1, -1, 4],
    "ams_mapping2": [UNUSED] * 6 + [{"ams_id": 1, "slot_id": 0}],
    "gcode_file": "/data/Metadata/plate_2.gcode",
    "print_type": "local",
}


def row(filament_id, grams, length=None, material="PLA", color="#FFFFFF"):
    return SimpleNamespace(
        filament_id=filament_id,
        material=material,
        color_hex=color,
        tray_info_idx="GFA00",
        estimated_grams=grams,
        estimated_length_m=length,
    )


def earlier_print(**overrides):
    values = {
        "plate_id": 2,
        "estimated_seconds": 16294,
        "object_count": 2,
        "nozzle_diameter": 0.4,
        "thumbnail": b"PNG",
        "thumbnail_mime": "image/png",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class ShapeOfPrintTest(unittest.TestCase):
    def test_the_print_without_its_3mf_still_names_plate_and_filament(self):
        shape = late_booking.shape_of_print(START_OF_50, total_layers=395)

        self.assertEqual(shape, PrintShape(plate_id=2, layer_count=395, filament_ids=frozenset({7})))

    def test_a_print_from_before_1_2_0_does_not_know_its_layers(self):
        self.assertIsNone(late_booking.shape_of_print(START_OF_50, total_layers=None).layer_count)

    def test_a_layer_count_of_zero_is_not_one(self):
        # What a printer reports before the first layer.
        self.assertIsNone(late_booking.shape_of_print(START_OF_50, total_layers=0).layer_count)

    def test_without_a_start_report_nothing_is_known(self):
        self.assertEqual(late_booking.shape_of_print(None, total_layers=None), PrintShape())

    def test_the_flat_mapping_alone_is_enough(self):
        # An older firmware reports no ams_mapping2.
        report = {"ams_mapping": [-1, 2, 5]}

        self.assertEqual(late_booking.shape_of_print(report, None).filament_ids, {2, 3})

    def test_an_ams_ht_named_only_in_mapping2_counts(self):
        report = {"ams_mapping": [-1], "ams_mapping2": [{"ams_id": 128, "slot_id": 0}]}

        self.assertEqual(late_booking.shape_of_print(report, None).filament_ids, {1})

    def test_garbage_in_the_mapping_counts_as_nothing(self):
        report = {"ams_mapping": [True, "x", None, 3], "ams_mapping2": "broken"}

        self.assertEqual(late_booking.shape_of_print(report, None).filament_ids, {4})


class PlateTest(unittest.TestCase):
    def test_the_plate_is_read_off_the_gcode_path(self):
        self.assertEqual(late_booking.plate_of("/data/Metadata/plate_12.gcode"), 12)

    def test_anything_else_names_no_plate(self):
        for value in ("Teabox.gcode.3mf", "", None, 2):
            with self.subTest(value=value):
                self.assertIsNone(late_booking.plate_of(value))


class MismatchTest(unittest.TestCase):
    EXPECTED = PrintShape(plate_id=2, layer_count=395, filament_ids=frozenset({7}))

    def test_the_same_file_fits(self):
        self.assertEqual(late_booking.mismatches(self.EXPECTED, self.EXPECTED), [])

    def test_another_plate_is_named(self):
        offered = PrintShape(plate_id=1, layer_count=395, filament_ids=frozenset({7}))

        self.assertEqual(late_booking.mismatches(self.EXPECTED, offered), [MISMATCH_PLATE])

    def test_another_layer_count_is_named(self):
        offered = PrintShape(plate_id=2, layer_count=396, filament_ids=frozenset({7}))

        self.assertEqual(late_booking.mismatches(self.EXPECTED, offered), [MISMATCH_LAYERS])

    def test_a_filament_the_printer_used_but_the_file_lacks_is_named(self):
        offered = PrintShape(plate_id=2, layer_count=395, filament_ids=frozenset({1}))

        self.assertEqual(late_booking.mismatches(self.EXPECTED, offered), [MISMATCH_FILAMENTS])

    def test_more_filaments_in_the_file_than_mapped_is_normal(self):
        offered = PrintShape(plate_id=2, layer_count=395, filament_ids=frozenset({1, 7}))

        self.assertEqual(late_booking.mismatches(self.EXPECTED, offered), [])

    def test_what_one_side_does_not_know_is_no_contradiction(self):
        # #50 itself ended before 1.2.0 and knows no layer count.
        self.assertEqual(late_booking.mismatches(PrintShape(), self.EXPECTED), [])
        self.assertEqual(
            late_booking.mismatches(self.EXPECTED, PrintShape(filament_ids=frozenset({7}))), []
        )

    def test_everything_wrong_is_named_at_once(self):
        offered = PrintShape(plate_id=1, layer_count=12, filament_ids=frozenset({2}))

        self.assertEqual(
            late_booking.mismatches(self.EXPECTED, offered),
            [MISMATCH_PLATE, MISMATCH_LAYERS, MISMATCH_FILAMENTS],
        )


class MetadataFromPrintTest(unittest.TestCase):
    def test_an_earlier_print_reads_back_as_its_3mf(self):
        curves = {7: [0.5, 1.0]}

        metadata = late_booking.metadata_from_print(earlier_print(), [row(7, 146.36, 46.1)], curves)

        self.assertEqual(metadata.plate_id, 2)
        self.assertEqual(metadata.estimated_seconds, 16294)
        self.assertEqual(metadata.thumbnail, b"PNG")
        self.assertEqual(metadata.layer_shares, curves)
        self.assertEqual(
            metadata.filaments,
            [FilamentInfo(7, "PLA", "#FFFFFF", "GFA00", used_g=146.36, used_m=46.1)],
        )

    def test_a_split_row_is_added_back_together(self):
        # #49 ran out of a spool and the backup took over: two rows, one file.
        rows = [row(7, 81.57, 25.69), row(7, 64.79, 20.41)]

        metadata = late_booking.metadata_from_print(earlier_print(), rows, {})

        self.assertEqual(len(metadata.filaments), 1)
        self.assertAlmostEqual(metadata.filaments[0].used_g, 146.36)
        self.assertAlmostEqual(metadata.filaments[0].used_m, 46.1)

    def test_an_unknown_part_leaves_the_known_one(self):
        metadata = late_booking.metadata_from_print(earlier_print(), [row(7, 80.0), row(7, None)], {})

        self.assertEqual(metadata.filaments[0].used_g, 80.0)
        self.assertIsNone(metadata.filaments[0].used_m)

    def test_filaments_come_back_in_slicer_order(self):
        rows = [row(3, 1.0), row(1, 2.0)]

        metadata = late_booking.metadata_from_print(earlier_print(), rows, {})

        self.assertEqual([f.filament_id for f in metadata.filaments], [1, 3])

    def test_its_shape_is_that_of_the_file(self):
        metadata = late_booking.metadata_from_print(
            earlier_print(), [row(7, 146.36)], {7: [0.1] * 395}
        )

        self.assertEqual(
            late_booking.shape_of_metadata(metadata),
            PrintShape(plate_id=2, layer_count=395, filament_ids=frozenset({7})),
        )

    def test_a_file_without_curves_knows_no_layer_count(self):
        self.assertIsNone(late_booking.shape_of_metadata(PrintMetadata()).layer_count)


if __name__ == "__main__":
    unittest.main()
