import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents"))
import _shorts_feedback as feedback
import editor_agent
import media_agent
import research_agent
import script_agent
import topic_agent


class ShortsFeedbackTests(unittest.TestCase):
    def test_local_feedback_uses_current_public_shorts_and_returns_titles_only(self):
        day = dt.date(2026, 12, 9)
        row = {
            "title": "Visible animal behavior",
            "privacy": "public",
            "format": "shorts_title_label",
            "analytics": {"last_28_days": {"engagedViews": 40, "subscribersGained": 2}},
        }
        report = {
            "coverage": {"latest_channel_day_returned": "2026-12-06"},
            "channel": {"id": feedback.CHANNEL_ID},
            "videos": {
                "public": row,
                "private": dict(row, privacy="unlisted", title="Unlisted Short"),
                "long": dict(row, format="long_pipeline_label", title="A Long"),
            },
        }
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "channel_analytics.json"
            path.write_text(json.dumps(report), encoding="utf-8")
            self.assertEqual(feedback.report_titles(path, day), [row["title"]])
            self.assertEqual(feedback.report_titles(path, day + dt.timedelta(days=10)), [])

    def test_reference_tries_both_names_from_a_combined_subject(self):
        subject = "Lithobates sylvaticus (Wood Frog)"
        sentence = "The wood frog can survive freezing and resume activity after thawing."
        responses = [
            {"title": subject, "missing": True},
            {"title": "Lithobates sylvaticus", "missing": True},
            {"title": "Wood frog", "extract": sentence},
        ]
        with mock.patch.object(research_agent.requests, "get") as get:
            get.side_effect = [
                mock.Mock(json=mock.Mock(return_value={"query": {"pages": [page]}}))
                for page in responses
            ]
            reference = research_agent.find_reference({"source_subject": subject})
        self.assertEqual([call.kwargs["params"]["titles"] for call in get.call_args_list],
                         [subject, "Lithobates sylvaticus", "Wood Frog"])
        self.assertEqual(reference["url"], "https://en.wikipedia.org/wiki/Wood_frog")
        self.assertIn(sentence, reference["evidence"])

    def test_reference_requires_an_article_instead_of_disambiguation(self):
        response = mock.Mock()
        response.json.return_value = {"query": {"pages": [{
            "title": "Mercury", "extract": "Mercury can refer to several things.",
            "pageprops": {"disambiguation": ""},
        }]}}
        with mock.patch.object(research_agent.requests, "get", return_value=response):
            with self.assertRaisesRegex(ValueError, "No usable Wikipedia article"):
                research_agent.find_reference({"source_subject": "Mercury"})

    def test_research_rejects_a_quote_missing_from_the_evidence(self):
        sentence = "Archerfish can knock prey down from above the surface with a water jet."
        reference = {"title": "Archerfish", "url": "https://en.wikipedia.org/wiki/Archerfish",
                     "evidence": sentence}
        notes = {"core_fact": "Archerfish knock down prey with a water jet.", "source_excerpt": sentence}
        with mock.patch.object(research_agent, "find_reference", return_value=reference), \
                mock.patch.object(research_agent, "call_ai",
                                  side_effect=lambda prompt, response_parser: response_parser(json.dumps(notes))):
            result = research_agent.research_topic({"source_subject": "Archerfish"})
            self.assertEqual(result["reference"]["url"], reference["url"])
            notes["source_excerpt"] = "This fabricated quote does not appear in the article."
            with self.assertRaisesRegex(ValueError, "supporting sentence"):
                research_agent.research_topic({"source_subject": "Archerfish"})

    def test_new_topic_requires_reference_subject_and_only_matches_supplied_titles(self):
        chosen = {
            "chosen_topic": "A fish that spits",
            "suggested_title": "How this fish catches prey",
            "unique_angle": "A water jet as a hunting tool",
            "format": "long",
            "source_subject": "Archerfish",
            "related_short_title": "Invented example",
        }
        with mock.patch.object(topic_agent, "load_recent_chosen_topics", return_value=[]), \
                mock.patch.object(topic_agent, "call_ai",
                                  side_effect=lambda prompt, response_parser: response_parser(json.dumps(chosen))):
            result = topic_agent.ask_gemini_to_pick_best_topic([], ["Actual Short"])
            self.assertEqual(result["format"], "short")
            self.assertIsNone(result["related_short_title"])
            del chosen["source_subject"]
            with self.assertRaisesRegex(ValueError, "reference subject"):
                topic_agent.ask_gemini_to_pick_best_topic([])

    def test_short_keeps_video_through_second_six_with_close_up_replay(self):
        script = {
            "title": "A fish that spits",
            "sections": [
                {"label": "Hook", "narration": "Watch the water.", "visual_suggestion": "archerfish water jet"},
                {"label": "Payoff", "narration": "The jet hits the target.", "visual_suggestion": "jet reaches prey"},
                {"label": "Explanation", "narration": "A concentrated hit knocks insects off branches.",
                 "visual_suggestion": "insect above a pond"},
            ],
        }
        with mock.patch.object(script_agent, "call_ai",
                               side_effect=lambda prompt, response_parser: response_parser(json.dumps(script))):
            script = script_agent.generate_script({}, {}, "short")
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(media_agent, "MEDIA_DIR", temp), \
                mock.patch.object(media_agent, "search_pexels_video",
                                  side_effect=[None, "https://clip.test/action", "https://clip.test/explanation"]) as search, \
                mock.patch.object(media_agent, "download_file") as download:
            manifest = media_agent.fetch_media_for_script(script, "short", "portrait", [])
            self.assertEqual(manifest[0]["type"], "video")
            self.assertEqual(manifest[1]["file"], manifest[0]["file"])
            self.assertGreater(manifest[1]["zoom"], 1)
            self.assertEqual(search.call_args_list[1].kwargs["orientation"], "landscape")
            self.assertEqual(download.call_count, 2)
        durations = editor_agent.opening_visual_durations([1, 2, 20])
        self.assertEqual(durations[:2], [1.5, 4.5])
        self.assertAlmostEqual(sum(durations), 23)

    def test_optional_long_uses_distinct_clips_and_never_writes_a_skip_result(self):
        topic = {"related_short_title": "Earlier Short", "unique_angle": "Hunting demonstration"}
        research = {"core_fact": "The archerfish hunts with water.", "long_plan": {
            "angle": "Why the jet reaches the target as a single impact",
            "footage_queries": ["archerfish aiming", "archerfish firing", "archerfish catching prey"],
        }}
        with mock.patch.object(media_agent, "search_pexels_video", side_effect=["a", "b", "a"]):
            self.assertFalse(script_agent.long_plan_queries(topic, research))
        with mock.patch.object(media_agent, "search_pexels_video", side_effect=["a", "b", "c"]):
            queries = script_agent.long_plan_queries(topic, research)
        self.assertEqual(queries, research["long_plan"]["footage_queries"])
        with mock.patch.object(sys, "argv", ["script_agent.py", "long-if-ready"]), \
                mock.patch.object(script_agent, "load_latest_research",
                                  return_value={"topic": topic, "research": research}), \
                mock.patch.object(script_agent, "long_plan_queries", return_value=[]), \
                mock.patch.object(script_agent, "save_result") as save:
            self.assertIsNone(script_agent.run())
            save.assert_not_called()
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(media_agent, "MEDIA_DIR", temp), \
                mock.patch.object(media_agent, "search_pexels_video", side_effect=["a", "b", "c"]), \
                mock.patch.object(media_agent, "download_file") as download:
            long_script = {
                "required_footage_queries": queries,
                "sections": [{"label": f"Section {i}"} for i in range(3)],
            }
            manifest = media_agent.fetch_media_for_script(long_script, "long", "landscape", [])
            self.assertEqual([shot["query"] for shot in manifest], queries)
            self.assertEqual(download.call_count, 3)
