#!/usr/bin/env python3
import argparse, hashlib, logging, os, platform, shutil, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.parse import urlparse, urlunparse
import codecs


logger = logging.getLogger("GitAutoLFS")


def setup_logging(verbosity: int):
    levels = {0: logging.ERROR, 1: logging.WARNING, 2: logging.INFO, 3: logging.DEBUG}
    level = levels.get(verbosity, logging.DEBUG if verbosity > 3 else logging.ERROR)
    formatter = logging.Formatter(fmt='%(asctime)s | %(levelname)-7s | %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    logger.setLevel(level)
    if not logger.handlers:
        logger.addHandler(handler)


def verify_generated_freshness():
    """单文件脚本运行时自检：脚本旁存在 git/ 源码目录时，校验是否由该目录最新源码生成。

    生成器在单文件末尾写入 GENERATED_SOURCE_STAMP（参与生成的源码指纹）和
    GENERATED_SOURCE_FILES（参与生成的文件清单）。以模块包方式运行时没有这两个
    常量，单文件旁没有 git/ 目录（独立部署）时同样直接跳过，不做任何事。
    """
    expected_stamp = globals().get("GENERATED_SOURCE_STAMP")
    source_files = globals().get("GENERATED_SOURCE_FILES")
    if not expected_stamp or not source_files:
        return
    script_path = Path(__file__).resolve()
    package_dir = script_path.parent / "git"
    if not package_dir.is_dir():
        return
    digest = hashlib.sha256()
    for name in source_files:
        source_path = package_dir / name
        try:
            digest.update(name.encode("utf-8"))
            digest.update(b"\0")
            digest.update(source_path.read_bytes())
            digest.update(b"\0")
        except OSError as error:
            logger.warning(f"⚠️ 无法读取源码文件，跳过新鲜度校验: {source_path} ({error})")
            return
    if digest.hexdigest() == expected_stamp:
        logger.debug(f"单文件与 git/ 源码一致性校验通过: {script_path}")
        return
    logger.warning(f"⚠️ {script_path} 不是由当前源码最新生成，{package_dir} 中的源码已变动。")
    logger.warning("请执行 python git/generate_single_file.py --force 重新生成，"
                   "避免单文件与源码行为不一致。")


def stime():
    ft = time.time()
    return time.strftime('%Y-%m-%d__%H.%M.%S', time.localtime(ft)) + '__.' + f"{ft:.3f}".split('.')[1]


def kill_process_tree(pid: int, proc: subprocess.Popen = None):
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except:
            pass
    else:
        if proc:
            try:
                proc.kill()
            except:
                pass


REPO_URL_SCHEMES = {"http", "https", "ssh", "git", "file"}


def looks_like_url(s: str) -> bool:
    """判断字符串是否是 Git 仓库地址，而不是任意的带 scheme 的值。

    只认仓库协议（http/https/ssh/git/file）与 scp 风格 git@host:path。
    不能再用“包含 :// 就算 URL”的粗判断：否则 `--proxy socks5h://127.0.0.1:41080`
    里的代理地址会被改写成 `--remote`，最终把 origin 写成代理地址（真实事故）。
    """
    if not s:
        return False
    if s.startswith("git@"):
        return ":" in s
    try:
        parsed = urlparse(s)
    except ValueError:
        return False
    if parsed.scheme not in REPO_URL_SCHEMES:
        return False
    if parsed.scheme == "file":
        return bool(parsed.path)
    return bool(parsed.netloc)


def is_valid_remote_url(value: str) -> bool:
    """远端是否可安全使用：仓库地址，或本地路径（如 C:\\repo、/tmp/repo.git、./repo）。

    只拦未知 scheme（socks5h:// 之类），避免把代理地址之类的东西写进 origin。
    """
    return looks_like_url(value) or "://" not in value


def redact_url(value: str) -> str:
    # 兼容 `git -c key=url` 形式：先剥掉 KEY= 前缀再脱敏，避免代理凭据写进日志。
    prefix, sep, target = value.partition("=")
    if sep and target and "://" in target and "://" not in prefix:
        return f"{prefix}={redact_url(target)}"
    parsed = urlparse(value)
    if parsed.scheme and parsed.netloc and "@" in parsed.netloc:
        userinfo, host = parsed.netloc.rsplit("@", 1)
        username = userinfo.split(":", 1)[0]
        return urlunparse(parsed._replace(netloc=f"{username}:***@{host}"))
    return value


URL_WRAP_CHARS = "`\"'"


def clean_url_token(token: str) -> str:
    """去掉复制命令时常见的外层包裹字符（反引号/引号/空白）。

    只有“剥掉之后确实变成合法仓库地址”才返回剥掉后的结果，其余原样返回，
    避免误伤 --commit-msg 这类本来就需要引号的参数。
    """
    if not token:
        return token
    stripped = token.strip().strip(URL_WRAP_CHARS)
    if stripped != token and looks_like_url(stripped):
        return stripped
    return token


def parse_size_str(val: str) -> int:
    if not val:
        return 104857600
    s = str(val).strip().lower()
    multiplier = 1
    if s.endswith("gb") or s.endswith("g"):
        multiplier = 1024 ** 3
        s = s.rstrip("gb").rstrip("g")
    elif s.endswith("mb") or s.endswith("m"):
        multiplier = 1024 ** 2
        s = s.rstrip("mb").rstrip("m")
    elif s.endswith("kb") or s.endswith("k"):
        multiplier = 1024
        s = s.rstrip("kb").rstrip("k")
    elif s.endswith("b"):
        s = s.rstrip("b")
    try:
        return int(float(s) * multiplier)
    except ValueError:
        return 104857600


def preprocess_args():
    valid_modes = {"push", "pull", "clone", "config", "init", "list-big", "listbig", "remove-big", "undo", "log"}
    no_ask_aliases = {"--noask", "-noask", "--no-ask", "-y", "-yes"}
    # 取值型选项：后面的那个 token 是值，绝不能再被当成仓库地址改写。
    # 之前的 bug：`--proxy socks5h://127.0.0.1:41080` 的代理值被改写成了
    # `--remote socks5h://...`，把 origin 写坏；显式登记值选项即可根治。
    value_options = {
        "--git", "--repo-path", "--repo", "--path", "-path", "-p",
        "--branch", "-b", "--size", "-s", "--threshold", "--hashes", "--hash",
        "--proxy", "--config", "-c", "--retry", "-retry", "-r",
        "--verbose", "-v", "--connect-timeout", "--low-speed-limit",
        "--low-speed-time", "--max-commit-size", "--count", "-n",
    }
    raw = sys.argv[1:]
    url_indices = {i for i, arg in enumerate(raw) if looks_like_url(clean_url_token(arg))}
    new, need_auto_user, missing_value, i = [], False, False, 0
    while i < len(raw):
        arg = raw[i]
        if arg == "--remote":
            new.append(arg)
            if i + 1 < len(raw):
                new.append(clean_url_token(raw[i + 1]))
                i += 2
            else:
                i += 1
            continue
        if arg in ("-m", "--commit-msg", "--commit_msg"):
            msg_parts = raw[i + 1:]
            if msg_parts:
                new.append("--commit-msg")
                new.append(" ".join(msg_parts))
            else:
                new.append(arg)
                missing_value = True
            i = len(raw)
            continue
        if arg in ("-u", "--user"):
            if i + 1 < len(raw):
                nxt = raw[i + 1]
                if (i + 1) in url_indices:
                    new.extend(["--user", "--remote", clean_url_token(nxt)])
                    i += 2
                    continue
                elif nxt in no_ask_aliases:
                    new.extend(["--user", "--no-ask"])
                    i += 2
                    continue
                elif nxt in valid_modes or nxt.startswith("-"):
                    need_auto_user = True
                    i += 1
                    continue
                else:
                    new.extend([arg, nxt])
                    i += 2
                    continue
            else:
                need_auto_user = True
                i += 1
                continue
        if arg in value_options:
            new.append(arg)
            if i + 1 < len(raw):
                new.append(raw[i + 1])
                i += 2
            else:
                i += 1
            continue
        cleaned = clean_url_token(arg)
        if looks_like_url(cleaned):
            new.extend(["--remote", cleaned])
            i += 1
            continue
        if not cleaned.startswith("-") and "://" in cleaned and not is_valid_remote_url(cleaned):
            # 这类参数会被 git push 当成 remote/refspec，静默透传只会换来一条与真实
            # 原因无关的报错（例如地址被反引号包裹 → protocol '`https' is not supported）。
            logger.critical(f"无法识别的参数，既不是有效的仓库地址，也不是 git 选项: {redact_url(cleaned)}")
            logger.critical("若这是仓库地址，请去掉首尾的反引号/引号；"
                            "若要给 git 透传参数，请使用以 - 开头的选项形式。")
            sys.exit(1)
        new.append(arg)
        i += 1
    if need_auto_user:
        new.append("--user")
    if not missing_value and not any(a in valid_modes for a in new):
        new.append("push")
    return [sys.argv[0]] + new


def find_git(user_git: str) -> str:
    if user_git and Path(user_git).is_file():
        return user_git
    env_git = os.environ.get("GIT_PATH", "")
    if env_git and Path(env_git).is_file():
        return env_git
    sys_git = shutil.which("git")
    if sys_git:
        return sys_git
    logger.critical("无法找到 git 可执行文件。请设置 GIT_PATH 或确保 git 在 PATH 中。")
    sys.exit(1)


def get_origin_url(git_bin: str, repo_root: Path = None) -> str:
    try:
        res = subprocess.run([git_bin, "remote", "get-url", "origin"], cwd=repo_root,
                             capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except:
        pass
    return ""


def get_current_branch(git_bin: str, repo_root: Path = None) -> str:
    """Return the current branch, including an unborn branch after git init."""
    try:
        result = subprocess.run(
            [git_bin, "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except OSError:
        pass
    return ""


def is_git_repository(git_bin: str, repo_root: Path) -> bool:
    result = subprocess.run(
        [git_bin, "rev-parse", "--git-dir"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def get_branch_tracking_url(git_bin: str, branch: str, repo_root: Path = None) -> str:
    try:
        remote_name = subprocess.run([git_bin, "config", "--get", f"branch.{branch}.remote"],
                                     cwd=repo_root, capture_output=True, text=True).stdout.strip()
        if not remote_name:
            return ""
        url_res = subprocess.run([git_bin, "remote", "get-url", remote_name], cwd=repo_root,
                     capture_output=True, text=True)
        if url_res.returncode == 0 and url_res.stdout.strip():
            return url_res.stdout.strip()
        if looks_like_url(remote_name):
            return remote_name
    except:
        pass
    return ""


def run_shell(git_bin: str, args: list[str], realtime: bool = False, extra_env: dict = None,
              cwd: Path = None, abort_patterns: list[str] | None = None) -> subprocess.CompletedProcess:
    cmd = [git_bin] + args
    git_exe_path = Path(git_bin).resolve()
    git_bin_dir = git_exe_path.parent
    git_root = git_bin_dir.parent
    portable_paths = [str(git_root / "cmd"), str(git_bin_dir), str(git_root / "mingw64" / "bin"),
                      str(git_root / "usr" / "bin")]
    env = os.environ.copy()
    env["NoDefaultCurrentDirectoryInExePath"] = "1"
    env["GIT_FLUSH"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    valid_paths = [p for p in portable_paths if os.path.exists(p)]
    env["PATH"] = os.pathsep.join(valid_paths) + os.pathsep + env.get("PATH", "")
    if extra_env:
        env.update(extra_env)

    logger.info(f"▶ RUN: {' '.join(redact_url(arg) for arg in cmd)}")
    proc = None
    try:
        if realtime:
            proc = subprocess.Popen(cmd, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            output_chunks = []
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            recent = ""
            aborted = False
            # read1 只取“当前可读”的数据：git 进度用 \r 刷新且每次很短，
            # 换成 read(4096) 会攒满 4096 字符才返回，看起来像卡死。
            while True:
                chunk = proc.stdout.read1(4096)
                if not chunk:
                    break
                text = decoder.decode(chunk)
                if text:
                    sys.stdout.write(text)
                    sys.stdout.flush()
                    output_chunks.append(text)
                    if abort_patterns:
                        # 连接已断但 git 还会继续压缩/写 pack（例如 curl 28 之后仍打印
                        # Writing objects 好几分钟）。命中关键字立刻杀掉进程树止损。
                        recent = (recent + text.lower())[-512:]
                        if any(pattern in recent for pattern in abort_patterns):
                            logger.warning("⚠️ 检测到连接已失败，终止 git 进程，避免继续向死连接写 pack。")
                            kill_process_tree(proc.pid, proc)
                            aborted = True
                            break
            if aborted:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            tail = decoder.decode(b"", final=True)
            if tail:
                sys.stdout.write(tail)
                sys.stdout.flush()
                output_chunks.append(tail)
            retcode = proc.wait()
            return subprocess.CompletedProcess(cmd, retcode, stdout=''.join(output_chunks), stderr='')
        else:
            proc = subprocess.Popen(cmd, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace")
            stdout, stderr = proc.communicate()
            if stdout and stdout.strip():
                logger.debug(f"[STDOUT]\n{stdout.strip()}")
            if stderr and stderr.strip():
                if proc.returncode == 0:
                    logger.debug(f"[STDERR]\n{stderr.strip()}")
                else:
                    logger.error(f"[STDERR]\n{stderr.strip()}")
            if proc.returncode != 0:
                logger.warning(f"命令执行非 0 返回码: {proc.returncode}")
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    except KeyboardInterrupt:
        logger.warning("\n[CANCEL] 收到中断信号，正在清理 Git 进程树...")
        if proc and proc.poll() is None:
            kill_process_tree(proc.pid, proc)
        logger.warning("[CANCEL] 所有相关进程已终止。")
        sys.exit(130)
    except Exception as e:
        logger.critical(f"执行异常: {repr(e)}")
        raise
import zipfile
from urllib.request import Request, urlopen


GIT_LFS_WINDOWS_URL = ("https://ghfast.top/https://github.com/git-lfs/git-lfs/releases/"
                       "download/v3.7.0/git-lfs-windows-amd64-v3.7.0.zip")
GIT_LFS_WINDOWS_ARCHIVE = "git-lfs-windows-amd64.zip"


def check_lfs_available(git_bin: str) -> bool:
    return run_shell(git_bin, ["lfs", "version"], realtime=False).returncode == 0


def download_file(url: str, dest: Path, retry_count: int = 3, retry_seconds: int = 5,
                  is_debug: bool = False) -> bool:
    """带重试与进度显示地下载文件，复用统一的重试次数；失败返回 False。"""
    for attempt in range(1, retry_count + 1):
        logger.info(f"===== 下载 {redact_url(url)} (尝试 {attempt}/{retry_count}) 间隔 {retry_seconds}s =====")
        try:
            request = Request(url, headers={"User-Agent": "git.bat"})
            with urlopen(request, timeout=30) as response:
                total = int(response.headers.get("Content-Length") or 0)
                logger.info(f"[连接详情] 状态码 {response.status} | 服务器 {response.headers.get('Server', '')} "
                            f"| 大小 {total} 字节 | 地址 {redact_url(response.geturl())}")
                if is_debug:
                    for key, value in response.headers.items():
                        logger.debug(f"[响应头] {key}: {value}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                received = 0
                with open(dest, "wb") as handle:
                    while True:
                        chunk = response.read(1024 * 256)
                        if not chunk:
                            break
                        handle.write(chunk)
                        received += len(chunk)
                        if total:
                            sys.stdout.write(f"\r下载进度: {received * 100 // total}% ({received}/{total} 字节)")
                        else:
                            sys.stdout.write(f"\r下载进度: {received} 字节")
                        sys.stdout.flush()
                sys.stdout.write("\n")
            return True
        except Exception as exc:
            logger.warning(f"下载失败: {exc!r}")
            if attempt < retry_count:
                time.sleep(retry_seconds)
    return False


def install_lfs(git_bin: str, retry_count: int = 3, retry_seconds: int = 5, is_debug: bool = False) -> bool:
    system = platform.system()
    logger.info("检测到大文件，但未找到 Git LFS，尝试自动安装...")
    if system == "Linux":
        for cmd in [["sudo", "apt-get", "install", "-y", "git-lfs"],
                    ["sudo", "yum", "install", "-y", "git-lfs"],
                    ["sudo", "dnf", "install", "-y", "git-lfs"],
                    ["sudo", "zypper", "install", "-y", "git-lfs"]]:
            if shutil.which(cmd[0]):
                try:
                    subprocess.run(cmd, check=True)
                    return True
                except subprocess.CalledProcessError:
                    pass
        return False
    elif system == "Darwin" and shutil.which("brew"):
        try:
            subprocess.run(["brew", "install", "git-lfs"], check=True)
            return True
        except subprocess.CalledProcessError:
            return False
    elif system == "Windows":
        return install_lfs_windows(git_bin, retry_count, retry_seconds, is_debug)
    return False


def install_lfs_windows(git_bin: str, retry_count: int = 3, retry_seconds: int = 5,
                        is_debug: bool = False) -> bool:
    """下载 git-lfs 压缩包并安装到 git.exe 同目录（run_shell 已把该目录加入 PATH）。"""
    git_bin_dir = Path(git_bin).resolve().parent
    target = git_bin_dir / "git-lfs.exe"
    if target.is_file():
        return True
    install_dir = git_bin_dir / "git-lfs-install"
    archive = install_dir / GIT_LFS_WINDOWS_ARCHIVE
    if not download_file(GIT_LFS_WINDOWS_URL, archive, retry_count, retry_seconds, is_debug):
        logger.error("git-lfs 下载失败，无法自动安装。")
        return False
    extract_dir = install_dir / "extracted"
    try:
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(extract_dir)
    except (OSError, zipfile.BadZipFile) as exc:
        logger.error(f"git-lfs 解压失败: {exc!r}")
        return False
    executable = next(iter(sorted(extract_dir.rglob("git-lfs.exe"))), None)
    if executable is None:
        logger.error("git-lfs 压缩包中未找到 git-lfs.exe。")
        return False
    shutil.copy2(executable, target)
    logger.info(f"✅ git-lfs 已安装到: {target}")
    return True


def init_lfs(git_bin: str, repo_root: Path = None) -> bool:
    logger.info("执行 git lfs install 初始化仓库过滤器...")
    lfs_args = ["lfs", "install"]
    if repo_root:
        lfs_args.append("--local")
    if run_shell(git_bin, lfs_args, cwd=repo_root).returncode != 0:
        logger.error("Git LFS 初始化失败！")
        return False
    return True


def remove_stale_index_lock(git_bin: str, repo_root: Path) -> bool:
    """Remove an abandoned index lock, but never remove one held by Git."""
    result = subprocess.run(
        [git_bin, "rev-parse", "--git-path", "index.lock"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return True
    lock_path = Path(result.stdout.strip())
    if not lock_path.is_absolute():
        lock_path = repo_root / lock_path
    if not lock_path.exists():
        return True

    if sys.platform == "win32":
        # Windows 没有 fuser/lsof：用 tasklist 判断是否有 git 进程。
        # 有 git 在跑就明确提示“并发执行”，没有则按中断遗留的锁清理。
        try:
            tasklist = subprocess.run(["tasklist", "/FI", "IMAGENAME eq git.exe", "/NH"],
                                      capture_output=True, text=True, errors="replace")
            has_git = "git.exe" in (tasklist.stdout or "").lower()
        except OSError:
            has_git = True
        if has_git:
            logger.error(f"检测到 git.exe 正在运行，索引锁可能被其他进程占用，"
                         f"请等待其结束后重试: {lock_path}")
            return False
        try:
            lock_path.unlink()
            logger.warning(f"已清理中断后遗留的 Git 索引锁: {lock_path}")
            return True
        except OSError as exc:
            logger.error(f"无法清理 Git 索引锁 {lock_path}: {exc}")
            return False

    fuser = shutil.which("fuser")
    lsof = shutil.which("lsof")
    if fuser:
        holder = subprocess.run([fuser, "-s", str(lock_path)], capture_output=True)
    elif lsof:
        holder = subprocess.run([lsof, "-t", "--", str(lock_path)], capture_output=True)
    else:
        logger.error("无法确认 Git 索引锁是否被占用，请先手动检查并清理: " + str(lock_path))
        return False
    if holder.returncode == 0:
        logger.error(f"Git 索引锁正在被其他进程使用: {lock_path}")
        return False
    try:
        lock_path.unlink()
        logger.warning(f"已清理中断后遗留的 Git 索引锁: {lock_path}")
        return True
    except OSError as exc:
        logger.error(f"无法清理 Git 索引锁 {lock_path}: {exc}")
        return False


def renormalize_lfs(git_bin: str, repo_root: Path, paths: set[str] | None = None,
                    cleanup_deleted: bool = True) -> bool:
    """Re-clean tracked files after adding or changing LFS attributes."""
    logger.info("执行 Git LFS 重新规范化，确保已跟踪大文件转换为 LFS 指针...")
    realtime = logger.getEffectiveLevel() <= logging.DEBUG
    if not remove_stale_index_lock(git_bin, repo_root):
        return False
    if cleanup_deleted and run_shell(git_bin, ["add", "-u"], realtime=realtime, cwd=repo_root).returncode != 0:
        logger.error("清理已删除文件的暂存状态失败！")
        return False
    if not paths:
        return True
    add_args = ["add", "--renormalize", "--verbose", "--"] + sorted(paths)
    if run_shell(git_bin, add_args, realtime=realtime, cwd=repo_root).returncode != 0:
        logger.error("Git LFS 重新规范化失败！")
        return False
    return True

def verify_staged_lfs_files(git_bin: str, repo_root: Path) -> bool:
    """Fail before push if a staged LFS-matched file is still a large blob."""
    attrs_result = subprocess.run(
        [git_bin, "diff", "--cached", "--name-only", "-z"],
        cwd=repo_root,
        capture_output=True,
    )
    if attrs_result.returncode != 0:
        return True
    staged_paths = [path for path in attrs_result.stdout.split(b"\0") if path]
    if not staged_paths:
        return True

    attr_result = subprocess.run(
        [git_bin, "check-attr", "-z", "filter", "--stdin"],
        cwd=repo_root,
        input=b"\0".join(staged_paths) + b"\0",
        capture_output=True,
    )
    if attr_result.returncode != 0:
        logger.warning("批量检查 Git 属性失败，跳过 LFS Blob 校验。")
        return True

    # check-attr -z emits path, attribute, and value as NUL-separated fields.
    attr_fields = attr_result.stdout.split(b"\0")
    lfs_paths = [
        attr_fields[index].decode("utf-8", errors="surrogateescape")
        for index in range(0, len(attr_fields) - 2, 3)
        if attr_fields[index + 2] == b"lfs"
    ]
    if not lfs_paths:
        return True

    cat_result = subprocess.run(
        [git_bin, "cat-file", "--batch"],
        cwd=repo_root,
        input=b"\n".join(f":{path}".encode("utf-8", errors="surrogateescape") for path in lfs_paths) + b"\n",
        capture_output=True,
    )
    invalid_files = []
    output = cat_result.stdout
    offset = 0
    pointer_prefix = b"version https://git-lfs.github.com/spec/v1\n"
    for path in lfs_paths:
        header_end = output.find(b"\n", offset)
        if header_end < 0:
            invalid_files.append(path)
            break
        header = output[offset:header_end].split(b" ")
        offset = header_end + 1
        if len(header) != 3 or header[1] != b"blob":
            invalid_files.append(path)
            continue
        try:
            blob_size = int(header[2])
        except ValueError:
            invalid_files.append(path)
            continue
        blob = output[offset:offset + blob_size]
        offset += blob_size
        if offset < len(output) and output[offset:offset + 1] == b"\n":
            offset += 1
        if not blob.startswith(pointer_prefix):
            invalid_files.append(path)
    if invalid_files:
        logger.error("以下暂存文件匹配 LFS 规则，但仍是普通 Git Blob: "
                     f"{invalid_files}")
        logger.error("已阻止提交，请执行 git lfs install --local，"
                     "再执行 git add --renormalize . && git add -A。")
        return False
    return True


def install_git_filter_repo(git_bin: str) -> bool:
    """Install git-filter-repo with the same Python used to run this tool."""
    logger.info("未检测到 git-filter-repo，尝试使用清华源自动安装...")
    command = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "-i",
        "https://pypi.tuna.tsinghua.edu.cn/simple",
        "--trusted-host",
        "pypi.tuna.tsinghua.edu.cn",
        "git-filter-repo",
    ]
    try:
        subprocess.check_call(command)
    except (OSError, subprocess.CalledProcessError) as error:
        logger.error(f"git-filter-repo 自动安装失败: {error}")
        return False
    return run_shell(git_bin, ["filter-repo", "--version"]).returncode == 0


def set_remote(git_bin: str, remote_url: str, repo_root: Path = None):
    if not remote_url:
        return
    check = subprocess.run([git_bin, "remote", "get-url", "origin"], cwd=repo_root,
                           capture_output=True, text=True)
    if check.returncode == 0:
        if check.stdout.strip() == remote_url:
            return
        logger.info("更新远程 origin 地址...")
        run_shell(git_bin, ["remote", "set-url", "origin", remote_url], cwd=repo_root)
    else:
        logger.info("添加远程 origin 地址...")
        run_shell(git_bin, ["remote", "add", "origin", remote_url], cwd=repo_root)


def parse_github_subdirectory_url(remote_url: str) -> tuple[str, str | None, str | None]:
    """Return (repository URL, branch, subdirectory) for a GitHub URL."""
    parsed = urlparse(remote_url)
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in ("github.com", "www.github.com"):
        return remote_url, None, None
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) == 3:
        owner, repository, branch = parts
        repository = repository.removesuffix(".git")
        repository_url = urlunparse(parsed._replace(
            path=f"/{owner}/{repository}.git", params="", query="", fragment=""
        ))
        return repository_url, branch, None
    if len(parts) < 5 or parts[2] not in ("blob", "tree"):
        return remote_url, None, None
    owner, repository, _, branch, *subdirectory = parts
    repository = repository.removesuffix(".git")
    repository_url = urlunparse(parsed._replace(path=f"/{owner}/{repository}.git", params="", query="", fragment=""))
    return repository_url, branch, "/".join(subdirectory)


def scan_large_files(repo_root: Path, threshold: int) -> set[str]:
    large_files = set()
    skip_dirs = {".git", "dist", "__pycache__"}
    scanned_files = 0
    scanned_dirs = 0
    last_report = time.monotonic()
    for current_root, dirnames, filenames in os.walk(repo_root, topdown=True, followlinks=False):
        dirnames[:] = [name for name in dirnames if name not in skip_dirs]
        # A submodule is a separate Git worktree. Its files must not be passed
        # to Git commands running against the containing repository.
        dirnames[:] = [
            name for name in dirnames
            if not (Path(current_root) / name / ".git").exists()
        ]
        scanned_dirs += 1
        for filename in filenames:
            path = Path(current_root) / filename
            if path.is_symlink():
                continue
            scanned_files += 1
            try:
                fsize = path.lstat().st_size
            except OSError:
                continue
            if fsize >= threshold:
                large_files.add(str(path.relative_to(repo_root)).replace("\\", "/"))
            now = time.monotonic()
            if now - last_report >= 1:
                display_path = str(path.relative_to(repo_root)).replace("\\", "/")
                prefix = f"扫描文件: {scanned_files:,} | 目录: {scanned_dirs:,} | 当前: "
                width = shutil.get_terminal_size(fallback=(120, 1)).columns
                available = max(1, width - len(prefix) - 1)
                if len(display_path) > available:
                    display_path = "..." + display_path[-max(1, available - 3):]
                status = prefix + display_path
                sys.stdout.write("\r\033[2K" + status)
                sys.stdout.flush()
                last_report = now
    if scanned_files:
        sys.stdout.write("\r\033[2K")
        sys.stdout.flush()
    return large_files


def clean_and_apply_lfs(git_bin: str, repo_root: Path, large_patterns: set[str]):
    attr_path = repo_root / ".gitattributes"
    other_lines, lfs_lines = [], set()
    nested_repo_prefixes = set()
    for current_root, dirnames, _ in os.walk(repo_root, topdown=True, followlinks=False):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        for name in list(dirnames):
            nested_root = Path(current_root) / name
            if (nested_root / ".git").exists():
                nested_repo_prefixes.add(nested_root.relative_to(repo_root).as_posix() + "/")
                dirnames.remove(name)
    if attr_path.exists():
        with open(attr_path, "r", encoding="utf-8") as f:
            for line in f.readlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if "filter=lfs" in stripped:
                    rule_path = stripped.split(None, 1)[0].strip('"')
                    if any(rule_path.startswith(prefix) for prefix in nested_repo_prefixes):
                        continue
                    if (repo_root / rule_path).is_symlink():
                        continue
                    lfs_lines.add(stripped)
                else:
                    other_lines.append(stripped)
    for pat in large_patterns:
        safe_pat = f'"{pat}"' if " " in pat else pat
        lfs_lines.add(f"{safe_pat} filter=lfs diff=lfs merge=lfs -text")
    all_rules = other_lines + sorted(lfs_lines)
    if all_rules:
        with open(attr_path, "w", encoding="utf-8") as f:
            f.write("\n".join(all_rules) + "\n")
    logger.info(f".gitattributes 更新完成，LFS追踪总数: {len(lfs_lines)}")
import json
import re
from urllib.error import HTTPError
from urllib.parse import unquote, urlunparse
from urllib.request import ProxyHandler, Request, build_opener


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
def extract_remote_user_from_url(remote_url: str) -> str | None:
    if not remote_url:
        return None
    parsed = urlparse(remote_url)
    if parsed.scheme and parsed.netloc:
        if parsed.username:
            return parsed.username
        path_parts = [p for p in parsed.path.strip("/").split("/") if p]
        if path_parts:
            return path_parts[0]
    if remote_url.startswith("git@"):
        parts = remote_url.split("@", 1)
        if len(parts) == 2 and ":" in parts[1]:
            path_parts = [p for p in parts[1].split(":", 1)[1].strip("/").split("/") if p]
            if path_parts:
                return path_parts[0]
    path_parts = [p for p in (parsed.path if parsed.path else remote_url).strip("/").split("/") if p]
    return path_parts[0] if path_parts else None


def parse_user_identity_input(value: str, current_name: str, current_email: str,
                              default_name: str, default_email: str) -> tuple[str, str]:
    """Parse one interactive name/email answer, including numeric defaults."""
    answer = value.strip()
    if answer in ("", "1"):
        return current_name, current_email
    if answer == "2":
        return default_name, default_email
    normalized = answer.replace("，", ",").replace("、", ",")
    if "," in normalized:
        name, email = (part.strip() for part in normalized.split(",", 1))
    else:
        parts = normalized.split()
        if len(parts) < 2:
            name = answer
            return name, f"{name}@users.noreply.github.com"
        name, email = " ".join(parts[:-1]), parts[-1]
    return name or current_name or default_name, email or current_email or default_email


def apply_git_user_config(git_bin: str, remote_url: str, user_arg: str,
                          no_ask: bool = False, repo_root: Path = None):
    if not remote_url:
        return
    remote_user = extract_remote_user_from_url(remote_url)
    if user_arg is not None:
        target_user = remote_user if user_arg == "AUTO" else user_arg
        if not target_user:
            target_user = "git_user"
            logger.warning("无法提取用户名，回退为 'git_user'")
        target_email = f"{target_user}@users.noreply.github.com"
        logger.info(f"强制应用用户配置 (-u): user.name=[{target_user}], user.email=[{target_email}]")
        run_shell(git_bin, ["config", "user.name", target_user], cwd=repo_root)
        run_shell(git_bin, ["config", "user.email", target_email], cwd=repo_root)
        return
    if not remote_user:
        return
    if no_ask:
        logger.info("非交互模式：保留当前 Git 用户配置。")
        return
    local_name = subprocess.run([git_bin, "config", "user.name"], cwd=repo_root,
                                capture_output=True, text=True).stdout.strip()
    local_email = subprocess.run([git_bin, "config", "user.email"], cwd=repo_root,
                                 capture_output=True, text=True).stdout.strip()
    default_email = f"{remote_user}@users.noreply.github.com"
    if local_name != remote_user or local_email != default_email:
        logger.warning("发现当前 Git 用户配置与远程目标不一致！")
        print(f"\n请输入本次 Commit 的用户名和邮箱：\n"
              f"  [1] 保持当前 ({local_name}, {local_email})\n"
              f"  [2] 使用默认 ({remote_user}, {default_email})\n"
              "  也可直接输入：name mail@example.com 或 name，mail@example.com")
        try:
            identity = input("用户名和邮箱 (默认 1): ")
        except KeyboardInterrupt:
            sys.exit(130)
        target_name, target_email = parse_user_identity_input(
            identity, local_name, local_email, remote_user, default_email
        )
        run_shell(git_bin, ["config", "user.name", target_name], cwd=repo_root)
        run_shell(git_bin, ["config", "user.email", target_email], cwd=repo_root)
        logger.info(f"✅ 应用本次 Commit 配置: user.name={target_name}, user.email={target_email}")
import queue
import threading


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
        commit_msg = (f"[{max_file} {max_size}B] {stime()} {__file__[-20:]} auto"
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
def git_list_big(git_bin: str, threshold_bytes: int) -> list[tuple[int, str, str]]:
    logger.info(f"===== 扫描历史大文件 >= {threshold_bytes / 1024 / 1024:.2f} MB =====")
    try:
        p1 = subprocess.Popen([git_bin, "rev-list", "--objects", "--all"], stdout=subprocess.PIPE, text=True)
        p2 = subprocess.Popen([git_bin, "cat-file",
                               "--batch-check=%(objectname) %(objecttype) %(objectsize) %(rest)"],
                              stdin=p1.stdout, stdout=subprocess.PIPE, text=True)
        p1.stdout.close()
        large_files = []
        count = 0
        for line in p2.stdout:
            count += 1
            if count % 10000 == 0:
                logger.info(f"已扫描 {count} 个对象...")
            parts = line.split(" ", 3)
            if len(parts) >= 4 and parts[1] == "blob":
                size = int(parts[2])
                if size >= threshold_bytes:
                    large_files.append((size, parts[3], parts[0]))
        p2.wait()
        large_files.sort(key=lambda x: x[0], reverse=True)
        if not large_files:
            logger.info("🎉 未发现超过阈值的大文件。")
        else:
            print(f"\n{'大小 (MB)':<12} | {'Blob Hash':<40} | {'文件路径'}")
            print("-" * 85)
            for size, path, blob_hash in large_files:
                print(f"{size / 1024 / 1024:<12.2f} | {blob_hash:<40} | {path}")
        return large_files
    except Exception as e:
        logger.error(f"扫描失败: {e}")
        return []


def git_remove_big(git_bin: str, threshold_bytes: int, target_hashes: list[str] = None):
    logger.info("===== 准备清理历史大文件 =====")
    logger.info("🛡️ 仅移除指定 Blob 及其关联 Commit，更早的历史哈希保持不变。\n")
    if run_shell(git_bin, ["filter-repo", "--version"]).returncode != 0:
        if not install_git_filter_repo(git_bin):
            logger.error("请手动安装：pip install -i https://pypi.tuna.tsinghua.edu.cn/simple git-filter-repo")
            sys.exit(1)
    hashes_to_remove = set()
    if target_hashes:
        for h in target_hashes:
            h = h.strip()
            if h:
                hashes_to_remove.add(h)
        logger.info(f"使用指定 {len(hashes_to_remove)} 个 Blob Hash 进行精准删除。")
    else:
        large_files = git_list_big(git_bin, threshold_bytes)
        if not large_files:
            logger.info("没有符合条件的大文件。")
            return
        for _, _, blob_hash in large_files:
            hashes_to_remove.add(blob_hash)
    if not hashes_to_remove:
        return
    logger.info(f"即将擦除 {len(hashes_to_remove)} 个 Blob:")
    for h in sorted(hashes_to_remove):
        logger.info(f"  - {h}")
    hash_list_code = ", ".join([f'"{h}"' for h in hashes_to_remove])
    callback_code = (
        f"target_hashes = {{{hash_list_code}}}\n"
        f"if blob.original_id.decode('ascii') in target_hashes:\n"
        f"    blob.skip()"
    )
    res = run_shell(git_bin, ["filter-repo", "--blob-callback", callback_code, "--force"], realtime=True)
    if res.returncode == 0:
        msg = '''
filter‑repo 重写历史后，旧对象还在本地 git 库，磁盘空间不会立刻释放，需要手动：
git reflog expire --expire=now --all
git gc --prune=now --aggressive
✅ 历史大文件 Blob 已擦除 （ 之前 Commit 保留未动）
'''
        logger.info(msg)
        logger.warning("⚠️ 历史已重写，推送需使用 --force")
    else:
        logger.error("❌ 清理失败")
        sys.exit(1)
from urllib.request import urlopen



def parse_retry_count(value: str) -> int | str:
    if value.lower() == "auto":
        return "auto"
    try:
        retry_count = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("重试次数必须是正整数或 auto") from error
    if retry_count < 1:
        raise argparse.ArgumentTypeError("重试次数必须大于 0")
    return retry_count


def can_reach_google(timeout: float = 5) -> bool:
    """尝试与 google.com 建立 HTTPS 连接，判断是否处于可直连 Google 的网络。

    ipapi.co 之类的公网 IP 地理接口不稳定，可能限流或返回异常内容导致地区误判；
    改用连通性探测：大陆网络通常无法直连 google.com，连通即视为海外网络。
    """
    try:
        with urlopen("https://www.google.com/generate_204", timeout=timeout):
            return True
    except (OSError, TimeoutError):
        return False


def resolve_retry_count(value: int | str) -> int:
    if value != "auto":
        return value
    google_reachable = can_reach_google()
    retry_count = 3 if google_reachable else 99
    logger.info(f"自动重试次数: {retry_count}"
                f"（google.com HTTPS 直连{'成功' if google_reachable else '失败'}）")
    return retry_count


def build_network_config(proxy: str, config_items: list[str]) -> list[str]:
    """把 --proxy / --config(-c) 变成 git 前置的 -c 参数，透传给网络子命令。

    git 只接受 `-c key=value` 出现在子命令之前（`git -c ... push`），
    不能追加到 `git push` 之后，所以统一由各网络函数拼接在子命令前面。
    """
    config_args = []
    if proxy:
        config_args.extend(["-c", f"http.proxy={proxy}"])
    for item in config_items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            logger.critical(f"--config/-c 必须是 KEY=VALUE 形式: {item}")
            sys.exit(1)
        config_args.extend(["-c", f"{key.strip()}={value}"])
    return config_args

def main():
    sys.argv = preprocess_args()
    default_git = os.environ.get("GIT_PATH", "git")
    configured_branch = os.environ.get("BRANCH") or 'main'
    parser = argparse.ArgumentParser(description="Git Auto LFS Tool", allow_abbrev=False)
    parser.add_argument("--git", default=default_git, help="git 可执行文件路径")
    parser.add_argument("--repo-path", "--repo", "--path", "-path", "-p", dest="repo_path", default=".",
                        help="指定 Git 仓库路径，默认使用当前目录")
    parser.add_argument("--branch", '-b', default=configured_branch, help="分支名称")
    parser.add_argument("--size", '-s', default="100mb", help="大文件大小限制（默认 100mb）")
    parser.add_argument("--threshold", type=int, default=0, help="字节数阈值（兼容）")
    parser.add_argument("--hashes", "--hash", default="", help="手动指定 Blob Hash，逗号分隔")
    parser.add_argument("--remote", default="", help="完整远程 URL")
    parser.add_argument("--commit-msg", "--commit_msg", '-m', default="", help="自定义 commit 消息")
    parser.add_argument("--user", "-u", nargs="?", const="AUTO", default=None, help="自动配置 Git 用户")
    parser.add_argument("--noask", "-noask", "--no-ask", "-y", "-yes", dest="no_ask", action="store_true",
                        help="非交互模式：自动确认初始化并跳过用户配置询问")
    parser.add_argument("--retry", "-retry", "-r", type=parse_retry_count, default="auto",
                        help="Push/Pull 失败重试次数（默认 auto：google.com 可直连按海外 3 次，不可直连按国内 99 次）")
    parser.add_argument("--create-repo", "--create", "-create", dest="create_repo", action="store_true",
                        default=None,
                        help="强制启用 GitHub 仓库自动创建（默认：远程地址带 ghp_/github_pat_ token 时自动启用）")
    parser.add_argument("--no-create-repo", "--no-create", "-no-create", dest="create_repo",
                        action="store_false",
                        help="关闭 GitHub 仓库自动创建：仓库不存在时按普通推送失败处理")
    parser.add_argument("--verbose", "-v", type=int, default=2,
                        help="日志级别: 0=Error, 1=Warn, 2=Info, 3=Debug")
    # 新增网络超时相关参数
    parser.add_argument("--connect-timeout", type=int, default=45,
                        help="HTTP TCP连接建立超时时间（秒），默认45")
    parser.add_argument("--low-speed-limit", type=int, default=10,
                        help="传输低速阈值（字节/秒），低于该值持续指定时间则断开")
    parser.add_argument("--low-speed-time", type=int, default=60,
                        help="低速持续超时时间（秒）")
    parser.add_argument("--max-commit-size", type=parse_size_str, default=1900 * 1024 * 1024,
                        help="单个提交的最大暂存 Blob 大小（默认 1900mb，超过后自动分段）")
    parser.add_argument("--proxy", default=os.environ.get("GIT_PROXY", ""),
                        help="本次网络操作的代理（如 socks5h://127.0.0.1:41080），"
                             "等价于 git -c http.proxy=...；也可用 GIT_PROXY 环境变量")
    parser.add_argument("--config", "-c", dest="git_config", action="append", default=[],
                        metavar="KEY=VALUE",
                        help="透传任意 git 配置给本次 push/pull/clone（可重复），"
                             "如 -c http.connectTimeout=45；等价于 git -c KEY=VALUE ...")
    parser.add_argument("--count", "-n", type=int, default=5,
                        help="log 模式显示的提交条数（默认 5）")
    parser.add_argument("mode", nargs="?", default="push",
                        choices=["push", "pull", "clone", "config", "init", "list-big", "listbig", "remove-big", "undo", "log"])
    args, extra = parser.parse_known_args()

    setup_logging(args.verbose)
    network_config = build_network_config(args.proxy, args.git_config)
    verify_generated_freshness()
    # 只有真正走网络的模式才需要探测 google 连通性；log/init/undo 等别白等 5 秒。
    if args.mode in ("push", "pull", "clone", "remove-big"):
        args.retry = resolve_retry_count(args.retry)
    git_exe = find_git(args.git)
    repo_root = Path(args.repo_path).expanduser().resolve()
    if not repo_root.is_dir():
        logger.critical(f"指定的仓库路径不存在或不是目录: {repo_root}")
        sys.exit(1)
    os.chdir(repo_root)
    if args.mode == "push" and not is_git_repository(git_exe, repo_root):
        logger.warning("当前目录尚未初始化 Git 仓库。")
        # 自动建库依赖显式 URL 里的 token；此时 init 也一并自动确认，避免中途还要回车。
        auto_create_repo = args.create_repo is not False and bool(github_credentials(args.remote or ""))
        choice = "yes" if (args.no_ask or auto_create_repo) else ""
        if not args.no_ask and not auto_create_repo:
            try:
                choice = input("是否执行 git init 初始化当前目录？[Y/n]: ").strip().lower()
            except KeyboardInterrupt:
                sys.exit(130)
        if choice not in ("", "y", "yes"):
            logger.info("已取消初始化，操作终止。")
            return
        if run_shell(git_exe, ["init"], cwd=repo_root).returncode != 0:
            logger.error("git init 失败")
            sys.exit(1)
    if args.mode == "log" and not is_git_repository(git_exe, repo_root):
        logger.critical(f"当前目录不是 Git 仓库，无法查看历史: {repo_root}")
        sys.exit(1)
    if not args.branch and args.mode in ("push", "pull"):
        args.branch = get_current_branch(git_exe, repo_root) or "main"
    remote_url = (args.remote or get_origin_url(git_exe, repo_root)
                  or get_branch_tracking_url(git_exe, args.branch, repo_root))
    if remote_url and not is_valid_remote_url(remote_url):
        # 显式输入/本地配置都只在这两种情况下出现：origin 被写坏，或代理之类
        # 选项的值被误当成仓库地址。宁可明确失败，也不要推到错误的目标。
        logger.critical(f"远程地址不是有效的 Git 仓库地址: {redact_url(remote_url)}")
        logger.critical("只支持 http(s)://、ssh://、git://、git@host:path 或本地路径。"
                        "若 origin 被写坏，请用 --remote 指定真实地址，"
                        "或执行 git remote set-url origin <真实地址> 修复。")
        sys.exit(1)
    clone_branch = args.branch
    clone_subdirectory = None
    explicit_branch = any(option in sys.argv[1:] for option in ("--branch", "-b"))
    if remote_url and args.mode in ("push", "pull", "clone"):
        remote_url, url_branch, clone_subdirectory = parse_github_subdirectory_url(remote_url)
        if url_branch and not explicit_branch:
            args.branch = url_branch
            clone_branch = url_branch
    if not remote_url and args.mode not in ("list-big", "listbig", "remove-big", "undo", "log"):
        logger.critical("未提供远程仓库地址，且未找到 origin/tracking 配置。")
        sys.exit(1)
    if args.create_repo is not False and remote_url and args.mode in ("push", "init"):
        # 默认：URL 里有 GitHub token 就自动建库（可用 --no-create-repo 关闭）；
        # --create-repo 即使没有 token 也强制执行一次（内部会跳过并给出提示）。
        if args.create_repo or github_credentials(remote_url):
            ensured_url = ensure_github_repository(remote_url, proxy=args.proxy,
                                                   timeout=args.connect_timeout,
                                                   fallback_name=repo_root.name)
            if ensured_url is None:
                logger.critical("自动创建远程仓库失败，已终止。")
                sys.exit(1)
            remote_url = ensured_url
    threshold_bytes = args.threshold if args.threshold > 0 else parse_size_str(args.size)
    logger.info(f"仓库路径: {repo_root.absolute()}")
    logger.info(f"Git程序: {git_exe}")
    if args.mode not in ("init", "log"):
        logger.info(f"文件限制: {threshold_bytes / 1024 / 1024:.2f} MB ({threshold_bytes} 字节)")
    if remote_url:
        logger.info(f"远程地址: {redact_url(remote_url)}")
    logger.info(f"分支: {clone_branch if args.mode == 'clone' else args.branch}")
    logger.info(f"连接超时: {args.connect_timeout}s | 低速阈值: {args.low_speed_limit}B/s | 低速超时: {args.low_speed_time}s")
    if network_config:
        logger.info(f"透传 git 配置: {' '.join(redact_url(item) for item in network_config)}")

    try:
        if args.mode == "log":
            if args.count < 1:
                logger.critical(f"-n/--count 必须是正整数: {args.count}")
                sys.exit(1)
            logger.info(f"===== 最近 {args.count} 次提交 =====")
            # %s 后接 %n%n：git 在条目之间还会补一个换行，最终每条之间空两行，
            # 长 subject 自动折行后也不会糊成一片。
            result = run_shell(
                git_exe,
                ["--no-pager", "log", "-n", str(args.count), "--date=short",
                 "--pretty=format:%h | %ad | %an | %s%n%n"] + extra,
                realtime=True, cwd=repo_root,
            )
            print()
            if result.returncode != 0:
                logger.error("git log 执行失败")
                sys.exit(1)
            logger.info("✅ 历史查询结束！")
            return
        if args.mode == "config":
            logger.info("===== 根据远程 URL 配置当前仓库用户 =====")
            apply_git_user_config(git_exe, remote_url, "AUTO", args.no_ask, repo_root)
            logger.info("✅ 当前仓库用户配置完成！")
            return
        if args.mode == "clone":
            git_clone(git_exe, clone_branch, remote_url, extra, clone_subdirectory,
                      connect_timeout=args.connect_timeout,
                      low_speed_limit=args.low_speed_limit,
                      low_speed_time=args.low_speed_time,
                      retry_count=args.retry,
                      network_config=network_config,
                    )
            logger.info("✅ clone 及 LFS 大文件恢复完成！")
            return
        if args.mode == "undo":
            logger.info("===== 撤销上一次提交 =====")
            run_shell(git_exe, ["reset", "--soft", "HEAD~1"])
            run_shell(git_exe, ["reset", "HEAD", "."])
            logger.info("✅ 撤销完成，工作区文件未改动。")
            return
        if args.mode == "init":
            logger.info("===== 执行 git init =====")
            run_shell(git_exe, ["init"])
            run_shell(git_exe, ["remote", "remove", "origin"])
            run_shell(git_exe, ["remote", "add", "origin", remote_url])
            logger.info("✅ 初始化完成！")
            return
        if args.mode in ("list-big", "listbig"):
            git_list_big(git_exe, threshold_bytes)
            return
        if args.mode == "remove-big":
            target_hashes = [h.strip() for h in args.hashes.split(",") if h.strip()] if args.hashes else None
            git_remove_big(git_exe, threshold_bytes, target_hashes)
            if remote_url:
                set_remote(git_exe, remote_url, repo_root)
                logger.info("✅ 远程地址已重新绑定。")
            return
        large_files = scan_large_files(repo_root, threshold_bytes)
        has_large = len(large_files) > 0
        logger.info(f"扫描到 {len(large_files)} 个本地大文件")
        if has_large:
            if not check_lfs_available(git_exe):
                if not install_lfs(git_exe, retry_count=args.retry):
                    sys.exit(1)
                if not check_lfs_available(git_exe):
                    logger.critical("Git LFS 安装后仍不可用")
                    sys.exit(1)
            if not init_lfs(git_exe, repo_root):
                sys.exit(1)
            clean_and_apply_lfs(git_exe, repo_root, large_files)
        if remote_url:
            set_remote(git_exe, remote_url, repo_root)
        if args.mode == "pull":
            git_pull(git_exe, args.branch, extra, remote_url,
                     retry_count=args.retry,
                     connect_timeout=args.connect_timeout,
                     low_speed_limit=args.low_speed_limit,
                     low_speed_time=args.low_speed_time,
                     repo_root=repo_root,
                     network_config=network_config)
        elif args.mode == "push":
            git_push(git_exe, args.branch, repo_root, extra, args.commit_msg, remote_url,
                     args.user, args.retry,
                     connect_timeout=args.connect_timeout,
                     low_speed_limit=args.low_speed_limit,
                     low_speed_time=args.low_speed_time,
                     no_ask=args.no_ask, lfs_paths=large_files,
                     max_commit_bytes=args.max_commit_size,
                     network_config=network_config)
        logger.info("✅ 操作结束！")
    except KeyboardInterrupt:
        logger.warning("\n[CANCEL] 用户手动终止。")
        sys.exit(130)
GENERATED_SOURCE_STAMP = "0d3a75f702d463ad3a4765c101f3d85167d63da40e41aa53e720753891b081a8"
GENERATED_SOURCE_FILES = ('shared.py', 'core.py', 'lfs.py', 'network.py', 'identity.py', 'commit.py', 'history.py', 'cli.py', 'generate_single_file.py')
if __name__ == "__main__":
    main()
