"""Offline failure and recovery drills. These tests never contact a YouTube account."""
import datetime as dt
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'agents'))
import _content_guard as guard
import _performance as performance
import _vision
import editor_agent as editor
import qa_agent as qa
import script_agent
import seo_agent
import upload_agent as upload
import voice_agent
import thumbnail_agent


def package(fmt):
    return dict(title_variants=[{'title': f'{fmt} otter discovery {i}', 'why': 'action'} for i in range(5)],
                recommended_title_index=2, description=fmt + ' story',
                tags=['otter', 'survival', 'tools'], hashtags=['#Otter'])


class Recovery(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = self.root = Path(temporary.name)
        folder = root / 'assets/final_videos'
        folder.mkdir(parents=True)
        self.start(patch.dict(os.environ, {'GITHUB_ACTIONS': '', 'WILDFACTS_TEST': '0',
                                           'PYTEST_CURRENT_TEST': ''}))
        self.start(patch.object(upload, 'PROJECT_ROOT', root))
        self.start(patch.object(seo_agent, 'ROOT', root))
        for name, path in [('SEO_DB_PATH','seo.json'), ('SCRIPTS_DB_PATH','scripts.json'),
                           ('QA_DB_PATH','qa_reports.json'), ('UPLOADS_DB_PATH','uploads.json'),
                           ('STATE_PATH','publish_state.json')]:
            self.start(patch.object(upload, name, root / 'database' / path))
        self.start(patch.object(upload, 'THUMBNAIL_PATH', root / 'image.jpg'))
        self.start(patch.object(upload, 'checkpoint'))
        self.auth = self.start(patch.object(upload, 'get_authenticated_service'))
        self.send = self.start(patch.object(upload, 'upload_video', side_effect=[
            ('test-short', 'mock:first'), ('test-long','mock:second')]))
        self.thumb = self.start(patch.object(upload, 'set_thumbnail'))
        self.source = {'topic': {'chosen_topic': 'Otter'}, 'research': {'claims': {'C1': 'test'}}}
        self.record = dict(timestamp='2027-01-01T00:00:00+00:00', run_id='test', topic_id='1',
                           topic=self.source['topic'], research_id=guard.fingerprint(self.source))
        for fmt in ['short', 'long']:
            self.record[fmt+'_script'] = {'sections':[{'narration':fmt + ' story'}]}
            path = folder / f'final_{fmt}.mp4'
            path.write_bytes(fmt.encode())
            guard.save_proof(root, self.record, fmt, path, 'render')
        upload.THUMBNAIL_PATH.write_bytes(b'thumbnail')
        guard.save_proof(root,self.record,'long',upload.THUMBNAIL_PATH,'thumbnail')
        guard.append_record(root/'database/research.json',self.source)
        guard.append_record(upload.SCRIPTS_DB_PATH,self.record)
        self.qa = dict(script_timestamp=self.record['timestamp'], passed=True,
                       video_sha256={fmt:guard.file_sha256(folder / f'final_{fmt}.mp4')
                                     for fmt in ['short','long']},
                       bindings={fmt:guard.binding(self.record,fmt) for fmt in ['short','long']})
        guard.append_record(upload.QA_DB_PATH,self.qa)
        with patch.object(seo_agent, 'generate', side_effect=[package('short'),package('long')]):
            self.metadata = seo_agent.run()

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_two_formats_do_not_share_metadata(self):
        upload.run()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args_list[0].args[2], 'short otter discovery 2 #Shorts')
        self.assertIn('long story',self.send.call_args_list[1].args[3])
        self.assertNotIn('short',self.send.call_args_list[1].args[3])
        self.assertEqual(upload.run(), {})
        self.assertEqual(self.send.call_count, 2)

    def test_partial_pair_only_sends_remaining_long(self):
        guard.append_record(upload.UPLOADS_DB_PATH, dict(format='short', video_id='done',
                             script_timestamp=self.record['timestamp'],video_sha256=self.qa['video_sha256']['short']))
        self.assertEqual(list(upload.run()), ['long'])
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[2], 'long otter discovery 2')

    def test_no_duplicate_after_accepted_but_log_fails(self):
        with patch.object(upload,'log_upload',side_effect=OSError('disk')):
            with self.assertRaises(OSError):
                upload.run()
        row = guard.latest(upload.STATE_PATH)
        self.assertEqual((row['status'],row['video_id']),('accepted','test-short'))
        with self.assertRaisesRegex(RuntimeError,'Reconcile'):
            upload.run()
        self.send.assert_called_once()

    def test_no_duplicate_on_ambiguous_response(self):
        self.send.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            upload.run()
        with self.assertRaisesRegex(RuntimeError,'Reconcile'):
            upload.run()
        self.send.assert_called_once()

    def test_durable_intent_required(self):
        upload.checkpoint.side_effect = RuntimeError('push failed')
        with self.assertRaises(RuntimeError):
            upload.run()
        self.send.assert_not_called()

    def test_thumbnail_failure_never_reinserts_video(self):
        self.thumb.side_effect = OSError('offline')
        with self.assertRaises(OSError):
            upload.run()
        self.assertEqual(guard.latest(upload.STATE_PATH)['status'], 'thumbnail_pending')
        self.assertEqual(upload.run(), {})
        self.assertEqual(self.send.call_count, 2)

    def test_relabelled_record_or_tamper_fails_before_auth(self):
        self.metadata['formats']['long'] = self.metadata['formats']['short']
        guard.append_record(upload.SEO_DB_PATH,self.metadata)
        with self.assertRaises(ValueError):
            upload.run()
        self.auth.assert_not_called()

    def test_tampered_research_and_stale_thumbnail(self):
        guard.append_record(self.root/'database/research.json',dict(self.source, timestamp='other'))
        with self.assertRaises(ValueError):
            seo_agent.run()
        upload.THUMBNAIL_PATH.write_bytes(b'unrelated')
        with self.assertRaises(ValueError):
            upload.run()
        self.auth.assert_not_called()

    def test_corrupt_history_is_preserved(self):
        path = upload.SEO_DB_PATH
        path.write_text('[truncated')
        with self.assertRaises(ValueError):
            guard.append_record(path, {'new':True})
        self.assertEqual(path.read_text(),'[truncated')


class ProductionChecks(unittest.TestCase):
    def test_drivers_for_quality(self):
        with self.assertRaises(ValueError):
            voice_agent.validate_timing(40,[],90,'short')
        with self.assertRaises(ValueError):
            editor.build_section_clip({'file':None,'type':None},3,(16,16),'unused',1)
        with self.assertRaises(ValueError):
            guard.validate_seo(dict(package('long'),recommended_title_index=True))
        with self.assertRaises(ValueError):
            script_agent.validate_script({'sections':[]},{'claims':{'C1':'quote'}},'short')

    def test_vision_must_match_every_scene(self):
        with patch.object(_vision,'frame',return_value='fake'), patch.object(_vision,'review',return_value={'shots':[]}):
            with self.assertRaises(ValueError):
                _vision.position_subjects({'sections':[{'narration':'dive','visual_suggestion':'otter'}]},
                    [{'section':1,'file':'x','type':'video','seconds':5}],'otter')

    def test_growth_is_the_change_between_observations(self):
        now = dt.datetime.now(dt.timezone.utc)
        row = {'timestamp':(now-dt.timedelta(hours=2)).isoformat(),
               'candidates_considered':[dict(video_id='a',views=1000)]}
        videos = performance.growth_deltas([dict(video_id='a',views=1020,title='otter'),
                                             dict(video_id='b',views=500,title='owl')], [row], now)
        self.assertEqual(videos[0]['growth_per_hour'],10)
        self.assertIsNone(videos[1]['growth_per_hour'])
        topic = dict(source_subject='otter',pillar='abilities',footage_confidence=.8,wildlife=True)
        self.assertLess(performance.score_topic(topic,videos,[])['coverage'],100)
        with self.assertRaises(ValueError):
            performance.choose([topic],videos,[],[topic])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg required')
    def test_real_both_aspect_ratios_speech_sync_and_black_detection(self):
        def ff(*args):
            subprocess.run(['ffmpeg','-v','error','-y',*args],capture_output=True,check=True,timeout=60)
        with tempfile.TemporaryDirectory() as temp, patch.object(editor,'OUTPUT_DIR',temp):
            video = str(Path(temp)/'clip.mp4')
            audio = str(Path(temp)/'voice.mp3')
            ff('-f','lavfi','-i','testsrc2=s=480x320:d=3:r=12','-c:v','libx264',video)
            ff('-f','lavfi','-i','sine=duration=3',audio)
            cues = [[0,.7,'See'],[1,1.8,'the'],[2,2.8,'otter']]
            for fmt in ['short','long']:
                out, _ = editor.assemble_video({'sections':[{'label':'Hook','narration':'See the otter'}]},
                    [dict(type='video',file=video,section=1,center=[.6,.3])],audio,fmt,cues)
                issues = []
                duration=qa.check_streams_and_resolution(out,fmt,issues)
                self.assertAlmostEqual(duration,3,delta=.25)
                self.assertFalse(issues)
            bad = str(Path(temp)/'bad.mp4')
            ff('-f','lavfi','-i','color=blue:s=320x180:d=4:r=10,tpad=stop_duration=1:color=black',bad)
            issues=[]
            qa.check_black_screen_ratio(bad,'short',5,issues)
            self.assertTrue(issues)
