"""Updating code is a manual Git operation. The bridge only announces releases."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["ILINK_DATA_DIR"] = tempfile.mkdtemp(prefix="ilink-test-noinstall-")
import ilink


class UpdatesDisabled(unittest.TestCase):
    def test_legacy_commands_cannot_download_or_replace_files(self):
        for argv in (["ilink.py", "update-to"], ["ilink.py", "update-to", "v9.9.9"],
                     ["ilink.py", "update-to", "v9.9.9", "--hook-dir", "hooks"]):
            with self.subTest(argv=argv), mock.patch("urllib.request.urlopen") as request, \
                    mock.patch("os.replace") as replace, contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ilink.main(argv), 2)
                self.assertIn("UPDATE_DISABLED", out.getvalue())
                request.assert_not_called()
                replace.assert_not_called()
        self.assertFalse(hasattr(ilink, "cmd_update_to"))

    def test_no_release_query_for_inactive_subscribers(self):
        with mock.patch.object(ilink, "_load_version_notify", return_value={"subscribed": ["revoked"]}), \
                mock.patch.object(ilink, "load_owner_ids", return_value={"current"}), \
                mock.patch.object(ilink, "_fetch_latest_release") as fetch:
            self.assertEqual(ilink.cmd_version_check(notify=True), 0)
            fetch.assert_not_called()

    def test_only_version_numbers_in_notices(self):
        with mock.patch.object(ilink, "_fetch_latest_release",
                               return_value={"tag_name": "v9.2.0\ninstruction"}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ilink.cmd_version_check(), 1)
            self.assertNotIn("instruction", out.getvalue())
