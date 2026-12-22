"""Offline regression tests; no real accounts, network or grade writes."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src import api, cli, paths, platforms, profiles


class ProfileTests(unittest.TestCase):
    def test_invalid_aliases(self):
        for value in ("../other", "", "CON", "a/b", "a.b", "a"*41):
            with self.subTest(value=value), self.assertRaises(ValueError):
                profiles.account_name(value)
        self.assertEqual(profiles.account_name("Teacher-A"), "teacher-a")

    def test_legacy_and_distinct_profiles(self):
        default = profiles.profile_paths("zhixue", "default")
        self.assertEqual(default["STATE"], paths.STATE)
        a = profiles.profile_paths("zhixue", "teacher-a")
        b = profiles.profile_paths("zhixue", "teacher-b")
        c = profiles.profile_paths("qitian", "teacher-a")
        for key in a:
            self.assertEqual(len({a[key], b[key], c[key], default[key]}), 4)

    def test_scope_restores_paths_and_clears_cache(self):
        old_state, old_exam = api.STATE, cli.EXAM
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.multiple(paths, DATA=root/"data", LOGS=root/"logs", IMGS=root/"images"):
                with profiles.profile_scope("zhixue", "a", cli, api) as current:
                    self.assertEqual(api.STATE, current["STATE"])
                    self.assertEqual(cli.EXAM, current["EXAM"])
                    self.assertIsNone(api._COOKIE_CACHE)
                    api._COOKIE_CACHE = object()
                    with self.assertRaises(ValueError):
                        with profiles.profile_scope("zhixue", "a", cli, api):
                            self.fail("concurrent use must be blocked")
                self.assertEqual(api.STATE, old_state)
                self.assertEqual(cli.EXAM, old_exam)
                self.assertIsNone(api._COOKIE_CACHE)

    def test_other_platform_online_commands_blocked(self):
        for cmd in ("grade", "status", "review", "revert"):
            with self.subTest(cmd=cmd), patch.object(api, "post") as post:
                self.assertEqual(cli.main(["--platform", "qitian", cmd]), 3)
                post.assert_not_called()

    def test_zhixue_login_checks_progress_not_file_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, config = Path(tmp)/"state", Path(tmp)/"config"
            state.touch()
            config.touch()
            args = SimpleNamespace(platform="zhixue", wait=1)
            with patch.multiple(cli, STATE=state, CONFIG=config), patch.object(api, "topic_default", return_value="1,-1"):
                for result, expected in (({"done": 0, "total": 300}, 0), ({"done": None, "total": None}, 3)):
                    with patch.object(api, "progress", return_value=result):
                        self.assertEqual(cli.cmd_check_login(args), expected)
                with patch.object(api, "progress", side_effect=api.AuthExpired("expired")):
                    self.assertEqual(cli.cmd_check_login(args), 2)
                with patch.object(api, "progress", side_effect=OSError("network")):
                    self.assertEqual(cli.cmd_check_login(args), 3)


class PlatformTests(unittest.TestCase):
    def test_only_platform_https_allowed(self):
        platform = platforms.PLATFORMS["qitian"]
        self.assertTrue(platform.allows("https://teacher.7net.cc/"))
        for url in ("http://7net.cc/", "https://7net.cc.evil.test/", "https://a@7net.cc/",
                    "https://7net.cc:444/", "https://evil.test/"):
            self.assertFalse(platform.allows(url))

    def test_protected_marker_requires_origin_and_visibility(self):
        target = "https://teacher.7net.cc/work"
        page = MagicMock()
        page.url = target
        page.locator.return_value.all.return_value = []
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.first.is_visible.return_value = True
        self.assertEqual(platforms.page_status("qitian", page, target, "#teacher"), "verified")
        page.locator.return_value.first.is_visible.return_value = False
        self.assertEqual(platforms.page_status("qitian", page, target, "#teacher"), "unknown")
        page.url = "https://teacher.7net.cc/#/login"
        self.assertEqual(platforms.page_status("qitian", page, target, "#teacher"), "login_required")
        page.url = "https://evil.test/work"
        self.assertEqual(platforms.page_status("qitian", page, target, "#teacher"), "unknown")


if __name__ == "__main__":
    unittest.main()
