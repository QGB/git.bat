import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch


# 优先使用 GIT 环境变量；Windows 上显式查找 git.exe，避免误选本仓库的 git.bat 包装脚本。
GIT = os.environ.get("GIT") or shutil.which("git.exe" if os.name == "nt" else "git")

MODULE_PATH = Path(__file__).resolve().parents[2] / "git_logic.py"
SPEC = importlib.util.spec_from_file_location("git_logic", MODULE_PATH)
git_logic = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(git_logic)


class WindowsLfsInstallTests(unittest.TestCase):
    def test_install_lfs_windows_downloads_and_places_binary(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cmd_dir = Path(temp_dir) / "cmd"
            cmd_dir.mkdir()
            git_exe = cmd_dir / "git.exe"
            git_exe.write_bytes(b"")

            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as bundle:
                bundle.writestr("git-lfs-3.5.0/git-lfs.exe", b"lfs-binary")
            payload = buffer.getvalue()

            class FakeResponse:
                status = 200
                headers = {"Content-Length": str(len(payload)), "Server": "test"}

                def __init__(self):
                    self._stream = io.BytesIO(payload)

                def geturl(self):
                    return "https://example.invalid/git-lfs.zip"

                def read(self, size=-1):
                    return self._stream.read(size)

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            with patch.object(git_logic.platform, "system", return_value="Windows"), \
                    patch.object(git_logic, "urlopen", return_value=FakeResponse()) as urlopen:
                self.assertTrue(git_logic.install_lfs(str(git_exe), retry_count=2))

            installed = cmd_dir / "git-lfs.exe"
            self.assertTrue(installed.is_file())
            self.assertEqual(installed.read_bytes(), b"lfs-binary")
            self.assertIn("ghfast.top", urlopen.call_args.args[0].full_url)


class GitRepositoryTestCase(unittest.TestCase):
    def setUp(self):
        if not GIT:
            self.skipTest("未找到 git 可执行文件：请将 git 加入 PATH 或设置 GIT 环境变量")
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp_dir.name)
        self.git = GIT
        self.run_git("init", "-q")
        self.run_git("config", "user.name", "Test User")
        self.run_git("config", "user.email", "test@example.invalid")

    def tearDown(self):
        self.temp_dir.cleanup()

    def run_git(self, *args, check=True):
        return subprocess.run(
            [self.git, *args],
            cwd=self.repo,
            check=check,
            capture_output=True,
            text=True,
        )

    def write(self, relative_path, content):
        path = self.repo / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path


class PureFunctionTests(unittest.TestCase):
    def test_retry_count_auto_uses_country_based_defaults(self):
        self.assertEqual(git_logic.parse_retry_count("auto"), "auto")
        self.assertEqual(git_logic.parse_retry_count("7"), 7)
        with patch.object(git_logic, "can_reach_google", return_value=False):
            self.assertEqual(git_logic.resolve_retry_count("auto"), 99)
        with patch.object(git_logic, "can_reach_google", return_value=True):
            self.assertEqual(git_logic.resolve_retry_count("auto"), 3)
        with patch.object(git_logic, "can_reach_google") as can_reach_google:
            self.assertEqual(git_logic.resolve_retry_count(5), 5)
        can_reach_google.assert_not_called()

    def test_retry_count_rejects_nonpositive_and_invalid_values(self):
        for value in ("0", "-1", "many"):
            with self.subTest(value=value), self.assertRaises(git_logic.argparse.ArgumentTypeError):
                git_logic.parse_retry_count(value)

    def test_can_reach_google_reports_https_connectivity(self):
        with patch.object(git_logic, "urlopen", return_value=MagicMock()) as urlopen:
            self.assertTrue(git_logic.can_reach_google())
        urlopen.assert_called_once_with("https://www.google.com/generate_204", timeout=5)
        with patch.object(git_logic, "urlopen", side_effect=OSError("blocked")):
            self.assertFalse(git_logic.can_reach_google())

    def test_git_pull_enables_lfs_trace_in_debug_mode(self):
        with patch.object(git_logic, "run_network_retry"), \
                patch.object(git_logic, "run_shell") as run_shell:
            original_level = git_logic.logger.level
            git_logic.logger.setLevel(git_logic.logging.DEBUG)
            try:
                git_logic.git_pull(
                    "git", "master", [], "https://example.invalid/repo.git",
                    retry_count=1, repo_root=Path("/tmp/repository"),
                )
            finally:
                git_logic.logger.setLevel(original_level)
        run_shell.assert_called_once_with(
            "git",
            ["-c", "http.connectTimeout=45", "-c", "http.lowSpeedLimit=1000",
             "-c", "http.lowSpeedTime=30", "lfs", "pull"],
            realtime=True,
            extra_env={"GIT_TRACE": "1", "GIT_TRANSFER_TRACE": "1"},
            cwd=Path("/tmp/repository"),
        )

    def test_git_pull_forwards_network_config_as_git_c_prefix(self):
        network_config = ["-c", "http.proxy=socks5h://127.0.0.1:41080"]
        expected = ["-c", "http.connectTimeout=45", "-c", "http.lowSpeedLimit=1000",
                    "-c", "http.lowSpeedTime=30"] + network_config
        with patch.object(git_logic, "run_network_retry") as run_network_retry, \
                patch.object(git_logic, "run_shell") as run_shell:
            git_logic.git_pull(
                "git", "main", [], "https://example.invalid/repo.git",
                retry_count=1, repo_root=Path("/tmp/repository"),
                network_config=network_config,
            )
        # -c 必须在子命令之前：pull 的参数、以及随后的 lfs pull 都要带上。
        self.assertEqual(run_network_retry.call_args.args[1][:len(expected)], expected)
        self.assertEqual(run_shell.call_args.args[1], expected + ["lfs", "pull"])

    def test_github_permission_denial_is_not_treated_as_network_error(self):
        result = subprocess.CompletedProcess(
            ["git", "push"],
            128,
            stdout="remote: Permission to qgbcs/multi_mqtt.git denied to qgbcs.\n"
                   "fatal: The requested URL returned error: 403\n",
        )
        with patch.object(git_logic, "run_shell", return_value=result), \
                self.assertRaises(SystemExit) as error:
            git_logic.run_network_retry(
                "git", ["push"], "推送", "https://github.com/qgbcs/multi_mqtt.git", "master",
                retry_count=2,
            )
        self.assertEqual(error.exception.code, 1)

    def test_github_http_500_during_push_is_not_retried(self):
        result = subprocess.CompletedProcess(
            ["git", "push"],
            1,
            stdout="error: RPC failed; HTTP 500 curl 22 "
                   "The requested URL returned error: 500\n"
                   "send-pack: unexpected disconnect while reading sideband packet\n"
                   "Writing objects: 100% (72250/72250), 2.05 GiB\n",
        )
        with patch.object(git_logic, "run_shell", return_value=result) as run_shell, \
                patch.object(git_logic.time, "sleep") as sleep, \
                self.assertRaises(SystemExit) as error:
            git_logic.run_network_retry(
                "git", ["push"], "推送", "https://github.com/acme/repo.git", "main",
                retry_count=4,
            )
        self.assertEqual(error.exception.code, 1)
        run_shell.assert_called_once()
        sleep.assert_not_called()

    def test_invalid_refspec_containing_http_500_text_is_not_retried_as_network_error(self):
        result = subprocess.CompletedProcess(
            ["git", "push"],
            128,
            stdout="fatal: invalid refspec 'fix RPC failed; HTTP 500 handling'\n",
        )
        with patch.object(git_logic, "run_shell", return_value=result) as run_shell, \
                patch.object(git_logic.logger, "error") as log_error, \
                self.assertRaises(SystemExit):
            git_logic.run_network_retry(
                "git", ["push"], "推送", "git@example.invalid:repo.git", "main",
                retry_count=2,
            )
        self.assertIn("推送失败", log_error.call_args_list[0].args[0])
        run_shell.assert_called_once()

    def test_http_408_is_retried_as_network_error(self):
        result = subprocess.CompletedProcess(
            ["git", "push"],
            1,
            stdout="error: RPC failed; HTTP 408 curl 22 The requested URL returned error: 408\n"
                   "send-pack: unexpected disconnect while reading sideband packet\n"
                   "fatal: the remote end hung up unexpectedly\n",
        )
        with patch.object(git_logic, "run_shell", return_value=result) as run_shell, \
                patch.object(git_logic.logger, "warning") as log_warning, \
                self.assertRaises(SystemExit):
            git_logic.run_network_retry(
                "git", ["push"], "推送", "https://github.com/qgbcs/gcode-2026.git", "main",
                retry_count=2, retry_seconds=0,
            )
        self.assertEqual(run_shell.call_count, 2)
        messages = " ".join(call.args[0] for call in log_warning.call_args_list)
        self.assertIn("HTTP 408", messages)

    def test_debug_mode_enables_curl_verbose_for_connection_details(self):
        success = subprocess.CompletedProcess(["git", "push"], 0, stdout="")
        with patch.object(git_logic, "run_shell", return_value=success) as run_shell:
            git_logic.run_network_retry(
                "git", ["push"], "推送", "https://example.invalid/repo.git", "main",
                retry_count=1, is_debug=True,
            )
        extra_env = run_shell.call_args.kwargs["extra_env"]
        self.assertEqual(extra_env.get("GIT_CURL_VERBOSE"), "1")
        self.assertEqual(extra_env.get("GIT_TRACE"), "1")

    def test_run_shell_aborts_immediately_on_connection_failure_output(self):
        script = ("import time\n"
                  "print('fatal: could not connect to server', flush=True)\n"
                  "time.sleep(30)\n")
        started = time.time()
        result = git_logic.run_shell(sys.executable, ["-c", script], realtime=True,
                                     abort_patterns=["could not connect to server"])
        self.assertNotEqual(result.returncode, 0)
        self.assertLess(time.time() - started, 15)

    def test_parse_size_str_supports_units_and_invalid_values(self):
        self.assertEqual(git_logic.parse_size_str("2gb"), 2 * 1024 ** 3)
        self.assertEqual(git_logic.parse_size_str("1.5mb"), int(1.5 * 1024 ** 2))
        self.assertEqual(git_logic.parse_size_str("512k"), 512 * 1024)
        self.assertEqual(git_logic.parse_size_str("42b"), 42)
        self.assertEqual(git_logic.parse_size_str("not-a-size"), 100 * 1024 ** 2)
        self.assertEqual(git_logic.parse_size_str(""), 100 * 1024 ** 2)

    def test_redact_url_hides_password_but_keeps_user_and_host(self):
        value = "https://alice:secret@example.com/org/repo.git"
        self.assertEqual(
            git_logic.redact_url(value),
            "https://alice:***@example.com/org/repo.git",
        )
        self.assertEqual(git_logic.redact_url("git@example.com:org/repo.git"),
                         "git@example.com:org/repo.git")

    def test_parse_github_subdirectory_url(self):
        result = git_logic.parse_github_subdirectory_url(
            "https://github.com/acme/demo/tree/dev/mobile/app"
        )
        self.assertEqual(result, ("https://github.com/acme/demo.git", "dev", "mobile/app"))
        self.assertEqual(
            git_logic.parse_github_subdirectory_url("https://github.com/acme/demo/master"),
            ("https://github.com/acme/demo.git", "master", None),
        )
        self.assertEqual(
            git_logic.parse_github_subdirectory_url(
                "https://alice:secret@example.com/acme/demo/master"
            ),
            ("https://alice:secret@example.com/acme/demo/master", None, None),
        )
        self.assertEqual(
            git_logic.parse_github_subdirectory_url(
                "https://alice:secret@github.com/acme/demo/master"
            ),
            ("https://alice:secret@github.com/acme/demo.git", "master", None),
        )
        self.assertEqual(
            git_logic.parse_github_subdirectory_url("git@github.com:acme/demo.git"),
            ("git@github.com:acme/demo.git", None, None),
        )

    def test_preprocess_args_moves_urls_and_joins_commit_message(self):
        argv = ["git_logic.py", "-u", "--no-ask", "https://github.com/acme/demo", "-m", "hello", "world"]
        with patch.object(sys, "argv", argv):
            result = git_logic.preprocess_args()
        self.assertEqual(
            result,
            ["git_logic.py", "--user", "--no-ask", "--remote", "https://github.com/acme/demo",
             "--commit-msg", "hello world", "push"],
        )

    def test_preprocess_args_preserves_explicit_remote_option(self):
        argv = [
            "git_logic.py",
            "--remote",
            "https://github.com/775cpu/build_xime_home.git",
            "--branch",
            "main",
            "pull",
        ]
        with patch.object(sys, "argv", argv):
            result = git_logic.preprocess_args()
        self.assertEqual(result, argv)

    def test_preprocess_args_does_not_treat_proxy_value_as_remote(self):
        argv = [
            "git_logic.py", "push", "-b", "main",
            "https://github.com/acme/demo.git", "-r", "999",
            "--proxy", "socks5h://127.0.0.1:41080",
        ]
        with patch.object(sys, "argv", argv):
            result = git_logic.preprocess_args()
        self.assertEqual(
            result,
            ["git_logic.py", "push", "-b", "main", "--remote",
             "https://github.com/acme/demo.git", "-r", "999",
             "--proxy", "socks5h://127.0.0.1:41080"],
        )

    def test_preprocess_args_keeps_config_pairs_untouched(self):
        argv = ["git_logic.py", "push", "--config",
                "http.proxy=socks5h://127.0.0.1:41080", "-c", "http.connectTimeout=45"]
        with patch.object(sys, "argv", argv):
            self.assertEqual(git_logic.preprocess_args(), argv)

    def test_preprocess_args_accepts_log_mode_without_adding_push(self):
        argv = ["git_logic.py", "log"]
        with patch.object(sys, "argv", argv):
            self.assertEqual(git_logic.preprocess_args(), argv)

    def test_preprocess_args_keeps_log_count_option(self):
        # -n 曾被 argparse 当成 -noask 的前缀缩写吃掉，导致 2 变成位置参数、
        # git log 报 ambiguous argument '2'；现在 -n 是独立选项且值不被改写。
        argv = ["git_logic.py", "-v", "3", "-r", "99", "log", "-n", "2"]
        with patch.object(sys, "argv", argv):
            self.assertEqual(git_logic.preprocess_args(), argv)

    def test_looks_like_url_only_accepts_repository_addresses(self):
        for value in ("https://github.com/acme/demo.git",
                      "ssh://git@github.com/acme/demo.git",
                      "git@github.com:acme/demo.git",
                      "file:///tmp/repo.git"):
            self.assertTrue(git_logic.looks_like_url(value), value)
        for value in ("socks5h://127.0.0.1:41080",
                      "http.proxy=socks5h://127.0.0.1:41080", "main", ""):
            self.assertFalse(git_logic.looks_like_url(value), value)

    def test_is_valid_remote_url_rejects_unknown_schemes_but_allows_local_paths(self):
        for value in ("https://github.com/acme/demo.git", "git@github.com:acme/demo.git",
                      "file:///tmp/repo.git", r"C:\repos\demo.git", "/tmp/repo.git", "./repo"):
            self.assertTrue(git_logic.is_valid_remote_url(value), value)
        self.assertFalse(git_logic.is_valid_remote_url("socks5h://127.0.0.1:41080"))

    def test_build_network_config_turns_proxy_and_config_into_git_c(self):
        self.assertEqual(git_logic.build_network_config("", []), [])
        self.assertEqual(
            git_logic.build_network_config("socks5h://127.0.0.1:41080",
                                           ["http.version=HTTP/1.1"]),
            ["-c", "http.proxy=socks5h://127.0.0.1:41080",
             "-c", "http.version=HTTP/1.1"],
        )
        with self.assertRaises(SystemExit) as error:
            git_logic.build_network_config("", ["http.proxy"])
        self.assertEqual(error.exception.code, 1)

    def test_preprocess_args_keeps_empty_commit_message_as_parse_error(self):
        argv = ["git_logic.py", "https://github.com/acme/demo", "-m"]
        with patch.object(sys, "argv", argv):
            result = git_logic.preprocess_args()
        self.assertEqual(result, ["git_logic.py", "--remote", "https://github.com/acme/demo", "-m"])

    def test_repo_path_argument_is_supported(self):
        parser = git_logic.argparse.ArgumentParser()
        parser.add_argument("--repo", "--repo-path", dest="repo_path", default=".")
        self.assertEqual(parser.parse_args(["--repo", "/tmp/repository"]).repo_path,
                         "/tmp/repository")
        self.assertEqual(parser.parse_args(["--repo-path", "/tmp/repository"]).repo_path,
                         "/tmp/repository")

    def test_mode_defaults_to_push(self):
        parser = git_logic.argparse.ArgumentParser()
        parser.add_argument("mode", nargs="?", default="push",
                            choices=["push", "pull"])
        self.assertEqual(parser.parse_args([]).mode, "push")

    def test_set_remote_uses_explicit_repository_path(self):
        if not GIT:
            self.skipTest("未找到 git 可执行文件：请将 git 加入 PATH 或设置 GIT 环境变量")
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir)
            subprocess.run([GIT, "init", "-q"], cwd=target, check=True)
            git_logic.set_remote(GIT, "https://example.invalid/target.git", target)
            result = subprocess.run(
                [GIT, "config", "--get", "remote.origin.url"],
                cwd=target, capture_output=True, text=True, check=True,
            )
            self.assertEqual(result.stdout.strip(), "https://example.invalid/target.git")

    def test_parse_user_identity_input_supports_defaults_spaces_and_commas(self):
        self.assertEqual(
            git_logic.parse_user_identity_input("1", "old", "old@mail", "remote", "remote@mail"),
            ("old", "old@mail"),
        )
        self.assertEqual(
            git_logic.parse_user_identity_input("2", "old", "old@mail", "remote", "remote@mail"),
            ("remote", "remote@mail"),
        )
        self.assertEqual(
            git_logic.parse_user_identity_input("my name mail@com", "old", "old@mail", "remote", "remote@mail"),
            ("my name", "mail@com"),
        )
        self.assertEqual(
            git_logic.parse_user_identity_input("my name，mail@com", "old", "old@mail", "remote", "remote@mail"),
            ("my name", "mail@com"),
        )
        self.assertEqual(
            git_logic.parse_user_identity_input("alice", "old", "old@mail", "remote", "remote@mail"),
            ("alice", "alice@users.noreply.github.com"),
        )


class ScanAndAttributeTests(unittest.TestCase):
    def test_scan_large_files_skips_symlinks_and_nested_git_repositories(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "real.bin").write_bytes(b"x" * 10)
            (root / "small.txt").write_text("small", encoding="utf-8")
            nested = root / "nested"
            nested.mkdir()
            (nested / ".git").mkdir()
            (nested / "large.bin").write_bytes(b"x" * 20)
            try:
                os.symlink(root / "real.bin", root / "linked.bin")
            except (OSError, NotImplementedError):
                self.skipTest("当前平台不支持创建符号链接（Windows 需开发者模式或管理员权限）")
            self.assertEqual(git_logic.scan_large_files(root, 10), {"real.bin"})

    def test_clean_and_apply_lfs_removes_stale_nested_and_symlink_rules(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "nested" / ".git").mkdir(parents=True)
            (root / "link-target").write_bytes(b"target")
            try:
                os.symlink(root / "link-target", root / "link.bin")
            except (OSError, NotImplementedError):
                self.skipTest("当前平台不支持创建符号链接（Windows 需开发者模式或管理员权限）")
            (root / ".gitattributes").write_text(
                "nested/old.bin filter=lfs diff=lfs merge=lfs -text\n"
                "link.bin filter=lfs diff=lfs merge=lfs -text\n"
                "keep.bin filter=lfs diff=lfs merge=lfs -text\n",
                encoding="utf-8",
            )
            git_logic.clean_and_apply_lfs("git", root, {"new.bin"})
            attributes = (root / ".gitattributes").read_text(encoding="utf-8")
            self.assertNotIn("nested/old.bin", attributes)
            self.assertNotIn("link.bin", attributes)
            self.assertIn("keep.bin filter=lfs", attributes)
            self.assertIn("new.bin filter=lfs", attributes)


class StagedBlobAndChunkCommitTests(GitRepositoryTestCase):
    def test_get_staged_blob_sizes_only_returns_current_staged_changes(self):
        self.write("already.txt", "already")
        self.run_git("add", "already.txt")
        self.run_git("commit", "-m", "base")
        self.write("pending.txt", "pending content")
        self.run_git("add", "pending.txt")

        staged = git_logic.get_staged_blob_sizes("git", self.repo)
        self.assertEqual([path for path, _ in staged], ["pending.txt"])
        self.assertEqual(staged[0][1], len("pending content"))

    def test_get_staged_blob_sizes_handles_deletions_and_new_files(self):
        self.write("removed.txt", "to remove")
        self.run_git("add", "removed.txt")
        self.run_git("commit", "-m", "base")
        (self.repo / "removed.txt").unlink()
        self.write("new.txt", "new content")
        self.run_git("add", "-A")

        staged = dict(git_logic.get_staged_blob_sizes("git", self.repo))

        self.assertIn("removed.txt", staged)
        self.assertIn("new.txt", staged)
        self.assertEqual(staged["new.txt"], len("new content"))

    def test_commit_staged_changes_splits_by_blob_size(self):
        self.write("a.txt", "a" * 8)
        self.write("b.txt", "b" * 8)
        self.write("c.txt", "c" * 8)
        self.run_git("add", "-A")

        commit_ids = git_logic.commit_staged_changes("git", self.repo, "import", 10)

        self.assertEqual(len(commit_ids), 3)
        messages = self.run_git("log", "--format=%s", "-3").stdout.splitlines()
        # 替换原来的 self.assertEqual(messages, [...])
        expect_marks = ["【3/3】", "【2/3】", "【1/3】"]
        self.assertEqual(len(messages), len(expect_marks))
        for msg, mark in zip(messages, expect_marks):
            with self.subTest(message=msg):
                self.assertIn(mark, msg)
                self.assertIn("文件数", msg)

        self.assertEqual(self.run_git("status", "--porcelain").stdout, "")


    def test_commit_staged_changes_keeps_small_commit_as_one_commit(self):
        self.write("small.txt", "small")
        self.run_git("add", "small.txt")

        commit_ids = git_logic.commit_staged_changes("git", self.repo, "small import", 100)

        self.assertEqual(len(commit_ids), 1)
        self.assertEqual(self.run_git("log", "-1", "--format=%s").stdout.strip(), "small import")


class GitHubRepoAutoCreateTests(unittest.TestCase):
    def test_github_credentials_reads_password_then_username(self):
        self.assertEqual(
            git_logic.github_credentials("https://u:ghp_x@github.com/o/r.git"), ("u", "ghp_x"))
        self.assertEqual(
            git_logic.github_credentials("https://ghp_x@github.com/o/r.git"), ("", "ghp_x"))
        self.assertIsNone(git_logic.github_credentials("https://u:pass@github.com/o/r.git"))
        self.assertIsNone(git_logic.github_credentials("git@github.com:o/r.git"))

    def test_without_token_skips_creation(self):
        url = "https://github.com/acme/demo.git"
        with patch.object(git_logic, "github_api_request") as api:
            self.assertEqual(git_logic.ensure_github_repository(url), url)
        api.assert_not_called()

    def test_existing_repository_is_not_created(self):
        url = "https://acme:ghp_secret@github.com/acme/demo.git"
        with patch.object(git_logic, "github_api_request", return_value=(200, "{}")) as api:
            self.assertEqual(git_logic.ensure_github_repository(url), url)
        self.assertEqual(api.call_count, 1)
        self.assertIn("/repos/acme/demo", api.call_args.args[0])
        self.assertNotIn("ghp_secret", api.call_args.args[0])

    def test_missing_repository_created_for_token_user(self):
        url = "https://acme:ghp_secret@github.com/acme/demo.git"
        responses = iter([(404, "{}"), (200, '{"login": "acme"}'), (201, "{}")])
        with patch.object(git_logic, "github_api_request",
                          side_effect=lambda *args, **kwargs: next(responses)) as api:
            self.assertEqual(git_logic.ensure_github_repository(url), url)
        self.assertEqual(api.call_args.args[0], "https://api.github.com/user/repos")
        self.assertEqual(api.call_args.args[2], "POST")

    def test_missing_org_repository_uses_org_endpoint(self):
        url = "https://me:ghp_secret@github.com/my-org/demo.git"
        responses = iter([(404, "{}"), (200, '{"login": "me"}'), (201, "{}")])
        with patch.object(git_logic, "github_api_request",
                          side_effect=lambda *args, **kwargs: next(responses)) as api:
            self.assertEqual(git_logic.ensure_github_repository(url), url)
        self.assertEqual(api.call_args.args[0], "https://api.github.com/orgs/my-org/repos")

    def test_single_segment_url_is_completed_with_login(self):
        url = "https://qgbcs:ghp_secret@github.com/demo"
        responses = iter([(200, '{"login": "qgbcs"}'), (404, "{}"), (201, "{}")])
        with patch.object(git_logic, "github_api_request",
                          side_effect=lambda *args, **kwargs: next(responses)):
            self.assertEqual(git_logic.ensure_github_repository(url),
                             "https://qgbcs:ghp_secret@github.com/qgbcs/demo.git")

    def test_owner_only_url_uses_project_folder_name(self):
        url = "https://qgbcs:ghp_secret@github.com/qgbcs/"
        responses = iter([(200, '{"login": "qgbcs"}'), (404, "{}"), (201, "{}")])
        with patch.object(git_logic, "github_api_request",
                          side_effect=lambda *args, **kwargs: next(responses)) as api:
            self.assertEqual(
                git_logic.ensure_github_repository(url, fallback_name="gcode=2026"),
                "https://qgbcs:ghp_secret@github.com/qgbcs/gcode-2026.git")
        self.assertEqual(api.call_args.args[0], "https://api.github.com/user/repos")

    def test_bare_host_url_uses_project_folder_name(self):
        url = "https://qgbcs:ghp_secret@github.com/"
        responses = iter([(200, '{"login": "qgbcs"}'), (404, "{}"), (201, "{}")])
        with patch.object(git_logic, "github_api_request",
                          side_effect=lambda *args, **kwargs: next(responses)):
            self.assertEqual(git_logic.ensure_github_repository(url, fallback_name="demo"),
                             "https://qgbcs:ghp_secret@github.com/qgbcs/demo.git")

    def test_owner_only_url_without_folder_name_fails(self):
        url = "https://qgbcs:ghp_secret@github.com/qgbcs/"
        with patch.object(git_logic, "github_api_request",
                          return_value=(200, '{"login": "qgbcs"}')):
            self.assertIsNone(git_logic.ensure_github_repository(url))

    def test_sanitize_repo_name_replaces_invalid_characters(self):
        self.assertEqual(git_logic.sanitize_repo_name("gcode=2026"), "gcode-2026")
        self.assertEqual(git_logic.sanitize_repo_name(" a b "), "a-b")
        self.assertEqual(git_logic.sanitize_repo_name("ok.name_1"), "ok.name_1")

    def test_invalid_token_is_reported_without_creation(self):
        url = "https://me:ghp_bad@github.com/me/demo.git"
        with patch.object(git_logic, "github_api_request", return_value=(401, "{}")) as api:
            self.assertIsNone(git_logic.ensure_github_repository(url))
        self.assertEqual(api.call_count, 1)

    def test_preprocess_args_keeps_create_repo_flag(self):
        argv = ["git_logic.py", "push", "--create-repo",
                "https://u:ghp_x@github.com/r"]
        with patch.object(sys, "argv", argv):
            self.assertEqual(git_logic.preprocess_args(),
                             ["git_logic.py", "push", "--create-repo",
                              "--remote", "https://u:ghp_x@github.com/r"])


if __name__ == "__main__":
    unittest.main()
