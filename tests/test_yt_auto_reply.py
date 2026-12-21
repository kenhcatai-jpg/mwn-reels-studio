import json
import os
import random
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import merge_json_logs as mjl
import yt_auto_reply as yar


def _make_thread(
    *,
    thread_id: str = "th_1",
    comment_id: str = "cm_1",
    video_id: str = "vid_1",
    text: str = "Does this transformer shortage mean higher electric bills this winter?",
    author_channel_id: str = "UC_VIEWER_123",
    author_name: str = "GridReader",
    published_at: str | None = None,
    can_reply: bool = True,
    is_public: bool = True,
    is_pinned: bool = False,
    inline_replies: list | None = None,
    total_reply_count: int | None = None,
) -> dict:
    pub = published_at or datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc).isoformat()
    rep_list = inline_replies or []
    return {
        "id": thread_id,
        "snippet": {
            "videoId": video_id,
            "canReply": can_reply,
            "isPublic": is_public,
            "isPinned": is_pinned,
            "totalReplyCount": total_reply_count if total_reply_count is not None else len(rep_list),
            "topLevelComment": {
                "id": comment_id,
                "snippet": {
                    "textOriginal": text,
                    "textDisplay": text,
                    "authorDisplayName": author_name,
                    "authorChannelId": {"value": author_channel_id},
                    "publishedAt": pub,
                },
            },
        },
        "replies": {"comments": rep_list},
    }


class _FakeResp:
    def __init__(self, payload: dict):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestYtAutoReply(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 21, 16, 0, 0, tzinfo=timezone.utc)
        self.own_cid = "UC4FHLKLesqWHcQuDCQ_b9fw"
        self.v_title = "Why Replacing One U.S. Grid Transformer Now Takes 3 Years"
        self.v_desc = "Lead times for large power transformers have tripled as data center demand surges."

    def test_skip_own_pinned_already_replied_and_stale_comments(self):
        # Own channel comment
        ok, r = yar.evaluate_comment_eligibility(
            _make_thread(author_channel_id=self.own_cid, author_name="@mwnwire"),
            own_channel_id=self.own_cid,
            own_handle="@mwnwire",
            own_brand_name="Meridian World News",
            video_title=self.v_title,
            now_utc=self.now,
        )
        self.assertFalse(ok)
        self.assertEqual(r, "own_channel_comment")

        # Pinned comment
        ok, r = yar.evaluate_comment_eligibility(
            _make_thread(is_pinned=True),
            own_channel_id=self.own_cid,
            video_title=self.v_title,
            now_utc=self.now,
        )
        self.assertFalse(ok)
        self.assertEqual(r, "pinned_comment")

        # Already logged in data/yt_replied_comments.json
        ok, r = yar.evaluate_comment_eligibility(
            _make_thread(comment_id="cm_dup", thread_id="th_dup"),
            own_channel_id=self.own_cid,
            seen_comment_ids={"cm_dup"},
            video_title=self.v_title,
            now_utc=self.now,
        )
        self.assertFalse(ok)
        self.assertEqual(r, "already_logged_comment")

        ok, r = yar.evaluate_comment_eligibility(
            _make_thread(comment_id="cm_new", thread_id="th_dup"),
            own_channel_id=self.own_cid,
            seen_thread_ids={"th_dup"},
            video_title=self.v_title,
            now_utc=self.now,
        )
        self.assertFalse(ok)
        self.assertEqual(r, "already_logged_thread")

        # Thread already replied to by owner in inline replies
        ok, r = yar.evaluate_comment_eligibility(
            _make_thread(
                inline_replies=[
                    {"snippet": {"authorChannelId": {"value": self.own_cid}, "authorDisplayName": "@mwnwire"}}
                ]
            ),
            own_channel_id=self.own_cid,
            video_title=self.v_title,
            now_utc=self.now,
        )
        self.assertFalse(ok)
        self.assertEqual(r, "already_replied_by_owner")

        # Comment older than 72h
        stale_iso = (self.now - timedelta(hours=73)).isoformat()
        ok, r = yar.evaluate_comment_eligibility(
            _make_thread(published_at=stale_iso),
            own_channel_id=self.own_cid,
            video_title=self.v_title,
            now_utc=self.now,
        )
        self.assertFalse(ok)
        self.assertTrue(r.startswith("older_than_72h"))

    def test_skip_spam_urls_scam_low_effort_and_trolls(self):
        skip_cases = [
            ("Check https://scam.example.com for free energy secrets", "spam_url_or_domain"),
            ("Visit www.cryptopump.live right now for gains", "spam_url_or_domain"),
            ("Join my telegram signal group t.me/abc123", "spam_url_or_domain"),
            ("Check my channel for daily stock picks and forex signals", "spam_promo_scam"),
            ("sub4sub anyone? let us help each other grow fast", "spam_promo_scam"),
            ("You guys are total idiots and a propaganda bot", "abusive_or_troll"),
            ("first", "low_effort_too_short"),
            ("nice", "low_effort_too_short"),
            ("good video", "low_effort_too_short"),
            ("lol", "low_effort_too_short"),
            ("🔥🔥🔥❤️❤️👍", "low_effort_too_short"),
            ("Who's watching this in December 2026?", "low_effort_generic_bait"),
            ("really nice good video awesome work bro", "low_effort_generic_praise"),
            ("I love eating pizza every Friday night with friends", "off_topic_or_low_substance"),
        ]
        for text, expected_prefix in skip_cases:
            with self.subTest(text=text):
                ok, reason = yar.evaluate_comment_eligibility(
                    _make_thread(text=text),
                    own_channel_id=self.own_cid,
                    video_title=self.v_title,
                    video_description=self.v_desc,
                    now_utc=self.now,
                )
                self.assertFalse(ok, f"Expected skip for {text!r}, got ok")
                self.assertTrue(
                    reason.startswith(expected_prefix),
                    f"Expected {expected_prefix} for {text!r}, got {reason}",
                )

    def test_allow_genuine_questions_takes_and_topic_remarks(self):
        allow_cases = [
            "Does this transformer shortage mean higher electric bills for Texas households this winter?",
            "Utilities always pass grid upgrade costs onto residential customers instead of data centers.",
            "Wait, why did manufacturing lead times jump from one year to three years so fast?",
            "My uncle works at a substation and says grain-oriented electrical steel is the real bottleneck.",
        ]
        for text in allow_cases:
            with self.subTest(text=text):
                ok, reason = yar.evaluate_comment_eligibility(
                    _make_thread(text=text),
                    own_channel_id=self.own_cid,
                    video_title=self.v_title,
                    video_description=self.v_desc,
                    now_utc=self.now,
                )
                self.assertTrue(ok, f"Expected allow for {text!r}, got {reason}")
                self.assertEqual(reason, "ok")

    def test_zero_link_and_natural_reply_validator(self):
        recent = [
            "Lead times stretched because electrical steel capacity has not kept up with AI data centers.",
            "Most utilities are ordering transformers two to three years ahead just to hold factory slots.",
        ]

        bad_replies = [
            ("Read the full breakdown at https://mwnwire.live/articles/grid", "contains_url_or_domain"),
            ("Check mwnwire.live for the state map.", "contains_url_or_domain"),
            ("More details on www.example.com right now.", "contains_url_or_domain"),
            ("Factory backlogs are hitting three years now. #PowerGrid", "contains_hashtag"),
            ("Thanks for watching! Factory backlogs are hitting three years now.", "banned_bot_template"),
            ("Great point about electrical steel supply bottlenecks in Texas.", "banned_bot_template"),
            ("Lead times for new substations now stretch well past 36 months.", "repeated_opener"),
            ("Too short.", "too_short"),
            ("A " * 120, "too_long"),
            ("First sentence here. Second sentence here. Third sentence breaks cap.", "sentence_count"),
        ]
        for txt, expected_prefix in bad_replies:
            with self.subTest(txt=txt[:40]):
                ok, reason = yar.validate_yt_reply(
                    txt,
                    channel_key="mwnwire",
                    style_id="concrete_context",
                    recent_replies=recent,
                )
                self.assertFalse(ok)
                self.assertTrue(reason.startswith(expected_prefix), f"got {reason} for {txt!r}")

        # Brand hygiene on Folded World
        ok_fw, reason_fw = yar.validate_yt_reply(
            "MWN covered how electrical steel bottlenecks doubled transformer wait times.",
            channel_key="folded_world",
            style_id="concrete_context",
            recent_replies=recent,
        )
        self.assertFalse(ok_fw)
        self.assertTrue(reason_fw.startswith("brand_hygiene_violation"))

        # Valid crisp zero-link reply
        ok_good, reason_good = yar.validate_yt_reply(
            "Grain-oriented electrical steel capacity barely grew while data center demand tripled.",
            channel_key="folded_world",
            style_id="concrete_context",
            recent_replies=recent,
        )
        self.assertTrue(ok_good, reason_good)

    def test_daily_cap_run_cap_pacing_and_scope_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "yt_replied_comments.json"
            # Seed 5 replies in last 24h for mwnwire -> only 1 remaining before 6/24h cap!
            seed = [
                {
                    "comment_id": f"old_{i}",
                    "thread_id": f"th_old_{i}",
                    "channel_key": "mwnwire",
                    "reply_text": f"Previous reply number {i} on electrical grid capacity.",
                    "replied_at": (self.now - timedelta(hours=i + 1)).isoformat(),
                }
                for i in range(5)
            ]
            state_path.write_text(json.dumps(seed), encoding="utf-8")

            threads = [
                _make_thread(
                    thread_id="th_c1",
                    comment_id="cm_c1",
                    text="Does this transformer shortage mean higher electric bills this winter?",
                    published_at=(self.now - timedelta(hours=1)).isoformat(),
                ),
                _make_thread(
                    thread_id="th_c2",
                    comment_id="cm_c2",
                    text="Why are utility companies not building domestic transformer factories faster?",
                    published_at=(self.now - timedelta(hours=2)).isoformat(),
                ),
                _make_thread(
                    thread_id="th_spam",
                    comment_id="cm_spam",
                    text="nice video bro",
                    published_at=(self.now - timedelta(minutes=30)).isoformat(),
                ),
            ]

            inserted_bodies: list[dict] = []

            def fake_opener(req, timeout=25):
                url = req.full_url
                if "oauth2.googleapis.com/tokeninfo" in url:
                    return _FakeResp({"scope": yar.REQUIRED_YT_SCOPE})
                if "oauth2.googleapis.com/token" in url:
                    return _FakeResp({"access_token": "tok_test_123"})
                if "youtube/v3/channels" in url:
                    return _FakeResp({
                        "items": [{
                            "id": self.own_cid,
                            "snippet": {"title": "Meridian World News", "customUrl": "@mwnwire"},
                            "contentDetails": {"relatedPlaylists": {"uploads": "UU4FHLKLesqWHcQuDCQ_b9fw"}},
                        }]
                    })
                if "youtube/v3/commentThreads" in url:
                    return _FakeResp({"items": threads})
                if "youtube/v3/videos" in url:
                    return _FakeResp({"items": [{"id": "vid_1", "snippet": {"title": self.v_title, "description": self.v_desc}}]})
                if "youtube/v3/comments" in url and req.get_method() == "POST":
                    inserted_bodies.append(json.loads(req.data.decode("utf-8")))
                    return _FakeResp({"id": f"rep_{len(inserted_bodies)}"})
                raise AssertionError(f"Unexpected URL: {url}")

            replies_pool = iter([
                "Utilities usually roll capital upgrades into state rate cases over several years.",
                "Domestic electrical steel mills take years to permit and scale up.",
            ])

            def fake_gen(**kwargs):
                if kwargs.get("style_id") in yar.QUESTION_STYLE_IDS:
                    return "Utilities usually roll upgrades into rate cases. Did your local utility already raise rates?"
                return next(replies_pool)

            with mock.patch.dict(os.environ, {
                "YOUTUBE_CLIENT_ID": "cid",
                "YOUTUBE_CLIENT_SECRET": "csec",
                "YOUTUBE_REFRESH_TOKEN": "rtok",
            }, clear=False):
                res = yar.run_youtube_auto_reply(
                    target_channels=["mwnwire"],
                    state_path=state_path,
                    dry_run=False,
                    now_utc=self.now,
                    opener=fake_opener,
                    reply_generator=fake_gen,
                    rng=random.Random(1),
                )

            # Cap was 6/24h with 5 existing -> only 1 reply posted!
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["replied_count"], 1)
            self.assertEqual(len(inserted_bodies), 1)
            self.assertEqual(inserted_bodies[0]["snippet"]["parentId"], "cm_c1")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 6)

    def test_max_2_replies_per_run_and_delay_between_replies(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "yt_replied_comments.json"
            state_path.write_text("[]", encoding="utf-8")

            threads = [
                _make_thread(
                    thread_id=f"th_{i}",
                    comment_id=f"cm_{i}",
                    text=f"How long before residential utility rates reflect these grid transformer costs ({i})?",
                    published_at=(self.now - timedelta(hours=i + 1)).isoformat(),
                )
                for i in range(4)
            ]

            def fake_opener(req, timeout=25):
                url = req.full_url
                if "oauth2.googleapis.com/tokeninfo" in url:
                    return _FakeResp({"scope": yar.REQUIRED_YT_SCOPE})
                if "oauth2.googleapis.com/token" in url:
                    return _FakeResp({"access_token": "tok_test_123"})
                if "youtube/v3/channels" in url:
                    return _FakeResp({
                        "items": [{
                            "id": self.own_cid,
                            "snippet": {"title": "Meridian World News", "customUrl": "@mwnwire"},
                            "contentDetails": {"relatedPlaylists": {"uploads": "UU4FHLKLesqWHcQuDCQ_b9fw"}},
                        }]
                    })
                if "youtube/v3/commentThreads" in url:
                    return _FakeResp({"items": threads})
                if "youtube/v3/videos" in url:
                    return _FakeResp({"items": [{"id": "vid_1", "snippet": {"title": self.v_title, "description": self.v_desc}}]})
                if "youtube/v3/comments" in url and req.get_method() == "POST":
                    return _FakeResp({"id": "rep_ok"})
                raise AssertionError(f"Unexpected URL: {url}")

            gen_replies = iter([
                "Rate commissions typically phase utility capital costs in across 12 to 24 months.",
                "Commercial data center tariffs are separate in some states, though grid upgrades still overlap.",
                "Third reply should never be reached.",
            ])

            def fake_gen_run(**kwargs):
                if kwargs.get("style_id") in yar.QUESTION_STYLE_IDS:
                    return "State regulators usually phase upgrades over years. Are utilities separating data center fees in your area?"
                return next(gen_replies)

            sleeps: list[float] = []

            with mock.patch.dict(os.environ, {
                "YOUTUBE_CLIENT_ID": "cid",
                "YOUTUBE_CLIENT_SECRET": "csec",
                "YOUTUBE_REFRESH_TOKEN": "rtok",
            }, clear=False):
                res = yar.run_youtube_auto_reply(
                    target_channels=["mwnwire"],
                    state_path=state_path,
                    dry_run=False,
                    now_utc=self.now,
                    opener=fake_opener,
                    sleep_fn=sleeps.append,
                    reply_generator=fake_gen_run,
                    rng=random.Random(2),
                )

            self.assertEqual(res["replied_count"], 2)
            self.assertEqual(len(sleeps), 1)
            self.assertTrue(15 <= sleeps[0] <= 60)

    def test_missing_force_ssl_scope_fails_loud(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "yt_replied_comments.json"
            state_path.write_text("[]", encoding="utf-8")

            def fake_opener(req, timeout=25):
                url = req.full_url
                if "oauth2.googleapis.com/tokeninfo" in url:
                    return _FakeResp({"scope": "https://www.googleapis.com/auth/youtube.readonly"})
                if "oauth2.googleapis.com/token" in url:
                    return _FakeResp({"access_token": "tok_readonly"})
                raise AssertionError(f"Unexpected URL: {url}")

            with mock.patch.dict(os.environ, {
                "YOUTUBE_CLIENT_ID": "cid",
                "YOUTUBE_CLIENT_SECRET": "csec",
                "YOUTUBE_REFRESH_TOKEN": "rtok",
            }, clear=False):
                res = yar.run_youtube_auto_reply(
                    target_channels=["mwnwire"],
                    state_path=state_path,
                    dry_run=False,
                    now_utc=self.now,
                    opener=fake_opener,
                )

            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["channel_errors"], 1)
            self.assertIn("youtube.force-ssl", res["channel_reports"]["mwnwire"]["error"])

    def test_merge_json_logs_preserves_yt_replied_comments(self):
        base = [{"comment_id": "cm_1", "channel_key": "mwnwire", "reply_text": "One."}]
        local = [
            {"comment_id": "cm_1", "channel_key": "mwnwire", "reply_text": "One."},
            {"comment_id": "cm_2", "channel_key": "folded_world", "reply_text": "Two."},
        ]
        merged = mjl._merge_json(base, local)
        self.assertEqual(len(merged), 2)
        self.assertEqual({x["comment_id"] for x in merged}, {"cm_1", "cm_2"})


if __name__ == "__main__":
    unittest.main()
