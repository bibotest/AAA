# -*- coding: utf-8 -*-
"""
狼楼(tid=47288722) 狼大(UID=150058) 发言监控模块（已集成到 AAA 盘中盯盘，亦可独立运行）

优化点：
  1) 免 Windows 计划任务、零黑框弹窗：由 intraday_minute_monitor.py 主循环每 60 秒非阻塞调用。
  2) 安全读取本地 config.py 的 SERVERCHAN_KEY / 环境变量，绝不硬编码密钥。
  3) 修复原版 find_last_page 末页暴走（159 -> 4023）：优先用 NGA 原生 page=e 直达末页并解析 __PAGE，
     每分钟仅需 1~2 次请求，大幅降低被限流风险。
  4) 修复 PID 字符串比大小隐患：全程按 int 比较 + 最近 200 条 seen_pids 去重，破 10 亿不漏推。
  5) 内存复用访客 Cookie（25 分钟或失效时才刷新），清洗 HTML 实体与 BBCode 提升微信阅读体验。

独立手动测试：
  python nga_wolf_monitor.py --force
"""
from __future__ import annotations

import datetime
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
TID = "47288722"
WOLF_UID = "150058"
BASE = "https://bbs.nga.cn"
STATE_PATH = BASE_DIR / "wolf_monitor_state.json"
LOG_PATH = BASE_DIR / "wolf_monitor.log"
COOKIE_TTL_SEC = 1500

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

_CACHED_COOKIE: str = ""
_CACHED_COOKIE_TS: float = 0.0


def _get_serverchan_key() -> str:
    try:
        import config as cfg  # type: ignore

        key = str(getattr(cfg, "SERVERCHAN_KEY", "") or "").strip()
        if key:
            return key
    except Exception:
        pass
    return str(os.getenv("SERVERCHAN_KEY", "") or "").strip()


def _get_custom_nga_cookie() -> str:
    try:
        import config as cfg  # type: ignore

        return str(getattr(cfg, "NGA_COOKIE", "") or "").strip()
    except Exception:
        return str(os.getenv("NGA_COOKIE", "") or "").strip()


def log(msg: str) -> None:
    line = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] [NGA狼楼] {msg}"
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def _http_get(url: str, cookie: str | None = None, timeout: int = 12) -> tuple[bytes, object]:
    headers = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    if cookie:
        headers["Cookie"] = cookie
        headers["Referer"] = BASE + "/"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as r:
            return r.read(), r.headers
    except urllib.error.HTTPError as e:
        try:
            return e.read(), e.headers
        except Exception:
            return b"", {}


def acquire_guest_cookie(force: bool = False) -> str | None:
    """获取或复用 NGA 访客 Cookie（若本地配置了完整 NGA_COOKIE 则优先使用）。"""
    global _CACHED_COOKIE, _CACHED_COOKIE_TS

    custom = _get_custom_nga_cookie()
    if custom and "ngaPassportCid" in custom:
        return custom

    now = time.time()
    if (not force) and _CACHED_COOKIE and (now - _CACHED_COOKIE_TS < COOKIE_TTL_SEC):
        return _CACHED_COOKIE

    try:
        raw, hdr = _http_get(f"{BASE}/read.php?tid={TID}", timeout=12)
        txt = raw.decode("gb18030", "ignore")
        m = re.search(r"guestJs=(\d+_\w+)", txt)
        sc = hdr.get("Set-Cookie", "") if hasattr(hdr, "get") else ""
        um = re.search(r"ngaPassportUid=([^;]+)", sc or "")
        if not m:
            return _CACHED_COOKIE or None
        uid = um.group(1) if um else "guest06b1bf8415dd7b"
        _CACHED_COOKIE = f"ngaPassportUid={uid}; guestJs={m.group(1)}; lastpath=0; lastvisit={int(now)}"
        _CACHED_COOKIE_TS = now
        return _CACHED_COOKIE
    except Exception:
        return _CACHED_COOKIE or None


def fetch_html(url: str, cookie: str | None, retry: int = 2) -> tuple[str | None, str | None]:
    ck = cookie or acquire_guest_cookie()
    for _ in range(retry):
        try:
            raw, _ = _http_get(url, ck, timeout=12)
        except Exception:
            time.sleep(0.5)
            continue
        txt = raw.decode("gb18030", "ignore")
        if ("访客不能直接访问" in txt) or ("请先登录" in txt) or len(raw) < 3000:
            ck = acquire_guest_cookie(force=True) or ck
            time.sleep(0.5)
            continue
        return txt, ck
    return None, ck


def parse_page_meta(html_text: str) -> tuple[int | None, int | None]:
    """从 NGA 页面 __PAGE 结构中提取 (真实总页数, 当前页码)。"""
    m = re.search(
        r"__PAGE\s*=\s*\{[^}]*?\b1\s*:\s*(\d+)\s*,\s*2\s*:\s*(\d+)\s*,\s*3\s*:\s*(\d+)",
        html_text,
        re.S,
    )
    if not m:
        return None, None
    total_rows = int(m.group(1))
    cur_page = int(m.group(2))
    per_page = max(1, int(m.group(3)))
    total_pages = max(1, (total_rows + per_page - 1) // per_page)
    return total_pages, cur_page


def clean_nga_body(raw_body: str) -> str:
    txt = raw_body.replace("<br/>", "\n").replace("<br />", "\n").replace("<br>", "\n")
    txt = re.sub(r"\[img\].*?\[/img\]", "[图片]", txt, flags=re.S | re.I)

    def _fmt_quote(m: re.Match) -> str:
        inner = re.sub(r"\[/?[^\]]+\]", "", m.group(1)).strip()
        inner = re.sub(r"\s+", " ", inner)
        return f"> 引用：{inner[:120]}\n" if inner else ""

    txt = re.sub(r"\[quote\](.*?)\[/quote\]", _fmt_quote, txt, flags=re.S | re.I)
    txt = re.sub(r"\[s:[^\]]+\]", "", txt, flags=re.I)
    txt = re.sub(r"\[/?(?:b|i|u|del|color|size|align|font|collapse|url|pid|uid|tid)[^\]]*\]", "", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = html.unescape(txt).replace("\xa0", " ")
    lines = [ln.rstrip() for ln in txt.splitlines()]
    cleaned = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def parse_page(html_text: str) -> list[dict]:
    posts: list[dict] = []
    for m in re.finditer(
        r"<span id='postcontent(\d+)' class='postcontent[^']*'>(.*?)</span>",
        html_text,
        re.S,
    ):
        idx, body = m.group(1), m.group(2)
        dm = re.search(r"<span id='postdate" + idx + r"'[^>]*>(.*?)</span>", html_text, re.S)
        date = dm.group(1).strip() if dm else ""
        pm = re.search(
            r"commonui\.postArg\.proc\(\s*"
            + idx
            + r",.*?null,null,(\d+),0,\s*\n?\s*null,'(\d+)',\d+,'([\d,]+)'",
            html_text,
            re.S,
        )
        pid_int, uid, votes = 0, "", ""
        if pm:
            pid_int, uid, votes = int(pm.group(1)), pm.group(2), pm.group(3)
        posts.append(
            {
                "date": date,
                "uid": uid,
                "pid": pid_int,
                "votes": votes,
                "body": clean_nga_body(body),
            }
        )
    return posts


def load_state(path: Path = STATE_PATH) -> dict:
    default = {"last_pid": 0, "last_page": 141, "seen": []}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            last_pid = int(str(raw.get("last_pid", 0) or 0))
            last_page = max(1, int(raw.get("last_page", 141) or 141))
            seen = [int(x) for x in (raw.get("seen") or []) if str(x).isdigit()][-200:]
            return {"last_pid": last_pid, "last_page": last_page, "seen": seen}
        except Exception:
            pass
    return default


def save_state(state: dict, path: Path = STATE_PATH) -> None:
    payload = {
        "last_pid": int(state.get("last_pid", 0)),
        "last_page": max(1, int(state.get("last_page", 1))),
        "seen": [int(x) for x in (state.get("seen") or [])][-200:],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def push_serverchan(title: str, desp: str) -> tuple[bool, str]:
    key = _get_serverchan_key()
    if not key:
        print(f"[NGA狼楼·未配置KEY仅打印] {title}\n{desp}", flush=True)
        return True, "local_print_only"
    url = f"https://sctapi.ftqq.com/{key}.send"
    data = urllib.parse.urlencode({"title": title, "desp": desp}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=15, context=_SSL_CTX) as r:
            res = json.loads(r.read().decode("utf-8", errors="ignore"))
        return res.get("code") == 0, str(res.get("message", ""))
    except Exception as e:
        return False, str(e)


def in_scan_window(now: datetime.datetime | None = None, force: bool = False) -> bool:
    if force:
        return True
    now = now or datetime.datetime.now()
    if now.weekday() >= 5:
        return False
    t = now.hour * 60 + now.minute
    return (540 <= t <= 690) or (780 <= t <= 905)


def poll_wolf_updates(
    state_path: Path = STATE_PATH,
    push_fn=None,
    force: bool = False,
) -> tuple[list[dict], str]:
    """执行一次狼大新发言抓取与推送（供 intraday_minute_monitor.py 或 CLI 调用）。"""
    if not in_scan_window(force=force):
        return [], "OUT_OF_WINDOW"

    state = load_state(state_path)
    last_pid = int(state["last_pid"])
    prev_page = max(1, int(state["last_page"]))
    seen_set = set(int(x) for x in state.get("seen", []))

    ck = acquire_guest_cookie()
    if not ck:
        log("获取访客 Cookie 失败")
        return [], "COOKIE_FAILED"

    end_html, ck = fetch_html(f"{BASE}/read.php?tid={TID}&authorid={WOLF_UID}&page=e", ck)
    if not end_html:
        log("抓取末页失败，保持原页码不变")
        return [], "FETCH_FAILED"

    total_pages, cur_page = parse_page_meta(end_html)
    real_last_page = total_pages or cur_page or prev_page
    end_posts = parse_page(end_html)
    candidates: list[dict] = list(end_posts)

    if real_last_page > 1 and (real_last_page > prev_page or len(end_posts) <= 3):
        prev_html, ck = fetch_html(
            f"{BASE}/read.php?tid={TID}&authorid={WOLF_UID}&page={real_last_page - 1}",
            ck,
        )
        if prev_html:
            candidates.extend(parse_page(prev_html))

    wolf_posts = [p for p in candidates if p["uid"] == WOLF_UID and p["pid"] > 0]
    if last_pid <= 0 and wolf_posts:
        max_pid = max(p["pid"] for p in wolf_posts)
        state["last_pid"] = max_pid
        state["last_page"] = real_last_page
        state["seen"] = sorted(seen_set | {max_pid})[-200:]
        save_state(state, state_path)
        log(f"首次初始化游标完成 (末页{real_last_page}, last_pid={max_pid})")
        return [], "INIT"

    uniq_map: dict[int, dict] = {}
    for p in wolf_posts:
        pid = int(p["pid"])
        if pid > last_pid and pid not in seen_set:
            p["url"] = f"{BASE}/read.php?tid={TID}&authorid={WOLF_UID}&page={real_last_page}#pid{pid}"
            uniq_map[pid] = p

    new_posts = [uniq_map[k] for k in sorted(uniq_map.keys())]
    if not new_posts:
        if real_last_page != prev_page:
            state["last_page"] = real_last_page
            save_state(state, state_path)
        return [], f"NO_NEW(page={real_last_page})"

    blocks = []
    for p in new_posts:
        v_tag = f" (赞{p['votes']})" if p["votes"] else ""
        blocks.append(f"**{p['date']}**{v_tag}\n\n{p['body'][:1200]}\n\n[查看原楼]({p['url']})")
    title = f"【狼大新发言】x{len(new_posts)} | {new_posts[-1]['date'][5:16]}"
    desp = "\n\n".join(blocks)

    if push_fn is not None:
        ok = bool(push_fn(title, desp))
        msg = "ok" if ok else "push_fn_failed"
    else:
        ok, msg = push_serverchan(title, desp)

    if ok:
        newest_pid = int(new_posts[-1]["pid"])
        state["last_pid"] = max(last_pid, newest_pid)
        state["last_page"] = real_last_page
        state["seen"] = sorted(seen_set | {int(p["pid"]) for p in new_posts})[-200:]
        save_state(state, state_path)
        log(f"推送成功 {len(new_posts)} 条，末页 {real_last_page}，新 PID {newest_pid}")
        return new_posts, "PUSHED"

    log(f"推送失败: {msg}")
    return [], f"PUSH_FAILED:{msg}"


def main() -> None:
    force = "--force" in sys.argv
    posts, status = poll_wolf_updates(force=force)
    if force:
        print(f"[手动测试完成] status={status}, new_count={len(posts)}", flush=True)


if __name__ == "__main__":
    main()
