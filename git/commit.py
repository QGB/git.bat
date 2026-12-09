import queue
import threading

from .shared import Path, logging, os, subprocess, sys, tempfile
from .core import is_git_repository, logger, run_shell, stime
from .lfs import remove_stale_index_lock, renormalize_lfs, verify_staged_lfs_files
from .network import run_network_retry
from .identity import apply_git_user_config

def get_staged_blob_sizes(git_bin: str, repo_root: Path) -> list[tuple[str, int]]:
    """Return staged paths and their indexed blob sizes without reading worktree files."""
    staged_result = subprocess.run(
        [git_bin, "diff", "--cached", "--name-only", "-z"],
        cwd=repo_root,
        capture_output=True,
    )
    if staged_result.returncode != 0:
        return []
    staged_paths = [
        path.decode("utf-8", errors="surrogateescape")
        for path in staged_result.stdout.split(b"\0")
        if path
    ]
    if not staged_paths:
        return []

    index_result = subprocess.run(
        [git_bin, "ls-files", "--stage", "-z"],
        cwd=repo_root,
        capture_output=True,
    )
    if index_result.returncode != 0:
        return []
    index_entries = {}
    object_ids = []
    for record in index_result.stdout.split(b"\0"):
        if not record or b"\t" not in record:
            continue
        metadata, path = record.split(b"\t", 1)
        fields = metadata.split()
        if len(fields) != 3:
            continue
        object_id = fields[1].decode("ascii")
        decoded_path = path.decode("utf-8", errors="surrogateescape")
        index_entries[decoded_path] = object_id
        object_ids.append(object_id)
    if not object_ids:
        return []
    size_result = subprocess.run(
        [git_bin, "cat-file", "--batch-check=%(objectsize)"],
        cwd=repo_root,
        input=("\n".join(object_ids) + "\n").encode("ascii"),
        capture_output=True,
    )
    if size_result.returncode != 0:
        return []
    sizes = size_result.stdout.splitlines()
    object_sizes = {
        object_id: int(size)
        for object_id, size in zip(object_ids, sizes)
        if size.isdigit()
    }
    return [
        (path, object_sizes.get(index_entries.get(path, ""), 0))
        for path in staged_paths
    ]


def commit_staged_changes(git_bin: str, repo_root: Path, commit_msg: str,
                          max_commit_bytes: int,
                          on_commit=None) -> list[str] | None:
    """Commit staged files in bounded batches when a single commit is too large.

    on_commit(commit_id, index, total) 在每段提交完成后立刻回调，用于“提交一段、推送一段”，
    避免全部提交做完才开始上传。
    """
    staged = get_staged_blob_sizes(git_bin, repo_root)
    if not staged:
        return None
    total_size = sum(size for _, size in staged)
    if total_size <= max_commit_bytes:
        if run_shell(git_bin, ["commit", "-m", commit_msg], cwd=repo_root).returncode != 0:
            return None
        result = subprocess.run([git_bin, "rev-parse", "HEAD"], cwd=repo_root,
                                capture_output=True, text=True)
        if result.returncode != 0:
            return None
        commit_id = result.stdout.strip()
        if on_commit is not None:
            on_commit(commit_id, 1, 1)
        return [commit_id]

    batches = []
    current, current_size = [], 0
    for path, size in sorted(staged, key=lambda item: item[0]):
        if current and current_size + size > max_commit_bytes:
            batches.append(current)
            current, current_size = [], 0
        current.append(path)
        current_size += size
    if current:
        batches.append(current)

    logger.warning(f"暂存内容约 {total_size / 1024 / 1024 / 1024:.2f} GiB，"
                   f"超过单提交上限 {max_commit_bytes / 1024 / 1024 / 1024:.2f} GiB，"
                   f"将拆分为 {len(batches)} 个提交。")
    if run_shell(git_bin, ["reset", "--", "."], cwd=repo_root).returncode != 0:
        logger.error("拆分提交时清空暂存区失败！")
        return None
    committed_ids = []
    for index, batch in enumerate(batches, 1):
        try:
            with tempfile.NamedTemporaryFile(prefix="git-pathspec-", mode="wb", delete=False) as path_file:
                path_file.write(b"\0".join(path.encode("utf-8", errors="surrogateescape") for path in batch))
                path_file.write(b"\0")
                pathspec_file = path_file.name
            try:
                add_result = run_shell(
                    git_bin,
                    ["add", "-A", "--pathspec-from-file=" + pathspec_file, "--pathspec-file-nul"],
                    cwd=repo_root,
                )
            finally:
                os.unlink(pathspec_file)
        except OSError as error:
            logger.error(f"第 {index}/{len(batches)} 段生成路径清单失败: {error}")
            return None
        if add_result.returncode != 0:
            logger.error(f"第 {index}/{len(batches)} 段重新暂存失败！")
            return None
        part_msg = f"【{index}/{len(batches)}】文件数：{len(batch)} {commit_msg}"
        if run_shell(git_bin, ["commit", "-m", part_msg], cwd=repo_root).returncode != 0:
            logger.error(f"第 {index}/{len(batches)} 段提交失败！")
            return None
        commit_result = subprocess.run(
            [git_bin, "rev-parse", "HEAD"], cwd=repo_root,
            capture_output=True, text=True,
        )
        if commit_result.returncode != 0 or not commit_result.stdout.strip():
            logger.error(f"第 {index}/{len(batches)} 段提交后无法读取提交 ID！")
            return None
        committed_ids.append(commit_result.stdout.strip())
        logger.info(f"✅ 已提交第 {index}/{len(batches)} 段，文件数: {len(batch)}")
        if on_commit is not None:
            on_commit(committed_ids[-1], index, len(batches))
    return committed_ids


def remote_branch_sha(git_bin: str, remote_url: str, branch: str,
                      config_args: list[str], timeout: int = 90) -> tuple[bool, str | None]:
    """查询远端分支当前指向，返回 (查询是否成功, sha)。

    这是“边缘能力”：查不到就返回 False，由调用方退回整分支推送，绝不阻塞主流程。
    GIT_TERMINAL_PROMPT=0 + stdin=DEVNULL 防止凭据过期时 ls-remote 交互式卡死。
    """
    try:
        result = subprocess.run(
            [git_bin] + config_args + ["ls-remote", "--heads", remote_url, f"refs/heads/{branch}"],
            capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return False, None
    if result.returncode != 0:
        return False, None
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == f"refs/heads/{branch}":
            return True, parts[0]
    return True, None


def list_unpushed_commits(git_bin: str, repo_root: Path, remote_url: str, branch: str,
                          config_args: list[str]) -> list[str] | None:
    """按“父先子后”列出远端分支上还没有的本地提交。

    返回 None 表示无法安全逐段续推（远端查询失败 / 远端还没有该分支 /
    远端提交本地不存在 / 历史已分叉），调用方应退回整分支推送；
    返回空列表表示本地与远端已同步。
    """
    ok, remote_sha = remote_branch_sha(git_bin, remote_url, branch, config_args)
    if not ok:
        logger.warning("无法查询远端分支状态，本次按整分支推送。")
        return None
    if remote_sha is None:
        logger.info(f"远端还没有 {branch} 分支，本次按整分支推送。")
        return None

    head = subprocess.run([git_bin, "rev-parse", "--verify", "HEAD"], cwd=repo_root,
                          capture_output=True, text=True)
    if head.returncode != 0 or not head.stdout.strip():
        return None
    if head.stdout.strip() == remote_sha:
        return []

    # 远端提交必须是本地 HEAD 的祖先，才谈得上“从断点往上续推”。
    ancestor = subprocess.run([git_bin, "merge-base", "--is-ancestor", remote_sha, "HEAD"],
                              cwd=repo_root, capture_output=True, text=True)
    if ancestor.returncode != 0:
        logger.warning(f"远端 {branch}({remote_sha[:7]}) 不是本地历史的祖先"
                       "（历史已分叉或本地缺少该提交），无法逐段续推，本次按整分支推送。")
        return None

    rev = subprocess.run([git_bin, "rev-list", "--reverse", "--topo-order", f"{remote_sha}..HEAD"],
                         cwd=repo_root, capture_output=True, text=True)
    if rev.returncode != 0:
        return None
    return [line.strip() for line in rev.stdout.splitlines() if line.strip()]


def git_push(git_bin: str, branch: str, repo_root: Path, extra_args: list[str],
             commit_msg: str = "", remote_url: str = "",
             user_arg: str = None, retry_count: int = 10, retry_seconds=5,
             connect_timeout: int = 45, low_speed_limit: int = 1000, low_speed_time: int = 30,
             no_ask: bool = False, lfs_paths: set[str] | None = None,
             max_commit_bytes: int = 1900 * 1024 * 1024,
             network_config: list[str] | None = None):
    EmptyAfterPush = False
    logger.info(f"当前工作目录: {repo_root.resolve()}")
    if not is_git_repository(git_bin, repo_root):
        logger.error("当前目录尚未初始化 Git 仓库。")
        sys.exit(1)
    apply_git_user_config(git_bin, remote_url, user_arg, no_ask, repo_root)
    realtime = logger.getEffectiveLevel() <= logging.DEBUG
    if not remove_stale_index_lock(git_bin, repo_root):
        sys.exit(1)
    if run_shell(git_bin, ["add", "-A", "--verbose"], realtime=realtime, cwd=repo_root).returncode != 0:
        logger.error("git add 失败")
        sys.exit(1)
    if lfs_paths and not renormalize_lfs(git_bin, repo_root, lfs_paths, cleanup_deleted=False):
        sys.exit(1)
    if (repo_root / ".gitattributes").is_file():
        if not verify_staged_lfs_files(git_bin, repo_root):
            sys.exit(1)
    status_result = subprocess.run([git_bin, "status", "--porcelain"], capture_output=True, text=True)
    changed_files = []
    if status_result.returncode == 0 and status_result.stdout.strip():
        changed_files = [line[3:].strip() for line in status_result.stdout.strip().split("\n") if line[3:].strip()]
    submodule_result = subprocess.run([git_bin, "ls-files", "--stage"], capture_output=True, text=True)
    submodule_paths = {
        line.split("\t", 1)[1].strip()
        for line in submodule_result.stdout.splitlines()
        if line.startswith("160000 ") and "\t" in line
    }
    staged_result = subprocess.run([git_bin, "diff", "--cached", "--name-only"], capture_output=True, text=True)
    staged_files = []
    if staged_result.returncode == 0 and staged_result.stdout.strip():
        staged_files = [line.strip() for line in staged_result.stdout.splitlines() if line.strip()]
    if not staged_files:
        submodule_changes = [path for path in changed_files
                             if path in submodule_paths or any(path.startswith(f"{item}/") for item in submodule_paths)]
        if submodule_changes:
            logger.warning("检测到子模块内部有未提交修改，但父仓库没有可提交的暂存内容: "
                           f"{submodule_changes}")
            logger.warning("请进入子模块单独提交，或在父仓库提交子模块更新后的 gitlink。")
        changed_files = []
    else:
        changed_files = staged_files
    if not commit_msg:
        max_file, max_size = None, -1
        for rel in changed_files:
            fp = repo_root / rel
            if not fp.is_file():
                continue
            try:
                sz = fp.stat().st_size
            except OSError:
                continue
            if sz > max_size:
                max_size = sz
                max_file = rel.replace("\\", "/")
        commit_msg = (f"[{max_file} {max_size}B] {stime()} {str(SCRIPT_FILE)[-20:]} auto"
                      if max_file else f" auto {stime()}")
    is_debug = logger.getEffectiveLevel() <= logging.DEBUG
    # 注入 HTTP 超时配置（临时生效，不修改全局配置）；用户透传的 -c 放后面，
    # 同一个 key 以用户显式设置（--proxy / --config）为准。
    git_config_args = [
        "-c", f"http.connectTimeout={connect_timeout}",
        "-c", f"http.lowSpeedLimit={low_speed_limit}",
        "-c", f"http.lowSpeedTime={low_speed_time}",
        # LFS 上传统一按二进制发送：不做 Content-Type 嗅探（否则文本文件会被识别为
        # text/plain，GIT_CURL_VERBOSE 下 git-lfs 会把文件正文整段打印到控制台）。
        "-c", "lfs.contenttype=false"
    ] + list(network_config or [])

    def push_target(commit_id: str | None, index: int = 1, total: int = 1) -> None:
        push_args = git_config_args + ["push", "-v", "--progress"] + extra_args
        if commit_id:
            push_args.extend([remote_url, f"{commit_id}:refs/heads/{branch}"])
        else:
            push_args.extend([remote_url, branch])
        run_network_retry(git_bin, push_args,
                          f"推送第 {index}/{total} 段" if total > 1 else "推送",
                          remote_url, branch, retry_count, retry_seconds, is_debug)

    # 本地提交与网络传输并行：提交线程每完成一段就入队，后台推送线程按顺序逐段串行上传。
    push_queue: "queue.Queue" = queue.Queue()
    push_errors: list = []

    def push_worker() -> None:
        while True:
            item = push_queue.get()
            if item is None:
                break
            commit_id, index, total = item
            try:
                push_target(commit_id, index, total)
            except SystemExit as exc:
                push_errors.append(exc.code if isinstance(exc.code, int) else 1)
                break
            except BaseException as exc:
                push_errors.append(exc)
                break

    def enqueue_commit(commit_id: str, index: int, total: int) -> None:
        push_queue.put((commit_id, index, total))

    worker = threading.Thread(target=push_worker, name="push-worker", daemon=True)

    commit_ids = []
    if changed_files:
        logger.info(f"变更文件: {len(changed_files)} 个" + (
            f" (显示前10: {changed_files[:10]})" if len(changed_files) > 10 else f" {changed_files}"))
        for f in changed_files:
            if f == "ReadMe.md":
                with open(repo_root / "ReadMe.md", 'rb') as fh:
                    if b'#EmptyAfterPush' in fh.read():
                        EmptyAfterPush = True
        worker.start()
        try:
            commit_ids = commit_staged_changes(git_bin, repo_root, commit_msg, max_commit_bytes,
                                               on_commit=enqueue_commit)
        finally:
            push_queue.put(None)
            worker.join()
        if push_errors:
            error = push_errors[0]
            if isinstance(error, int):
                sys.exit(error)
            raise error
        if not commit_ids:
            logger.error("git commit 失败。")
            logger.error("请查看上方 Git 输出；可执行 git status 和 git diff --cached 进一步确认暂存内容。")
            sys.exit(1)
    else:
        logger.info("暂存区为空")
        # 暂存区为空时不再整分支一把推：先比对远端，把本地未推送的提交逐段续推。
        # 这样上一次失败后重跑能从中断的那一段继续，而不是每次重传整个分支的 pack。
        pending = list_unpushed_commits(git_bin, repo_root, remote_url, branch, git_config_args)
        if pending is None:
            push_target(None)
        elif not pending:
            logger.info(f"本地与远端 {branch} 已同步，没有需要推送的提交。")
        else:
            logger.info(f"检测到 {len(pending)} 个提交尚未推送到 {branch}，逐段续推"
                        "（每段一次 push，失败后可从中断处继续）")
            for index, commit_id in enumerate(pending, 1):
                push_target(commit_id, index, len(pending))
    if EmptyAfterPush:
        with open(repo_root / 'ReadMe.md', 'wb') as f:
            f.write(b'')
        logger.info(f"EmptyAfterPush 成功 {stime()}")
    logger.info(f"✅ 推送成功 {stime()}")
