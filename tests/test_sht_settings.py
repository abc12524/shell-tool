import dataclasses
import os
import unittest

from sht import Settings
from tests.sht_util import temp_base


class SettingsTest(unittest.TestCase):
    def test_frozen_and_paths_normalized(self):
        base = temp_base(self)
        s = Settings(data_dir=os.path.join(base, "d", "..", "data"),
                     skill_dir=os.path.join(base, "skill"))
        self.assertEqual(os.path.normpath(s.data_dir), os.path.normpath(os.path.join(base, "data")))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            s.output_trim_enabled = False

    def test_evolve_returns_new_snapshot(self):
        base = temp_base(self)
        s = Settings(data_dir=base, skill_dir=base)
        s2 = s.evolve(output_trim_mode="chain")
        self.assertEqual(s.output_trim_mode, "auto")
        self.assertEqual(s2.output_trim_mode, "chain")

    def test_from_env_maps_known_keys(self):
        base = temp_base(self)
        env = {
            "SKILL_CTX_SKILLS": " nohup_run , other ",
            "OUTPUT_TRIM_ENABLED": "yes",
            "OUTPUT_TRIM_MODE": "bogus",
            "OUTPUT_TRIM_ROUTE": "off",
            "OUTPUT_TRIM_MAX_CHARS": "100",
            "SKILL_HUB_TYPE": "gitea",
            "SKILL_HUB_BASE": "http://192.168.30.181:3000/",
            "SKILL_HUB_REPO": "/hollow/skills/",
            "GITEA_TOKEN": "tok",
        }
        s = Settings.from_env(env, data_dir=os.path.join(base, "d"),
                              skill_dir=os.path.join(base, "s"))
        self.assertEqual(s.skill_ctx_skills, ("nohup_run", "other"))
        self.assertTrue(s.output_trim_enabled)
        self.assertEqual(s.output_trim_mode, "auto")
        self.assertEqual(s.output_trim_route, "off")
        self.assertEqual(s.output_trim_max_chars, 200)
        self.assertEqual(s.skill_hub_type, "gitea")
        self.assertEqual(s.skill_hub_base, "http://192.168.30.181:3000")
        self.assertEqual(s.skill_hub_repo, "hollow/skills")
        self.assertEqual(s.skill_hub_token, "tok")

    def test_from_env_github_token_fallback(self):
        base = temp_base(self)
        env = {"SKILL_HUB_TYPE": "github", "GITHUB_TOKEN": "gh"}
        s = Settings.from_env(env, data_dir=base, skill_dir=base)
        self.assertEqual(s.skill_hub_token, "gh")
        self.assertEqual(s.skill_hub_type, "github")

    def test_from_env_infers_token_type_like_hub(self):
        base = temp_base(self)
        s = Settings.from_env({"GITHUB_TOKEN": "gh"}, data_dir=base, skill_dir=base)
        self.assertEqual(s.skill_hub_token, "gh")
        s = Settings.from_env({"GITEA_TOKEN": "gt"}, data_dir=base, skill_dir=base)
        self.assertEqual(s.skill_hub_token, "")
        s = Settings.from_env({"GITEA_TOKEN": "gt", "SKILL_HUB_BASE": "http://g:3000"},
                              data_dir=base, skill_dir=base)
        self.assertEqual(s.skill_hub_token, "gt")


if __name__ == "__main__":
    unittest.main()
