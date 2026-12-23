import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import nga_wolf_monitor as nwm


SAMPLE_HTML = """
<script>var __PAGE = {0:'/read.php?tid=47288722&authorid=150058',1:2815,2:141,3:20};</script>
<span id='postdate0'>2026-12-21 14:43</span>
<span id='postcontent0' class='postcontent ubbcode'>[quote][pid=1,2,3]Reply[/pid] [b]Post by [uid=9]ST英伟达[/uid] (2026-12-21 14:39):[/b]<br/>今天170会不会就是狼大说的第三次圣诞树？[/quote]你家圣诞树只有个墩？</span>
<script>commonui.postArg.proc(0,null,null,891528096,0,null,'150058',1,'0,91,0');</script>
<span id='postdate1'>2026-12-21 14:44</span>
<span id='postcontent1' class='postcontent ubbcode'>今天也不至于差啊 挣个2-3%还是正常的啊</span>
<script>commonui.postArg.proc(1,null,null,1000000001,0,null,'150058',1,'0,39,0');</script>
"""


class TestNgaWolfMonitor(unittest.TestCase):
    def test_parse_page_meta_exact(self):
        total, cur = nwm.parse_page_meta(SAMPLE_HTML)
        self.assertEqual(total, 141)
        self.assertEqual(cur, 141)

    def test_parse_upvotes_and_quote_formatting(self):
        posts = nwm.parse_page(SAMPLE_HTML)
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["upvotes"], 91)
        self.assertEqual(posts[0]["quote_author"], "ST英伟达")
        self.assertEqual(posts[0]["reply"], "你家圣诞树只有个墩？")
        for p in posts:
            p["url"] = f"https://bbs.nga.cn/read.php?tid=47288722&page=141#pid{p['pid']}"
        title, desp = nwm.format_wechat_message(posts)
        self.assertIn("狼大新发言x2(14:44)｜今天也不至于差啊", title)
        self.assertIn("### 12-21 14:43 · 91赞", desp)
        self.assertIn("> 问（@ST英伟达）：今天170会不会就是狼大说的第三次圣诞树？", desp)
        self.assertIn("**狼大**：你家圣诞树只有个墩？", desp)
        self.assertNotIn("0,91,0", desp)

    def test_int_pid_comparison_over_1b_and_no_page_drift(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(nwm, "LOG_PATH", Path(td) / "wolf.log"):
            sp = Path(td) / "state.json"
            nwm.save_state({"last_pid": 891528096, "last_page": 141, "seen": []}, sp)
            pushed = []

            def fake_push(title, desp):
                pushed.append((title, desp))
                return True

            with mock.patch.object(nwm, "acquire_guest_cookie", return_value="ngaPassportUid=g; guestJs=1_a"), \
                 mock.patch.object(nwm, "fetch_html", return_value=(SAMPLE_HTML, "ngaPassportUid=g; guestJs=1_a")):
                new_posts, status = nwm.poll_wolf_updates(state_path=sp, push_fn=fake_push, force=True)

            self.assertEqual(status, "PUSHED")
            self.assertEqual(len(new_posts), 1)
            self.assertEqual(new_posts[0]["pid"], 1000000001)
            self.assertTrue(pushed[0][0].startswith("狼大 14:44｜"))
            st = nwm.load_state(sp)
            self.assertEqual(st["last_pid"], 1000000001)
            self.assertEqual(st["last_page"], 141)

    def test_scan_window(self):
        self.assertTrue(nwm.in_scan_window(datetime.datetime(2026, 12, 21, 9, 15)))
        self.assertTrue(nwm.in_scan_window(datetime.datetime(2026, 12, 21, 14, 59)))
        self.assertFalse(nwm.in_scan_window(datetime.datetime(2026, 12, 21, 12, 0)))
        self.assertFalse(nwm.in_scan_window(datetime.datetime(2026, 12, 21, 20, 0)))


if __name__ == "__main__":
    unittest.main()
