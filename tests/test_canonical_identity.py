"""Verify the independent add-on's existing API-owned token contract."""
import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch
from deploy import install


class CanonicalIdentityTests(unittest.TestCase):
    def test_native_installer_account_and_token_match_api(self):
        self.assertEqual(install.SERVICE_USER, "media-vision-api")
        self.assertEqual(install.TOKEN, Path("/var/lib/media-vision-api/mvartwork-token"))
        self.assertIn("User=media-vision-api\n", install.SERVICE)
        self.assertIn("Group=media-vision-api\n", install.SERVICE)
        self.assertIn("Environment=MVARTWORK_TOKEN_FILE=/var/lib/media-vision-api/mvartwork-token\n", install.SERVICE)
        self.assertIn("ReadWritePaths=/var/lib/mvartwork\n", install.SERVICE)
        self.assertEqual(install.DATA, Path("/var/lib/mvartwork"))

    def test_entry_point_uses_same_default_and_preserves_explicit_override(self):
        for env, expected in (
            ({}, install.TOKEN),
            ({"MVARTWORK_TOKEN_FILE": "/qa/explicit-token"}, Path("/qa/explicit-token")),
        ):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                    patch.object(Path, "read_text", autospec=True, return_value="synthetic-test-token\n") as read, \
                    patch("mvartwork.service.serve") as serve:
                runpy.run_module("mvartwork.__main__", run_name="__main__")
                read.assert_called_once_with(expected)
                serve.assert_called_once_with("/var/lib/mvartwork", "synthetic-test-token", 9494)
