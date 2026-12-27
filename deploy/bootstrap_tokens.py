#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memhub bootstrap —— 生成 tokens.json：管理员口令哈希 + 若干智能体席位 token。

用法：
  python3 deploy/bootstrap_tokens.py --agent lead --agent reviewer
  python3 deploy/bootstrap_tokens.py --agent lead --admin-pass '********' --out /opt/memhub/tokens.json

说明：
- 不传 --admin-pass 时交互输入（不回显、不进 shell 历史）。
- 已存在的 tokens.json 会**合并**：保留已有席位与管理员口令，只补新增席位 / 空缺的管理员口令；要重建加 --force。
- 每个席位 token 形如 mh_<43 字符 urlsafe>，只在本次输出里出现一次，请直接写进该席位自己的凭据文件。
- 文件权限设为 0600（POSIX）；Windows 请自行用 ACL 收紧。
"""
import argparse
import getpass
import hashlib
import json
import os
import secrets
import sys

DEFAULT_OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server", "tokens.json")


def pbkdf2(pw, salt_hex):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt_hex), 200000).hex()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", action="append", default=[], help="要开通的席位名（可重复，最多 40 字符）")
    ap.add_argument("--admin-pass", help="管理员口令（用于 /v1/admin/token 发放/轮换）；不传则交互输入")
    ap.add_argument("--out", default=DEFAULT_OUT, help="tokens.json 输出路径（默认 server/tokens.json）")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的 tokens.json")
    a = ap.parse_args()

    cfg = {"tokens": {}, "admin": {}}
    if os.path.exists(a.out) and not a.force:
        with open(a.out, encoding="utf-8") as f:
            cfg = json.load(f)
        cfg.setdefault("tokens", {})
        cfg.setdefault("admin", {})

    created = []
    for name in a.agent:
        name = name.strip()
        if not name or len(name) > 40 or not all(c.isalnum() or c in "._-" for c in name):
            sys.exit("bad agent name: %r（只允许字母/数字/._-，最多 40 字符）" % name)
        if name in cfg["tokens"] and not a.force:
            print("skip existing seat: %s" % name)
            continue
        cfg["tokens"][name] = "mh_" + secrets.token_urlsafe(32)
        created.append((name, cfg["tokens"][name]))

    need_pw = a.force or not cfg["admin"].get("hash")
    if a.admin_pass:
        pw = a.admin_pass
    elif need_pw:
        pw = getpass.getpass("admin password（至少 8 位）: ")
        if getpass.getpass("repeat: ") != pw:
            sys.exit("passwords do not match")
    else:
        pw = ""

    if need_pw:
        if len(pw) < 8:
            sys.exit("admin password too short (>= 8)")
        salt = secrets.token_bytes(16).hex()
        cfg["admin"] = {"salt": salt, "hash": pbkdf2(pw, salt)}

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, a.out)
    try:
        os.chmod(a.out, 0o600)
    except Exception:
        pass

    print("tokens.json ->", a.out)
    if created:
        print("新席位 token（只显示这一次，请立即保存）：")
        for name, tok in created:
            print("  %s\t%s" % (name, tok))
    else:
        print("没有新增席位。")


if __name__ == "__main__":
    main()
