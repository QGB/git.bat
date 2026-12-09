import codecs

from .shared import Path, hashlib, logging, os, shutil, subprocess, sys, time, urlparse, urlunparse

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
