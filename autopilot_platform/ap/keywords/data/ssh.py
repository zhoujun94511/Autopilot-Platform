"""SSH 关键字。关键字 id 见 keyword_defs 定义（参考 align-data-keywords.md）。paramiko 懒加载。

主机信任（AUD-2026-04）：
- 默认 ``RejectPolicy`` + 系统/指定 known_hosts，拒绝未知主机指纹（防 MITM）。
- 未知主机须显式 ``allow_unknown_host=true``，或进程环境
  ``AUTOPILOT_SSH_ALLOW_UNKNOWN_HOST=1``（运维级显式开关，默认关闭）。
- ``exec_command`` / SFTP 仍为产品能力；风险分级见 Intent risk / XML（AUD-2026-09）。
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable

from ..registry import keyword, KeywordError, python_dependency
from ..context import ExecutionContext


def _manager(ctx: ExecutionContext) -> dict:
    mgr = getattr(ctx, "ssh", None)
    if mgr is None:
        mgr = {}
        ctx.ssh = mgr  # type: ignore[attr-defined]
    return mgr


def _truthy(raw: Any) -> bool:
    s = str(raw or "").strip().lower()
    return s in ("1", "true", "yes", "on", "y")


def ssh_allow_unknown_host_env() -> bool:
    """运维显式放行未知主机（非默认）。"""
    return _truthy(os.environ.get("AUTOPILOT_SSH_ALLOW_UNKNOWN_HOST", "0"))


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return v if v > 0 else default


def _to_timeout(raw: Any, env: str, default: float) -> float:
    if raw not in (None, ""):
        try:
            v = float(raw)
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass
    return _env_float(env, default)


def _close_quiet(obj: Any) -> None:
    # noinspection PyBroadException
    try:
        obj.close()
    except Exception:
        pass


def default_ssh_factory(
    ip: str,
    port: int,
    user: str,
    passwd: str,
    *,
    allow_unknown_host: bool = False,
    known_hosts: str = "",
    timeout: float = 15.0,
):
    with python_dependency("SSH 连接", "paramiko", "paramiko"):
        import paramiko

    client = paramiko.SSHClient()
    # 系统 known_hosts（~/.ssh/known_hosts 等）
    try:
        client.load_system_host_keys()
    except OSError:
        pass
    kh = (known_hosts or "").strip()
    if kh:
        path = Path(kh).expanduser()
        if not path.is_file():
            raise KeywordError(f"known_hosts 文件不存在：{path}")
        try:
            client.load_host_keys(str(path))
        except OSError as exc:
            raise KeywordError(f"无法加载 known_hosts：{path} ({exc})") from exc

    allow = bool(allow_unknown_host) or ssh_allow_unknown_host_env()
    if allow:
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    else:
        client.set_missing_host_key_policy(paramiko.RejectPolicy())

    try:
        client.connect(
            ip, port=port, username=user, password=passwd or None,
            timeout=timeout, banner_timeout=timeout, auth_timeout=timeout,
        )
    except paramiko.BadHostKeyException as exc:
        raise KeywordError(
            f"SSH 主机密钥与 known_hosts 不符（可能遭篡改）：{ip}:{port}。"
            f"请核对指纹或更新 known_hosts。"
        ) from exc
    except paramiko.SSHException as exc:
        # 含未知主机被 RejectPolicy 拒绝
        msg = str(exc).strip() or exc.__class__.__name__
        hint = ""
        if not allow and (
            "not found in known_hosts" in msg.lower()
            or "unknown" in msg.lower()
            or "reject" in msg.lower()
        ):
            hint = (
                " 默认拒绝未知主机指纹；确认已写入 known_hosts，"
                "或显式设置 allow_unknown_host=true"
                " / AUTOPILOT_SSH_ALLOW_UNKNOWN_HOST=1。"
            )
        raise KeywordError(f"SSH 连接失败：{ip}:{port} — {msg}.{hint}") from exc
    return client


def _factory(ctx: ExecutionContext) -> Callable[..., Any]:
    return getattr(ctx, "ssh_factory", None) or default_ssh_factory


def _open_client(
    ctx: ExecutionContext,
    ip: str,
    port: int,
    user: str,
    passwd: str,
    *,
    allow_unknown_host: bool,
    known_hosts: str,
    timeout: float = 15.0,
) -> Any:
    factory = _factory(ctx)
    try:
        return factory(
            ip,
            port,
            user,
            passwd,
            allow_unknown_host=allow_unknown_host,
            known_hosts=known_hosts,
            timeout=timeout,
        )
    except TypeError:
        # 测试注入的 4 参 factory（lambda ip,port,user,pwd）
        return factory(ip, port, user, passwd)


# noinspection PyPep8Naming
@keyword("linux_ssh_connect", name="连接SSH", category="Public",
         legacy_impl="SshKeyword:connectSSH")
def connect_ssh(
    ctx: ExecutionContext,
    alias="",
    IP="",
    port="22",
    user="",
    passwd="",
    allow_unknown_host="0",
    known_hosts="",
    timeout="",
    **_kw,
) -> None:
    allow = _truthy(allow_unknown_host)
    mgr = _manager(ctx)
    new_client = _open_client(
        ctx,
        IP,
        int(port or "22"),
        user,
        passwd,
        allow_unknown_host=allow,
        known_hosts=str(known_hosts or "").strip(),
        timeout=_to_timeout(timeout, "AP_SSH_CONNECT_TIMEOUT", 15.0),
    )
    old = mgr.pop(alias or "", None)
    if old is not None:
        _close_quiet(old)  # 重开同别名：先关旧连接
    mgr[alias or ""] = new_client


def _client(ctx: ExecutionContext, alias: str):
    c = _manager(ctx).get(alias or "")
    if c is None:
        raise KeywordError(f"SSH 未连接（alias={alias!r}），请先 linux_ssh_connect")
    return c


def _text(raw: Any) -> str:
    return raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)


def _run(client, cmd: str, *, timeout: float = 60.0, ctx: Any = None,
         ignore_exit_code: bool = False) -> str:
    """执行命令，返回 stdout；非零退出码（除非 ignore）抛 KeywordError 并附 stderr。

    等待期间轮询引擎取消检查点；超时 / 取消会关闭通道。
    """
    _stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    chan = getattr(stdout, "channel", None)
    out_parts: list = []
    err_parts: list = []
    if chan is not None and hasattr(chan, "exit_status_ready") and hasattr(chan, "recv_ready"):
        from ...engine.interrupt import flow_checkpoint

        deadline = time.monotonic() + timeout
        while True:
            drained = False
            while chan.recv_ready():
                out_parts.append(chan.recv(65536))
                drained = True
            while chan.recv_stderr_ready():
                err_parts.append(chan.recv_stderr(65536))
                drained = True
            if chan.exit_status_ready() and not drained:
                break
            if ctx is not None and flow_checkpoint(ctx):
                _close_quiet(chan)
                raise KeywordError(f"SSH 命令已取消：{cmd}")
            if time.monotonic() > deadline:
                _close_quiet(chan)
                raise KeywordError(f"SSH 命令执行超时（{timeout:g}s）：{cmd}")
            if not drained:
                time.sleep(0.05)
        code = chan.recv_exit_status()
        out = b"".join(out_parts)
        err = b"".join(err_parts)
    else:
        out = stdout.read()
        err = stderr.read() if stderr is not None else b""
        code = chan.recv_exit_status() if chan is not None else 0
    if code != 0 and not ignore_exit_code:
        raise KeywordError(f"SSH 命令退出码 {code}：{cmd}\nstderr: {_text(err).strip()}")
    return _text(out)


@keyword("linux_ssh_runCmd_WithResult", name="执行命令(取结果)", category="Public",
         out_params=["result"], legacy_impl="SshKeyword:runCmdWithResult")
def run_cmd_with_result(ctx: ExecutionContext, alias="", cmd="", result="",
                        timeout="", ignore_exit_code="0", **_kw) -> dict:
    return {result: _run(_client(ctx, alias), cmd,
                         timeout=_to_timeout(timeout, "AP_SSH_CMD_TIMEOUT", 60.0), ctx=ctx,
                         ignore_exit_code=_truthy(ignore_exit_code))}


@keyword("linux_ssh_runCmd_WithoutResult", name="执行命令(不取结果)", category="Public",
         legacy_impl="SshKeyword:runCmdWithoutResult")
def run_cmd_without_result(ctx: ExecutionContext, alias="", cmd="",
                           timeout="", ignore_exit_code="0", **_kw) -> None:
    _run(_client(ctx, alias), cmd,
         timeout=_to_timeout(timeout, "AP_SSH_CMD_TIMEOUT", 60.0), ctx=ctx,
         ignore_exit_code=_truthy(ignore_exit_code))


@keyword("linux_ssh_close", name="关闭SSH", category="Public",
         legacy_impl="SshKeyword:closeSSH")
def close_ssh(ctx: ExecutionContext, alias="", **_kw) -> None:
    c: Any = _manager(ctx).pop(alias or "", None)
    if c is not None:
        # noinspection PyBroadException
        try:
            c.close()
        except Exception:
            pass


def _resolve_transfer_path(ctx: ExecutionContext, position: str, filename: str) -> str:
    from ...runtime.paths import assert_contained_path, join_project, to_native

    pos = str(position or "").strip()
    fn = to_native(filename)
    proj = str(ctx.get_var("__project_path__", "") or getattr(ctx, "project_path", None) or os.getcwd())
    if pos in ("", "工程"):
        target = join_project(proj, fn)
        return assert_contained_path(target, raw_path=filename, project_dir=proj)
    if pos == "本地":
        return assert_contained_path(fn, raw_path=filename)
    target = os.path.normpath(os.path.join(to_native(pos), fn))
    return assert_contained_path(target, raw_path=target)


# noinspection PyPep8Naming
@keyword("linux_ssh_sftp_fileUpload", name="SFTP文件上传", category="Public",
         legacy_impl="SshKeyword:fileUpload")
def linux_ssh_sftp_file_upload(ctx: ExecutionContext, alias="", srcPosition="工程",
                               srcFile="", dstFile="", **_kw) -> None:
    local = _resolve_transfer_path(ctx, srcPosition, srcFile)
    sftp = _client(ctx, alias).open_sftp()
    try:
        sftp.put(local, dstFile)
    finally:
        sftp.close()


# noinspection PyPep8Naming
@keyword("linux_ssh_sftp_fileDownload", name="SFTP文件下载", category="Public",
         legacy_impl="SshKeyword:fileDownload")
def linux_ssh_sftp_file_download(ctx: ExecutionContext, alias="", srcFile="",
                                 dstPosition="工程", dstFile="", **_kw) -> None:
    local = _resolve_transfer_path(ctx, dstPosition, dstFile)
    parent = os.path.dirname(local)
    if parent:
        os.makedirs(parent, exist_ok=True)
    sftp = _client(ctx, alias).open_sftp()
    try:
        sftp.get(srcFile, local)
    finally:
        sftp.close()
