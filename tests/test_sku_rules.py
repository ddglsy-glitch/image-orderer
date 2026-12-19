"""SKU classification and import boundaries, using synthetic reports only."""

import csv
from copy import deepcopy
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/scripts"))

import catalog_data
from catalog_v31 import Reports
from image_zip import InputError
from session_v34 import Sessions


class SkuRulesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="image-orderer-sku-rules-")))
        self.enterContext(patch.dict(os.environ, {"IMAGE_ORDERER_TEST_STATE_ROOT": str(self.root / "locks")}))
        self.workspace = self.root / "workspace"
        self.reports = Reports(Sessions(self.workspace))

    def import_rows(self, rows, *, incremental=False):
        path = self.root / ("changes.tsv" if incremental else "catalog.tsv")
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t")
            writer.writerow(("seller-sku", "asin1"))
            writer.writerows(rows)
        if incremental:
            catalog_data.update_catalog(path, self.workspace, incremental=True)
        else:
            preview = self.reports.preview(path)
            self.reports.apply(preview["preview_id"])
        return catalog_data.current_catalog(self.workspace)[0]

    def test_priority_is_local_to_style_color_and_size_and_mfn_never_overrides(self):
        rows = [
            ("AA1", "B000000000"),
            ("AA1-Blue-L", "B000000001"),
            ("AA1-blue-L-T01", "B000000002"),
            ("AA1-Blue-S", "B000000003"),
            ("AA1-Red-L", "B000000004"),
            ("BB2-Blue-L", "B000000005"),
            ("AA1-Blue-L-MFN", "B000000001"),
            ("AA1-Blue-L-T01-MFN", "B000000002"),
            ("AA1-Red-L-T02-mfn", "B000000004"),
            ("AA1-Black-S-MFN", "B000000006"),
            ("Amazon.Found.B000000003", "B000000003"),
        ]
        for batch in (rows, list(reversed(rows))):
            catalog = self.import_rows(batch)
            colors = catalog_data.mapping_for(catalog, "AA1")
            self.assertEqual({color.lower(): set(values) for color, values in colors.items()},
                             {"blue": {"B000000002", "B000000003"}, "red": {"B000000004"}})
            self.assertEqual(catalog_data.mapping_for(catalog, "BB2"), {"Blue": ["B000000005"]})
            self.assertFalse(catalog_data.review_items(catalog, "AA1"))
            self.assertFalse(catalog["issues"])
            self.assertNotIn("AA1-Black-S-MFN", catalog["sku_lookup"])
            with self.assertRaisesRegex(InputError, "父体"):
                catalog_data.require_temporary_asin_ownership(catalog, "AA1", {"Blue": ["B000000000"]})

    def test_t02_blocks_only_its_size_for_manual_output_and_keeps_all_candidates(self):
        catalog = self.import_rows([
            ("AA1-Red-S", "B000000011"),
            ("AA1-Red-M", "B000000012"),
            ("AA1-Red-M-T01", "B000000013"),
            ("AA1-Red-M-T02", "B000000014"),
            ("BB2-Green-L-T02", "B000000015"),
            ("AA1-Black-XL", "B000000016"),
        ])
        pending = catalog_data.review_items(catalog, "AA1")
        self.assertEqual({r["asin"] for r in pending}, {"B000000012", "B000000013", "B000000014"})
        self.assertTrue(all(r["color"] == "Red" and r["size"] == "M" and "T02" in r["reason"] for r in pending))
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "AA1"),
                         {"Red": ["B000000011"], "Black": ["B000000016"]})
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "BB2"), {})
        self.assertIn("Green", catalog["products"]["BB2"]["colors"])
        self.assertEqual(catalog_data.review_items(catalog, "BB2")[0]["asin"], "B000000015")
        with self.assertRaisesRegex(InputError, "T02"):
            catalog_data.mapping_for(catalog, "AA1")
        self.assertEqual(catalog_data.require_temporary_asin_ownership(catalog, "AA1", {"Red": ["B000000014"]}), [])
        with self.assertRaisesRegex(InputError, "颜色归属冲突"):
            catalog_data.require_temporary_asin_ownership(catalog, "AA1", {"Blue": ["B000000014"]})
        with self.assertRaisesRegex(InputError, "其他款号"):
            catalog_data.require_temporary_asin_ownership(catalog, "AA1", {"Green": ["B000000015"]})

    def test_irregular_codes_remain_reviewable_without_polluting_normal_output(self):
        catalog = self.import_rows([
            ("AA1-Black-L", "B000000011"),
            ("AA1-Black-L-1", "B000000012"),
            ("AA1-Black-L-T01-1", "B000000013"),
            ("FFO-AA1-Pink-L", "B000000014"),
            ("AA1-Gold", "B000000015"),
            ("AA1-T01", "B000000016"),
            ("AA1-Black-L-T03", "B000000017"),
            ("AA1-S", "B000000018"),
            ("KK-8XYZ-ABC1", "B000000019"),
            ("S9-OVKN-2ZFL", "B000000020"),
            ("AA1-Black-L-XYZ", "B000000021"),
            ("AA1-Black-L-2", "B000000022"),
        ])
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "AA1"), {"Black": ["B000000011"]})
        pending = catalog_data.review_items(catalog, "AA1")
        self.assertEqual(len(pending), 9)
        self.assertEqual({r["asin"] for r in pending}, {f"B{number:09d}" for number in [*range(12, 19), 21, 22]})
        self.assertEqual(catalog_data.review_items(catalog, "KK-8XYZ-ABC1")[0]["asin"], "B000000019")
        self.assertEqual(catalog_data.review_items(catalog, "S9")[0]["asin"], "B000000020")
        self.assertEqual(next(r["color"] for r in pending if r["seller_sku"].startswith("FFO-")), "Pink")

    def test_color_punctuation_compound_sizes_and_numeric_sizes_are_preserved(self):
        catalog = self.import_rows([
            ("AA1-Blue-Gray-S-M", "B000000011"),
            ("AA1-Blue-Gray-L-XL-T01", "B000000012"),
            ("AA1-Navy-1-S", "B000000013"),
            ("AA1-Navy-10", "B000000014"),
            ("AA1-Red-F", "B000000015"),
        ])
        self.assertEqual(catalog_data.mapping_for(catalog, "AA1"), {
            "Blue-Gray": ["B000000011", "B000000012"], "Navy-1": ["B000000013"],
            "Navy": ["B000000014"], "Red": ["B000000015"]})

    def test_special_alias_still_prompts_but_skipping_it_keeps_the_normal_child(self):
        catalog = self.import_rows([
            ("AA1-Red-M", "B000000001"),
            ("AA1-Red-M-1", "B000000001"),
            ("FFO-AA1-RED-M", "B000000001"),
            ("AA1-Blue-L", "B000000002"),
            ("AA1-Blue-L-T02", "B000000002"),
            ("AA1-Green-S", "B000000003"),
            ("FFO-AA1-White-L", "B000000003"),
        ])
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "AA1"), {"Red": ["B000000001"]})
        pending = catalog_data.review_items(catalog, "AA1")
        self.assertEqual({r["seller_sku"] for r in pending if r["shared_child"]},
                         {"AA1-Red-M-1", "FFO-AA1-RED-M"})
        self.assertEqual(catalog_data.require_temporary_asin_ownership(catalog, "AA1", {"Red": ["B000000001"]}), [])

    def test_reviewed_version_in_another_product_cannot_claim_the_wrong_color(self):
        catalog = self.import_rows([
            ("AA1-Red-M", "B000000001"),
            ("AA1-Red-S", "B000000002"),
            ("BB2-White-M-T02", "B000000001"),
        ])
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "AA1"), {"Red": ["B000000002"]})
        with self.assertRaisesRegex(InputError, "不同款号对应不同颜色"):
            catalog_data.mapping_for(catalog, "AA1")

    def test_bad_size_does_not_prevent_importing_a_valid_sibling(self):
        catalog = self.import_rows([
            ("AA1-Red-S", "B000000011"),
            ("AA1-Red-M", "invalid"),
            ("AA1-Red-L", "B000000013"),
            ("BB2-Blue-M", "B000000013"),
        ])
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "AA1"), {"Red": ["B000000011"]})
        self.assertEqual({row["size"] for row in catalog_data.review_items(catalog, "AA1")}, {"M", "L"})
        self.assertFalse(catalog_data.confirmed_mapping(catalog, "BB2"))

    def test_same_edition_multiple_asins_are_reviewed_only_after_version_selection(self):
        catalog = self.import_rows([
            ("AA1-Blue-S", "B000000001"),
            ("AA1-Blue-L", "B000000002"),
            ("AA1-Blue-L-T01", "B000000003"),
            ("AA1-blue-l-t01", "B000000004"),
            ("AA1-Blue-S-T01", "B000000005"),
            ("AA1-blue-S-t01", "B000000005"),
            ("AA1-Blue-XL", "B000000006"),
            ("AA1-blue-xl", "B000000007"),
        ])
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "AA1"), {"Blue": ["B000000005"]})
        self.assertFalse(catalog_data.manual_mapping_required(catalog, "AA1"))
        pending = catalog_data.review_items(catalog, "AA1")
        self.assertEqual({r["asin"] for r in pending}, {"B000000003", "B000000004", "B000000006", "B000000007"})
        self.assertTrue(all('多个 ASIN' in r['reason'] for r in pending))

    def test_unrecognized_tail_is_never_accepted_as_part_of_color_based_on_case(self):
        catalog = self.import_rows([
            ("AA1-Blue-M", "B000000011"),
            ("AA1-Blue-L-T02-test", "B000000012"),
            ("AA1-Blue-S-extra", "B000000013"),
            ("AA1-Blue-XS-EXTRA", "B000000014"),
            ("AA1-Blue-XL-T02-foo-x", "B000000015"),
            ("AA1-Blue-XXL-T02-x-MFN", "B000000016"),
        ])
        pending = catalog_data.review_items(catalog, "AA1")
        self.assertEqual({r["size"] for r in pending}, {"L", "S", "XS", "XL"})
        self.assertTrue(all(r["color"] == "Blue" for r in pending))
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "AA1"), {"Blue": ["B000000011"]})

    def test_ambiguous_style_preserves_prefixes_and_requires_explicit_product_mapping(self):
        catalog = self.import_rows([
            ("AA1", "B000000010"),
            ("AA1-Blue-M", "B000000011"),
            ("AA1-R-Blue-M", "B000000012"),
            ("AA1-R-Green-M", "B000000013"),
            ("AA1-Q-Blue-M", "B000000014"),
            ("AA1-Q-Blue-M-T01", "B000000015"),
            ("AA1-Q-Blue-M-T01-MFN", "B000000015"),
            ("AA1-Q-Pink-M", "B000000016"),
            ("BB2-F-RedPlaid-S", "B000000017"),
        ])
        self.assertTrue(catalog_data.manual_mapping_required(catalog, "AA1"))
        self.assertFalse(catalog_data.manual_mapping_required(catalog, "BB2"))
        self.assertEqual(catalog_data.mapping_for(catalog, "BB2"), {"RedPlaid": ["B000000017"]})
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "AA1"), {})
        self.assertEqual(catalog_data.review_items(catalog, "AA1"), [])
        with self.assertRaisesRegex(InputError, "手动"):
            catalog_data.require_output_catalog(catalog, "AA1", colors=["R-Green"])
        expected = {"Blue": ["B000000011"], "R-Blue": ["B000000012"], "R-Green": ["B000000013"],
                    "Q-Blue": ["B000000015"], "Q-Pink": ["B000000016"]}
        self.assertEqual(catalog["products"]["AA1"]["colors"], expected)
        self.assertEqual({r["color"]: [r["asin"]] for r in catalog_data.manual_mapping_rows(catalog, "AA1")}, expected)
        self.assertEqual(catalog_data.require_temporary_asin_ownership(
            catalog, "AA1", {"MyBlue": ["B000000012", "B000000015"]}), [])
        for asin in ("B000000017", "B000000010"):
            with self.assertRaises(InputError):
                catalog_data.require_temporary_asin_ownership(catalog, "AA1", {"MyBlue": [asin]})
        with self.assertRaisesRegex(InputError, "多个颜色"):
            catalog_data.require_temporary_asin_ownership(
                catalog, "AA1", {"MyBlue": ["B000000012"], "Green": ["B000000012"]})

    def test_different_single_letter_prefixes_need_no_plain_sibling_to_require_review(self):
        catalog = self.import_rows([
            ("AA1-N-Blue-M", "B000000011"), ("AA1-X-Blue-M", "B000000012"),
        ])
        self.assertTrue(catalog_data.manual_mapping_required(catalog, "AA1"))
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "AA1"), {})
        self.assertFalse(catalog_data.review_items(catalog, "AA1"))

    def test_explicit_manual_color_cannot_override_a_foreign_or_inconsistent_claim(self):
        catalog = self.import_rows([
            ("AA1-Blue-M", "B000000011"), ("AA1-P-Blue-L", "B000000012"),
            ("AA1-R-Blue-L", "B000000013"), ("AA1-Wine-M", "B000000013"),
            ("BB2-Blue-M", "B000000012"),
        ])
        self.assertTrue(catalog_data.manual_mapping_required(catalog, "AA1"))
        for asin in ("B000000012", "B000000013"):
            with self.assertRaisesRegex(InputError, "颜色归属冲突"):
                catalog_data.require_temporary_asin_ownership(catalog, "AA1", {"Blue": [asin]})
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "BB2"), {})

    def test_incremental_import_detects_prefix_collision_across_reports(self):
        self.import_rows([("AA1-P-Blue-S", "B000000011")])
        catalog = self.import_rows([("AA1-Blue-M", "B000000012")], incremental=True)
        self.assertTrue(catalog_data.manual_mapping_required(catalog, "AA1"))
        self.assertEqual({r["color"] for r in catalog_data.manual_mapping_rows(catalog, "AA1")},
                         {"P-Blue", "Blue"})

    def test_previous_snapshot_cannot_bypass_prefix_review_and_is_not_rewritten(self):
        catalog = self.import_rows([
            ("AA1-Blue-M", "B000000011"), ("AA1-R-Blue-M", "B000000012"),
            ("AA1-R-Green-S", "B000000013"), ("BB2-White-M", "B000000014"),
        ])
        for row in catalog["records"]:
            row.pop("source_color", None)
            row.pop("manual_mapping_required", None)
        catalog["cleaner_schema"] = 16
        catalog.update(catalog_data.build_index(catalog["records"]))
        before = deepcopy(catalog)
        self.assertTrue(catalog_data.manual_mapping_required(catalog, "AA1"))
        with self.assertRaisesRegex(InputError, "手动"):
            catalog_data.mapping_for(catalog, "AA1")
        self.assertEqual(catalog_data.require_temporary_asin_ownership(
            catalog, "AA1", {"R-Blue": ["B000000012"]}), [])
        self.assertEqual(before, catalog)

    def test_incremental_relisting_supersedes_only_the_reported_size(self):
        self.import_rows([("AA1-Red-S", "B000000011"), ("AA1-Red-M", "B000000012")])
        catalog = self.import_rows([("AA1-Red-S-T01", "B000000013")], incremental=True)
        self.assertEqual(catalog_data.mapping_for(catalog, "AA1"), {"Red": ["B000000012", "B000000013"]})
        catalog = self.import_rows([("AA1-Red-S-T02", "B000000014"), ("AA1-Blue-L", "B000000015")],
                                   incremental=True)
        self.assertEqual(catalog_data.confirmed_mapping(catalog, "AA1"),
                         {"Red": ["B000000012"], "Blue": ["B000000015"]})
        self.assertEqual(len(catalog_data.review_items(catalog, "AA1")), 3)
