#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
merge.py —— 干净地合并上游广告规则，产出 rules.txt / rules-cosmetic.txt / allow.txt。

为什么重写 data/script/update-rules.sh
------------------------------------
1. 源清单里 ".../assets/filter_29.txtt" 末尾多打了一个 t，404 之后 GitHub Pages
   的 HTML 错误页被 curl 原样存盘，再被 sed/awk 拆碎塞进 rules.txt。
   实测旧 rules.txt 里混了 64 行 HTML 标签、346 行 CSS、42 行 base64 图片。
2. 下载零校验：任何 404 / 超时都会把垃圾当规则，没人知道少了什么。
3. AWAvenue 源已改名 AWAvenue-Ads-Rule.txt，旧链接 404。
4. raw.hellogithub.com/hosts 是 GitHub520 的加速 hosts，不是广告规则，
   混进来会把 github 相关域名的解析搞乱。
5. `cat tmp1-dns1.txt | sort -n | uniq -u` 用的是 -u（只留不重复的行），
   等于把所有出现两次以上的规则全删了。

另一个必须防的坑
----------------
上游里存在这两种行：
    baidu.com$$div[class="ec_wise_ad"]        ← AdGuard CSS 选择器规则
    .baidu.com/h.                             ← 带路径的裸域名
如果按"抽取域名"的方式处理，前者的域名是 baidu.com，后者剥掉路径也是 baidu.com，
结果整条链路上 baidu.com 被整域拦截，百度直接打不开。旧脚本就是这么裸跑的。
现在：$$ 规则归入元素隐藏类，带 / 的裸域名原样保留，绝不规范化成整域。

输出
----
    rules.txt            只有 DNS 层能生效的规则（||domain^ / @@ / 正则）
    rules-cosmetic.txt   元素隐藏、CSS 选择器、scriptlet —— 给浏览器 AdGuard 扩展用，
                         AdGuard Home（DNS）用不上，分开免得白占解析时间
    allow.txt            白名单

用法
----
    python3 data/script/merge.py               # 只生成文件
    python3 data/script/merge.py --push        # 生成并推到 master
    python3 data/script/merge.py --offline     # 只用 .cache/
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / ".cache"
BLOCK_SRC = ROOT / "data" / "rules" / "adblock.txt"
ALLOW_SRC = ROOT / "data" / "rules" / "whitelist.txt"
IGNORE_SRC = ROOT / "data" / "rules" / "ignore-whitelist.txt"
OUT_BLOCK = ROOT / "rules.txt"
OUT_COSMETIC = ROOT / "rules-cosmetic.txt"
OUT_ALLOW = ROOT / "allow.txt"

OWNER, REPO, BRANCH = "sccheng460", "me", "master"
API = "https://api.github.com"
BJ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 me-rules-merge/3.0"
TIMEOUT = 90
RETRIES = 3
WORKERS = 8
MIN_BYTES = 2048

SOURCES: list[tuple[str, str]] = [
    ("AdRules Lite",  "https://raw.githubusercontent.com/Cats-Team/AdRules/main/adblock_lite.txt"),
    ("混合规则",       "https://raw.githubusercontent.com/lingeringsound/adblock/master/adblock"),
    ("ADgk",          "https://raw.githubusercontent.com/banbendalao/ADgk/master/ADgk.txt"),
    ("anti-AD",       "https://adguardteam.github.io/HostlistsRegistry/assets/filter_21.txt"),
    ("混合规则(精简)",  "https://raw.githubusercontent.com/lingeringsound/adblock/master/adblock_lite"),
    ("DD-AD",         "https://raw.githubusercontent.com/afwfv/DD-AD/main/rule/DD-AD.txt"),
    ("大萌主",         "https://raw.githubusercontent.com/damengzhu/banad/main/jiekouAD.txt"),
    ("AdRules DNS",   "https://adguardteam.github.io/HostlistsRegistry/assets/filter_29.txt"),
    ("秋风 AWAvenue",  "https://raw.githubusercontent.com/TG-Twilight/AWAvenue-Adblock-Rule/main/AWAvenue-Ads-Rule.txt"),
    ("5-whys Medium", "https://raw.githubusercontent.com/5-whys/adh-rules/main/rules/output_medium.txt"),
    ("GOODBYEADS",    "https://raw.githubusercontent.com/8680/GOODBYEADS/master/data/rules/adblock.txt"),
    # 补缺口：没有这个源的话 doubleclick.net / googlesyndication.com 这些
    # 最经典的广告域根本不在名单里。AdGuard 官方 DNS 列表，误杀率低。
    ("AdGuard DNS",   "https://adguardteam.github.io/AdGuardSDNSFilter/Filters/filter.txt"),
]

DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
HOSTS_RE = re.compile(r"^(?:0\.0\.0\.0|127\.0\.0\.1|::1|::)\s+(\S+)$")
COSMETIC_TAGS = ("##", "@#", "#@#", "#?#", "#$#", "#%#", "#@?#", "#@$#")
REAL_HTML_RE = re.compile(r"^\s*<|<\s*(?:!doctype|html|head|body|meta|link|script|div|span|p|img|style|title|a\s+href)", re.I)


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------
def norm_domain(raw: str) -> str | None:
    s = raw.strip().lower().strip(".")
    s = s.removeprefix("@@").removeprefix("@")
    s = re.sub(r"^\|\|?", "", s)
    s = s.removeprefix("*.").lstrip(".")
    s = s.split("^")[0].split("$")[0].split("/")[0].split(":")[0]
    if not s or len(s) > 253:
        return None
    if not s.isascii():
        for ch in s:
            if ord(ch) > 127 and not (
                "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"
                or "\u3040" <= ch <= "\u30ff" or "\uac00" <= ch <= "\ud7af" or ch in "·－"
            ):
                return None
        try:
            s = s.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return None
    if not DOMAIN_RE.match(s) or s.split(".")[-1].isdigit():
        return None
    return s


def is_junk(s: str) -> bool:
    """下载 404 页面被拆碎后的残渣：HTML 标签、CSS 声明、base64、超长行。"""
    if len(s) > 2000:
        return True
    if "base64," in s:
        return True
    if REAL_HTML_RE.search(s) and not any(t in s for t in COSMETIC_TAGS):
        return True
    if ("{" in s or "}" in s) and not any(t in s for t in COSMETIC_TAGS):
        return True
    if re.match(r"^(?:\.[\w-]+\s*\{|[\w-]+\s*:\s*[\w#%.\-]+\s*;)", s):
        return True
    return False


def classify(line: str) -> tuple[str, str] | None:
    """返回 (类别, 内容)。类别：block / allow / cosmetic / comment / junk。"""
    s = line.strip()
    if not s:
        return None
    # ||域名^$replace=/.../ 是 AdGuard 的内容替换规则，里面带 {} 但不是垃圾
    if s.startswith("||") and "$" in s:
        return ("block", s)
    if is_junk(s):
        return ("junk", s)

    if s.startswith(("!", "[", "#")):
        return ("comment", s)

    # AdGuard 的 CSS 选择器规则：domain$$selector —— 归元素隐藏，不是域名拦截
    if "$$" in s:
        return ("cosmetic", s)

    if any(t in s for t in COSMETIC_TAGS):
        return ("cosmetic", s)

    if s.startswith("@@"):
        body = s[2:]
        if "/" not in body.split("$")[0]:
            d = norm_domain(body)
            if d:
                return ("allow", f"@@||{d}^")
        return ("allow", s)

    m = HOSTS_RE.match(s)
    if m:
        d = norm_domain(m.group(1))
        return ("block", f"||{d}^") if d else ("junk", s)

    if s.startswith("||"):
        # 通配符规则 ||access*.tpns.tencent.com^ 是合法的，别按域名正则判死
        if "*" in s or "?" in s:
            return ("block", s) if re.search(r"[a-z0-9]", s) else ("junk", s)
        return ("block", s) if norm_domain(s) else ("junk", s)

    if s.startswith("|") or (s.startswith("/") and s.rstrip("$;,").endswith("/")):
        return ("block", s)

    # 裸域名：带路径/修饰符的原样保留，绝不剥成整域
    head = s.split("$")[0]
    if "/" in head or "$" in s:
        d = norm_domain(head.split("/")[0])
        return ("block", s) if d else ("junk", s)
    d = norm_domain(s)
    if d:
        return ("block", f"||{d}^")
    return ("junk", s)


# --------------------------------------------------------------------------
def cache_file(url: str) -> Path:
    return CACHE / (hashlib.sha1(url.encode()).hexdigest()[:16] + ".txt")


def fetch(url: str, offline: bool) -> tuple[str, str]:
    cp = cache_file(url)
    if offline:
        return (cp.read_text("utf-8", "replace"), "cache") if cp.exists() else ("", "fail")
    if cp.exists() and time.time() - cp.stat().st_mtime < 6 * 3600:
        return cp.read_text("utf-8", "replace"), "cache"

    err = None
    for attempt in range(RETRIES):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                data = resp.read()
            if "text/html" in ctype:
                raise ValueError(f"Content-Type={ctype}，是网页不是规则")
            if len(data) < MIN_BYTES:
                raise ValueError(f"只返回 {len(data)} 字节，疑似错误页")
            text = data.decode("utf-8", "replace")
            if "<!doctype html" in text[:400].lower() or "<html" in text[:400].lower():
                raise ValueError("内容是 HTML 页面")
            CACHE.mkdir(parents=True, exist_ok=True)
            cp.write_text(text, "utf-8")
            return text, "net"
        except Exception as exc:  # noqa: BLE001
            err = exc
            time.sleep(1.5 * (attempt + 1))
    log(f"  ! {url} 拉取失败：{err}")
    if cp.exists():
        log("    改用旧缓存")
        return cp.read_text("utf-8", "replace"), "stale"
    return "", "fail"


def merge(offline: bool) -> dict:
    jobs = list(SOURCES)
    texts: dict[str, str] = {}
    with ThreadPoolExecutor(WORKERS) as pool:
        for (name, _), (text, status) in zip(jobs, pool.map(lambda it: fetch(it[1], offline), jobs)):
            texts[name] = text
            texts[name + "#status"] = status

    texts["本仓库 adblock.txt"] = BLOCK_SRC.read_text("utf-8", "replace") if BLOCK_SRC.exists() else ""
    texts["本仓库 adblock.txt#status"] = "local"
    texts["本仓库 whitelist.txt"] = ALLOW_SRC.read_text("utf-8", "replace") if ALLOW_SRC.exists() else ""
    texts["本仓库 whitelist.txt#status"] = "local"

    block: set[str] = set()          # 上游来源
    local_block: set[str] = set()    # 本仓库 adblock.txt 手写
    allow: set[str] = set()
    cosmetic: set[str] = set()
    stats: dict[str, dict] = {}
    junk_total = 0

    for name in [n for n in texts if not n.endswith("#status")]:
        text, status = texts[name], texts[name + "#status"]
        b0, a0, c0 = len(block), len(allow), len(cosmetic)
        junk = 0
        for line in text.splitlines():
            r = classify(line)
            if not r:
                continue
            kind, val = r
            if kind == "block":
                (local_block if name.startswith("本仓库 adblock") else block).add(val)
            elif kind == "allow":
                allow.add(val)
            elif kind == "cosmetic":
                cosmetic.add(val)
            elif kind == "junk":
                junk += 1
        junk_total += junk
        stats[name] = {
            "status": status, "lines": text.count("\n") + 1 if text else 0,
            "block": len(block) - b0, "allow": len(allow) - a0,
            "cosmetic": len(cosmetic) - c0, "junk": junk,
        }
        log(f"  {name:<18} +{len(block) - b0:>7} 域名  +{len(allow) - a0:>5} 白名单"
            f"  +{len(cosmetic) - c0:>5} 元素  junk {junk:>5}  [{status}]")

    # 反白名单：data/rules/ignore-whitelist.txt 里的域名，永不因白名单而放行
    ignore: set[str] = set()
    if IGNORE_SRC.exists():
        for line in IGNORE_SRC.read_text("utf-8", "replace").splitlines():
            s_ = line.strip()
            if not s_ or s_.startswith(("#", "!")):
                continue
            d = norm_domain(s_)
            if d:
                ignore.add(d)

    def in_ignore(d: str) -> bool:
        if not d:
            return False
        parts = d.split(".")
        return any(".".join(parts[i:]) in ignore for i in range(len(parts) - 1))

    # 白名单：上游 + 本仓库的纯域名条目（带路径/$ 的是精确放行，DNS 层表达不了，不参与）
    whitelist: set[str] = set()
    for rule in allow:
        body = rule[2:] if rule.startswith("@@") else rule
        if "$" in body or "/" in body:
            continue
        d = norm_domain(body)
        if d and not in_ignore(d):
            whitelist.add(d)

    # 本仓库手写规则只受本仓库 whitelist.txt 约束，不被上游白名单吞掉。
    # 上游白名单里塞了 @@||sinaimg.cn^ 这种，会把用户手写的 ||wx1.sinaimg.cn^ 一起删掉。
    local_wl: set[str] = set()
    for rule in allow:
        if not rule.startswith("@@||"):
            continue
        d = norm_domain(rule)
        if d and "$" not in rule and "/" not in rule:
            local_wl.add(d)
    # allow 里无法区分来源，所以本仓库白名单单独再读一次
    local_wl = set()
    if ALLOW_SRC.exists():
        for line in ALLOW_SRC.read_text("utf-8", "replace").splitlines():
            s_ = line.strip()
            if not s_ or s_.startswith(("!", "#", "[")):
                continue
            body = s_[2:] if s_.startswith("@@") else s_
            d = norm_domain(body.split("$")[0].split("/")[0])
            if d:
                local_wl.add(d)

    def covered_by(d: str, wl: set[str]) -> bool:
        parts = d.split(".")
        return any(".".join(parts[i:]) in wl for i in range(len(parts) - 1))

    kept, removed = set(), 0
    for rule in block:
        d = norm_domain(rule)
        if d and covered_by(d, whitelist) and not rule.startswith("/") and not in_ignore(d):
            removed += 1
            continue
        kept.add(rule)

    kept_local, removed_local = set(), 0
    for rule in local_block:
        d = norm_domain(rule)
        if d and covered_by(d, local_wl) and not rule.startswith("/") and not in_ignore(d):
            removed_local += 1
            continue
        kept_local.add(rule)

    block = kept | kept_local
    removed += removed_local

    # allow.txt 里对应的整域放行也要去掉，否则 AdGuard Home 的允许列表会把它们放回来
    allow = {
        r for r in allow
        if not (r.startswith("@@||") and in_ignore(norm_domain(r)))
    }

    return {
        "block": block, "allow": allow, "cosmetic": cosmetic,
        "stats": stats, "junk": junk_total, "removed": removed,
        "whitelist_size": len(whitelist), "ignore_size": len(ignore),
        "local_rules": len(kept_local),
    }


# --------------------------------------------------------------------------
def write_outputs(res: dict) -> dict:
    now = datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S")
    block_rules = sorted(res["block"])
    allow_rules = sorted(res["allow"])
    cosmetic_rules = sorted(res["cosmetic"])
    ver = hashlib.sha1(("".join(block_rules) + now).encode()).hexdigest()[:12]
    ups = "、".join(n for n in res["stats"] if not n.startswith("本仓库"))

    OUT_BLOCK.write_text("\n".join([
        "[Adblock Plus 2.0]",
        "! Title: 自用规则",
        "! Homepage: https://github.com/sccheng460/me/",
        "! Expires: 12 Hours",
        "! Description: 上游广告/隐私域名合并 + 本仓库手写规则，DNS 层规则",
        f"! 上游: {ups}",
        f"! Version: {now}（北京时间）",
        f"! Total count: {len(block_rules)}",
        f"! Build: {ver}",
        "! 元素隐藏 / CSS 选择器规则在 rules-cosmetic.txt",
    ] + block_rules) + "\n", "utf-8")

    OUT_COSMETIC.write_text("\n".join([
        "[Adblock Plus 2.0]",
        "! Title: 自用规则 - 元素隐藏",
        "! Homepage: https://github.com/sccheng460/me/",
        "! Expires: 12 Hours",
        "! Description: 元素隐藏 / CSS 选择器 / scriptlet，只有浏览器 AdGuard 扩展吃，AdGuard Home 用不上",
        f"! Version: {now}（北京时间）",
        f"! Total count: {len(cosmetic_rules)}",
        f"! Build: {ver}",
    ] + cosmetic_rules) + "\n", "utf-8")

    OUT_ALLOW.write_text("\n".join([
        "[Adblock Plus 2.0]",
        "! Title: 自用规则白名单",
        "! Homepage: https://github.com/sccheng460/me/",
        "! Expires: 12 Hours",
        "! Description: 上游白名单 + 本仓库手写白名单",
        f"! Version: {now}（北京时间）",
        f"! Total count: {len(allow_rules)}",
        f"! Build: {ver}",
    ] + allow_rules) + "\n", "utf-8")

    return {
        "version": ver, "block": len(block_rules), "cosmetic": len(cosmetic_rules),
        "allow": len(allow_rules),
        "block_bytes": OUT_BLOCK.stat().st_size,
        "cosmetic_bytes": OUT_COSMETIC.stat().st_size,
        "allow_bytes": OUT_ALLOW.stat().st_size,
    }


# --------------------------------------------------------------------------
def token() -> str:
    t = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not t:
        for p in (ROOT / ".token", Path("/root/workspace/me-rules/.token")):
            if p.exists():
                t = p.read_text("utf-8").strip()
                break
    if not t:
        sys.exit("没有 token：export GH_TOKEN=... 或写到 .token")
    return t


def api(method: str, path: str, tok: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Authorization", f"token {tok}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "me-rules-merge/3.0")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} {method} {path}\n{e.read().decode('utf-8', 'replace')[:400]}") from e


def push(message: str) -> str:
    tok = token()
    head = api("GET", f"/repos/{OWNER}/{REPO}/git/ref/heads/{BRANCH}", tok)["object"]["sha"]
    tree_sha = api("GET", f"/repos/{OWNER}/{REPO}/git/commits/{head}", tok)["tree"]["sha"]
    entries = []
    for p in (OUT_BLOCK, OUT_COSMETIC, OUT_ALLOW):
        blob = api("POST", f"/repos/{OWNER}/{REPO}/git/blobs", tok, {
            "content": base64.b64encode(p.read_bytes()).decode(), "encoding": "base64",
        })
        entries.append({"path": p.name, "mode": "100644", "type": "blob", "sha": blob["sha"]})
    new_tree = api("POST", f"/repos/{OWNER}/{REPO}/git/trees", tok, {"base_tree": tree_sha, "tree": entries})
    nc = api("POST", f"/repos/{OWNER}/{REPO}/git/commits", tok, {
        "message": message, "tree": new_tree["sha"], "parents": [head],
    })
    api("PATCH", f"/repos/{OWNER}/{REPO}/git/refs/heads/{BRANCH}", tok, {"sha": nc["sha"]})
    return nc["sha"]


def main() -> int:
    ap = argparse.ArgumentParser(description="合并上游广告规则，生成 rules.txt / rules-cosmetic.txt / allow.txt")
    ap.add_argument("--offline", action="store_true", help="只用缓存")
    ap.add_argument("--push", action="store_true", help="生成后推送到 master")
    args = ap.parse_args()

    log(f"开始合并（{len(SOURCES)} 个上游源 + 本仓库手写规则）")
    res = merge(args.offline)
    out = write_outputs(res)
    log("")
    log(f"rules.txt           {out['block']:>7} 条  {out['block_bytes'] / 1048576:.2f} MB  （DNS 层）")
    log(f"rules-cosmetic.txt  {out['cosmetic']:>7} 条  {out['cosmetic_bytes'] / 1048576:.2f} MB  （浏览器扩展）")
    log(f"allow.txt           {out['allow']:>7} 条  {out['allow_bytes'] / 1024:.0f} KB")
    log(f"丢弃垃圾 {res['junk']} 行 · 白名单剔除 {res['removed']} 条（白名单域名 {res['whitelist_size']} 个）")

    if args.push:
        msg = f"chore: 重建规则 {datetime.now(BJ).strftime('%Y-%m-%d %H:%M')}（北京时间）"
        sha = push(msg)
        log(f"\n已推送 {sha[:8]}：{msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
