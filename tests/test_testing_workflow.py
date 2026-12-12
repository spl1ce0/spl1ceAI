import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import bot as bot_module
from cogs.billing.cog import Billing, resolve_webhook_port
from cogs.dev import (
    Dev,
    is_branch_update_allowed,
    parse_update_target,
    resolve_website_dir,
)
from cogs.utils.constants import Emojis


class TestRuntimeEnvOverrides(unittest.TestCase):
    def test_resolve_db_path_default_and_override(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bot_module.resolve_db_path(), "bot.db")

        with patch.dict(os.environ, {"DB_PATH": "  bot_test.db  "}, clear=True):
            self.assertEqual(bot_module.resolve_db_path(), "bot_test.db")

    def test_resolve_dev_guild_id_handles_empty_valid_and_invalid(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(bot_module.resolve_dev_guild_id())

        with patch.dict(os.environ, {"DEV_GUILD_ID": "1027212609608491148"}, clear=True):
            self.assertEqual(bot_module.resolve_dev_guild_id(), 1027212609608491148)

        with patch.dict(os.environ, {"DEV_GUILD_ID": "not-an-id"}, clear=True):
            self.assertIsNone(bot_module.resolve_dev_guild_id())

    def test_resolve_webhook_port_precedence_and_disable(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_webhook_port(), 8080)

        with patch.dict(os.environ, {"PORT": "9090"}, clear=True):
            self.assertEqual(resolve_webhook_port(), 9090)

        with patch.dict(os.environ, {"WEBHOOK_PORT": "8081", "PORT": "9090"}, clear=True):
            self.assertEqual(resolve_webhook_port(), 8081)

        with patch.dict(os.environ, {"WEBHOOK_PORT": "0"}, clear=True):
            self.assertEqual(resolve_webhook_port(), 0)

        with patch.dict(os.environ, {"WEBHOOK_PORT": "invalid"}, clear=True):
            self.assertEqual(resolve_webhook_port(), 8080)

    def test_parse_update_target_main_pr_branch_and_validation(self):
        # Default / main works even when non-main updates are disabled (prod)
        self.assertEqual(parse_update_target(None, allow_non_main=False), ("branch", "main", "main"))
        self.assertEqual(parse_update_target("main", allow_non_main=False), ("branch", "main", "main"))

        with self.assertRaises(ValueError):
            parse_update_target("19", allow_non_main=False)
        with self.assertRaises(ValueError):
            parse_update_target("fix/quote-command", allow_non_main=False)

        # PR formats when enabled (test bot)
        self.assertEqual(parse_update_target("19", allow_non_main=True), ("pr", "19", "PR #19"))
        self.assertEqual(parse_update_target("#19", allow_non_main=True), ("pr", "19", "PR #19"))
        self.assertEqual(parse_update_target("pr/19", allow_non_main=True), ("pr", "19", "PR #19"))
        self.assertEqual(
            parse_update_target("<https://github.com/spl1ce0/spl1ceAI/pull/19>", allow_non_main=True),
            ("pr", "19", "PR #19"),
        )

        # Branch names when enabled
        self.assertEqual(
            parse_update_target("fix/quote-command", allow_non_main=True),
            ("branch", "fix/quote-command", "branch `fix/quote-command`"),
        )

        # Reject unsafe refs / injection attempts
        for bad in ("; rm -rf /", "../main", "-flag", "foo..bar", "bad name"):
            with self.assertRaises(ValueError, msg=f"Expected rejection for {bad!r}"):
                parse_update_target(bad, allow_non_main=True)

    def test_is_branch_update_allowed_env_flag(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(is_branch_update_allowed())
        with patch.dict(os.environ, {"ALLOW_BRANCH_UPDATE": "1"}, clear=True):
            self.assertTrue(is_branch_update_allowed())
        with patch.dict(os.environ, {"ALLOW_BRANCH_UPDATE": "false"}, clear=True):
            self.assertFalse(is_branch_update_allowed())

    def test_resolve_website_dir_precedence_and_defaults(self):
        with patch.dict(os.environ, {"HOME": "/home/ubuntu", "USER": "ubuntu"}, clear=True):
            self.assertEqual(resolve_website_dir(), "/home/ubuntu/spl1ceAI-website")

        with patch.dict(os.environ, {"HOME": "/home/debian", "USER": "debian"}, clear=True):
            self.assertEqual(resolve_website_dir(), "/home/debian/spl1ceAI-website")

        with patch.dict(
            os.environ,
            {"HOME": "/home/debian", "USER": "debian", "ALLOW_BRANCH_UPDATE": "1"},
            clear=True,
        ):
            self.assertEqual(resolve_website_dir(), "/home/debian/spl1ceAI-website")

        with patch.dict(
            os.environ,
            {"HOME": "/home/debian", "USER": "debian", "WEBSITE_DIR": "  ~/custom-site  "},
            clear=True,
        ):
            self.assertEqual(resolve_website_dir(), "/home/debian/custom-site")


class TestBillingWebhookDisableAndDevSync(unittest.IsolatedAsyncioTestCase):
    async def test_billing_skips_webhook_server_when_port_is_zero(self):
        fake_bot = MagicMock()
        with patch.dict(os.environ, {"WEBHOOK_PORT": "0"}, clear=True):
            cog = Billing(fake_bot)
            self.assertIsNone(cog.webhook_server)
            cog.billing_service.sync_active_subscriptions = AsyncMock()
            await cog.cog_load()
            await cog.cog_unload()

    async def test_commands_sync_local_copies_global_before_syncing(self):
        fake_bot = MagicMock()
        fake_bot.tree = MagicMock()
        fake_bot.tree.copy_global_to = MagicMock()
        fake_bot.tree.sync = AsyncMock(return_value=[])

        guild = MagicMock(spec=discord.Guild)
        guild.id = 123456

        ctx = MagicMock()
        ctx.guild = guild
        ctx.message = MagicMock()
        ctx.message.add_reaction = AsyncMock()

        cog = Dev(fake_bot)
        with patch("cogs.dev.GuildConverter.convert", new=AsyncMock(return_value=guild)):
            await cog.sync.callback(cog, ctx, scope="local", target=None)

        fake_bot.tree.copy_global_to.assert_called_once_with(guild=guild)
        fake_bot.tree.sync.assert_awaited_once_with(guild=guild)
        ctx.message.add_reaction.assert_awaited_once_with(Emojis.SUCCESS)

    async def test_commands_sync_global_does_not_copy_global(self):
        fake_bot = MagicMock()
        fake_bot.tree = MagicMock()
        fake_bot.tree.copy_global_to = MagicMock()
        fake_bot.tree.sync = AsyncMock(return_value=[])

        ctx = MagicMock()
        ctx.message = MagicMock()
        ctx.message.add_reaction = AsyncMock()

        cog = Dev(fake_bot)
        await cog.sync.callback(cog, ctx, scope="global", target=None)

        fake_bot.tree.copy_global_to.assert_not_called()
        fake_bot.tree.sync.assert_awaited_once_with(guild=None)
        ctx.message.add_reaction.assert_awaited_once_with(Emojis.SUCCESS)

    async def test_update_bot_rejects_pr_when_locked_to_main(self):
        fake_bot = MagicMock()
        fake_bot.db_manager = MagicMock()
        fake_bot.db_manager.save_system_state = AsyncMock()

        ctx = MagicMock()
        ctx.message = MagicMock()
        ctx.message.add_reaction = AsyncMock()
        ctx.reply = AsyncMock()

        cog = Dev(fake_bot)
        with patch.dict(os.environ, {}, clear=True):
            await cog.update_bot.callback(cog, ctx, target="#19")

        ctx.message.add_reaction.assert_awaited_once_with(Emojis.ERROR)
        ctx.reply.assert_awaited_once()
        self.assertIn("ALLOW_BRANCH_UPDATE=1", ctx.reply.call_args.args[0])
        fake_bot.db_manager.save_system_state.assert_not_awaited()

    async def test_update_bot_invokes_script_with_pr_and_bot_pid_and_cleans_up_on_error(self):
        fake_bot = MagicMock()
        fake_bot.user = MagicMock()
        fake_bot.db_manager = MagicMock()
        fake_bot.db_manager.save_system_state = AsyncMock()
        fake_bot.db_manager.delete_system_state = AsyncMock()

        status_msg = MagicMock()
        status_msg.id = 999
        status_msg.edit = AsyncMock()

        ctx = MagicMock()
        ctx.channel = MagicMock(id=10)
        ctx.message = MagicMock(id=20)
        ctx.message.add_reaction = AsyncMock()
        ctx.message.remove_reaction = AsyncMock()
        ctx.reply = AsyncMock(return_value=status_msg)

        fake_proc = MagicMock()
        fake_proc.returncode = 1
        fake_proc.communicate = AsyncMock(return_value=(b"", b"fatal: couldn't find remote ref pull/999/head"))

        cog = Dev(fake_bot)
        with (
            patch.dict(os.environ, {"ALLOW_BRANCH_UPDATE": "1"}, clear=True),
            patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)) as mock_exec,
        ):
            await cog.update_bot.callback(cog, ctx, target="#999")

        mock_exec.assert_awaited_once()
        args = mock_exec.call_args.args
        kwargs = mock_exec.call_args.kwargs
        self.assertEqual(args, ("./update.sh", "pr", "999"))
        self.assertEqual(kwargs["env"]["BOT_PID"], str(os.getpid()))
        fake_bot.db_manager.delete_system_state.assert_awaited_once_with("restart_info")
        status_msg.edit.assert_awaited_once()
        self.assertIn("PR #999", status_msg.edit.call_args.kwargs["content"])

    async def test_update_web_rejects_non_main_when_locked(self):
        fake_bot = MagicMock()
        fake_bot.user = MagicMock(id=729113113475022859)

        ctx = MagicMock()
        ctx.message = MagicMock()
        ctx.message.add_reaction = AsyncMock()
        ctx.reply = AsyncMock()

        cog = Dev(fake_bot)
        with patch.dict(os.environ, {"HOME": "/home/ubuntu", "USER": "ubuntu"}, clear=True):
            await cog.update_web.callback(cog, ctx, target="#12")

        ctx.message.add_reaction.assert_awaited_once_with(Emojis.ERROR)
        ctx.reply.assert_awaited_once()
        self.assertIn("ALLOW_BRANCH_UPDATE=1", ctx.reply.call_args.args[0])

    async def test_update_web_passes_branch_website_dir_and_client_id(self):
        fake_bot = MagicMock()
        fake_bot.user = MagicMock(id=1480340874515714118)

        status_msg = MagicMock()
        status_msg.edit = AsyncMock()

        ctx = MagicMock()
        ctx.message = MagicMock()
        ctx.message.add_reaction = AsyncMock()
        ctx.message.remove_reaction = AsyncMock()
        ctx.reply = AsyncMock(return_value=status_msg)

        fake_proc = MagicMock()
        fake_proc.returncode = 0
        fake_proc.communicate = AsyncMock(return_value=(b"ok", b""))

        cog = Dev(fake_bot)
        with (
            patch.dict(
                os.environ,
                {"HOME": "/home/debian", "USER": "debian", "ALLOW_BRANCH_UPDATE": "1"},
                clear=True,
            ),
            patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)) as mock_exec,
        ):
            await cog.update_web.callback(cog, ctx, target="feat/dashboard")

        mock_exec.assert_awaited_once()
        self.assertEqual(mock_exec.call_args.args, ("./update_website.sh", "branch", "feat/dashboard"))
        env = mock_exec.call_args.kwargs["env"]
        self.assertEqual(env["WEBSITE_DIR"], "/home/debian/spl1ceAI-website")
        self.assertEqual(env["VITE_DISCORD_CLIENT_ID"], "1480340874515714118")
        ctx.message.add_reaction.assert_any_await(Emojis.SUCCESS)
        self.assertIn("branch `feat/dashboard`", status_msg.edit.call_args.kwargs["content"])

    async def test_update_web_passes_pr_target(self):
        fake_bot = MagicMock()
        fake_bot.user = MagicMock(id=1480340874515714118)

        status_msg = MagicMock()
        status_msg.edit = AsyncMock()

        ctx = MagicMock()
        ctx.message = MagicMock()
        ctx.message.add_reaction = AsyncMock()
        ctx.message.remove_reaction = AsyncMock()
        ctx.reply = AsyncMock(return_value=status_msg)

        fake_proc = MagicMock()
        fake_proc.returncode = 0
        fake_proc.communicate = AsyncMock(return_value=(b"ok", b""))

        cog = Dev(fake_bot)
        with (
            patch.dict(
                os.environ,
                {"HOME": "/home/debian", "USER": "debian", "ALLOW_BRANCH_UPDATE": "1"},
                clear=True,
            ),
            patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)) as mock_exec,
        ):
            await cog.update_web.callback(cog, ctx, target="#42")

        mock_exec.assert_awaited_once()
        self.assertEqual(mock_exec.call_args.args, ("./update_website.sh", "pr", "42"))
        self.assertIn("PR #42", status_msg.edit.call_args.kwargs["content"])

    async def test_update_web_preserves_explicit_vite_client_id(self):
        fake_bot = MagicMock()
        fake_bot.user = MagicMock(id=729113113475022859)

        status_msg = MagicMock()
        status_msg.edit = AsyncMock()

        ctx = MagicMock()
        ctx.message = MagicMock()
        ctx.message.add_reaction = AsyncMock()
        ctx.message.remove_reaction = AsyncMock()
        ctx.reply = AsyncMock(return_value=status_msg)

        fake_proc = MagicMock()
        fake_proc.returncode = 0
        fake_proc.communicate = AsyncMock(return_value=(b"ok", b""))

        cog = Dev(fake_bot)
        with (
            patch.dict(
                os.environ,
                {
                    "HOME": "/home/ubuntu",
                    "USER": "ubuntu",
                    "VITE_DISCORD_CLIENT_ID": "999999999999999999",
                },
                clear=True,
            ),
            patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)) as mock_exec,
        ):
            await cog.update_web.callback(cog, ctx, target=None)

        env = mock_exec.call_args.kwargs["env"]
        self.assertEqual(mock_exec.call_args.args, ("./update_website.sh", "branch", "main"))
        self.assertEqual(env["WEBSITE_DIR"], "/home/ubuntu/spl1ceAI-website")
        self.assertEqual(env["VITE_DISCORD_CLIENT_ID"], "999999999999999999")


class TestUpdateWebsiteScript(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parent.parent
        self.script_path = self.repo_root / "update_website.sh"
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmpdir.name)

        # Create a bare remote git repo with `main` and `feat/test-branch`
        self.remote_repo = self.base / "remote.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.remote_repo)], check=True, capture_output=True)

        seed = self.base / "seed"
        subprocess.run(["git", "clone", str(self.remote_repo), str(seed)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(seed), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)

        (seed / ".gitignore").write_text("dist/\nnode_modules/\n", encoding="utf-8")
        (seed / "package.json").write_text('{"name":"site","version":"1.0.0"}\n', encoding="utf-8")
        (seed / "package-lock.json").write_text('{"lockfileVersion":3,"v":1}\n', encoding="utf-8")
        (seed / "index.html").write_text("main-v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
        subprocess.run(["git", "-C", str(seed), "commit", "-m", "initial"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "main"], check=True, capture_output=True)

        # Create a feature branch with a different package-lock.json
        subprocess.run(["git", "-C", str(seed), "checkout", "-b", "feat/test-branch"], check=True, capture_output=True)
        (seed / "package-lock.json").write_text('{"lockfileVersion":3,"v":2}\n', encoding="utf-8")
        (seed / "index.html").write_text("feat-v2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
        subprocess.run(["git", "-C", str(seed), "commit", "-m", "feat branch"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "feat/test-branch"], check=True, capture_output=True)

        # Also expose a PR ref (`refs/pull/42/head`) on the bare remote
        subprocess.run(["git", "-C", str(seed), "checkout", "-b", "pr-42"], check=True, capture_output=True)
        (seed / "index.html").write_text("pr-42-content\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
        subprocess.run(["git", "-C", str(seed), "commit", "-m", "pr 42"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(seed), "push", "origin", "HEAD:refs/pull/42/head"], check=True, capture_output=True)

        # Stub `npm` executable that logs invocations and creates node_modules / dist
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.npm_log = self.base / "npm.log"
        npm_stub = self.bin_dir / "npm"
        npm_stub.write_text(
            "#!/bin/bash\n"
            "set -e\n"
            f'echo "$*|VITE_DISCORD_CLIENT_ID=${{VITE_DISCORD_CLIENT_ID:-}}" >> "{self.npm_log}"\n'
            'if [ "$1" = "ci" ] || [ "$1" = "install" ]; then\n'
            '    mkdir -p node_modules\n'
            'elif [ "$1" = "run" ] && [ "$2" = "build" ]; then\n'
            '    mkdir -p dist\n'
            '    cp index.html dist/index.html\n'
            'fi\n',
            encoding="utf-8",
        )
        npm_stub.chmod(npm_stub.stat().st_mode | stat.S_IXUSR)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run_script(self, *args: str, website_dir: Path, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '')}",
            "WEBSITE_DIR": str(website_dir),
            "WEBSITE_REPO_URL": str(self.remote_repo),
            "VITE_DISCORD_CLIENT_ID": "1480340874515714118",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(self.script_path), *args],
            env=env,
            capture_output=True,
            text=True,
        )

    def test_auto_clone_skip_unchanged_npm_ci_and_branch_switch(self):
        target_dir = self.base / "fresh-site"

        # 1. Fresh clone on main: runs npm ci + npm run build
        res1 = self._run_script("main", website_dir=target_dir)
        self.assertEqual(res1.returncode, 0, msg=res1.stderr + res1.stdout)
        self.assertEqual((target_dir / "dist" / "index.html").read_text(encoding="utf-8"), "main-v1\n")
        lines1 = self.npm_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines1), 2)
        self.assertIn("ci --no-audit --no-fund|VITE_DISCORD_CLIENT_ID=1480340874515714118", lines1[0])
        self.assertIn("run build|VITE_DISCORD_CLIENT_ID=1480340874515714118", lines1[1])

        # 2. Second run on main with unchanged package-lock.json and node_modules present: skips npm ci
        res2 = self._run_script("main", website_dir=target_dir)
        self.assertEqual(res2.returncode, 0, msg=res2.stderr + res2.stdout)
        lines2 = self.npm_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines2), 3)
        self.assertIn("run build|", lines2[2])

        # 3. Switch to feat/test-branch where package-lock.json changed: runs npm ci + npm run build
        res3 = self._run_script("branch", "feat/test-branch", website_dir=target_dir)
        self.assertEqual(res3.returncode, 0, msg=res3.stderr + res3.stdout)
        self.assertEqual((target_dir / "dist" / "index.html").read_text(encoding="utf-8"), "feat-v2\n")
        lines3 = self.npm_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines3), 5)
        self.assertIn("ci --no-audit --no-fund|", lines3[3])
        self.assertIn("run build|", lines3[4])

        # 4. Deploy PR #42 (same package-lock.json as feat/test-branch): skips npm ci, builds PR head
        res4 = self._run_script("pr", "42", website_dir=target_dir)
        self.assertEqual(res4.returncode, 0, msg=res4.stderr + res4.stdout)
        self.assertEqual((target_dir / "dist" / "index.html").read_text(encoding="utf-8"), "pr-42-content\n")
        lines4 = self.npm_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines4), 6)
        self.assertIn("run build|", lines4[5])

    def test_handles_existing_non_git_dir_with_dist_safely(self):
        target_dir = self.base / "rsync-only-site"
        (target_dir / "dist").mkdir(parents=True)
        (target_dir / "dist" / "legacy.txt").write_text("old-rsync-file\n", encoding="utf-8")

        res = self._run_script("branch", "main", website_dir=target_dir)
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertTrue((target_dir / ".git").is_dir())
        self.assertEqual((target_dir / "dist" / "index.html").read_text(encoding="utf-8"), "main-v1\n")

    def test_rejects_invalid_branch_name_and_pr_number(self):
        target_dir = self.base / "bad-branch-site"
        res_branch = self._run_script("branch", "../evil", website_dir=target_dir)
        self.assertNotEqual(res_branch.returncode, 0)
        self.assertIn("Invalid branch name", res_branch.stdout + res_branch.stderr)

        res_pr = self._run_script("pr", "not-a-num", website_dir=target_dir)
        self.assertNotEqual(res_pr.returncode, 0)
        self.assertIn("Invalid PR number", res_pr.stdout + res_pr.stderr)


if __name__ == "__main__":
    unittest.main()
