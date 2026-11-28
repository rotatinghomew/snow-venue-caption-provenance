"""核对节目文字服务的发布认证、复核、呈现与确认规则。"""
import json
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from service import ProgrammeTextService, serve

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "observations.jsonl"


def load_sample():
    return [json.loads(line) for line in
            SAMPLE.read_text(encoding="utf-8").splitlines() if line.strip()]


class SampleScenario(unittest.TestCase):
    """用样本资料回放完整更正规程。"""

    @classmethod
    def setUpClass(cls):
        cls.service = ProgrammeTextService()
        cls.effects = {}
        for record in load_sample():
            cls.effects[record["record_id"]] = cls.service.ingest(record)

    def effect(self, record_id):
        return self.effects[record_id]

    def feed(self, terminal):
        return self.service.feed(terminal)["events"]

    def test_translation_accepted_within_assignment(self):
        self.assertTrue(self.effect("en-ver-1")["accepted"])
        self.assertTrue(self.effect("en-ver-2")["accepted"])

    def test_handoff_replay_rejected_by_actual_interval(self):
        # 旧字幕员交班后重发，自称 59 秒制作，按实际受理时刻 61 秒拒收
        effect = self.effect("old-after-handoff")
        self.assertFalse(effect["accepted"])
        self.assertIn("受理时刻不在委派工作区间", effect["reasons"])
        translation = self.service.translations["old-after-handoff"]
        self.assertFalse(translation["accepted"])
        # 被拒译文不进入正式台账，第 2 版正式译文仍是新字幕员的
        self.assertEqual(self.service._official[("start-message", 2, "en")],
                         "en-ver-2")

    def test_cross_programme_review_rejected(self):
        effect = self.effect("late-other-review")
        self.assertFalse(effect["accepted"])
        self.assertIn("复核委派属于其他节目", effect["reasons"])
        self.assertIn("原文版本已更新，旧版译文不能新发", effect["reasons"])
        self.assertFalse(effect["official"])

    def test_official_translation_needs_independent_review(self):
        review = self.service.reviews["en-review-1"]
        translation = self.service.translations["en-ver-1"]
        self.assertTrue(review["valid"])
        self.assertNotEqual(review["reviewer"], translation["translator"])

    def test_terminal_feed_distinguishes_message_kinds(self):
        kinds = {event["kind"] for event in self.feed("hall-screen")}
        self.assertEqual(kinds, {"official", "caption", "withdrawn"})
        # 支持回退的终端才能看到原文回退
        self.assertIn("fallback", {event["kind"] for event in self.feed("personal-app")})
        self.assertNotIn("fallback",
                         {event["kind"] for event in self.feed("speaker-en")})

    def test_stale_translation_not_resent_after_correction(self):
        # 第 1 版译文在 t=44 原文更正后不得新发：speaker-en 之后只收到撤回
        events = self.feed("speaker-en")
        stale = [event for event in events
                 if event.get("revision") == 1 and event["at"] >= 44]
        self.assertTrue(stale)
        self.assertEqual({event["kind"] for event in stale}, {"withdrawn"})

    def test_correction_respects_terminal_capability(self):
        hall = next(event for event in self.feed("hall-screen")
                    if event["kind"] == "withdrawn" and event["revision"] == 1)
        self.assertTrue(hall["received"])
        self.assertEqual(hall["past_slot"], "fixed")  # 旧画面无法替换，不算已更正
        app = next(event for event in self.feed("personal-app")
                   if event["kind"] == "withdrawn" and event["revision"] == 1)
        self.assertEqual(app["past_slot"], "replaceable")

    def test_captions_continue_despite_correction(self):
        for terminal in ("hall-screen", "personal-app", "speaker-en"):
            captions = [event for event in self.feed(terminal)
                        if event["kind"] == "caption"]
            self.assertEqual(len(captions), 1)
            self.assertEqual(captions[0]["play_at"], 35)

    def test_feed_resume_from_actual_position(self):
        full = self.service.feed("hall-screen")
        again = self.service.feed("hall-screen", after=3)
        self.assertEqual([event["seq"] for event in again["events"]],
                         [4, 5, 6, 7, 8])
        self.assertEqual(again["next"], full["next"])

    def test_receipt_duplicate_records_merge(self):
        receipt = self.service.receipts[("hall-screen", "board/81")]
        self.assertEqual(receipt["state"], "shown")
        self.assertEqual(receipt["received_at"], 32)
        self.assertEqual(receipt["records"], ["hall-r1", "hall-r1-late"])

    def test_confirmation_counts_person_once_across_devices(self):
        self.assertTrue(self.effect("seen-a-v1")["accepted"])
        self.assertTrue(self.effect("seen-b-v1")["accepted"])
        acks = self.service.acknowledgements("start-message")
        # 同一观众经两台终端代办呈现，只记一次确认
        self.assertEqual(acks[1]["direct"], 1)
        self.assertEqual(acks[1]["effective"], 1)

    def test_confirmation_carry_rules(self):
        acks = self.service.acknowledgements("start-message")
        # 第 2 版改了开场时间且未声明接续：旧版确认不能代替
        self.assertFalse(acks[2]["carry_ack"])
        self.assertEqual(acks[2]["effective"], 0)
        # 第 3 版仅改措辞且声明接续：承接第 2 版（无人确认）
        self.assertTrue(acks[3]["carry_ack"])
        self.assertEqual(acks[3]["effective"], 0)

    def test_supervisor_view(self):
        view = self.service.message_view("start-message")
        self.assertEqual(view["authority"]["person"], "staff-014")
        self.assertEqual(view["authority"]["channel"], "office")
        self.assertEqual(view["current_revision"], 3)
        # 第 3 版尚无译文，尚缺 en 复核
        self.assertEqual(view["missing_review"], ["en"])
        # 实际呈现以回执为准：两台终端显示过第 1 版
        self.assertEqual(
            view["channels"]["hall-screen"]["receipts"][0]["revision"], 1)
        self.assertEqual(
            view["channels"]["personal-app"]["receipts"][0]["state"], "shown")
        self.assertNotIn("speaker-en", view["channels"])

    def test_desk_view_scoped_to_delegation(self):
        view = self.service.desk_view("ling-63")
        self.assertEqual([item["record"] for item in view["assignments"]],
                         ["translator-new"])
        records = {item["record"] for item in view["translations"]}
        # 只看得到委派内（final-a/en）的译文与交接状态
        self.assertEqual(records, {"en-ver-1", "old-after-handoff", "en-ver-2"})
        self.assertEqual(view["handover"]["rejected"], ["old-after-handoff"])
        self.assertEqual(set(view["handover"]["predecessor_items"]),
                         {"en-ver-1", "old-after-handoff"})
        self.assertEqual([item["record"] for item in view["captions"]],
                         ["normal-01"])
        # 译制方看不到回执与确认人数
        self.assertNotIn("channels", view)
        self.assertNotIn("acknowledgements", view)

    def test_unknown_message_view(self):
        self.assertIsNone(self.service.message_view("no-such-notice"))
        self.assertIsNone(self.service.desk_view("nobody"))


def base_records():
    """合成节目：一名译制、一名复核、一台可补发终端。"""
    return [
        {"observed": 0, "source": "office", "kind": "programme",
         "record_id": "p1", "relates_to": [],
         "payload": {"programme": "p1", "ends": 500}},
        {"observed": 1, "source": "office", "kind": "origin",
         "record_id": "auth", "relates_to": ["p1"],
         "payload": {"person": "staff-1", "role": "author",
                     "from": 0, "until": 500}},
        {"observed": 2, "source": "studio", "kind": "assignment",
         "record_id": "tr", "relates_to": ["p1"],
         "payload": {"person": "ling-1", "language": "en",
                     "role": "translate", "from": 0, "until": 100}},
        {"observed": 2, "source": "studio", "kind": "assignment",
         "record_id": "rv", "relates_to": ["p1"],
         "payload": {"person": "ling-2", "language": "en",
                     "role": "review", "from": 0, "until": 500}},
        {"observed": 3, "source": "board", "kind": "terminal",
         "record_id": "term", "relates_to": ["p1"],
         "payload": {"languages": ["en"], "can_backfill": True,
                     "supports_fallback": True}},
        {"observed": 10, "source": "office", "kind": "notice",
         "record_id": "n1", "relates_to": ["auth"],
         "payload": {"notice": "n", "revision": 1, "from": 10, "until": 200,
                     "requires_ack": True, "text": "第一版"}},
        {"observed": 20, "source": "studio", "kind": "translation",
         "record_id": "t1", "relates_to": ["n1", "tr"],
         "payload": {"translation_rev": 1, "language": "en", "text": "v1",
                     "auth_received_at": 20}},
    ]


class SyntheticRules(unittest.TestCase):
    """针对单条规则构造合成来件。"""

    def setUp(self):
        self.service = ProgrammeTextService()
        for record in base_records():
            self.service.ingest(record)

    def ingest(self, **record):
        record.setdefault("source", "studio")
        record.setdefault("relates_to", [])
        return self.service.ingest(record)

    def test_notice_requires_office_identity(self):
        effect = self.ingest(
            observed=30, kind="notice", record_id="fake",
            payload={"notice": "n", "revision": 9, "from": 30, "until": 40,
                     "text": "译制公司改稿"})
        self.assertFalse(effect["accepted"])
        self.assertIn("缺少竞赛办公室发布身份", effect["reasons"][0])
        self.assertNotIn(("n", 9), self.service._official)

    def test_notice_outside_origin_window_rejected(self):
        effect = self.ingest(
            observed=600, source="office", kind="notice", record_id="late-n",
            relates_to=["auth"],
            payload={"notice": "n", "revision": 2, "from": 600, "until": 700,
                     "text": "超期"})
        self.assertFalse(effect["accepted"])
        self.assertIn("发布身份不在有效期", effect["reasons"])

    def test_self_review_rejected(self):
        self.ingest(observed=4, kind="assignment", record_id="tr2",
                    relates_to=["p1"],
                    payload={"person": "ling-1", "language": "en",
                             "role": "review", "from": 0, "until": 500})
        effect = self.ingest(
            observed=25, kind="language-review", record_id="self-rv",
            relates_to=["t1", "tr2"], payload={"reviewed_at": 25})
        self.assertFalse(effect["accepted"])
        self.assertIn("复核身份与译制身份不独立", effect["reasons"])

    def test_translation_pointing_to_superseded_revision(self):
        self.ingest(observed=30, source="office", kind="notice",
                    record_id="n2", relates_to=["auth"],
                    payload={"notice": "n", "revision": 2, "from": 30,
                             "until": 200, "requires_ack": False,
                             "text": "第二版"})
        effect = self.ingest(
            observed=35, kind="translation", record_id="t-stale",
            relates_to=["n1", "tr"],
            payload={"translation_rev": 2, "language": "en",
                     "auth_received_at": 35, "text": "旧版译文"})
        self.assertFalse(effect["accepted"])
        self.assertIn("译文未指向仍适用于发布时段的原文版本", effect["reasons"])

    def test_predecessor_translation_remains_reviewable(self):
        # 交班前合法递交的译文，复核人之后处理仍有效
        self.ingest(observed=90, kind="assignment", record_id="tr-new",
                    relates_to=["tr"],
                    payload={"person": "ling-9", "language": "en",
                             "role": "translate", "from": 100, "until": 500})
        effect = self.ingest(
            observed=150, kind="language-review", record_id="rv-late",
            relates_to=["t1", "rv"], payload={"reviewed_at": 150})
        self.assertTrue(effect["accepted"])
        self.assertTrue(effect["official"])
        self.assertEqual(self.service._official[("n", 1, "en")], "t1")

    def test_confirmation_requires_registered_proof(self):
        self.ingest(observed=25, kind="language-review", record_id="rv1",
                    relates_to=["t1", "rv"], payload={"reviewed_at": 25})
        self.ingest(observed=26, source="board", kind="receipt",
                    record_id="r1", relates_to=["term", "rv1"],
                    payload={"receipt": "board/1", "received_at": 26,
                             "revision": 1, "view_time": 27, "state": "shown"})
        # 未认证终端可以呈现公开消息，但确认不能把终端号算成人
        effect = self.ingest(
            observed=28, source="access", kind="confirm", record_id="c-anon",
            relates_to=["r1"],
            payload={"notice": "n", "revision": 1, "confirmed_at": 28})
        self.assertFalse(effect["accepted"])
        self.assertIn("确认缺少本次节目登记的本人凭据", effect["reasons"])
        self.assertEqual(self.service.acknowledgements("n")[1]["effective"], 0)

    def test_expired_proof_and_revision_mismatch(self):
        self.ingest(observed=25, kind="language-review", record_id="rv1",
                    relates_to=["t1", "rv"], payload={"reviewed_at": 25})
        self.ingest(observed=26, source="board", kind="receipt",
                    record_id="r1", relates_to=["term", "rv1"],
                    payload={"receipt": "board/1", "received_at": 26,
                             "revision": 1, "view_time": 27, "state": "shown"})
        self.ingest(observed=5, source="access", kind="person-proof",
                    record_id="proof", relates_to=[],
                    payload={"programme": "p1", "audience_subject": "aud-9",
                             "expires": 40, "device": "term"})
        expired = self.ingest(
            observed=41, source="access", kind="confirm", record_id="c-old",
            relates_to=["r1", "proof"],
            payload={"notice": "n", "revision": 1, "confirmed_at": 41})
        self.assertFalse(expired["accepted"])
        self.assertIn("本人凭据已过期", expired["reasons"])
        mismatch = self.ingest(
            observed=30, source="access", kind="confirm", record_id="c-mix",
            relates_to=["r1", "proof"],
            payload={"notice": "n", "revision": 2, "confirmed_at": 30})
        self.assertFalse(mismatch["accepted"])
        self.assertIn("确认未指向该次正式内容", mismatch["reasons"])

    def test_carry_ack_chains_only_when_declared(self):
        self.ingest(observed=25, kind="language-review", record_id="rv1",
                    relates_to=["t1", "rv"], payload={"reviewed_at": 25})
        self.ingest(observed=26, source="board", kind="receipt",
                    record_id="r1", relates_to=["term", "rv1"],
                    payload={"receipt": "board/1", "received_at": 26,
                             "revision": 1, "view_time": 27, "state": "shown"})
        self.ingest(observed=5, source="access", kind="person-proof",
                    record_id="proof", relates_to=[],
                    payload={"programme": "p1", "audience_subject": "aud-9",
                             "expires": 400, "device": "term"})
        self.ingest(observed=28, source="access", kind="confirm",
                    record_id="c1", relates_to=["r1", "proof"],
                    payload={"notice": "n", "revision": 1, "confirmed_at": 28})
        # 仅改措辞且办公室声明接续：旧确认延续到第 2、3 版
        self.ingest(observed=30, source="office", kind="notice",
                    record_id="n2", relates_to=["auth", "n1"],
                    payload={"notice": "n", "revision": 2, "from": 30,
                             "until": 200, "requires_ack": True,
                             "carry_ack": True, "text": "第一版（措辞调整）"})
        self.ingest(observed=40, source="office", kind="notice",
                    record_id="n3", relates_to=["auth", "n2"],
                    payload={"notice": "n", "revision": 3, "from": 40,
                             "until": 200, "requires_ack": True,
                             "carry_ack": True, "text": "第一版（再次润色）"})
        acks = self.service.acknowledgements("n")
        self.assertEqual(acks[2]["carried"], 1)
        self.assertEqual(acks[3]["effective"], 1)
        # 第 4 版改变实质内容且未声明接续：必须重新确认
        self.ingest(observed=50, source="office", kind="notice",
                    record_id="n4", relates_to=["auth", "n3"],
                    payload={"notice": "n", "revision": 4, "from": 50,
                             "until": 200, "requires_ack": True,
                             "carry_ack": False, "text": "改为 11 时开始"})
        self.assertEqual(self.service.acknowledgements("n")[4]["effective"], 0)

    def test_reset_allows_repeated_drills(self):
        self.assertTrue(self.service.feed("term")["events"])
        self.service.reset()
        self.assertIsNone(self.service.feed("term"))
        for record in base_records():
            effect = self.service.ingest(record)
            self.assertTrue(effect["accepted"])
        self.assertTrue(self.service.feed("term")["events"])


class HttpApi(unittest.TestCase):
    """本地发布与接收接口。"""

    @classmethod
    def setUpClass(cls):
        cls.server = serve("127.0.0.1", 0)
        cls.worker = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.worker.start()
        cls.root = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.worker.join(timeout=2)

    def setUp(self):
        self.post("/reset", {"records": load_sample()})

    def post(self, path, payload):
        request = Request(self.root + path, method="POST",
                          data=json.dumps(payload).encode("utf-8"),
                          headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=2) as response:
            return json.load(response)

    def get(self, path):
        with urlopen(self.root + path, timeout=2) as response:
            return json.load(response)

    def test_reset_loads_records(self):
        result = self.post("/reset", {"records": load_sample()})
        self.assertEqual(result["ingested"], len(load_sample()))

    def test_ingest_rejects_handoff_replay(self):
        record = {"observed": 90, "source": "studio", "kind": "translation",
                  "record_id": "ghost", "relates_to": ["start-message-3",
                                                       "translator-old"],
                  "payload": {"translation_rev": 9, "language": "en",
                              "made_at": 50, "auth_received_at": 90}}
        effect = self.post("/ingest", record)
        self.assertFalse(effect["accepted"])
        self.assertIn("受理时刻不在委派工作区间", effect["reasons"])

    def test_terminal_feed_resume(self):
        first = self.get("/terminals/speaker-en/feed?after=0")
        self.assertEqual(first["next"], 5)
        rest = self.get("/terminals/speaker-en/feed?after=3")
        self.assertEqual([event["seq"] for event in rest["events"]], [4, 5])
        with self.assertRaises(HTTPError) as failure:
            self.get("/terminals/speaker-en/feed?after=abc")
        self.assertEqual(failure.exception.code, 400)
        failure.exception.close()

    def test_supervisor_and_desk_views(self):
        view = self.get("/messages/start-message")
        self.assertEqual(view["authority"]["person"], "staff-014")
        self.assertEqual(view["missing_review"], ["en"])
        desk = self.get("/desks/ling-45")
        self.assertEqual(len(desk["assignments"]), 2)
        with self.assertRaises(HTTPError) as failure:
            self.get("/messages/unknown-notice")
        self.assertEqual(failure.exception.code, 404)
        failure.exception.close()
        with self.assertRaises(HTTPError) as failure:
            self.get("/desks/unknown-person")
        self.assertEqual(failure.exception.code, 404)
        failure.exception.close()


if __name__ == "__main__":
    unittest.main()
