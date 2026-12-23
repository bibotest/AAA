# -*- coding: utf-8 -*-
"""
狼楼(tid=47288722) 狼大(UID=150058) 发言监控模块（已集成到 AAA 盘中盯盘，亦可独立运行）

用法：
  python nga_wolf_monitor.py --force   # 立即检查一次新发言并推送（更新游标）
  python nga_wolf_monitor.py --test 5  # 拉取最新 5 条发言测试推送到微信（不改游标）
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

from aaa_core.paths import runtime_path
from aaa_core.push_layout import mobile_markdown

BASE_DIR = Path(__file__).resolve().parent
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
TID = "47288722"
WOLF_UID = "150058"
BASE = "https://bbs.nga.cn"
STATE_PATH = runtime_path(BASE_DIR, "state", "wolf_monitor_state.json")
LOG_PATH = runtime_path(BASE_DIR, "logs", "wolf_monitor.log")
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
        Path(LOG_PATH).parent.mkdir(parents=True, exist_ok=True)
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


def parse_upvotes(votes_raw: str) -> int:
    """NGA postArg.proc 里的 votes 形如 '0,65,0'，中间位才是赞数。"""
    parts = [x.strip() for x in str(votes_raw or "").split(",") if x.strip().isdigit()]
    if len(parts) >= 2:
        return int(parts[1])
    if len(parts) == 1:
        return int(parts[0])
    return 0


def _strip_bbcode(txt: str) -> str:
    txt = txt.replace("<br/>", "\n").replace("<br />", "\n").replace("<br>", "\n")
    txt = re.sub(r"\[img\].*?\[/img\]", "[图片]", txt, flags=re.S | re.I)
    txt = re.sub(r"\[s:[^\]]+\]", "", txt, flags=re.I)
    txt = re.sub(
        r"\[/?(?:b|i|u|del|color|size|align|font|collapse|url|pid|uid|tid|quote)[^\]]*\]",
        "",
        txt,
        flags=re.I,
    )
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = html.unescape(txt).replace("\xa0", " ").replace("`", "")
    lines = [ln.rstrip() for ln in txt.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def split_quote_and_reply(raw_body: str) -> tuple[str, str, str]:
    """
    拆分引用与狼大本人回复，返回 (被引用网友, 引用精简内容, 狼大回复正文)。
    """
    quote_author, quote_text = "", ""
    qm = re.search(r"\[quote\](.*?)\[/quote\]", raw_body, flags=re.S | re.I)
    if qm:
        q_clean = _strip_bbcode(qm.group(1))
        q_flat = re.sub(r"\s+", " ", q_clean).strip()
        hm = re.match(
            r"^(?:Reply\s+)?Post\s+by\s+(.+?)\s*\(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\)\s*[:：]\s*(.*)$",
            q_flat,
            flags=re.I,
        )
        if hm:
            quote_author = hm.group(1).strip()
            quote_text = hm.group(2).strip()
        else:
            quote_text = q_flat
        rest = re.sub(r"\[quote\].*?\[/quote\]", "", raw_body, count=1, flags=re.S | re.I)
    else:
        rest = raw_body

    reply_text = _strip_bbcode(rest)
    return quote_author, quote_text, reply_text


def clean_nga_body(raw_body: str) -> str:
    """兼容旧调用：返回清洗后的纯文本。"""
    qa, qt, rp = split_quote_and_reply(raw_body)
    if qt:
        who = f"@{qa}" if qa else "楼友"
        return f"> 问 {who}：{qt[:120]}\n\n{rp}".strip()
    return rp


def parse_page(html_text: str) -> list[dict]:
    posts: list[dict] = []
    for m in re.finditer(
        r"<span id='postcontent(\d+)' class='postcontent[^']*'>(.*?)</span>",
        html_text,
        re.S,
    ):
        idx, raw_body = m.group(1), m.group(2)
        dm = re.search(r"<span id='postdate" + idx + r"'[^>]*>(.*?)</span>", html_text, re.S)
        date = dm.group(1).strip() if dm else ""
        pm = re.search(
            r"commonui\.postArg\.proc\(\s*"
            + idx
            + r",.*?null,null,(\d+),0,\s*\n?\s*null,'(\d+)',\d+,'([\d,]+)'",
            html_text,
            re.S,
        )
        pid_int, uid, votes_raw = 0, "", ""
        if pm:
            pid_int, uid, votes_raw = int(pm.group(1)), pm.group(2), pm.group(3)
        qa, qt, rp = split_quote_and_reply(raw_body)
        posts.append(
            {
                "date": date,
                "uid": uid,
                "pid": pid_int,
                "votes": votes_raw,
                "upvotes": parse_upvotes(votes_raw),
                "quote_author": qa,
                "quote_text": qt,
                "reply": rp,
                "body": clean_nga_body(raw_body),
            }
        )
    return posts


def format_wechat_message(posts: list[dict], is_test: bool = False) -> tuple[str, str]:
    """
    生成一眼看清的微信推送标题与正文：
    - 通知栏标题直接带时间 + 狼大最新一条回复摘要（不点开也能分辨盘面观点还是闲聊）
    - 正文按条分块：时间 + 赞数 / 网友提问（引用）/ 狼大回复 / 原楼直达链接
    """
    latest = posts[-1]
    latest_hm = latest["date"][11:16] if len(latest["date"]) >= 16 else latest["date"]
    preview = re.sub(r"\s+", " ", latest.get("reply") or latest.get("body") or "").strip()
    preview_short = (preview[:22] + "…") if len(preview) > 22 else preview

    if is_test:
        title = f"狼大最新{len(posts)}条({latest_hm})｜{preview_short}"
    elif len(posts) == 1:
        title = f"狼大 {latest_hm}｜{preview_short}"
    else:
        title = f"狼大新发言x{len(posts)}({latest_hm})｜{preview_short}"

    blocks: list[str] = []
    for p in posts:
        dt_short = p["date"][5:16] if len(p["date"]) >= 16 else p["date"]
        up = int(p.get("upvotes") or 0)
        up_tag = f" · {up}赞" if up > 0 else ""
        header = f"### {dt_short}{up_tag}"

        lines = [header]
        qt = (p.get("quote_text") or "").strip()
        qa = (p.get("quote_author") or "").strip()
        rp = (p.get("reply") or p.get("body") or "").strip()

        if qt:
            who = f"@{qa}" if qa else "楼友"
            q_show = (qt[:100] + "…") if len(qt) > 100 else qt
            lines.append(f"> 问（{who}）：{q_show}")
            lines.append("")
            lines.append(f"**狼大**：{rp[:1000]}")
        else:
            lines.append(rp[:1000])

        if p.get("url"):
            lines.append(f"[直达原楼]({p['url']})")
        blocks.append("\n".join(lines))

    return title, "\n\n".join(blocks)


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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def push_serverchan(title: str, desp: str) -> tuple[bool, str]:
    desp = mobile_markdown(desp)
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


def push_latest_n_test(n: int = 5, push_fn=None) -> tuple[list[dict], str]:
    """抓取狼大最新 N 条发言并测试推送到微信（不修改本地游标文件）。"""
    n = max(1, min(10, int(n)))
    ck = acquire_guest_cookie(force=True)
    if not ck:
        return [], "COOKIE_FAILED"
    end_html, ck = fetch_html(f"{BASE}/read.php?tid={TID}&authorid={WOLF_UID}&page=e", ck)
    if not end_html:
        return [], "FETCH_FAILED"
    total_pages, cur_page = parse_page_meta(end_html)
    pg = total_pages or cur_page or 141
    posts = [p for p in parse_page(end_html) if p["uid"] == WOLF_UID and p["pid"] > 0]
    if len(posts) < n and pg > 1:
        prev_html, ck = fetch_html(f"{BASE}/read.php?tid={TID}&authorid={WOLF_UID}&page={pg - 1}", ck)
        if prev_html:
            posts = [p for p in parse_page(prev_html) if p["uid"] == WOLF_UID and p["pid"] > 0] + posts
    uniq = {p["pid"]: p for p in posts}
    picked = [uniq[k] for k in sorted(uniq.keys())[-n:]]
    if not picked:
        return [], "EMPTY"
    for p in picked:
        p["url"] = f"{BASE}/read.php?tid={TID}&authorid={WOLF_UID}&page={pg}#pid{p['pid']}"
    title, desp = format_wechat_message(picked, is_test=True)
    if push_fn is not None:
        ok = bool(push_fn(title, desp))
        msg = "ok" if ok else "push_fn_failed"
    else:
        ok, msg = push_serverchan(title, desp)
    return (picked, f"OK(page={pg})") if ok else ([], f"PUSH_FAILED:{msg}")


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

    title, desp = format_wechat_message(new_posts, is_test=False)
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
    if "--test" in sys.argv:
        idx = sys.argv.index("--test")
        n = int(sys.argv[idx + 1]) if idx + 1 < len(sys.argv) and sys.argv[idx + 1].isdigit() else 5
        posts, status = push_latest_n_test(n)
        print(f"[测试推送完成] status={status}, count={len(posts)}", flush=True)
        return
    force = "--force" in sys.argv
    posts, status = poll_wolf_updates(force=force)
    if force:
        print(f"[手动检查完成] status={status}, new_count={len(posts)}", flush=True)


if __name__ == "__main__":
    main()
