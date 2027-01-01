import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents"))
import channel_analytics as collector


class ChannelAnalyticsTests(unittest.TestCase):
    def test_inventory_includes_manual_upload_and_distinguishes_missing_metrics_from_zero(self):
        ids = [f"video-{index}" for index in range(50)]
        manual = "manual-upload"
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {"items": [{
            "id": collector.CHANNEL_ID,
            "snippet": {"title": "WildFactsDailyTV", "publishedAt": "2023-07-21T00:00:00Z"},
            "contentDetails": {"relatedPlaylists": {"uploads": "uploads-playlist"}},
            "statistics": {},
        }]}
        youtube.playlistItems.return_value.list.return_value.execute.side_effect = [
            {"items": [{"contentDetails": {"videoId": video_id}} for video_id in ids],
             "nextPageToken": "second-page"},
            {"items": [{"contentDetails": {"videoId": manual}}]},
        ]
        youtube.videos.return_value.list.return_value.execute.side_effect = [
            {"items": []},
            {"items": [{"id": manual, "snippet": {"title": "Archerfish", "publishedAt": "2026-12-01"},
                        "contentDetails": {"duration": "PT27S"}, "status": {"privacyStatus": "public"},
                        "statistics": {"viewCount": "0"}}]},
        ]

        def rows(_analytics, _start, _end, _metrics, **options):
            if options["dimensions"] == "day":
                return [{"day": "2026-12-04"}]
            if options["filters"] == "creatorContentType==SHORTS":
                return [{"video": manual}]
            if options["dimensions"] == "elapsedVideoTimeRatio":
                return [{"elapsedVideoTimeRatio": 0.01, "audienceWatchRatio": 1.1}]
            if options["filters"] == f"video=={manual}":
                return [{"video": manual, "views": 0, "engagedViews": 0}]
            return []

        now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        with patch.object(collector, "query_rows", side_effect=rows):
            report = collector.collect(youtube, Mock(), {}, now, 1, progress=Mock())

        self.assertEqual(report["coverage"]["video_count"], 51)
        self.assertEqual(report["coverage"]["latest_channel_day_returned"], "2026-12-04")
        self.assertEqual(report["videos"][manual]["format"], "shorts_confirmed_by_analytics")
        self.assertEqual(report["videos"][manual]["retention"]["points"], [[0.01, 1.1]])
        self.assertIsNone(report["videos"][ids[0]]["analytics"]["lifetime"])
        snapshot = report["history"]["2026-12-06"]["videos"]
        self.assertEqual(snapshot[manual], [0, 0, 0, None])
        self.assertEqual(snapshot[ids[0]], [None, None, None, None])

    def test_refresh_keeps_previous_curve_when_api_returns_no_data(self):
        video = {"metadata_status": "available", "published_at": "2026-12-01"}
        previous = {"videos": {"recent": {"retention": {
            "through": "2026-12-02", "status": "available", "points": [[0.01, 1.1]],
        }}}}
        with patch.object(collector, "query_rows", return_value=[]) as query:
            result = collector.read_retention(
                Mock(), {"recent": video}, previous, date(2023, 7, 20), date(2026, 12, 5), 1,
            )
            collector.read_retention(
                Mock(), {"recent": video}, previous, date(2023, 7, 20), date(2026, 12, 5), 1,
            )

        self.assertEqual(result["attempted"], 1)
        self.assertEqual(video["retention"]["points"], [[0.01, 1.1]])
        self.assertEqual(video["retention"]["latest_attempt"]["status"], "no_data_returned")
        query.assert_called_once()


if __name__ == "__main__":
    unittest.main()
