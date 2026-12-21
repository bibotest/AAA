import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import nga_wolf_monitor as nwm


SAMPLE_HTML = """
<script>var __PAGE = {0:'/read.php?tid=47288722&authorid=150058',1:2815,2:141,3:20};</script>
<span id='postdate0'>2026-12-21 14:44</span>
<span id='postcontent0' class='postcontent ubbcode'>[quote]旧楼内容[/quote][b]测试&amp;内容[/b]<br/>[img]./a.jpg[/img]</span>
<script>commonui.postArg.proc(0,null,null,891528096,0,null,'150058',1,'12,0');</script>
<span id='postdate1'>2026-12-21 14:45</span>
<span id='postcontent1' class='postcontent ubbcode'>破十亿新发言</span>
<script>commonui.postArg.proc(1,null,null,1000000001,0,null,'150058',1,'3,0');</script>
"""


class TestNgaWolfMonitor(unittest.TestCase):
    def test_parse_page_meta_exact(self):
        total, cur = nwm.parse_page_meta(SAMPLE_HTML)
        self.assertEqual(total, 141)
        self.assertEqual(cur, 141)

    def test_parse_page_and_clean_body(self):
        posts = nwm.parse_page(SAMPLE_HTML)
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["pid"], 891528096)
        self.assertEqual(posts[1]["pid"], 1000000001)
        self.assertIn("测试&内容", posts[0]["body"])
        self.assertIn("[图片]", posts[0]["body"])
        self.assertIn("> 引用：旧楼内容", posts[0]["body"])

    def test_int_pid_comparison_over_1b_and_no_page_drift(self):
        with tempfile.TemporaryDirectory() as td:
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
            self.assertEqual(len(pushed), 1)
            st = nwm.load_state(sp)
            self.assertEqual(st["last_pid"], 1000000001)
            self.assertEqual(st["last_page"], 141)

    def test_scan_window(self):
        self.assertTrue(nwm.in_scan_window(datetime.datetime(2026, 12, 21, 9, 15)))
        self.assertTrue(nwm.in_scan_window(datetime.datetime(2026, 12, 21, 14, 59)))
        self.assertFalse(nwm.in_scan_window(datetime.datetime(2026, 12, 21, 12, 0)))
        self.assertFalse(nwm.in_scan_window(datetime.datetime(2026, 12, 21, 20, 0)))
        self.assertFalse(nwm.in_scan_window(datetime.datetime(2026, 12, 20, 10, 0)))


if __name__ == "__main__":
    unittest.main()
