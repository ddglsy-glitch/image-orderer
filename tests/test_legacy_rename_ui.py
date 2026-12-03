"""Exercise the v2 offline handoff using distinct original images and the legacy rename journal."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

SCRIPTS = Path(os.environ.get("IMAGE_ORDERER_TEST_SCRIPTS", Path(__file__).resolve().parents[1] / "app/scripts"))
sys.path.insert(0, str(SCRIPTS))
from image_zip import InputError, load_json, sha256
from rename_files import apply_plan, finish_applied_order, undo


class LegacyRenameUiTests(unittest.TestCase):
    def test_rename_only_checks_recorded_ids_for_untouched_files(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=temporary):
            base = Path(temporary)
            root = base / 'photos'
            root.mkdir()
            source, untouched = root / 'Red.png', root / 'Blue.png'
            for photo, color in ((source, 'red'), (untouched, 'blue')):
                Image.new('RGB', (3, 3), color).save(photo)
            files = []
            for photo in (source, untouched):
                info = photo.stat()
                files.append({'path': photo.name, 'size': info.st_size, 'sha256': sha256(photo),
                              'file_id': [info.st_dev, info.st_ino]})
            manifest = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                        'folder_name': root.name, 'operation': 'rename-only', 'files': files,
                        'renames': [{'source': source.name, 'target': 'Renamed.png'}]}
            original = untouched.rename(base / 'Blue-original.png')
            untouched.write_bytes(original.read_bytes())
            with self.assertRaisesRegex(InputError, '原图身份已变化.*Blue'):
                apply_plan(root, manifest, base / 'rejected')
            self.assertFalse((base / 'rejected').exists())
            self.assertTrue(source.is_file())
            untouched.unlink()
            original.rename(untouched)
            record, result = apply_plan(root, manifest, base / 'accepted')
            self.assertEqual(result['files'][1]['file_id'], files[1]['file_id'])
            self.assertEqual(undo(record)['status'], 'undone')
            files[1].pop('file_id')
            legacy_record, legacy = apply_plan(root, manifest, base / 'legacy')
            self.assertNotIn('file_id', legacy['files'][1])
            self.assertEqual(undo(legacy_record)['status'], 'undone')

    def test_selection_and_mark_methods_follow_the_originals_through_rename_and_undo(self):
        for swap in (True, False):
            with self.subTest(swap=swap), TemporaryDirectory() as temporary:
                base = Path(temporary)
                root = base / "photos"
                root.mkdir()
                names = ["a.png", "b.png", "c.png"]
                targets = ["b.png", "a.png", "c.png"] if swap else ["new.png", "b.png", "c.png"]
                for name, color in zip(names, ("red", "blue", "green")):
                    Image.new("RGB", (3, 3), color).save(root / name)
                files = [{"path": n, "size": (root / n).stat().st_size, "sha256": sha256(root / n)} for n in names]
                sequence = {"color": "Red", "position": 1, "method": "sequence"}
                fixed = {"color": "Red", "position": 9, "method": "fixed"}
                ui = {"checked": [names[0]], "marks": [[names[0], sequence], [names[1], fixed]],
                      "extra": ["Red"], "active": "Red", "display": "numbers"}
                manifest = {"format": "glassbox-image-order", "format_version": 2, "kind": "confirmed",
                            "operation": "rename-only", "folder_name": root.name, "files": files,
                            "groups": [{"id": "g1", "label": "Red", "order": names[:2], "excluded": [],
                                        "slots": {names[0]: "MAIN", names[1]: "PT08"}}],
                            "untouched": [names[2]], "ui": ui, "renames": [
                                {"source": old, "target": new} for old, new in zip(names, targets) if old != new]}
                task = base / "history"
                with patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(base / "locks")):
                    log, result = apply_plan(root, manifest, task)
                    handed = task / "order-after-rename.json"
                    self.assertEqual(load_json(handed), result)
                    self.assertEqual(result["ui"], {**ui, "checked": [targets[0]],
                                                    "marks": [[targets[0], sequence], [targets[1], fixed]]})
                    self.assertEqual(sha256(root / result["ui"]["checked"][0]), files[0]["sha256"])
                    self.assertEqual(result["groups"][0]["slots"], {targets[0]: "MAIN", targets[1]: "PT08"})
                    self.assertEqual(result["untouched"], [names[2]])
                    self.assertEqual(load_json(task / "input-order.json"), manifest)

                    old_output = {**result, "ui": ui}
                    handed.write_text(json.dumps(old_output), encoding="utf-8")
                    finish_applied_order(log, load_json(log))
                    self.assertEqual(load_json(handed), result)
                    self.assertEqual(sha256(root / targets[0]), files[0]["sha256"])
                    edited = {**old_output, "ui": {**ui, "checked": []}}
                    handed.write_text(json.dumps(edited), encoding="utf-8")
                    with self.assertRaisesRegex(InputError, "现有清单与本批不符"):
                        finish_applied_order(log, load_json(log))
                    self.assertEqual(load_json(handed), edited)

                    undo(log)
                    self.assertEqual(load_json(task / "order-restored.json")["ui"], ui)
                    self.assertEqual(sha256(root / names[0]), files[0]["sha256"])


if __name__ == "__main__":
    unittest.main()
