import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_astra_max import storage


DATA = files("codex_astra_max").joinpath("data")
PROFILE = DATA.joinpath("profile.toml").read_text(encoding="utf-8")
POLICY = DATA.joinpath("policy.md").read_text(encoding="utf-8")


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "codex"
        self.config = self.home / "config.toml"
        self.guide = self.home / "AGENTS.md"
        self.override = self.home / "AGENTS.override.md"
        self.backups = self.home / "backups" / "codex-astra-max"

    def plan(self):
        return storage.build_plan(self.home, PROFILE, POLICY)

    def apply(self):
        return storage.apply_plan(self.home, PROFILE, POLICY)

    def restore(self, backup):
        storage.restore_backup(self.home, backup.name)

    def originals(self):
        self.home.mkdir()
        self.config.write_bytes(b'# Local preference\r\nmodel = "earlier"\r\n')
        self.guide.write_bytes("Personal guidance with a snowman \u2603.\r\n".encode())

    def snapshots(self):
        return sorted(p for p in self.backups.iterdir() if p.is_dir())

    def interrupt_on(self, path, exception):
        real_write = storage._write_checked
        triggered = False

        def write(change):
            nonlocal triggered
            if change.path == path and not triggered:
                triggered = True
                raise exception
            return real_write(change)

        return patch.object(storage, "_write_checked", side_effect=write)

    def test_read_only_plan_and_fresh_noop(self):
        planned = self.plan()
        self.assertEqual([change.name for change in planned], ["config.toml", "AGENTS.md"])
        self.assertTrue(all(change.before is None and change.changed for change in planned))
        self.assertFalse(self.home.exists())
        self.home.mkdir()
        for change in planned:
            (self.home / change.name).write_bytes(change.after)
        self.assertTrue(all(not change.changed for change in self.plan()))
        self.assertIsNone(self.apply())
        self.assertEqual({p.name for p in self.home.iterdir()}, {"config.toml", "AGENTS.md"})
        self.backups.mkdir(parents=True)
        self.assertIsNone(self.apply())
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_inspect_guidance_reads_only_the_selected_instructions(self):
        self.assertEqual(storage.inspect_guidance(self.home, POLICY), (self.guide.name, False))
        self.assertFalse(self.home.exists())
        self.home.mkdir()
        self.config.write_bytes(b"This is not TOML")
        self.guide.write_bytes(POLICY.encode())
        self.assertEqual(storage.inspect_guidance(self.home, POLICY), (self.guide.name, True))
        self.override.write_bytes(b"Another instruction\n")
        self.assertEqual(storage.inspect_guidance(self.home, POLICY), (self.override.name, False))
        self.assertFalse(self.backups.exists())

    def test_apply_backup_noop_and_byte_exact_restore(self):
        self.originals()
        planned = self.plan()
        backup = self.apply()
        self.assertEqual(backup.parent, self.backups)
        self.assertRegex(backup.name, r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}$")
        for change in planned:
            self.assertEqual((backup / change.name).read_bytes(), change.before)
            self.assertEqual((self.home / change.name).read_bytes(), change.after)
        self.assertIsNone(self.apply())
        self.assertEqual(self.snapshots(), [backup])
        self.restore(backup)
        self.restore(backup)
        for change in planned:
            self.assertEqual((self.home / change.name).read_bytes(), change.before)

    def test_restore_distinguishes_empty_files_from_absent_files(self):
        self.home.mkdir()
        self.guide.write_bytes(b"")
        backup = self.apply()
        self.assertFalse((backup / self.config.name).exists())
        self.assertEqual((backup / self.guide.name).read_bytes(), b"")
        self.restore(backup)
        self.assertFalse(self.config.exists())
        self.assertEqual(self.guide.read_bytes(), b"")

    def test_only_the_active_nonempty_guidance_is_modified(self):
        self.originals()
        base = self.guide.read_bytes()
        for empty in (b"", b" \r\n\t", "\u2003".encode()):
            with self.subTest(empty=empty):
                self.override.write_bytes(empty)
                self.assertEqual(self.plan()[1].name, self.guide.name)
                backup = self.apply()
                self.assertEqual(self.override.read_bytes(), empty)
                self.restore(backup)
        self.override.write_bytes(b"Active override\n")
        backup = self.apply()
        self.assertEqual(self.guide.read_bytes(), base)
        self.assertFalse((backup / self.guide.name).exists())
        self.assertEqual((backup / self.override.name).read_bytes(), b"Active override\n")
        self.restore(backup)
        self.assertEqual(self.override.read_bytes(), b"Active override\n")

    def test_non_whitespace_and_invalid_utf8_overrides_keep_priority(self):
        self.originals()
        base = self.guide.read_bytes()
        for active in (b"\xef\xbb\xbf", b"\x1e"):
            with self.subTest(active=active):
                self.override.write_bytes(active)
                self.assertEqual(self.plan()[1].name, self.override.name)
        self.override.write_bytes(b"\xff")
        with self.assertRaisesRegex(storage.StorageError, "AGENTS.override.md.*invalid UTF-8"):
            self.apply()
        self.assertEqual(self.override.read_bytes(), b"\xff")
        self.assertEqual(self.guide.read_bytes(), base)
        self.assertFalse(self.backups.exists())

    def test_restore_ignores_unmodified_targets(self):
        self.home.mkdir()
        self.config.write_bytes(self.plan()[0].after)
        backup = self.apply()
        self.assertFalse((backup / self.config.name).exists())
        self.config.write_bytes(b"# A later, unrelated edit\n")
        self.restore(backup)
        self.assertEqual(self.config.read_bytes(), b"# A later, unrelated edit\n")
        self.assertFalse(self.guide.exists())

    def test_conflicting_user_edits_stop_restore_before_any_write(self):
        self.originals()
        backup = self.apply()
        installed = self.config.read_bytes()
        self.guide.write_bytes(b"My later edit\n")
        with self.assertRaisesRegex(storage.StorageError, r"AGENTS\.md.*current edits"):
            self.restore(backup)
        self.assertEqual(self.config.read_bytes(), installed)
        self.assertEqual(self.guide.read_bytes(), b"My later edit\n")
        self.guide.unlink()
        with self.assertRaisesRegex(storage.StorageError, r"AGENTS\.md"):
            self.restore(backup)
        self.assertEqual(self.config.read_bytes(), installed)

    def test_corrupt_original_or_manifest_cannot_restore(self):
        self.originals()
        backup = self.apply()
        installed = self.config.read_bytes()
        (backup / self.guide.name).write_bytes(b"Modified backup\n")
        with self.assertRaisesRegex(storage.StorageError, "integrity"):
            self.restore(backup)
        self.assertEqual(self.config.read_bytes(), installed)
        (backup / "manifest.json").write_bytes(b" " * 8193)
        with self.assertRaisesRegex(storage.StorageError, "size"):
            self.restore(backup)

    def test_backup_id_and_manifest_reject_unexpected_paths(self):
        with self.assertRaisesRegex(storage.StorageError, "backup ID"):
            storage.restore_backup(self.home, "../outside")
        self.assertFalse(self.home.exists())
        backup = self.apply()
        manifest = backup / "manifest.json"
        data = json.loads(manifest.read_bytes())
        record = data["files"].pop(self.guide.name)
        for name in ("../outside", "dir/config.toml", r"..\outside", "auth.json", "CONFIG.TOML"):
            with self.subTest(name=name):
                data["files"][name] = record
                manifest.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaisesRegex(storage.StorageError, "target names"):
                    self.restore(backup)
                del data["files"][name]
        with self.assertRaisesRegex(storage.StorageError, "direct Codex home"):
            storage.build_plan(self.home / ".." / "codex", PROFILE, POLICY)

    def test_backup_is_bound_to_its_codex_home(self):
        backup = self.apply()
        other = self.root / "another-home"
        shutil.copytree(self.home, other)
        with self.assertRaisesRegex(storage.StorageError, "different Codex home"):
            storage.restore_backup(other, backup.name)
        self.assertEqual((other / self.config.name).read_bytes(), self.config.read_bytes())

    def test_failed_apply_rolls_back_before_returning(self):
        self.originals()
        originals = [c.before for c in self.plan()]
        with self.interrupt_on(self.guide, OSError("interrupted write")):
            with self.assertRaisesRegex(storage.StorageError, "interrupted write"):
                self.apply()
        self.assertEqual([self.config.read_bytes(), self.guide.read_bytes()], originals)
        self.assertFalse((self.backups / "pending").exists())
        self.assertEqual(len(self.snapshots()), 1)
        self.assertIsNotNone(self.apply())

    def test_failed_restore_rolls_back_to_the_installed_contents(self):
        self.originals()
        backup = self.apply()
        installed = [self.config.read_bytes(), self.guide.read_bytes()]
        with self.interrupt_on(self.guide, OSError("interrupted restore")):
            with self.assertRaisesRegex(storage.StorageError, "interrupted restore"):
                self.restore(backup)
        self.assertEqual([self.config.read_bytes(), self.guide.read_bytes()], installed)
        self.assertFalse((self.backups / "pending").exists())
        self.restore(backup)
        self.assertEqual(self.guide.read_bytes(), (backup / self.guide.name).read_bytes())

    def test_interrupted_apply_recovers_originally_missing_files(self):
        with self.interrupt_on(self.guide, KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.apply()
        backup, = self.snapshots()
        self.assertTrue(self.config.exists())
        self.assertFalse(self.guide.exists())
        with self.assertRaisesRegex(storage.StorageError, backup.name):
            self.apply()
        self.restore(backup)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.guide.exists())
        self.assertFalse((self.backups / "pending").exists())

    def test_interrupted_restore_can_resume_from_a_mixed_state(self):
        self.originals()
        original = [self.config.read_bytes(), self.guide.read_bytes()]
        backup = self.apply()
        installed_guide = self.guide.read_bytes()
        with self.interrupt_on(self.guide, KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.restore(backup)
        self.assertEqual(self.config.read_bytes(), original[0])
        self.assertEqual(self.guide.read_bytes(), installed_guide)
        self.restore(backup)
        self.assertEqual([self.config.read_bytes(), self.guide.read_bytes()], original)
        self.assertFalse((self.backups / "pending").exists())

    def test_intervening_change_after_backup_is_preserved(self):
        self.originals()
        original_config = self.config.read_bytes()
        save = storage._save_backup

        def edit_after_backup(*args):
            result = save(*args)
            self.guide.write_bytes(b"Edit during apply\n")
            return result

        with patch.object(storage, "_save_backup", side_effect=edit_after_backup):
            with self.assertRaisesRegex(storage.StorageError, r"AGENTS\.md.*current edits"):
                self.apply()
        self.assertEqual(self.config.read_bytes(), original_config)
        self.assertEqual(self.guide.read_bytes(), b"Edit during apply\n")

    def test_new_override_during_apply_is_detected(self):
        self.originals()
        original = self.config.read_bytes()
        save = storage._save_backup

        def override_after_backup(*args):
            result = save(*args)
            self.override.write_bytes(b"New override\n")
            return result

        with patch.object(storage, "_save_backup", side_effect=override_after_backup):
            with self.assertRaisesRegex(storage.StorageError, "active global instructions"):
                self.apply()
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(self.override.read_bytes(), b"New override\n")

    def test_edit_to_next_target_rolls_back_an_earlier_write(self):
        self.originals()
        original = self.config.read_bytes()
        actual_write = storage._write_checked

        def edit_before_commit(write):
            if write.path == self.guide:
                self.guide.write_bytes(b"Concurrent edit\n")
            actual_write(write)

        with patch.object(storage, "_write_checked", side_effect=edit_before_commit):
            with self.assertRaisesRegex(storage.StorageError, r"AGENTS\.md.*current edits"):
                self.apply()
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(self.guide.read_bytes(), b"Concurrent edit\n")
        self.assertFalse((self.backups / "pending").exists())

    def test_edit_to_an_already_written_target_preserves_other_rollbacks(self):
        self.originals()
        original = self.config.read_bytes()
        actual_write = storage._write_checked
        planned_guide = self.plan()[1].after

        def edit_after_commit(write):
            actual_write(write)
            if write.path == self.guide and write.after == planned_guide:
                self.guide.write_bytes(b"Concurrent edit\n")

        with patch.object(storage, "_write_checked", side_effect=edit_after_commit):
            with self.assertRaisesRegex(storage.StorageError, "Use restore"):
                self.apply()
        backup, = self.snapshots()
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(self.guide.read_bytes(), b"Concurrent edit\n")
        self.assertEqual((self.backups / "pending").read_text(), backup.name)
        self.assertRaisesRegex(storage.StorageError, "Copy the original AGENTS.md", self.restore, backup)
        self.guide.write_bytes((backup / self.guide.name).read_bytes())
        self.restore(backup)
        self.assertFalse((self.backups / "pending").exists())

    def test_lock_excludes_a_second_process_and_releases_after_termination(self):
        self.originals()
        self.backups.mkdir(parents=True)
        code = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "from codex_astra_max.storage import _locked\n"
            "with _locked(Path(sys.argv[1])):\n"
            "    print('locked', flush=True)\n"
            "    time.sleep(15)\n"
        )
        pythonpath = str(Path(storage.__file__).resolve().parents[1])
        if os.environ.get("PYTHONPATH"):
            pythonpath += os.pathsep + os.environ["PYTHONPATH"]
        env = dict(os.environ, PYTHONPATH=pythonpath)
        with subprocess.Popen(
            [sys.executable, "-c", code, str(self.backups)],
            stdout=subprocess.PIPE, text=True, env=env,
        ) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), "locked")
                with self.assertRaisesRegex(storage.StorageError, "Another transaction"):
                    self.apply()
            finally:
                child.kill()
                child.wait(timeout=10)
        self.assertIsNotNone(self.apply())

    def test_file_symlinks_are_rejected(self):
        self.home.mkdir()
        outside = self.root / "external"
        outside.write_bytes(b"Outside this profile\n")
        try:
            self.config.symlink_to(outside)
        except OSError:
            self.skipTest("Creating a file symlink requires additional access here.")
        with self.assertRaisesRegex(storage.StorageError, "Linked or redirected"):
            self.apply()
        self.assertEqual(outside.read_bytes(), b"Outside this profile\n")
        self.config.unlink()
        backup = self.apply()
        (backup / "manifest.json").unlink()
        (backup / "manifest.json").symlink_to(outside)
        with self.assertRaisesRegex(storage.StorageError, "Linked or redirected"):
            self.restore(backup)
        self.assertEqual(outside.read_bytes(), b"Outside this profile\n")

    def test_redirected_backup_directory_is_rejected(self):
        self.home.mkdir()
        outside = self.root / "external"
        outside.mkdir()
        link = self.home / "backups"
        if os.name == "nt":
            import _winapi

            try:
                _winapi.CreateJunction(str(outside), str(link))
            except PermissionError:
                self.skipTest("Creating a real directory junction requires additional access here.")
        else:
            link.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(storage.StorageError, "Linked or redirected"):
            self.apply()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(self.config.exists())

    def test_reparse_attribute_is_rejected_even_for_a_directory(self):
        self.home.mkdir()
        redirect = self.home / "backups"
        redirect.mkdir()
        real_stat = Path.lstat

        def flagged(path):
            info = real_stat(path)
            if path == storage._disk(redirect):
                return SimpleNamespace(
                    st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
                )
            return info

        with patch.object(Path, "lstat", new=flagged):
            with self.assertRaisesRegex(storage.StorageError, "Linked or redirected"):
                self.apply()
        self.assertEqual(list(redirect.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_posix_file_permissions(self):
        self.originals()
        self.config.chmod(0o640)
        backup = self.apply()
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE((backup / self.config.name).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
        self.restore(backup)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o640)

    @unittest.skipUnless(os.name == "nt", "Windows discretionary access control list")
    def test_windows_preserves_a_distinct_file_acl(self):
        self.originals()
        dump = self.root / "acl.txt"

        def acl():
            subprocess.run(
                ["icacls.exe", str(self.config), "/save", str(dump), "/q"],
                check=True, capture_output=True,
            )
            return dump.read_bytes()

        inherited = acl()
        # Add an entry for the well-known Anonymous Logon SID to this fixture.
        result = subprocess.run(
            ["icacls.exe", str(self.config), "/deny", "*S-1-5-7:(W)"],
            capture_output=True,
        )
        original = acl()
        if result.returncode or original == inherited:
            self.skipTest("A distinct file ACL cannot be created on this filesystem.")
        backup = self.apply()
        self.assertEqual(acl(), original)
        self.restore(backup)
        self.assertEqual(acl(), original)


if __name__ == "__main__":
    unittest.main()
