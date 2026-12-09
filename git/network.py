import json
import re
from urllib.error import HTTPError
from urllib.parse import unquote, urlunparse
from urllib.request import ProxyHandler, Request, build_opener

from .shared import Path, logging, shutil, subprocess, sys, time
from .core import logger, redact_url, run_shell
from .lfs import check_lfs_available, install_lfs

# =====================================================================
# 网络重试相关关键字（run_network_retry 
# =====================================================================
RETRY_NET_KEYWORDS = [
    "could not read from remote repository",
    "ssh: connect to host",
    "connection timed out",
    "the remote end hung up unexpectedly",
    "fatal: unable to access",
    "failed to connect to",
    "network is unreachable",
    "remote: fatal:",
    "dial tcp",
    "connectex",
    "a connection attempt failed",
    "connected party did not properly respond",
    "connected host has failed to respond",
    "curl 28",
    "rpc failed",
    "expected flush after ref listing",
    "connection was reset",
    "empty reply from server",
]
RETRY_AUTH_KEYWORDS = [
    "http 401",
    "http 403",
    "error: 401",
    "error: 403",
    "fatal: authentication failed",
    "permission to ",
    "permission denied (publickey)",
]
# 传输层已经断掉的证据：请求根本没到远端业务层。此时 git 常在握手/连接被重置后
# 顺手擦掉凭据并补一句 fatal: Authentication failed，那句认证报错只是误导性结论，
# 不能据此放弃重试（真实事故：TLS 握手被重置，-r 999 第 1 次就退出）。
RETRY_TRANSPORT_KEYWORDS = [
    "connection was reset",
    "recv failure",
    "failed to receive handshake",
    "ssl/tls connection failed",
    "schannel",
    "empty reply from server",
    "could not connect to server",
    "the remote end hung up unexpectedly",
    "unexpected disconnect while reading sideband packet",
    "failed to connect to",
    "connection timed out",
    "connected host has failed to respond",
]
RETRY_LARGE_FILE_KEYWORDS = [
    "gh001: large files detected",
    "exceeds github's file size limit",
    "exceeds github's file size limit of 100.00 mb",
]
NON_RETRYABLE_PUSH_PREFIXES = [
    "error: rpc failed; http 500",
    "remote: fatal: pack exceeds maximum allowed size",
    "fatal: pack exceeds maximum allowed size",
]

# 连接已断的明确信号：git 收到后仍会继续压缩/写 pack 几分钟，命中即终止进程止损。
NETWORK_ABORT_PATTERNS = [
    "rpc failed; curl 28",
    "rpc failed; curl 7",
    "could not connect to server",
    "rpc failed; http 408",
    "the remote end hung up unexpectedly",
    "unexpected disconnect while reading sideband packet",
]

def run_network_retry(git_bin: str, cmd_args: list[str], operation: str, remote_url: str,
                      branch: str, retry_count: int = 10, retry_seconds: int = 5,
                      is_debug: bool = False, cwd: Path = None,
                      before_attempt=None, base_env: dict | None = None):
    """
    通用网络重试：适用于 pull / push / fetch 等“幂等、失败不留残留”的命令。

    可选钩子：
    - before_attempt(attempt): 在每次尝试（含第 1 次）前调用，参数是当前尝试编号 1..N。
                               pull / push 不传，行为与之前完全一致；
                               clone 传它来清理上一次失败留下的残留目录。
    - base_env:                每次尝试都叠加到 run_shell 的环境变量上的基础值。
                               clone 用它注入 GIT_LFS_SKIP_SMUDGE=1。

    - 成功：返回 run_shell 的结果
    - 历史大文件 / 认证失败：立即 sys.exit(1)，不重试
    - 网络错误 / 未知错误：重试，直到 retry_count 用尽
    """
    for attempt in range(1, retry_count + 1):
        logger.info(f"===== {operation} {redact_url(remote_url)} {branch} "
                    f"(尝试 {attempt}/{retry_count}) 间隔 {retry_seconds}s =====")

        # 钩子：clone 用它清理上一次失败的残留目录；pull/push 不传则为空操作
        if before_attempt is not None:
            try:
                before_attempt(attempt)
            except Exception as exc:
                logger.warning(f"⚠️ 第 {attempt} 次尝试前的钩子异常: {exc!r}")

        extra_env = dict(base_env) if base_env else {}
        if is_debug or attempt > 1:
            # 需要 HTTP 连接详情时用 GIT_CURL_VERBOSE；push 已通过
            # "-c lfs.contenttype=false" 让 LFS 对象按 application/octet-stream 上传，
            # 因此 git-lfs 只打印请求/响应头，不会再把文本文件正文打进控制台。
            extra_env.update({"GIT_CURL_VERBOSE": "1", "GIT_TRACE": "1"})
            if attempt > 1:
                logger.info("🔍 启用详细连接日志")
        try:
            result = run_shell(git_bin, cmd_args, realtime=True, extra_env=extra_env, cwd=cwd,
                               abort_patterns=NETWORK_ABORT_PATTERNS)
            if result.returncode == 0:
                return result
            output = (result.stdout or "").lower()
            diagnostic_output = "\n".join(
                line for line in output.splitlines()
                if not line.lstrip().startswith("fatal: invalid refspec ")
            )

            # 1) 历史大文件：不可重试
            if any(keyword in diagnostic_output for keyword in RETRY_LARGE_FILE_KEYWORDS):
                logger.error("❌ GitHub 拒绝了历史中的大文件，当前工作区扫描不到并不代表历史对象已清除。")
                logger.error("请先执行 ./git.py list-big，确认 Blob；再执行 ./git.py remove-big，"
                             "完成历史改写后使用 git push --force 推送。")
                logger.error("如果希望保留这些文件，请先配置 Git LFS 并迁移历史，而不是只新增 .gitattributes。")
                sys.exit(1)

            output_lines = [line.strip() for line in diagnostic_output.splitlines()]
            # HTTP 408 是服务端接收超时，可能是链路/代理瞬时中断，按网络错误重试；
            # 但同一大包反复超时也常见，所以给出拆包/换网络提示。
            if any(line.startswith("error: rpc failed; http 408")
                   or "requested url returned error: 408" in line
                   for line in output_lines):
                logger.warning("本次推送收到 HTTP 408（服务端接收超时），按网络错误重试；"
                               "若反复出现，请减小 --max-commit-size 或更换网络/代理。")
            if any(line.startswith(prefix)
                   for line in output_lines for prefix in NON_RETRYABLE_PUSH_PREFIXES):
                logger.error(f"❌ {operation}遇到 HTTP 500 或 pack 大小限制，停止自动重试。")
                logger.error("如果本次上传 pack 超过 GitHub 的 2 GiB 单次 push 限制，"
                             "需要把缺失的提交历史拆成更小批次推送；重复发送同一 pack 不会解决问题。")
                sys.exit(1)

            # 2) 网络 vs 认证：先看传输层是否已经断了。
            #    - 有传输层证据：一律按网络错误重试，即使输出里还有
            #      "fatal: Authentication failed"（握手失败后 git 的误导性结论）；
            #    - 无传输层证据但命中认证关键词：立即失败，重试没有意义。
            is_transport = any(keyword in diagnostic_output for keyword in RETRY_TRANSPORT_KEYWORDS)
            is_net = any(keyword in diagnostic_output for keyword in RETRY_NET_KEYWORDS)
            is_auth = any(keyword in diagnostic_output for keyword in RETRY_AUTH_KEYWORDS)
            # 注意这里只排除传输层证据：真正的 401/403 同样带 "fatal: unable to access"，
            # 那个关键词属于网络列表，不能据此把认证失败也拿去重试。
            if is_auth and not is_transport:
                logger.error(f"❌ {operation}失败 (返回码: {result.returncode})")
                logger.error("认证被远程拒绝：请检查远程地址里的 token 是否有效/过期，"
                             "以及该账号对目标仓库是否有写入权限。")
                sys.exit(1)
            if is_transport or is_net:
                if is_auth:
                    logger.warning(f"⚠️ 网络错误，稍后重试 (返回码: {result.returncode})；"
                                   "输出里的 Authentication failed 多为握手失败后的误导性结论")
                else:
                    logger.warning(f"⚠️ 网络错误，稍后重试 (返回码: {result.returncode})")
            else:
                logger.error(f"❌ {operation}失败 (返回码: {result.returncode})")
                sys.exit(1)
        except Exception as exc:
            logger.warning(f"⚠️ 异常: {repr(exc)}，重试")
        if attempt < retry_count:
            time.sleep(retry_seconds)
        else:
            logger.error(f"❌ {operation}达到最大重试次数 {retry_count}")
            sys.exit(1)

def git_clone(git_bin: str, branch: str, remote_url: str, extra_args: list[str],
              sparse_path: str | None = None,
              connect_timeout: int = 45, low_speed_limit: int = 1000,
              low_speed_time: int = 30,
              retry_count: int = 10, retry_seconds: int = 5,
              network_config: list[str] | None = None):
    """
    Clone or resume a repository and download its LFS objects.

    clone 的重试复用 run_network_retry：
      - before_attempt 钩子：每次尝试前清理目标目录残留
      - base_env：每次尝试都注入 GIT_LFS_SKIP_SMUDGE=1

    为什么 clone 需要钩子而 pull/push 不需要：
      - pull / push / fetch 作用在已存在的仓库上，失败不留残留，重试时原地重跑即可；
      - git clone 失败会留下半个目标目录（含 .git、部分 objects 等），不清理就重试会
        立刻报：
            fatal: destination path 'xxx' already exists and is not an empty directory

    恢复路径为什么先做健康检查：
      - destination 存在且含 .git，不代表这个 .git 是完好的。
      - 上一次中断的 clone 可能留下一个残破的 .git（HEAD 指向不存在的对象、
        refs 缺失等），此时 fetch 会立即失败且不会重试，也不会退回全新 clone。
      - 所以恢复前先用 git rev-parse 验证 .git 是否可用；不可用则清掉目录，
        退回走带重试的全新 clone 路径。
    """
    if not remote_url:
        logger.error("clone 缺少远程仓库地址。")
        sys.exit(1)

    # 所有相对路径都以进程启动时的 CWD 为基准，并显式传给 run_shell，避免隐式依赖。
    base_dir = Path.cwd()
    branch_display = branch if branch else "<default>"

    def _detect_default_branch() -> str | None:
        """探测远端默认分支，避免 branch=None 时拼出 origin/None。"""
        try:
            result = subprocess.run(
                [git_bin] + git_config_args + ["ls-remote", "--symref", remote_url, "HEAD"],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        for line in result.stdout.splitlines():
            if line.startswith("ref:"):
                ref = line.split("\t", 1)[0][len("ref:"):].strip()
                if ref.startswith("refs/heads/"):
                    return ref[len("refs/heads/"):]
        return None

    def _is_healthy_repo(path: Path) -> bool:
        """判断 path 里的 .git 是否可用：能定位 git-dir，且 HEAD 能解析出有效对象。"""
        try:
            r1 = subprocess.run(
                [git_bin, "rev-parse", "--git-dir"],
                cwd=path, capture_output=True, text=True,
            )
            if r1.returncode != 0:
                return False
            r2 = subprocess.run(
                [git_bin, "rev-parse", "--verify", "HEAD"],
                cwd=path, capture_output=True, text=True,
            )
            return r2.returncode == 0
        except OSError:
            return False

    # 内置超时在前、用户透传的 -c 在后：同 key 以用户显式设置为准。
    git_config_args = [
        "-c", f"http.connectTimeout={connect_timeout}",
        "-c", f"http.lowSpeedLimit={low_speed_limit}",
        "-c", f"http.lowSpeedTime={low_speed_time}"
    ] + list(network_config or [])
    clone_args = git_config_args + ["clone", "--progress"]
    if sparse_path:
        clone_args.extend(["--filter=blob:none", "--sparse"])
    if branch and "--branch" not in extra_args and "-b" not in extra_args:
        clone_args.extend(["--branch", branch])
    clone_options = list(extra_args)
    value_options = {
        "-b", "--branch", "-o", "--origin", "-c", "--config", "--depth",
        "--shallow-since", "--shallow-exclude", "--reference", "--reference-if-able",
        "--dissociate", "--separate-git-dir", "--template", "--upload-pack"
    }
    positional = [
        arg for index, arg in enumerate(clone_options)
        if not arg.startswith("-") and (index == 0 or clone_options[index - 1] not in value_options)
    ]
    destination = None
    if positional:
        destination = Path(positional[-1])
        for index in range(len(clone_options) - 1, -1, -1):
            if clone_options[index] == str(destination):
                clone_options.pop(index)
                break
    clone_args.extend(clone_options + [remote_url])
    if destination is None:
        if sparse_path:
            destination = Path(sparse_path.rstrip("/").rsplit("/", 1)[-1])
        else:
            repo_name = remote_url.rstrip("/").rsplit("/", 1)[-1]
            if ":" in repo_name and not remote_url.startswith(("http://", "https://")):
                repo_name = repo_name.rsplit(":", 1)[-1]
            destination = Path(repo_name.removesuffix(".git"))
    # 统一规范为绝对路径后再写回 clone_args，clone 命令不再依赖 CWD。
    if not destination.is_absolute():
        destination = base_dir / destination
    clone_args.append(str(destination))

    # 抽出“全新 clone”分支，恢复路径发现 .git 损坏时可以复用。
    def _do_fresh_clone():
        def _cleanup_destination(_attempt: int):
            if destination.exists():
                logger.info(f"清理克隆残留目录: {destination}")
                if destination.is_dir():
                    shutil.rmtree(destination, ignore_errors=True)
                else:
                    try:
                        destination.unlink()
                    except OSError:
                        pass

        run_network_retry(
            git_bin,
            clone_args,
            "克隆",
            remote_url,
            branch_display,
            retry_count,
            retry_seconds,
            logger.getEffectiveLevel() <= logging.DEBUG,
            cwd=base_dir,
            before_attempt=_cleanup_destination,
            base_env={"GIT_LFS_SKIP_SMUDGE": "1"},
        )

        if sparse_path and run_shell(
            git_bin,
            ["sparse-checkout", "set", "--no-cone", f"/{sparse_path.strip('/')}/"],
            cwd=destination,
        ).returncode != 0:
            logger.error("设置 sparse-checkout 子目录失败！")
            sys.exit(1)

    if destination.exists() and sparse_path and (destination / ".git").exists():
        existing_remote = subprocess.run(
            [git_bin, "remote", "get-url", "origin"],
            cwd=destination,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if existing_remote.rstrip("/").removesuffix(".git") != remote_url.rstrip("/").removesuffix(".git"):
            logger.error(f"目标目录已是其他 Git 仓库，无法复用: {destination}")
            sys.exit(1)
        logger.info(f"===== 复用已有仓库，仅检出项目子目录: {destination / sparse_path} =====")
        if run_shell(git_bin, ["sparse-checkout", "set", "--no-cone", f"/{sparse_path.strip('/')}/"], cwd=destination).returncode != 0:
            logger.error("设置 sparse-checkout 子目录失败！")
            sys.exit(1)
    elif destination.exists() and any(destination.iterdir()):
        if not (destination / ".git").exists():
            logger.error(f"目标目录已存在且不是 Git 仓库，拒绝覆盖: {destination}")
            sys.exit(1)

        # 关键：先验证 .git 是否真的可用，再决定“恢复”还是“清掉重 clone”。
        if not _is_healthy_repo(destination):
            logger.warning(f"检测到不完整或损坏的 .git，清理后重新 clone: {destination}")
            shutil.rmtree(destination, ignore_errors=True)
            _do_fresh_clone()
        else:
            logger.info(f"===== 检测到未完成的仓库，开始从远程恢复: {destination} =====")
            # branch 为 None 时先探测远端默认分支，避免拼出 origin/None。
            effective_branch = branch
            if not effective_branch:
                effective_branch = _detect_default_branch()
                if not effective_branch:
                    logger.error("未指定分支，且无法探测远端默认分支（ls-remote --symref 失败）。"
                                 "请通过 --branch/-b 显式指定分支后重试。")
                    sys.exit(1)
                logger.info(f"未指定分支，使用远端默认分支: {effective_branch}")
            if run_shell(git_bin, ["remote", "set-url", "origin", remote_url], cwd=destination).returncode != 0:
                logger.error("更新 origin 地址失败！")
                sys.exit(1)
            fetch_args = git_config_args + ["fetch", "--prune", "origin", effective_branch]
            if run_shell(git_bin, fetch_args, realtime=True, cwd=destination).returncode != 0:
                logger.error("获取远程最新提交失败！")
                sys.exit(1)
            if run_shell(git_bin, ["checkout", "-B", effective_branch, f"origin/{effective_branch}"], realtime=True,
                         extra_env={"GIT_LFS_SKIP_SMUDGE": "1"}, cwd=destination).returncode != 0:
                logger.error("切换到远程分支失败！")
                sys.exit(1)
            if run_shell(git_bin, ["reset", "--hard", f"origin/{effective_branch}"],
                         extra_env={"GIT_LFS_SKIP_SMUDGE": "1"}, cwd=destination).returncode != 0:
                logger.error("同步工作树到远程最新版本失败！")
                sys.exit(1)
            if run_shell(git_bin, ["clean", "-fdx"], cwd=destination).returncode != 0:
                logger.error("清理未完成克隆残留失败！")
                sys.exit(1)
    else:
        _do_fresh_clone()

    if sparse_path:
        selected_path = destination.joinpath(*sparse_path.strip("/").split("/"))
        if not selected_path.is_dir():
            logger.error(f"远程仓库中不存在子目录: {sparse_path}")
            sys.exit(1)
        for child in selected_path.iterdir():
            target = destination / child.name
            if target.exists():
                logger.error(f"子目录内容与目标目录冲突: {target}")
                sys.exit(1)
            shutil.move(str(child), str(target))
        shutil.rmtree(selected_path)
        for parent in selected_path.parents:
            if parent == destination:
                break
            try:
                parent.rmdir()
            except OSError:
                break

    attr_path = destination / ".gitattributes"
    has_lfs_rules = sparse_path or (attr_path.is_file() and "filter=lfs" in attr_path.read_text(encoding="utf-8", errors="ignore"))
    if not has_lfs_rules:
        logger.info("未发现 Git LFS 追踪规则，跳过大文件恢复。")
        return
    if not check_lfs_available(git_bin):
        if not install_lfs(git_bin, retry_count=retry_count) or not check_lfs_available(git_bin):
            logger.error("克隆 LFS 仓库需要 Git LFS，但自动安装失败。")
            sys.exit(1)
    logger.info(f"===== 开始恢复 Git LFS 大文件: {destination} =====")
    show_lfs_progress = logger.getEffectiveLevel() <= logging.INFO
    lfs_env = {}
    if show_lfs_progress:
        lfs_env["GIT_LFS_FORCE_PROGRESS"] = "1"
    lfs_args = ["lfs", "pull"]
    if logger.getEffectiveLevel() <= logging.DEBUG:
        # 不用 GIT_CURL_VERBOSE：git-lfs 会把下载到的 LFS 对象正文打进日志。
        lfs_env.update({"GIT_TRACE": "1", "GIT_TRANSFER_TRACE": "1"})
    if run_shell(git_bin, git_config_args + lfs_args, realtime=show_lfs_progress,
                 extra_env=lfs_env, cwd=destination).returncode != 0:
        logger.error("Git LFS 大文件恢复失败！")
        sys.exit(1)        

def git_pull(git_bin: str, branch: str, extra_args: list[str], remote_url: str = "",
             connect_timeout: int = 45, low_speed_limit: int = 1000, low_speed_time: int = 30,
             retry_count: int = 10, retry_seconds: int = 5, repo_root: Path = None,
             network_config: list[str] | None = None):
    # 内置超时在前、用户透传的 -c 在后：同 key 以用户显式设置为准。
    git_config_args = [
        "-c", f"http.connectTimeout={connect_timeout}",
        "-c", f"http.lowSpeedLimit={low_speed_limit}",
        "-c", f"http.lowSpeedTime={low_speed_time}"
    ] + list(network_config or [])
    pull_args = git_config_args + ["pull", "--progress"] + extra_args + [remote_url, branch]
    run_network_retry(git_bin, pull_args, "拉取", remote_url, branch, retry_count, retry_seconds,
                      logger.getEffectiveLevel() <= logging.DEBUG, cwd=repo_root)
    logger.info("===== 开始执行 git lfs pull =====")
    lfs_env = {}
    if logger.getEffectiveLevel() <= logging.DEBUG:
        # 不用 GIT_CURL_VERBOSE：git-lfs 会把下载到的 LFS 对象正文打进日志。
        lfs_env.update({"GIT_TRACE": "1", "GIT_TRANSFER_TRACE": "1"})
    if run_shell(git_bin, git_config_args + ["lfs", "pull"], realtime=True,
                 extra_env=lfs_env, cwd=repo_root).returncode != 0:
        logger.error("git lfs pull 执行失败：当前 git 未安装 Git LFS 或拉取 LFS 对象出错。"
                     "代码本身已成功拉取，如不依赖 LFS 内容可忽略此项。")


# =====================================================================
# GitHub 仓库自动创建：远程地址里带 ghp token 时默认启用（--no-create-repo
# 可关闭），远端仓库不存在就调 GitHub API 建好，让一次命令完成 init + 建库 + push。
# =====================================================================
GITHUB_TOKEN_PREFIXES = ("ghp_", "github_pat_")


def github_credentials(remote_url: str) -> tuple[str, str] | None:
    """从 HTTPS 远程地址取出 GitHub token：密码位优先，其次用户名位。

    返回 (用户名, token)；不是 http(s) 地址或没有 ghp token 时返回 None。
    """
    try:
        parsed = urlparse(remote_url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    if password.startswith(GITHUB_TOKEN_PREFIXES):
        return username, password
    if username.startswith(GITHUB_TOKEN_PREFIXES):
        return "", username
    return None


def github_api_request(api_url: str, token: str, method: str = "GET",
                       payload: dict | None = None, timeout: int = 45,
                       proxy: str = "") -> tuple[int, str]:
    """最小 GitHub API 客户端：返回 (状态码, 响应体)；网络异常返回 (0, 原因)。"""
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"token {token}",
        "User-Agent": "git.bat",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(api_url, data=data, headers=headers, method=method)
    opener = build_opener()
    if proxy and proxy.startswith(("http://", "https://")):
        opener = build_opener(ProxyHandler({"http": proxy, "https": proxy}))
    elif proxy:
        # urllib 不支持 socks，直连失败也只影响自动创建这一个附加能力。
        logger.warning(f"GitHub API 不支持代理协议 {proxy.split('://', 1)[0]}://，本次直连。")
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read(1024 * 1024).decode("utf-8", "replace")
    except HTTPError as error:
        return error.code, error.read(1024 * 1024).decode("utf-8", "replace")
    except (OSError, TimeoutError) as error:
        logger.warning(f"GitHub API 请求失败: {error!r}")
        return 0, str(error)


def github_login(api_base: str, token: str, timeout: int, proxy: str) -> str:
    """取 token 对应的登录名；失败返回空串。"""
    status, body = github_api_request(f"{api_base}/user", token, timeout=timeout, proxy=proxy)
    if status != 200:
        if status == 401:
            logger.error("GitHub token 无效或已过期，无法自动创建仓库。")
        return ""
    try:
        return json.loads(body).get("login") or ""
    except (ValueError, AttributeError):
        return ""


def sanitize_repo_name(name: str) -> str:
    """把项目文件夹名变成 GitHub 合法仓库名（只保留字母/数字/._-）。"""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).strip("-._")
    return cleaned[:100]


def ensure_github_repository(remote_url: str, proxy: str = "", timeout: int = 45,
                             fallback_name: str = "") -> str | None:
    """远端仓库不存在时用 URL 中的 GitHub token 自动创建。

    返回最终使用的远程地址（只有 owner 或只有仓库名的地址会补全成 owner/repo.git）；
    不是 GitHub 地址或 URL 中没有 token 时原样返回，不阻塞正常推送；
    明确判定无法创建时返回 None，由调用方终止。

    fallback_name 是项目文件夹名：URL 只给到 github.com/<owner>/ 时，
    用它作为仓库名（非法字符会替换成 -）。
    """
    credentials = github_credentials(remote_url)
    if credentials is None:
        logger.info("远程地址中未发现 GitHub token（ghp_/github_pat_），跳过自动创建仓库。")
        return remote_url
    username, token = credentials
    try:
        parsed = urlparse(remote_url)
    except ValueError:
        logger.error(f"远程地址无法解析: {redact_url(remote_url)}")
        return None
    host = (parsed.hostname or "").lower()
    api_base = ("https://api.github.com" if host in ("github.com", "www.github.com")
                else f"https://{host}/api/v3")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    login = ""
    if len(parts) <= 1:
        # github.com/ 或 github.com/<owner>/：仓库名取项目文件夹名。
        login = github_login(api_base, token, timeout, proxy)
        owner = login or username
        repository = ""
        if parts:
            segment = parts[0].removesuffix(".git")
            # 单段路径既可能是仓库名，也可能是 owner：与登录名/URL 用户名相同就是 owner。
            if segment.lower() not in {name.lower() for name in (login, username) if name}:
                owner, repository = (login or username), segment
            elif not fallback_name:
                logger.error(f"远程地址只给到账号 {segment}，且项目文件夹名为空，无法确定仓库名。")
                return None
        elif not fallback_name:
            logger.error("远程地址缺少仓库名，且项目文件夹名为空，无法自动创建仓库。")
            return None
        if not owner:
            logger.error("无法从 GitHub token 或 URL 中确定账号，无法自动创建仓库。")
            return None
        if not repository:
            repository = sanitize_repo_name(fallback_name)
            if not repository:
                logger.error(f"项目文件夹名无法转换成合法仓库名: {fallback_name!r}")
                return None
            if repository != fallback_name:
                logger.warning(f"文件夹名 {fallback_name!r} 含 GitHub 不允许的字符，仓库名使用 {repository!r}")
        remote_url = urlunparse(parsed._replace(path=f"/{owner}/{repository}.git"))
        logger.info(f"远程地址补全为: {owner}/{repository}.git")
    else:
        owner, repository = parts[0], parts[1].removesuffix(".git")

    status, body = github_api_request(f"{api_base}/repos/{owner}/{repository}", token,
                                      timeout=timeout, proxy=proxy)
    if status == 200:
        logger.info(f"远程仓库已存在: {owner}/{repository}")
        return remote_url
    if status != 404:
        if status == 401:
            logger.error("GitHub token 无效或已过期，无法自动创建仓库。")
            return None
        logger.warning(f"查询 GitHub 仓库失败 (HTTP {status})，继续尝试推送: {body[:200]}")
        return remote_url

    if not login:
        login = github_login(api_base, token, timeout, proxy)
    create_url = (f"{api_base}/user/repos"
                  if login and owner.lower() == login.lower()
                  else f"{api_base}/orgs/{owner}/repos")
    status, body = github_api_request(create_url, token, "POST",
                                      {"name": repository, "private": False},
                                      timeout=timeout, proxy=proxy)
    if status in (200, 201):
        logger.info(f"✅ 已自动创建 GitHub 仓库: {owner}/{repository}")
        return remote_url
    logger.error(f"自动创建 GitHub 仓库 {owner}/{repository} 失败 (HTTP {status}): {body[:300]}")
    if status == 404:
        logger.error("目标账号可能不是 token 所属用户，也不是可写组织；请确认 owner 名称。")
    return None
