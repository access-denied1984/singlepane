#!/usr/bin/env python3
"""Machine configuration: pools, tiers, limits, the owner channel and the projects."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import CONFIG_REPO, SHARED_REPO
from singlepane.settings import config  # noqa: E402

EXAMPLE = Path(__file__).resolve().parent.parent / "docs" / "machine.example.toml"


class Config(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-config-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def write(self, text):
        path = self.dir / "machine.toml"
        path.write_text(text)
        return path

    def test_a_project_file_in_the_playbook_is_overridden_key_by_key_by_the_machine(self):
        projects = self.dir / "projects"
        projects.mkdir()
        (projects / "ec.toml").write_text('''tracker = "acme"
target = "release-*"
review_free = ["bench/"]
verify = "pnpm test"
''')
        machine = config.load(shared=None, projects_dir=projects, path=self.write('''
[pools.c]
client = "claude"
[projects.ec]
repo = "~/work/ec"
key = "EC"
target = "main"
'''))
        project = machine.projects["ec"]
        self.assertEqual((project.tracker, project.target, project.verify), ("acme", "main", "pnpm test"))
        self.assertEqual(project.review_free, ["bench/"])

    def load_project(self, extra="", project_toml=None):
        projects = self.dir / "projects"
        projects.mkdir(exist_ok=True)
        if project_toml is not None:
            (projects / "a.toml").write_text(project_toml)
        return config.load(shared=None, projects_dir=projects, path=self.write(
            f'[pools.c]\nclient = "claude"\n[projects.a]\nrepo = "/x"\nkey = "A"\n{extra}')).projects["a"]

    def test_remote_is_empty_by_default_and_the_commit_author_and_the_deliveries_have_no_default(self):
        project = self.load_project()
        self.assertEqual((project.remote, project.commit_author, dict(project.deliveries)), ("", None, {}))

    def test_remote_commit_author_and_deliveries_come_from_the_project_file_and_the_machine_overrides_a_key(self):
        project = self.load_project(extra='remote = "forgejo"\n', project_toml='''remote = ""
commit_author = "anon <anon@localhost>"
[deliveries]
addon = ["addon/", "unlocker/"]
server = ["server/", "package.json"]
''')
        self.assertEqual((project.remote, project.commit_author), ("forgejo", "anon <anon@localhost>"))
        self.assertEqual(dict(project.deliveries), {"addon": ("addon/", "unlocker/"), "server": ("server/", "package.json")})

    def test_a_malformed_deliveries_table_or_commit_author_is_refused(self):
        for text in ('deliveries = "server/"', '[deliveries]\nserver = "server/"', '[deliveries]\nserver = [1]',
                     'commit_author = "anon"', 'remote = 5'):
            with self.subTest(text=text), self.assertRaises(config.ConfigError):
                self.load_project(project_toml=text if not text.startswith("[") else text)

    def test_regenerate_on_conflict_is_empty_by_default_and_comes_from_the_project_file(self):
        self.assertEqual(self.load_project().regenerate_on_conflict, ())
        project = self.load_project(project_toml='''[[regenerate_on_conflict]]
paths = ["pnpm-lock.yaml", "**/yarn.lock"]
command = "pnpm install --lockfile-only"
''')
        self.assertEqual(project.regenerate_on_conflict,
                         ({"paths": ("pnpm-lock.yaml", "**/yarn.lock"), "command": "pnpm install --lockfile-only"},))

    def test_the_machine_file_overrides_regenerate_on_conflict(self):
        project = self.load_project(extra='regenerate_on_conflict = []\n', project_toml='''[[regenerate_on_conflict]]
paths = ["x.lock"]
command = "true"
''')
        self.assertEqual(project.regenerate_on_conflict, ())

    def test_a_malformed_regenerate_on_conflict_is_refused(self):
        for text in ('regenerate_on_conflict = "x"', 'regenerate_on_conflict = [1]',
                     '[[regenerate_on_conflict]]\ncommand = "x"', '[[regenerate_on_conflict]]\npaths = []\ncommand = "x"',
                     '[[regenerate_on_conflict]]\npaths = ["a"]', '[[regenerate_on_conflict]]\npaths = "a"\ncommand = "x"',
                     '[[regenerate_on_conflict]]\npaths = ["a"]\ncommand = ""',
                     '[[regenerate_on_conflict]]\npaths = ["a"]\ncommand = "x"\nextra = 1'):
            with self.subTest(text=text), self.assertRaises(config.ConfigError):
                self.load_project(project_toml=text)

    def test_a_server_for_the_step_needs_a_policy_and_a_scope_at_load_not_at_the_first_check(self):
        full = {"allocations": '"https://stand:9000"',
                "allocation_policy": '"11111111-1111-4111-8111-111111111111"',
                "allocation_scope": '{resourceSelectors = [{kind = "world", ids = ["22222222-2222-4222-8222-222222222222"]}], '
                                    'actions = ["game.read"]}',
                "allocation_resources": '[{requestKey = "world", type = "world", source = {kind = "template", version = 1}, spec = {}}]'}
        render = lambda keep: "".join(f"{k} = {v}\n" for k, v in full.items() if k in keep)       # noqa: E731
        project = self.load_project(extra=render(full))
        self.assertEqual((project.allocation_policy, project.allocation_scope["actions"]),
                         ("11111111-1111-4111-8111-111111111111", ["game.read"]))
        for missing in ("allocation_policy", "allocation_scope", "allocation_resources"):
            with self.subTest(missing=missing), self.assertRaisesRegex(config.ConfigError, missing):
                self.load_project(extra=render(set(full) - {missing}))
        for bad in ('allocation_scope = {actions = []}', 'allocation_scope = "x"', 'allocation_policy = 5',
                    'allocation_resources = "x"', 'allocation_resources = [1]'):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load_project(extra=render({"allocations"} | ({"allocation_resources"} if "resources" not in bad else set()))
                                  + bad + "\n"
                                  + ("" if "policy" in bad else 'allocation_policy = "p"\n')
                                  + ("" if "scope" in bad else 'allocation_scope = {resourceSelectors = [], actions = []}\n'))

    def test_the_stand_table_is_read_with_its_adapter_and_its_token_file_expanded(self):
        project = self.load_project(extra='[projects.a.stand]\nadapter = "allocation_server"\nurl = "https://stand:9000"\n'
                                          'token_file = "~/stand.token"\n')
        self.assertEqual(project.stand["adapter"], "allocation_server")
        self.assertFalse(project.stand["token_file"].startswith("~"))
        self.assertEqual(config.stand_settings(project)[0], "allocation_server")

    def test_a_stand_table_without_an_adapter_is_refused_at_load(self):
        with self.assertRaisesRegex(config.ConfigError, "adapter"):
            self.load_project(extra='[projects.a.stand]\nurl = "https://stand:9000"\n')

    def test_a_project_without_a_server_needs_none_of_them(self):
        project = self.load_project()
        self.assertEqual((project.allocations, project.allocation_policy, project.allocation_scope), (None, None, {}))

    def test_the_owner_s_word_has_no_login_list_any_more(self):
        with self.assertRaisesRegex(config.ConfigError, "owner_logins"):
            self.load_project(extra='owner_logins = ["kirill"]\n')

    def test_the_acme_project_file_carries_the_delivery_table_the_remote_and_the_commit_author(self):
        shared = config.project_file(CONFIG_REPO / "projects", "acme")
        self.assertEqual((shared["remote"], shared["commit_author"]), ("", "anon <anon@localhost>"))
        project = self.load_project(project_toml=(CONFIG_REPO / "projects" / "acme.toml").read_text())
        self.assertEqual(project.deliveries["addon"],
                         ("addon/", "container/firmware/", "unlocker/", "node/lib/addon-exclude.txt"))
        self.assertIn("stand/server-agent/agent.py", project.deliveries["server"])
        self.assertIn("pnpm-workspace.yaml", project.deliveries["server"])
        self.assertEqual(project.remote, "")

    def test_a_pool_names_the_profile_that_runs_on_its_account(self):
        machine = config.load(shared=None, projects_dir=self.dir / "none", path=self.write('''
[pools.a]
client = "claude"
profile = "acct-a"
[pools.b]
client = "codex"
'''))
        self.assertEqual((machine.pools["a"].profile, machine.pools["b"].profile), ("acct-a", None))

    def test_by_name_only_from_machine_with_default_false(self):
        machine = config.load(shared=None, path=self.write('''
[pools.a]
kind = "endpoint"
check_url = "http://127.0.0.1:1/v1"
profile = "acct-a"
by_name_only = true
[pools.b]
client = "codex"
profile = "acct-b"
'''))
        self.assertEqual((machine.pools["a"].by_name_only, machine.pools["b"].by_name_only), (True, False))

    def test_by_name_only_from_config_repo_and_machine_override(self):
        shared = self.dir / "shared.toml"
        shared.write_text('[pools.a]\nclient = "claude"\nby_name_only = true\n'
                          '[pools.b]\nclient = "codex"\nby_name_only = true\n')
        machine = config.load(shared=shared, path=self.write('[pools.b]\nby_name_only = false\n'))
        self.assertEqual((machine.pools["a"].by_name_only, machine.pools["b"].by_name_only), (True, False))

    def test_a_project_file_for_a_project_this_machine_does_not_run_is_ignored(self):
        projects = self.dir / "projects"
        projects.mkdir()
        (projects / "other.toml").write_text('tracker = "acme"\n')
        machine = config.load(shared=None, projects_dir=projects, path=self.write('''
[pools.c]
client = "claude"
'''))
        self.assertEqual(machine.projects, {})

    def test_an_unknown_key_names_the_layer_it_came_from(self):
        projects = self.dir / "projects"
        projects.mkdir()
        (projects / "ec.toml").write_text('colour = "red"\n')
        with self.assertRaises(config.ConfigError) as error:
            config.load(shared=None, projects_dir=projects, path=self.write('''
[pools.c]
client = "claude"
[projects.ec]
repo = "~/x"
key = "EC"
'''))
        self.assertIn("colour (projects/ec.toml)", str(error.exception))

    def test_the_example_loads(self):
        machine = config.load(EXAMPLE, shared=None, projects_dir=self.dir / "none")
        self.assertIn("claude-work", machine.pools)
        self.assertTrue(machine.projects)

    def test_project_with_defaults_and_key_lookup(self):
        machine = config.load(shared=None, projects_dir=self.dir / "none", path=self.write("""
[pools.c]
client = "claude"
[owner]
channel = "telegram:1"
[projects.study-app]
repo = "~/work/study-app"
key = "EC"
token_file = "~/.config/forgejo/harness-token"
"""))
        project = machine.projects["study-app"]
        self.assertEqual((project.key, project.target, project.detail, project.utc), ("EC", "master", "minimal", False))
        self.assertEqual(project.repo, str(Path.home() / "work/study-app"))
        self.assertEqual(machine.owner_channel, "telegram:1")

    def test_epics_left_in_a_project_file_are_refused_since_the_queue_lives_in_the_controls(self):
        with self.assertRaisesRegex(config.ConfigError, "epics"):
            config.load(shared=None, projects_dir=self.dir / "none", path=self.write(
                '[pools.c]\nclient = "claude"\n[projects.x]\nrepo = "/r"\nkey = "X"\nepics = ["Map replay"]\n'))

    def test_the_old_card_list_is_gone(self):
        with self.assertRaisesRegex(config.ConfigError, "auto_cards"):
            config.load(shared=None, projects_dir=self.dir / "none", path=self.write(
                '[pools.c]\nclient = "claude"\n[projects.x]\nrepo = "/r"\nkey = "X"\nauto_cards = [1]\n'))

    def test_project_needs_repo_and_key(self):
        with self.assertRaises(config.ConfigError):
            config.load(shared=None, projects_dir=self.dir / "none", path=self.write('[pools.c]\nclient = "claude"\n[projects.x]\nrepo = "/r"\n'))

    def test_a_project_retains_the_project_id_and_rejects_a_workspace_id(self):
        machine = config.load(shared=None, projects_dir=self.dir / "none", path=self.write('''
[pools.c]
client = "claude"
[projects.cc]
repo = "/r"
key = "sc"
tracker = "acme"
token_file = "~/.config/acme-tracker/api-key"
project_id = "p1"
'''))
        project = machine.projects["cc"]
        self.assertEqual((project.tracker, project.project_id), ("acme", "p1"))
        with self.assertRaisesRegex(config.ConfigError, "workspace"):
            config.load(shared=None, projects_dir=self.dir / "none", path=self.write(
                '[pools.c]\nclient = "claude"\n[projects.cc]\nrepo = "/r"\nkey = "sc"\ntracker = "acme"\n'
                'workspace = "w1"\nproject_id = "p1"\n'))
        self.assertEqual(project.token_file, str(Path.home() / ".config/acme-tracker/api-key"))

    def test_project_overrides_default_to_the_harness_behaviour_and_validate(self):
        base = '[pools.c]\nclient = "claude"\n[projects.p]\nrepo = "/r"\nkey = "P"\n'
        project = config.load(shared=None, projects_dir=self.dir / "none", path=self.write(base)).projects["p"]
        self.assertEqual((project.delivery, project.comments, project.branch_type), ("push", True, "feat"))
        project = config.load(shared=None, projects_dir=self.dir / "none", path=self.write(base + 'delivery = "pr"\ncomments = false\n')).projects["p"]
        self.assertEqual((project.delivery, project.comments), ("pr", False))
        project = config.load(shared=None, projects_dir=self.dir / "none", path=self.write(base + 'comments = ["design", "decision"]\n')).projects["p"]
        self.assertEqual(project.comments, ["design", "decision"])
        with self.assertRaises(config.ConfigError):
            config.load(shared=None, projects_dir=self.dir / "none", path=self.write(base + 'delivery = "ship"\n'))

    def test_shared_settings_are_overlaid_by_the_machine_file(self):
        shared = self.dir / "shared.toml"
        shared.write_text('''
[pools.a]
client = "claude"
[pools.b]
client = "codex"
[tiers]
standard = ["a:sonnet"]
[limits]
five_hour_max = 85
weekly_max = 95
''')
        machine = config.load(shared=shared, projects_dir=self.dir / "none", path=self.write('''
[pools.b]
client = "codex"
binary = "/opt/codex"
[limits]
five_hour_max = 70
[owner]
channel = "telegram:1"
[projects.p]
repo = "/r"
key = "P"
'''))
        self.assertEqual(sorted(machine.pools), ["a", "b"])
        self.assertEqual(machine.pools["b"].binary, "/opt/codex")
        self.assertEqual(machine.tiers, {"standard": ["a:sonnet"]})
        self.assertEqual((machine.limits.five_hour_max, machine.limits.weekly_max), (70, 95))
        self.assertEqual(sorted(machine.projects), ["p"])

    def test_discussion_profile_comes_from_the_project_file_or_the_machine_and_must_be_a_plain_name(self):
        base = '[pools.c]\nclient = "claude"\n'
        projects = self.dir / "projects"
        projects.mkdir(exist_ok=True)
        (projects / "a.toml").write_text('discussion_profile = "lead"\n')
        load = lambda text: config.load(shared=None, projects_dir=projects, path=self.write(
            text + base + '[projects.a]\nrepo = "/x"\nkey = "A"\n'))
        machine = load("")
        self.assertEqual((machine.discussion_profile, machine.projects["a"].discussion_profile), (None, "lead"))
        machine = load('discussion_profile = "fallback"\n')
        self.assertEqual((machine.discussion_profile, machine.projects["a"].discussion_profile), ("fallback", "lead"))
        for bad in ('"a b"', '"x;rm"', '5', '""'):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                load(f"discussion_profile = {bad}\n")
        (projects / "a.toml").write_text('discussion_profile = "../x"\n')
        with self.assertRaises(config.ConfigError):
            load("")

    def test_the_machine_default_discussion_profile_is_a_fact_of_the_machine_not_of_the_shared_file(self):
        shared = self.dir / "shared.toml"
        shared.write_text('discussion_profile = "lead"\n')
        with self.assertRaises(config.ConfigError):
            config.load(shared=shared, projects_dir=self.dir / "none", path=self.write(
                '[pools.c]\nclient = "claude"\n[projects.a]\nrepo = "/x"\nkey = "A"\n'))

    def test_queue_limits_have_defaults_and_read_the_dotted_keys(self):
        base = '[pools.a]\nclient = "claude"\n[tiers]\nstandard = ["a:sonnet"]\n[projects.p]\nrepo = "/r"\nkey = "P"\n'
        machine = config.load(shared=None, projects_dir=self.dir / "none", path=self.write(base))
        self.assertEqual((machine.limits.queue_reservation_expiry, machine.limits.queue_max_retries), (600, 0))
        machine = config.load(shared=None, projects_dir=self.dir / "none", path=self.write(
            base + '[limits]\nfive_hour_max = 70\nqueue.reservation_expiry = 120\nqueue.max_retries = 2\n'))
        self.assertEqual((machine.limits.five_hour_max, machine.limits.queue_reservation_expiry,
                          machine.limits.queue_max_retries), (70, 120, 2))

    def test_a_machine_can_switch_one_key_of_a_shared_pool(self):
        shared = self.dir / "shared.toml"
        shared.write_text('[pools.codex]\nclient = "codex"\nprofile = "codex"\n[pools.a]\nclient = "claude"\nprofile = "a"\n')
        machine = config.load(shared=shared, path=self.write('[pools.codex]\nprofile = ""\n'))
        self.assertEqual((machine.pools["codex"].client, machine.pools["codex"].profile), ("codex", ""))
        self.assertEqual(machine.pools["a"].profile, "a")

    def test_the_shared_file_of_the_config_repository_loads_alone(self):
        machine = config.load(EXAMPLE, repo=SHARED_REPO, projects_dir=self.dir / "none")
        self.assertIn("claude-work", machine.pools)

    def test_review_other_account_defaults_to_prefer_and_is_validated(self):
        base = '[pools.a]\nclient = "claude"\n'
        load = lambda text: config.load(shared=None, projects_dir=self.dir / "none", path=self.write(base + text))
        self.assertEqual(load("").review_other_account, "prefer")
        self.assertEqual(load('[review]\nother_account = "require"\n').review_other_account, "require")
        with self.assertRaises(config.ConfigError) as raised:
            load('[review]\nother_account = "never"\n')
        self.assertIn("review.other_account", str(raised.exception))
        self.assertIn("never", str(raised.exception))

    def test_review_other_account_comes_from_the_shared_file(self):
        shared = self.dir / "shared.toml"
        shared.write_text('[pools.a]\nclient = "claude"\n[review]\nother_account = "require"\n')
        machine = config.load(shared=shared, projects_dir=self.dir / "none", path=self.write(""))
        self.assertEqual(machine.review_other_account, "require")


if __name__ == "__main__":
    unittest.main()


def test_merge_approval_defaults_to_github_and_accepts_run_review():
    from singlepane.settings import config
    assert config.Project.__dataclass_fields__["merge_approval"].default == "github"
    assert config.checked_settings("p", {"merge_approval": "run_review"})["merge_approval"] == "run_review"
    assert config.checked_settings("p", {"merge_approval": "github"})["merge_approval"] == "github"


def test_merge_approval_refuses_other_values():
    import pytest
    from singlepane.settings import config
    with pytest.raises(config.ConfigError, match="merge_approval"):
        config.checked_settings("p", {"merge_approval": "auto"})


def test_poll_every_defaults_to_five_minutes_and_refuses_nonsense():
    import pytest
    from singlepane.settings import config
    assert config.Project.__dataclass_fields__["poll_every"].default == 300
    assert config.checked_settings("p", {"poll_every": 60})["poll_every"] == 60
    for bad in (0, -5, 86401, "300", True, 1.5):
        with pytest.raises(config.ConfigError, match="poll_every"):
            config.checked_settings("p", {"poll_every": bad})
