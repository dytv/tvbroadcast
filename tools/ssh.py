"""远程执行工具（paramiko）：ssh 命令执行 / sftp 上传下载。

用法：
  python tools/ssh.py "v4l2-ctl --list-devices"
  python tools/ssh.py --put config.json switcher/config.json
  python tools/ssh.py --get /path/remote local
连接参数读 tools/remote.json
"""

from __future__ import annotations

import json
import os
import stat
import sys

import paramiko

HERE = os.path.dirname(os.path.abspath(__file__))


def conf():
    with open(os.path.join(HERE, "remote.json"), encoding="utf-8") as fh:
        return json.load(fh)


def connect(c=None):
    c = c or conf()
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(c["host"], port=int(c.get("port", 22)), username=c["user"],
                password=c["password"], timeout=12, banner_timeout=20, auth_timeout=20)
    return cli


def run(cli, cmd, timeout=150, quiet=False):
    stdin, stdout, stderr = cli.exec_command(cmd, timeout=timeout, get_pty=False)
    out = stdout.read().decode("utf-8", "ignore")
    err = stderr.read().decode("utf-8", "ignore")
    code = stdout.channel.recv_exit_status()
    if not quiet:
        if out.strip():
            print(out.rstrip())
        if err.strip():
            print("[stderr] " + err.rstrip())
    return code, out, err


def put(cli, local, remote):
    sftp = cli.open_sftp()
    dirs = os.path.dirname(remote)
    if dirs:
        parts = [p for p in dirs.split("/") if p]
        cur = "/" if remote.startswith("/") else ""
        for p in parts:
            cur = (cur.rstrip("/") + "/" + p) if cur else p
            try:
                sftp.stat(cur)
            except IOError:
                sftp.mkdir(cur, mode=0o755)
    sftp.put(local, remote)
    sftp.close()
    return remote


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 1
    cli = connect()
    try:
        if args[0] == "--put":
            put(cli, args[1], args[2])
            print(f"上传完成 {args[1]} -> {args[2]}")
        elif args[0] == "--get":
            sftp = cli.open_sftp()
            sftp.get(args[1], args[2])
            sftp.close()
            print(f"下载完成 {args[1]} -> {args[2]}")
        else:
            cmd = " ".join(args)
            code, _, _ = run(cli, cmd)
            return code
    finally:
        cli.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())