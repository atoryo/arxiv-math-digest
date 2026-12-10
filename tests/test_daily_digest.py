"""配信単位の書き込み順序と停止後の再実行を実通信なしで検証する。"""

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daily_digest import build, messages, units
from deliver_digest import deliver, path, plan
from digest_history import read
from discord_sender import send_message, WebhookRejected

SELECTION = "6339b06dd0aea7e4c29fe0a3678bed8852eaf5025c888f91d5c6ad831cdee00c"
DAY = "2026-12-08"


def sample(n):
    papers = [dict(base=str(i), key=f"{i}v1", position=i + 1, messages=[f"論文{i}"],
                   reason="ready", review_request="r", summary_request="s") for i in range(n)]
    return dict(day=DAY, selection_id=SELECTION, header="数学", papers=papers, carryover=[])


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def run_delivery(self, digest, send):
        return deliver(lambda fn: fn(self.root), lambda _: digest, send, Mock())

    def test_preview_zero_one_ten_read_only(self):
        with patch("requests.post", side_effect=AssertionError):
            for n in (0, 1, 10):
                report = plan(self.root, sample(n))
                self.assertEqual([r["key"] for r in report["papers"]], [f"{i}v1" for i in range(n)])
                self.assertEqual([r["parts"][0]["status"] for r in report["papers"]], ["unsent"] * n)
        self.assertFalse(list(self.root.iterdir()))
        send = Mock()
        self.assertTrue(self.run_delivery(sample(0), send))
        send.assert_not_called()

    def test_long_text(self):
        target = dict(key="1234.12345v1", position=1, source={"title": "原題"})
        sentence = "曲線" * 100 + "$x^2$。"
        parts = messages("", target, {"summary": sentence * 20, "unknowns": []},
                         {"rationale": "😀" * 1200 + "。"})
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(units(p) <= 2000 for p in parts))
        self.assertEqual(sum(p.count(sentence) for p in parts), 20)
        self.assertIn("省略", parts[-1])

    def test_partial_resume_and_newly_completed(self):
        digest = sample(5)
        for row in digest["papers"][3:]:
            row.update(messages=[], reason="pending")
        digest["papers"][0]["messages"].append("続き")
        self.assertFalse(self.run_delivery(digest, Mock(side_effect=[None, WebhookRejected()])))
        send = Mock()
        self.assertTrue(self.run_delivery(digest, send))
        self.assertEqual([c.args[0] for c in send.call_args_list], ["続き", "論文1", "論文2"])
        send.reset_mock()
        self.assertTrue(self.run_delivery(sample(5), send))
        self.assertEqual(send.call_count, 2)
        send.reset_mock()
        self.assertTrue(self.run_delivery(sample(5), send))
        send.assert_not_called()
        later = sample(1)
        later.update(day="2026-12-09")
        later["papers"][0]["key"] = "0v2"
        self.assertEqual(plan(self.root, later)["papers"][0]["reason"], "owned_by_other_day")

    def test_shared_day_limit_across_selections(self):
        self.run_delivery(sample(9), Mock())
        additional = sample(2)
        additional["selection_id"] = "other"
        for i, row in enumerate(additional["papers"], 9):
            row.update(base=str(i), key=f"{i}v1")
        result = plan(self.root, additional)
        self.assertEqual([p["reason"] for p in result["papers"]], ["ready", "daily_limit"])

    def test_unknown_blocks_rest_of_paper_but_allows_next_paper(self):
        digest = sample(2)
        digest["papers"][0]["messages"].append("送信を保留する続き")
        self.assertFalse(self.run_delivery(digest, Mock(side_effect=TimeoutError)))
        send = Mock()
        self.assertFalse(self.run_delivery(digest, send))
        send.assert_called_once_with("論文1")

    def test_ambiguous_response_blocks_resend(self):
        digest = sample(1)
        self.assertFalse(self.run_delivery(digest, Mock(side_effect=TimeoutError)))
        send = Mock()
        self.assertFalse(self.run_delivery(digest, send))
        send.assert_not_called()

    def test_precommit_and_postcommit_failure(self):
        digest = sample(1)
        send = Mock()
        with self.assertRaises(OSError):
            deliver(Mock(side_effect=OSError), lambda _: digest, send, Mock())
        send.assert_not_called()

        def tx(fn):
            if send.called:
                raise OSError("保存障害")
            return fn(self.root)
        with self.assertRaises(OSError):
            deliver(tx, lambda _: digest, send, Mock())
        self.assertEqual(read(path(self.root, DAY))["papers"]["0"]["parts"][0]["status"], "unknown")
        self.assertFalse(self.run_delivery(digest, send))
        self.assertEqual(send.call_count, 1)

    @patch.dict(os.environ, DISCORD_WEBHOOK_URL="https://example.invalid/mock")
    @patch("discord_sender.time.sleep")
    @patch("discord_sender.requests.post")
    def test_rate_limit_and_mentions(self, post, sleep):
        limited = Mock(status_code=429)
        limited.json.return_value = {"retry_after": 2}
        post.side_effect = [limited, Mock(status_code=204)]
        send_message("@everyone")
        sleep.assert_called_once_with(2)
        self.assertEqual(post.call_args.kwargs["json"]["allowed_mentions"], {"parse": []})
        post.side_effect = [limited] * 3
        with self.assertRaises(WebhookRejected):
            send_message("日本語")

    @unittest.skipUnless(os.getenv("DIGEST_FIXED_HISTORY"), "固定配信履歴の指定時に実行")
    def test_real_three_of_five(self):
        root = Path(os.environ["DIGEST_FIXED_HISTORY"])
        digest = build(root, DAY, SELECTION)
        report = plan(root, digest)
        self.assertEqual([r["key"] for r in report["papers"] if r["parts"]],
                         ["2612.06352v1", "2612.06353v1", "2612.06363v1"])
        self.assertEqual([r["reason"] for r in report["papers"][-2:]], ["http_503", "pending"])
        self.assertIn("649", report["header"])
        self.assertIn("12", report["header"])
