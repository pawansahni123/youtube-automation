"""Exercise the manual standalone path without tokens, generation or publication."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'agents'))
from _content_guard import active_formats
import research_agent
import script_agent
import topic_agent


@patch.dict(os.environ, {'WILDFACTS_FORMAT':'long', 'GITHUB_RUN_ID':'standalone'})
class StandaloneLong(unittest.TestCase):
    def test_workflow_is_manual_and_uses_long_script_only(self):
        workflow = (ROOT / '.github/workflows/only_long.yml').read_text(encoding='utf-8')
        self.assertIn('name: Only Long', workflow)
        self.assertIn('workflow_dispatch:', workflow)
        self.assertIn('WILDFACTS_FORMAT: long', workflow)
        self.assertNotIn('cron:', workflow)
        self.assertNotIn('long-if-ready', workflow)
        steps = [line.split('python agents/')[1].strip() for line in workflow.splitlines()
                 if 'python agents/' in line]
        self.assertEqual(steps, ['upload_agent.py --preflight','topic_agent.py','research_agent.py',
            'script_agent.py long','voice_agent.py','media_agent.py','editor_agent.py','qa_agent.py',
            'thumbnail_agent.py','seo_agent.py','upload_agent.py'])

    def test_mixed_and_short_records_rejected(self):
        for long in (None, {'title':'Long'}):
            with self.assertRaises(ValueError):
                active_formats({'long_script': long, 'short_script': {'title':'Short'}})

    def test_no_short_is_required(self):
        choice = dict(wildlife=True, pillar='intelligence', footage_confidence=.9,
                      source_subject='Sea otter', chosen_topic='Otter tools',
                      unique_angle='Tool use', suggested_title='How otters use rocks')
        candidate = dict(title='Sea otter', channel='A', velocity_score=1, matched_keyword='animals')
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(topic_agent, 'DB_PATH', str(Path(tmp)/'database/topics.json')), \
                patch.object(topic_agent, 'UPLOADS_DB_PATH', str(Path(tmp)/'database/uploads.json')), \
                patch.object(topic_agent, 'load_short_examples') as short, \
                patch.object(topic_agent, 'collect_trending_candidates', return_value=[candidate]), \
                patch.object(topic_agent, 'call_ai', side_effect=lambda prompt,response_parser:
                             response_parser(json.dumps({'options':[choice]}))):
            topic = topic_agent.run()['chosen']
            short.assert_not_called()
        self.assertEqual(topic['format'],'long')
        self.assertIsNone(topic['related_short_title'])

        sentences = ['Sea otters can use tools to help them open their food.',
                     'An otter can use a rock while resting on its back.',
                     'Sea otters can use rocks to break open hard shells.']
        ref = {'url':'https://example.org/otter', 'evidence':' '.join(sentences)}
        response = dict(ids=['S1','S2','S3'], angle='How do they open shells?',
                        footage_queries=['otter swimming','otter feeding','otter resting'])
        with patch.object(research_agent,'find_reference',return_value=ref), \
                patch.object(research_agent, 'call_ai', side_effect=lambda prompt,response_parser:
                             response_parser(json.dumps(response))):
            notes = research_agent.research_topic(topic)
            self.assertEqual(notes['claims']['C2']['quote'], sentences[1])
            response['ids'] = ['S1','S2','S999']
            with self.assertRaises(ValueError):
                research_agent.research_topic(topic)
        record = dict(topic=topic, research=notes)
        with patch.object(sys,'argv',['script_agent.py','long']), \
                patch.object(script_agent, 'load_latest_research', return_value=record), \
                patch.object(script_agent, 'long_plan_queries') as follow_up, \
                patch.object(script_agent, 'generate_script',return_value={'sections':[{}, {}, {}]}) as generate, \
                patch.object(script_agent,'load_history',return_value=[]), \
                patch.object(script_agent,'editorial_review'), \
                patch.object(script_agent, 'save_result') as save:
            script_agent.run()
            follow_up.assert_not_called()
            generate.assert_called_once_with(topic,notes,'long')
            self.assertIsNone(save.call_args.args[2])
            self.assertEqual(save.call_args.args[3]['required_footage_queries'], response['footage_queries'])
            topic['run_id'] = 'earlier'
            with self.assertRaises(ValueError):
                script_agent.run()
