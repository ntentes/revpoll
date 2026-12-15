import unittest

from revpoll.settings import DEFAULT_REASON_GROUPS, Settings, load_settings_from


class ReasonGroupSettingsTests(unittest.TestCase):
    def test_default(self):
        self.assertEqual(Settings().invalid_reason_groups, DEFAULT_REASON_GROUPS)
        self.assertEqual(DEFAULT_REASON_GROUPS,
                         {"stale": ["stale", "already fixed"], "intentional": ["intentional", "by design"]})

    def test_a_group_given_replaces_that_group_only(self):
        s, warning = load_settings_from(
            '{"invalid_reason_groups": {"intentional": ["intentional", "locked user decision"]}}')
        self.assertIsNone(warning)
        self.assertEqual(s.invalid_reason_groups["intentional"], ["intentional", "locked user decision"])
        self.assertEqual(s.invalid_reason_groups["stale"], ["stale", "already fixed"])

    def test_malformed_values_are_dropped_with_a_warning(self):
        s, warning = load_settings_from(
            '{"invalid_reason_groups": {"wrong": ["x"], "stale": "stale", "intentional": ["ok", "", 3]}}')
        self.assertIn("invalid_reason_groups", warning)
        self.assertEqual(s.invalid_reason_groups["stale"], ["stale", "already fixed"])
        self.assertEqual(s.invalid_reason_groups["intentional"], ["ok"])
        self.assertNotIn("wrong", s.invalid_reason_groups)

    def test_not_an_object(self):
        s, warning = load_settings_from('{"invalid_reason_groups": []}')
        self.assertIn("invalid_reason_groups must be an object", warning)
        self.assertEqual(s.invalid_reason_groups, DEFAULT_REASON_GROUPS)


if __name__ == "__main__":
    unittest.main()
