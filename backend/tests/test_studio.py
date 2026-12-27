import copy
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import Studio, Handler, Conflict, atomic_json, fingerprint, duration

DESKTOP = Path(__file__).resolve().parents[2]
# The engine as the app ships it (npm run stage).
ENGINE = DESKTOP / 'build/engine'
RAW = {'source_name':'测试 source', 'content':'第一段是 GUI 保存的新文稿。\n第二段讲述事情的发展。', 'total_length':38,
       'video_titles':['测试视频'], 'cover_titles':['封面'], 'cover_subtitles':['副标题'], 'golden_quotes':['开场金句']}
SCRIPT = {'actual_segments':2, 'video_titles':['测试视频'], 'segments':[{'index':i,'content':f'第{i}段的内容。','length':8,'estimated_duration':1.0,'visualizer':'image'} for i in [1,2]]}

def recording(path):
    with wave.open(str(path),'wb') as wav:
        wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(16000);wav.writeframes(b'\0\0'*16000)

class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.engine=Path(self.temp.name)/'引擎 with spaces'
        (self.engine/'core/pipeline').mkdir(parents=True)
        (self.engine/'core/pipeline/steps.py').write_text('')
        (self.engine/'config.example.yaml').write_text('global:\n  opening_quote: false\n')
        self.studio=self.open()
        self.p=self.studio.workspace/'测试 production'
        for folder in ['text','images','voice']:(self.p/folder).mkdir(parents=True)
        atomic_json(self.p/'text/raw.json',copy.deepcopy(RAW))
        atomic_json(self.p/'text/script.json',copy.deepcopy(SCRIPT))
        atomic_json(self.p/'text/mini_summary.json',{'summary':'上下文'})
        for i in [1,2]:
            (self.p/f'images/segment_{i}.png').write_bytes(b'visual')
            recording(self.p/f'voice/voice_{i}.wav')
    def open(self):
        """The service as the app starts it: read-only engine, user data, default projects folder."""
        return Studio(self.engine, Path(self.temp.name)/'用户 data', Path(self.temp.name)/'Grist')
    def tearDown(self): self.temp.cleanup()
    def test_system_check_finds_the_browser_library_folder(self):
        modules=self.engine.parent/'runtime/motion/node_modules'
        status=lambda:{c['name']:c for c in self.studio.components()}['Browser libraries']
        from unittest.mock import patch
        with patch.dict(os.environ,{'AIGC_MOTION_MODULES':str(modules)}):
            for package in ['puppeteer-core','three']:
                (modules/package).mkdir(parents=True);(modules/package/'package.json').write_text('{}')
            self.assertIsNone(status()['path'])
            (modules/'gsap').mkdir();(modules/'gsap/package.json').write_text('{}')
            self.assertEqual((status()['path'],status()['bundled']),(str(modules),True))
    def test_default_music_is_dropped_when_the_track_is_not_bundled(self):
        (self.engine/'config.example.yaml').write_text('step5:\n  bgm_filename: Theme.mp3\n')
        self.assertIsNone(self.studio.defaults()['step5']['bgm_filename'])
        (self.engine/'music').mkdir();(self.engine/'music/Theme.mp3').write_bytes(b'mp3')
        self.assertEqual(self.studio.defaults()['step5']['bgm_filename'],'Theme.mp3')
    def test_project_and_media_paths_are_confined(self):
        for name in ['../escape','/tmp/escape','测试 production/../other']:
            with self.assertRaises(ValueError):self.studio.project(name)
    def test_polling_does_not_change_revision(self):
        self.assertEqual(self.studio.detail(self.p.name)['revision'],self.studio.detail(self.p.name)['revision'])
    def test_different_projects_generate_concurrently_without_sharing_outputs(self):
        from unittest.mock import patch
        import shutil
        other = self.studio.workspace/'Second project'
        shutil.copytree(self.p, other)
        with patch('server.subprocess.Popen') as spawn, patch('server.threading.Thread'):
            first = self.studio.run_job(self.p.name, {'step':'4','mode':'segments','batch':'all'})
            second = self.studio.run_job(other.name, {'step':'4','mode':'segments','batch':'all'})
            requests = [json.loads(call.args[0][-1]) for call in spawn.call_args_list]
            self.assertNotEqual(first['id'], second['id'])
            self.assertEqual([r['project'] for r in requests], [str(self.p), str(other)])
            self.assertTrue(self.studio.busy(self.p.name))
            self.assertTrue(self.studio.busy(other.name))
            with self.assertRaises(Conflict):
                self.studio.run_job(self.p.name, {'step':'4','mode':'segments','batch':'all'})
    def test_interactive_sessions_are_independent_between_projects(self):
        from unittest.mock import patch
        import shutil
        other = self.studio.workspace/'Second project'
        shutil.copytree(self.p, other)
        with patch('context.prepare', side_effect=[{'id':'session-one', 'agent':'claude'}, {'id':'session-two', 'agent':'agy'}]):
            self.studio.prepare_agent(self.p.name, {'step':'1'})
            self.studio.prepare_agent(other.name, {'step':'1'})
        self.assertEqual(self.studio.state(self.p)['agent_active']['launch'], 'session-one')
        self.assertEqual(self.studio.state(other)['agent_active']['launch'], 'session-two')
        with self.assertRaises(Conflict): self.studio.prepare_agent(self.p.name, {'step':'1'})
    def test_save_preserves_revision_and_invalidates_dependents(self):
        d=self.studio.detail(self.p.name);value=copy.deepcopy(RAW);value['content']='GUI 新版本。'
        after=self.studio.save(self.p.name,{'kind':'raw','value':value,'expected_hash':d['hashes']['raw']})
        # Recordings and visuals follow the manuscript only through new segments.
        self.assertIn('2',after['state']['stale']);self.assertNotIn('3',after['state']['stale']);self.assertNotIn('4',after['state']['stale'])
        event=after['state']['events'][0]
        self.assertEqual(json.loads((self.p/'.studio/history'/event['id']/'text/raw.json').read_text())['content'],RAW['content'])
        restored=self.studio.restore(self.p.name,{'revision':event['id']})
        self.assertEqual(restored['raw']['content'],RAW['content'])
    def test_concurrent_editor_conflict_keeps_external_output(self):
        d=self.studio.detail(self.p.name);changed=copy.deepcopy(RAW);changed['content']='外部 agent 版本'
        atomic_json(self.p/'text/raw.json',changed)
        with self.assertRaises(Conflict):self.studio.save(self.p.name,{'kind':'raw','value':RAW,'expected_hash':d['hashes']['raw']})
        self.assertEqual(json.loads((self.p/'text/raw.json').read_text())['content'],changed['content'])
    def test_saved_choices_preserve_alternatives_and_restore_previous_choices(self):
        d = self.studio.detail(self.p.name)
        value = copy.deepcopy(RAW)
        choices = {'video_titles': 2, 'cover_titles': 1, 'cover_subtitles': 2, 'golden_quotes': 1}
        for field in choices:
            value[field] = [f'{field} 原选项', f'{field} 第二项\n保留换行', f'{field} 第三项']
        after = self.studio.save(self.p.name, {'kind': 'raw', 'value': value, 'selections': choices, 'expected_hash': d['hashes']['raw']})
        for field, index in choices.items():
            self.assertEqual(after['raw'][field][0], value[field][index])
            self.assertCountEqual(after['raw'][field], value[field])
        self.assertEqual(self.studio.detail(self.p.name)['raw'], after['raw'])
        # Titles, cover text and quotes reach the segments without segmenting again.
        self.assertNotIn('2', after['state']['stale'])
        self.assertIn('6', after['state']['stale'])
        for field, index in choices.items():
            self.assertEqual(after['script'][field][0], value[field][index])
        self.assertEqual([s['content'] for s in after['script']['segments']], [s['content'] for s in SCRIPT['segments']])
        restored = self.studio.restore(self.p.name, {'revision': after['state']['events'][0]['id']})
        for field in choices:
            self.assertEqual(restored['raw'][field], RAW[field])
            self.assertEqual(restored['script'].get(field), SCRIPT.get(field))
    def test_invalid_or_empty_selected_candidates_do_not_save(self):
        d = self.studio.detail(self.p.name)
        invalid = [{'video_titles': 1}, {'cover_titles': -1}, {'golden_quotes': True}, {'cover_subtitles': None}, {'unknown': 0}, []]
        for choices in invalid:
            with self.subTest(choices=choices), self.assertRaises(ValueError):
                self.studio.save(self.p.name, {'kind': 'raw', 'value': copy.deepcopy(RAW), 'selections': choices, 'expected_hash': d['hashes']['raw']})
        blank = copy.deepcopy(RAW); blank['video_titles'] = ['   ']
        with self.assertRaisesRegex(ValueError, 'selected candidate cannot be empty'):
            self.studio.save(self.p.name, {'kind': 'raw', 'value': blank, 'expected_hash': d['hashes']['raw']})
        self.assertEqual(fingerprint(self.p/'text/raw.json'), d['hashes']['raw'])
        self.assertFalse(self.studio.state(self.p)['events'])
    def test_empty_optional_candidate_groups_can_be_saved(self):
        d = self.studio.detail(self.p.name)
        value = copy.deepcopy(RAW); value['cover_subtitles'] = []; value['golden_quotes'] = []
        after = self.studio.save(self.p.name, {'kind': 'raw', 'value': value, 'selections': {'cover_subtitles': None, 'golden_quotes': None}, 'expected_hash': d['hashes']['raw']})
        self.assertEqual(after['raw']['cover_subtitles'], [])
        self.assertEqual(after['raw']['golden_quotes'], [])
    def test_first_writing_draft_saves_without_a_manuscript_and_can_start_writing(self):
        from unittest.mock import patch
        created = self.studio.create({'name': 'First writing draft'})
        project_id = created['id']
        before = self.studio.detail(project_id)
        value = {**copy.deepcopy(RAW), 'source_name': '', 'content': ' \n ', 'video_titles': ['Draft title']}
        after = self.studio.save(project_id, {'kind': 'raw', 'value': value, 'expected_hash': before['hashes']['raw']})
        self.assertEqual(after['raw']['content'], '')
        self.assertEqual(after['raw']['total_length'], 0)
        self.assertEqual(after['raw']['video_titles'], ['Draft title'])
        self.assertFalse(after['ready']['1'])
        self.assertFalse(after['state']['stale'])
        self.assertEqual(self.open().detail(project_id)['raw'], after['raw'])
        with self.assertRaisesRegex(Conflict, 'manuscript before generating segments'):
            self.studio.run_job(project_id, {'step': '2'})
        with patch('context.prepare', return_value={'id': 'first-writing-session', 'agent': 'agy'}):
            self.studio.prepare_agent(project_id, {'step': '1'})
        self.assertEqual(self.studio.state(self.studio.project(project_id))['agent_active']['step'], '1')
    def test_first_writing_draft_accepts_missing_content_then_a_complete_manuscript(self):
        project_id = self.studio.create({'name': 'Draft to manuscript'})['id']
        value = copy.deepcopy(RAW); value.pop('content')
        draft = self.studio.save(project_id, {'kind': 'raw', 'value': value, 'expected_hash': ''})
        self.assertFalse(draft['ready']['1'])
        ready = self.studio.save(project_id, {'kind': 'raw', 'value': copy.deepcopy(RAW), 'expected_hash': draft['hashes']['raw']})
        self.assertTrue(ready['ready']['1'])
        self.assertEqual(ready['raw']['content'], RAW['content'])
    def test_empty_draft_cannot_erase_existing_manuscript_or_segmented_narration(self):
        before = self.studio.detail(self.p.name)
        value = {**copy.deepcopy(RAW), 'content': ''}
        with self.assertRaisesRegex(ValueError, 'manuscript cannot be empty'):
            self.studio.save(self.p.name, {'kind': 'raw', 'value': value, 'expected_hash': before['hashes']['raw']})
        self.assertEqual(fingerprint(self.p/'text/raw.json'), before['hashes']['raw'])
        (self.p/'text/raw.json').unlink()
        with self.assertRaisesRegex(ValueError, 'manuscript cannot be empty'):
            self.studio.save(self.p.name, {'kind': 'raw', 'value': value, 'expected_hash': ''})
        self.assertFalse((self.p/'text/raw.json').exists())
        self.assertEqual(fingerprint(self.p/'text/script.json'), before['hashes']['script'])
    def test_first_writing_draft_rejects_non_text_content(self):
        project_id = self.studio.create({'name': 'Invalid draft'})['id']
        for content in [None, [], {}, 0]:
            with self.subTest(content=content), self.assertRaisesRegex(ValueError, 'manuscript cannot be empty'):
                self.studio.save(project_id, {'kind': 'raw', 'value': {**copy.deepcopy(RAW), 'content': content}, 'expected_hash': ''})
    def test_new_recording_outdates_only_assembly(self):
        # Visuals come from the segment text; assembly fits each one, motion clips included, to its recording.
        script=copy.deepcopy(SCRIPT);script['segments'][1]['visualizer']='hf';atomic_json(self.p/'text/script.json',script)
        self.studio.detail(self.p.name)
        recording(self.p/'voice/voice_2.wav')
        stale=self.studio.detail(self.p.name)['state']['stale']
        self.assertEqual(sorted(stale),['5'])
        for indices in ([1,2],None,[0]):
            state={'stale':{},'reviewed':{}};self.studio.invalidate(state,'3',indices,project=self.p)
            self.assertEqual(sorted(state['stale']),['5'])
    def test_malformed_agent_output_releases_edit_lock(self):
        state=self.studio.state(self.p);state['agent_active']={'step':'1','indices':[]};self.studio.persist(self.p,state)
        (self.p/'text/raw.json').write_text('{incomplete')
        result=self.studio.finish_agent(self.p.name,{})
        self.assertIn('warning',result);self.assertNotIn('agent_active',result['state']);self.assertFalse(result['ready']['1'])
    def agent_started(self):
        state=self.studio.state(self.p);state['agent_active']={'step':'1','indices':[],'raw_before':fingerprint(self.p/'text/raw.json')};self.studio.persist(self.p,state)
    def test_writing_agent_manuscript_saved_under_output_is_moved_to_text(self):
        self.agent_started();(self.p/'text/raw.json').unlink()
        legacy=self.p/'output/测试/text';legacy.mkdir(parents=True);raw=copy.deepcopy(RAW);raw['content']='旧路径里的新文稿。';raw['total_length']=len(raw['content']);atomic_json(legacy/'raw.json',raw)
        result=self.studio.finish_agent(self.p.name,{})
        self.assertIsNone(result['warning']);self.assertEqual(json.loads((self.p/'text/raw.json').read_text())['content'],'旧路径里的新文稿。')
        self.assertTrue(result['ready']['1'])
    def test_writing_agent_miscounted_length_is_corrected(self):
        self.agent_started();raw=copy.deepcopy(RAW);raw['content']='模型数错了字数。';raw['total_length']=999;atomic_json(self.p/'text/raw.json',raw)
        result=self.studio.finish_agent(self.p.name,{})
        self.assertIsNone(result['warning']);self.assertEqual(result['raw']['total_length'],len('模型数错了字数。'))
    def test_writing_agent_with_combined_candidates_is_rejected(self):
        self.agent_started();raw=copy.deepcopy(RAW);raw['video_titles']='标题一\n标题二';atomic_json(self.p/'text/raw.json',raw)
        self.assertIsNotNone(self.studio.finish_agent(self.p.name,{})['warning'])
    def test_writing_agent_is_told_where_to_save_everything(self):
        (self.engine/'prompts').mkdir()
        for name in ['agent_rules.md','step1_agent.md']:(self.engine/'prompts'/name).write_text((DESKTOP/'engine/prompts'/name).read_text(),encoding='utf-8')
        skill=self.engine/'skills/step1/sample_writer';skill.mkdir(parents=True);(skill/'SKILL.md').write_text('---\nname: sample_writer\ndescription: 测试\n---\n正文',encoding='utf-8')
        studio=self.open()
        # The default writing skill is not the sample one this test installs.
        state=studio.state(self.p);state['settings']['step1']={'writing_mode':'direct','agent_skill':'sample_writer'};studio.persist(self.p,state)
        launch=studio.prepare_agent(self.p.name,{'step':'1'})
        prompt=Path(launch['context']).read_text(encoding='utf-8')
        self.assertEqual(launch['cwd'],str(self.p))
        for expected in [str(self.p/'text/raw.json'),str(self.p/'text'),'中间文件只放在','`python`']:self.assertIn(expected,prompt)
        self.assertTrue(Path(launch['context']).resolve().is_relative_to((self.p/'.studio/agent').resolve()))
    def test_dead_agent_lease_recovers_on_restart(self):
        state=self.studio.state(self.p);state['agent_active']={'step':'4','indices':[1]};self.studio.persist(self.p,state)
        restarted=self.open()
        self.assertFalse(restarted.busy(self.p.name));self.assertIn('4',restarted.state(self.p)['stale'])
    def test_restart_creates_new_project(self):
        source=self.engine/'source.txt';source.write_text('source')
        new=self.studio.create({'name':'Another','source':str(source),'settings':{}})
        self.assertNotEqual(new['id'],self.p.name);self.assertTrue((self.p/'text/raw.json').exists())
    def test_direct_project_and_restart_need_no_source(self):
        new = self.studio.create({'name': '自由写作'})
        p = self.studio.project(new['id'])
        self.assertEqual(self.studio.state(p)['source'], '')
        self.assertEqual(self.studio.writing_options(self.studio.state(p))['mode'], 'direct')
        settings = {'step1': {'writing_mode': 'direct', 'agent_skill': 'custom'}, 'step3': {'voice': 'chosen'}}
        self.studio.persist(p, {**self.studio.state(p), 'source': '/no-longer-existing/old-source.txt', 'settings': settings})
        restarted = self.studio.restart(p.name, {})
        self.assertEqual(self.studio.state(self.studio.project(restarted['id']))['settings'], settings)
        self.assertTrue((self.p/'text/raw.json').exists())
    def test_opening_switch_persists_and_preserves_candidates_and_segment_media(self):
        before = self.studio.detail(self.p.name)
        state = before['state']; state['settings'] = {'global': {'opening_quote': True, 'other_option': 'keep'}, 'step3': {'voice': 'chosen'}}
        state['reviewed'] = {s: 'reviewed' for s in ['1','2','3','4','5','6']}
        self.studio.persist(self.p, state)
        assets = [self.p/'images/segment_1.png', self.p/'voice/voice_1.wav']
        hashes = [fingerprint(p) for p in assets]
        after = self.studio.set_opening(self.p.name, {'enabled': False, 'expected': True})
        self.assertFalse(after['state']['settings']['global']['opening_quote'])
        self.assertEqual(after['raw']['golden_quotes'], RAW['golden_quotes'])
        self.assertEqual(after['hashes'], before['hashes'])
        self.assertEqual(hashes, [fingerprint(p) for p in assets])
        self.assertEqual(set(after['state']['stale']), {'5'})
        self.assertNotIn('5', after['state']['reviewed'])
        self.assertEqual(after['state']['reviewed']['3'], 'reviewed')
        self.assertEqual(after['state']['settings']['global']['other_option'], 'keep')
        self.assertEqual(after['state']['settings']['step3']['voice'], 'chosen')
        reopened = self.open()
        self.assertFalse(reopened.state(self.p)['settings']['global']['opening_quote'])
        self.assertTrue(reopened.detail(self.p.name)['ready']['3'])
        self.assertTrue(reopened.detail(self.p.name)['ready']['4'])
        self.assertFalse(reopened.set_opening(self.p.name, {'enabled': True, 'expected': False})['ready']['3'])
    def test_excluded_opening_does_not_block_body_but_keeps_its_stale_scope(self):
        state = self.studio.state(self.p); state['settings'] = {'global': {'opening_quote': True}}
        state['stale'] = {'3': {'reason':'Opening narration edit','segments':[0]}, '4': {'reason':'Visual edit','segments':[0,2]}}
        self.studio.persist(self.p, state)
        disabled = self.studio.set_opening(self.p.name, {'enabled': False})['state']
        self.assertNotIn('3', disabled['stale'])
        self.assertEqual(disabled['stale']['4']['segments'], [2])
        enabled = self.studio.set_opening(self.p.name, {'enabled': True})['state']
        self.assertEqual(enabled['stale']['3']['segments'], [0])
        self.assertEqual(enabled['stale']['4']['segments'], [0,2])
    def test_opening_switch_rejects_conflicts_running_agents_and_invalid_values(self):
        with self.assertRaises(Conflict): self.studio.set_opening(self.p.name, {'enabled': True, 'expected': True})
        for value in [None, 'false', 0]:
            with self.assertRaises(ValueError): self.studio.set_opening(self.p.name, {'enabled': value})
        state = self.studio.state(self.p); state['agent_active'] = {'step': '1'}; self.studio.persist(self.p, state)
        with self.assertRaises(Conflict): self.studio.set_opening(self.p.name, {'enabled': True})
    def test_document_mode_still_requires_existing_source(self):
        for source in ['', str(self.engine/'missing.txt')]:
            with self.assertRaisesRegex(ValueError, 'does not exist'):
                self.studio.create({'source': source, 'settings': {'step1': {'writing_mode': 'source'}}})
        source = self.engine/'source.txt'; source.write_text('input')
        new = self.studio.create({'source': str(source)})
        self.assertEqual(self.studio.writing_options(self.studio.state(self.studio.project(new['id'])))['mode'], 'source')
    def test_writing_setup_preserves_outputs_other_settings_and_review(self):
        state = self.studio.state(self.p)
        state['settings'] = {'step3': {'voice': 'chosen'}, 'step1': {'other_option': 'keep'}}
        state['reviewed']['1'] = 'reviewed'; self.studio.persist(self.p, state)
        before = self.studio.detail(self.p.name)
        previous = self.studio.writing_options(before['state'])
        options = {**previous, 'mode': 'source', 'source': str(self.engine/'source.txt')}
        after = self.studio.save_writing(self.p.name, {'options': options, 'expected': previous})
        self.assertEqual(after['hashes'], before['hashes'])
        self.assertEqual(after['state']['reviewed'], before['state']['reviewed'])
        self.assertEqual(after['state']['stale'], before['state']['stale'])
        self.assertEqual(after['state']['settings']['step3'], {'voice': 'chosen'})
        self.assertEqual(after['state']['settings']['step1']['other_option'], 'keep')
        reopened = self.open()
        self.assertEqual(reopened.writing_options(reopened.state(self.p)), options)
        with self.assertRaises(Conflict):
            reopened.save_writing(self.p.name, {'options': previous, 'expected': previous})
        state = reopened.state(self.p); state['agent_active'] = {'step': '1'}; reopened.persist(self.p, state)
        with self.assertRaises(Conflict):
            reopened.save_writing(self.p.name, {'options': options})
    def test_unexpected_job_exit_becomes_failed(self):
        process=subprocess.Popen([sys.executable,'-c','pass'],stdout=subprocess.PIPE,text=True)
        job={'id':'test','project':self.p.name,'step':'3','status':'running','log':[],'result':None}
        self.studio.observe_job(job,process);self.assertEqual(job['status'],'failed')
    def test_partial_regeneration_does_not_clear_other_stale_outputs(self):
        state=self.studio.state(self.p);state['stale']['3']={'reason':'Script edit','segments':[1,2]};self.studio.persist(self.p,state)
        process=subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":true}\')'],stdout=subprocess.PIPE,text=True)
        job={'id':'test','project':self.p.name,'step':'3','status':'running','log':[],'result':None,'scope':[1],'opening':False}
        self.studio.observe_job(job,process)
        self.assertEqual(self.studio.state(self.p)['stale']['3']['segments'],[2])
    def test_failed_job_that_changed_nothing_keeps_the_step_current(self):
        self.studio.detail(self.p.name);state=self.studio.state(self.p);state['stale']={};self.studio.persist(self.p,state)
        process=subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":false}\')'],stdout=subprocess.PIPE,text=True)
        job={'id':'test','project':self.p.name,'step':'3','status':'running','log':[],'result':None,'scope':None,'opening':True}
        self.studio.observe_job(job,process)
        self.assertEqual(job['status'],'failed');self.assertEqual(self.studio.detail(self.p.name)['state']['stale'],{})
    def test_opening_only_recording_outdates_only_assembly(self):
        self.studio.detail(self.p.name);state=self.studio.state(self.p);state['stale']={};self.studio.persist(self.p,state)
        recording(self.p/'voice/opening.wav');(self.p/'voice/字幕.srt').write_text('1\n')
        process=subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":true}\')'],stdout=subprocess.PIPE,text=True)
        job={'id':'test','project':self.p.name,'step':'3','status':'running','log':[],'result':None,'scope':[],'opening':True}
        self.studio.observe_job(job,process)
        stale=self.studio.detail(self.p.name)['state']['stale']
        self.assertEqual(sorted(stale),['5'])
    def test_subtitle_file_belongs_to_no_segment(self):
        self.studio.detail(self.p.name);state=self.studio.state(self.p);state['stale']={};self.studio.persist(self.p,state)
        (self.p/'voice/字幕.srt').write_text('changed\n')
        self.assertEqual(self.studio.detail(self.p.name)['state']['stale'],{})
    def test_pipeline_managed_rewrite_does_not_invalidate_its_own_step(self):
        self.studio.detail(self.p.name)
        raw=copy.deepcopy(RAW);raw['created_time']=None;atomic_json(self.p/'text/raw.json',raw)
        process=subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":true}\')'],stdout=subprocess.PIPE,text=True)
        job={'id':'test','project':self.p.name,'step':'2','status':'running','log':[],'result':None}
        self.studio.observe_job(job,process)
        self.assertNotIn('2',self.studio.detail(self.p.name)['state']['stale'])
    def test_noop_writing_session_keeps_downstream_current(self):
        state=self.studio.state(self.p);state['agent_active']={'step':'1','indices':[],'raw_before':fingerprint(self.p/'text/raw.json')};self.studio.persist(self.p,state)
        result=self.studio.finish_agent(self.p.name,{})
        self.assertNotIn('3',result['state']['stale'])
    def spawn_job(self, body):
        from unittest.mock import patch
        with patch('server.subprocess.Popen'), patch('server.threading.Thread'):
            job = self.studio.run_job(self.p.name, body)
        self.studio.jobs.clear()
        return job
    def enable_opening(self):
        state=self.studio.state(self.p);state.setdefault('settings',{})['global']={'opening_quote':True};state['stale']={};self.studio.persist(self.p,state)
    def test_source_name_edit_reaches_the_script_and_outdates_only_the_assembly(self):
        synced={k:RAW[k] for k in ['source_name','video_titles','cover_titles','cover_subtitles','golden_quotes']}
        atomic_json(self.p/'text/script.json',{**copy.deepcopy(SCRIPT),**synced})
        self.enable_opening()
        d=self.studio.detail(self.p.name);value=copy.deepcopy(RAW);value['source_name']='  《新书名》  '
        after=self.studio.save(self.p.name,{'kind':'raw','value':value,'expected_hash':d['hashes']['raw']})
        self.assertEqual(after['raw']['source_name'],'《新书名》')
        self.assertEqual(after['script']['source_name'],'《新书名》')
        stale=after['state']['stale']
        # Assembly draws the name under the quote; nothing speaks it, and every visual (the opening's background too) is kept.
        self.assertEqual(sorted(stale),['5'])
    def test_blank_source_name_does_not_save(self):
        d=self.studio.detail(self.p.name);value=copy.deepcopy(RAW);value['source_name']='  '
        with self.assertRaisesRegex(ValueError,'source name cannot be empty'):
            self.studio.save(self.p.name,{'kind':'raw','value':value,'expected_hash':d['hashes']['raw']})
        self.assertEqual(fingerprint(self.p/'text/raw.json'),d['hashes']['raw'])
    def test_images_queued_behind_a_running_job_start_together_when_it_ends(self):
        from unittest.mock import patch
        self.enable_opening()
        with patch('server.subprocess.Popen'), patch('server.threading.Thread'):
            running=self.studio.run_job(self.p.name,{'step':'3'})
        for index in [2,1,0,2]:
            queued=self.studio.queue_image(self.p.name,{'index':index})
        self.assertEqual((queued['status'],queued['scope'],queued['opening']),('queued',[1,2],True))
        queued=self.studio.queue_image(self.p.name,{'index':0,'remove':True})
        self.assertEqual((queued['scope'],queued['opening']),([1,2],False))
        with self.assertRaises(ValueError):self.studio.queue_image(self.p.name,{'index':9})
        process=subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":true}\')'],stdout=subprocess.PIPE,text=True)
        job=self.studio.jobs[running['id']]
        with patch('server.subprocess.Popen') as spawn, patch('server.threading.Thread'):
            self.studio.observe_job(job,process)
            request=json.loads(spawn.call_args.args[0][-1])
        self.assertEqual((request['step'],request['mode'],request['indices'],request['opening']),('4','static',[1,2],False))
        self.assertIsNone(self.studio.queued(self.p.name))
        self.assertTrue(self.studio.running(self.p.name,'4'))
    def test_queueing_with_nothing_running_starts_the_image_now(self):
        from unittest.mock import patch
        with patch('server.subprocess.Popen') as spawn, patch('server.threading.Thread'):
            job=self.studio.queue_image(self.p.name,{'index':2})
            request=json.loads(spawn.call_args.args[0][-1])
        self.assertEqual((job['status'],request['mode'],request['indices']),('running','static',[2]))
        self.assertIsNone(self.studio.queued(self.p.name))
    def test_stopping_the_running_job_drops_its_queue(self):
        from unittest.mock import patch
        with patch('server.subprocess.Popen'), patch('server.threading.Thread'):
            running=self.studio.run_job(self.p.name,{'step':'3'})
        queued=self.studio.queue_image(self.p.name,{'index':1})
        with patch('server.signal_job'), patch('server.threading.Timer'):self.studio.cancel_job(running['id'])
        self.assertIsNone(self.studio.queued(self.p.name))
        self.assertNotIn(queued['id'],self.studio.jobs)
    @unittest.skipIf(os.name=='nt','POSIX process groups')
    def test_a_job_that_ignores_stop_is_killed_after_the_grace_period(self):
        """Regression: Stop left a job cancelling (and auto production stopping) while its process kept retrying a provider."""
        from unittest.mock import patch
        import time
        stubborn=subprocess.Popen([sys.executable,'-c','import signal,time\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\nprint("ready",flush=True)\ntime.sleep(60)'],
                                  stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,start_new_session=True)
        try:
            with patch('server.subprocess.Popen',return_value=stubborn), patch('server.STOP_GRACE',.5):
                job=self.studio.run_job(self.p.name,{'step':'3'})
                deadline=time.time()+10
                while not self.studio.jobs[job['id']]['log'] and time.time()<deadline:time.sleep(.05)
                self.assertEqual(self.studio.cancel_job(job['id'])['status'],'cancelling')
                while self.studio.jobs[job['id']]['status']=='cancelling' and time.time()<deadline:time.sleep(.05)
            self.assertEqual(self.studio.jobs[job['id']]['status'],'cancelled')
            self.assertIsNotNone(stubborn.poll())
        finally:
            if stubborn.poll() is None:stubborn.kill()
    def test_a_result_cut_short_still_ends_the_job(self):
        from unittest.mock import patch
        with patch('server.subprocess.Popen'), patch('server.threading.Thread'):
            running=self.studio.run_job(self.p.name,{'step':'3'})
        process=subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":tr\')'],stdout=subprocess.PIPE,text=True)
        job=self.studio.jobs[running['id']]
        self.studio.observe_job(job,process)
        self.assertEqual((job['status'],job['result']),('failed',None))
    def test_clearing_the_queue_leaves_the_running_job(self):
        from unittest.mock import patch
        with patch('server.subprocess.Popen'), patch('server.threading.Thread'):
            running=self.studio.run_job(self.p.name,{'step':'3'})
        queued=self.studio.queue_image(self.p.name,{'index':1})
        self.assertEqual(self.studio.cancel_job(queued['id'])['status'],'cancelled')
        self.assertIsNone(self.studio.queued(self.p.name))
        self.assertEqual(self.studio.jobs[running['id']]['status'],'running')
    def test_queued_images_that_cannot_start_report_a_failed_job(self):
        from unittest.mock import patch
        with patch('server.subprocess.Popen'), patch('server.threading.Thread'):
            running=self.studio.run_job(self.p.name,{'step':'3'})
        queued=self.studio.queue_image(self.p.name,{'index':1})
        process=subprocess.Popen([sys.executable,'-c','pass'],stdout=subprocess.PIPE,text=True)
        with patch.object(self.studio,'run_job',side_effect=ValueError('No image key')):
            self.studio.observe_job(self.studio.jobs[running['id']],process)
        failed=self.studio.jobs[queued['id']]
        self.assertEqual(failed['status'],'failed');self.assertIn('No image key',failed['result']['message'])
        self.assertIsNone(self.studio.queued(self.p.name))
    def test_assembly_needs_inputs_but_runs_with_outdated_ones(self):
        state=self.studio.state(self.p);state['stale']['3']={'reason':'Edit','segments':[1]};self.studio.persist(self.p,state)
        self.assertEqual(self.spawn_job({'step':'5'})['step'],'5')
        (self.p/'voice/voice_2.wav').unlink()
        with self.assertRaises(Conflict):self.studio.run_job(self.p.name,{'step':'5'})
    def test_assembly_uses_the_default_method_and_respects_a_saved_override(self):
        (self.engine/'config.example.yaml').write_text('global:\n  opening_quote: false\nstep5: {}\n')
        with self.assertRaisesRegex(ValueError, 'interactive Agent terminal'):
            self.studio.run_job(self.p.name, {'step':'5'})
        with self.assertRaisesRegex(ValueError, 'Start Auto production'):
            self.studio.run_job(self.p.name, {'step':'5', 'mode':'agent'})
        state = self.studio.state(self.p)
        state['settings'] = {'step5': {'assembly_method':'standard'}}
        self.studio.persist(self.p, state)
        self.assertEqual(self.spawn_job({'step':'5'})['step'], '5')
        with self.assertRaisesRegex(ValueError, 'Choose Agent editing'):
            self.studio.run_job(self.p.name, {'step':'5', 'mode':'agent'})
    def post_settings(self, settings):
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.studio=self.studio;server.token='test-token'
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            conn=http.client.HTTPConnection('127.0.0.1',server.server_port)
            route='/api/projects/'+__import__('urllib.parse',fromlist=['quote']).quote(self.p.name)+'/settings'
            conn.request('POST',route,body=json.dumps({'settings':settings}),headers={'Authorization':'Bearer test-token','Content-Type':'application/json'})
            self.assertEqual(conn.getresponse().status,200);conn.close()
        finally:server.shutdown();server.server_close()
        return self.studio.state(self.p)
    def test_shared_preferences_reach_existing_and_new_projects_after_restart(self):
        other = Path(self.studio.create({"name": "Earlier"})["path"])
        self.studio.save_voice({"id": "custom", "name": "Narrator"})
        self.post_settings({"step3": {"speech_rate": 20, "voice": "custom"},
                            "three_by_four": {"title_text": "Only this video"}})
        self.studio = self.open()
        new = Path(self.studio.create({"name": "Later"})["path"])
        for project in [other, new]:
            state = self.studio.detail(project.name)["state"]
            self.assertEqual(state["settings"]["step3"], {"speech_rate": 20, "voice": "custom"})
            self.assertNotIn("title_text", state["settings"].get("three_by_four", {}))
        self.assertEqual(self.studio.state(new)["stale"], {})
        deleted = self.studio.delete_voice({"id": "custom"})
        self.assertNotIn("custom", [voice["id"] for voice in deleted["voices"]])
        self.assertEqual(self.open().state(new)["settings"]["step3"]["voice"], deleted["fallback"])

    def test_shared_rate_changed_during_recording_outdates_the_finished_audio(self):
        state = self.studio.state(self.p)
        state["settings"] = {"step3": {"speech_rate": 25}}
        self.studio.persist(self.p, state)
        job = {"project": self.p.name, "step": "3", "status": "running", "scope": None, "result": {"success": True}}
        self.studio.jobs["recording"] = job
        self.studio.remember_settings({"step3": {"speech_rate": 20}})
        self.assertEqual(self.studio.state(self.p)["settings"]["step3"]["speech_rate"], 25)
        self.studio.job_ended(job, 0)
        updated = self.studio.state(self.p)
        self.assertEqual(updated["settings"]["step3"]["speech_rate"], 20)
        self.assertIn("3", updated["stale"])

    def test_panel_settings_outdate_only_the_three_by_four_copy(self):
        (self.p/'final_video.mp4').write_bytes(b'master')
        state=self.studio.state(self.p);state['stale']={};state['reviewed']={'5':'reviewed'};self.studio.persist(self.p,state)
        state=self.post_settings({'three_by_four':{'theme':'paper','top_share':0.4}})
        self.assertEqual(state['stale'],{});self.assertTrue(state['three_by_four_stale']);self.assertEqual(state['reviewed'],{'5':'reviewed'})
        state=self.post_settings({'step5':{'bgm_default_volume':0.3}})
        self.assertIn('5',state['stale'])
    def test_three_by_four_rebuild_needs_a_landscape_video(self):
        with self.assertRaises(Conflict):self.studio.run_job(self.p.name,{'step':'5','mode':'three_by_four'})
        (self.p/'final_video.mp4').write_bytes(b'master')
        state=self.studio.state(self.p);state['stale']={'5':{'reason':'Edit','segments':[]}};self.studio.persist(self.p,state)
        self.assertEqual(self.spawn_job({'step':'5','mode':'three_by_four'})['mode'],'three_by_four')
        with self.assertRaises(ValueError):self.studio.run_job(self.p.name,{'step':'5','mode':'unknown'})
    def test_three_by_four_rebuild_keeps_the_landscape_step_as_it_was(self):
        state=self.studio.state(self.p);state['stale']={'6':{'reason':'Edit','segments':[]}};state['three_by_four_stale']=True;state['reviewed']={'5':'reviewed'}
        self.studio.persist(self.p,state)
        process=subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":true}\')'],stdout=subprocess.PIPE,text=True)
        job={'id':'test','project':self.p.name,'step':'5','status':'running','log':[],'result':None,'scope':None,'mode':'three_by_four','opening':False}
        self.studio.observe_job(job,process)
        state=self.studio.state(self.p)
        self.assertNotIn('three_by_four_stale',state);self.assertEqual(state['reviewed'],{'5':'reviewed'});self.assertIn('6',state['stale'])
    def test_added_music_is_listed_served_and_confined(self):
        track=Path(self.temp.name)/'My theme.mp3';track.write_bytes(b'ID3music')
        first=self.studio.import_music({'path':str(track)});second=self.studio.import_music({'path':str(track)})
        self.assertEqual((first['name'],second['name']),('My theme.mp3','My theme (2).mp3'))
        self.assertEqual(self.studio.bootstrap()['user_music'],['My theme (2).mp3','My theme.mp3'])
        self.assertEqual(self.studio.music_file('My theme.mp3').read_bytes(),b'ID3music')
        for name in ['../escape.mp3','', 'missing.mp3']:
            with self.assertRaises(ValueError):self.studio.music_file(name)
        (Path(self.temp.name)/'notes.txt').write_text('x')
        with self.assertRaises(ValueError):self.studio.import_music({'path':str(Path(self.temp.name)/'notes.txt')})
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.studio=self.studio;server.token='test-token'
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            from urllib.parse import urlencode
            conn=http.client.HTTPConnection('127.0.0.1',server.server_port)
            conn.request('GET','/api/music?'+urlencode({'name':'My theme.mp3','token':'test-token'}));response=conn.getresponse()
            self.assertEqual((response.status,response.read()),(200,b'ID3music'))
            conn.request('GET','/api/music?'+urlencode({'name':'My theme.mp3'}));self.assertEqual(conn.getresponse().status,401)
            conn.close()
        finally:server.shutdown();server.server_close()
    def batch_request(self, batch):
        from unittest.mock import patch
        with patch('server.subprocess.Popen') as spawn, patch('server.threading.Thread'):
            result = self.studio.run_job(self.p.name, {'step': '4', 'mode': 'static', 'batch': batch})
            request = json.loads(spawn.call_args.args[0][-1])
        self.studio.jobs.clear()
        return result, request
    def test_batch_missing_and_all_skip_motion_and_preserve_existing_images(self):
        script = copy.deepcopy(SCRIPT)
        script['segments'].append({'index':3,'content':'Motion','visualizer':'hf'})
        script['actual_segments'] = 3
        atomic_json(self.p/'text/script.json',script)
        (self.p/'images/segment_2.png').unlink()
        (self.p/'images/segment_3.mp4').write_bytes(b'motion')
        before = (self.p/'images/segment_1.png').read_bytes()
        job, request = self.batch_request('missing')
        self.assertEqual(request['indices'], [2]); self.assertFalse(request['opening'])
        self.assertEqual(job['scope'], [2])
        self.assertEqual((self.p/'images/segment_1.png').read_bytes(), before)
        _, request = self.batch_request('all')
        self.assertEqual(request['indices'], [1,2]); self.assertFalse(request['opening'])
    def test_batch_opening_only_and_nothing_missing(self):
        with self.assertRaisesRegex(ValueError, 'already available'):
            self.batch_request('missing')
        state = self.studio.state(self.p)
        state['settings'] = {'global': {'opening_quote': True}}
        self.studio.persist(self.p, state)
        _, request = self.batch_request('missing')
        self.assertEqual(request['indices'], []); self.assertTrue(request['opening'])
    def test_batch_runs_with_outdated_segments(self):
        state = self.studio.state(self.p)
        state['stale']['2'] = {'reason':'Changed manuscript','segments':[]}
        self.studio.persist(self.p,state)
        self.assertEqual(self.batch_request('all')[1]['indices'], [1, 2])
    def segment_batch_request(self, **body):
        from unittest.mock import patch
        with patch('server.subprocess.Popen') as spawn, patch('server.threading.Thread'):
            result = self.studio.run_job(self.p.name, {'step':'4', 'mode':'segments', **body})
            request = json.loads(spawn.call_args.args[0][-1])
        self.studio.jobs.clear()
        return result, request
    def test_segment_batches_include_motion_and_use_selected_numbers(self):
        script = copy.deepcopy(SCRIPT)
        script['segments'][1]['visualizer'] = 'hf'
        atomic_json(self.p/'text/script.json', script)
        (self.p/'images/segment_2.png').unlink()
        _, request = self.segment_batch_request(batch='missing')
        self.assertEqual(request['indices'], [2])
        self.assertEqual(set(request['motion_folders']), {'2'})
        self.assertFalse(request['opening'])
        _, request = self.segment_batch_request(batch='all')
        self.assertEqual(request['indices'], [1,2])
        _, request = self.segment_batch_request(batch='selected', indices=[2,2])
        self.assertEqual(request['indices'], [2])
        self.assertEqual(json.loads((self.p/'text/script.json').read_text())['segments'][1]['visualizer'], 'hf')
    def test_default_visual_request_generates_all_images_without_interactive_agent(self):
        _, request = self.segment_batch_request(mode=None, batch='all')
        self.assertEqual(request['mode'], 'segments')
        self.assertEqual(request['indices'], [1, 2])
        self.assertEqual(request['motion_folders'], {})
        self.assertNotIn('agent_active', self.studio.state(self.p))
    def test_new_motion_clip_runs_in_background_even_for_image_segment(self):
        from unittest.mock import patch
        with patch.object(self.studio, 'prepare_agent', side_effect=AssertionError('Interactive agent activated')):
            _, request = self.segment_batch_request(batch='selected', indices=[1], visualizer='hf')
        self.assertEqual(set(request['motion_folders']), {'1'})
        self.assertEqual(request['visualizer'], 'hf')
        self.assertNotIn('agent_active', self.studio.state(self.p))
        self.assertEqual(json.loads((self.p/'text/script.json').read_text())['segments'][0]['visualizer'], 'image')
        (self.p/'voice/voice_1.wav').unlink()
        with self.assertRaisesRegex(ValueError, 'recordings for motion segments first: 1'):
            self.segment_batch_request(batch='selected', indices=[1], visualizer='hf')
    def test_invalid_segment_selection_never_generates_everything(self):
        for indices in [None, [], [0], [3], ['1'], [True]]:
            with self.subTest(indices=indices), self.assertRaises(ValueError):
                self.segment_batch_request(batch='selected', indices=indices)
        self.assertFalse(self.studio.jobs)
    def test_motion_only_selection_does_not_consult_image_templates(self):
        from unittest.mock import patch
        script = copy.deepcopy(SCRIPT); script['segments'][1]['visualizer'] = 'hf'
        atomic_json(self.p/'text/script.json', script)
        (self.p/'images/segment_2.png').unlink()
        with patch.object(self.studio.library, 'item', side_effect=AssertionError('Image template consulted')):
            _, request = self.segment_batch_request(batch='selected', indices=[2])
        self.assertEqual(request['indices'], [2]); self.assertFalse(request['opening'])
    def test_selected_opening_and_motion_recording_preflight(self):
        state = self.studio.state(self.p)
        state['settings'] = {'global': {'opening_quote': True}}
        self.studio.persist(self.p, state)
        _, request = self.segment_batch_request(batch='selected', indices=[], opening=True)
        self.assertEqual(request['indices'], []); self.assertTrue(request['opening'])
        script = copy.deepcopy(SCRIPT); script['segments'][1]['visualizer'] = 'hf'
        detail = self.studio.detail(self.p.name)
        self.studio.save(self.p.name, {'kind':'script', 'value':script, 'expected_hash':detail['hashes']['script'], 'segments':[2]})
        (self.p/'voice/voice_2.wav').unlink()
        with self.assertRaisesRegex(ValueError, 'recordings for motion segments first: 2'):
            self.segment_batch_request(batch='all')
    def test_partial_segment_batch_clears_only_successful_segments(self):
        self.studio.detail(self.p.name)
        state = self.studio.state(self.p)
        state['stale']['4'] = {'reason':'Edited style','segments':[]}
        self.studio.persist(self.p,state)
        process = subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":false,"processed_segments":[1],"failed_segments":[2]}\')'],stdout=subprocess.PIPE,text=True)
        job = {'id':'partial','project':self.p.name,'step':'4','status':'running','log':[],'result':None,'scope':[1,2],'mode':'segments','opening':False}
        self.studio.observe_job(job,process)
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(self.studio.state(self.p)['stale']['4']['segments'], [2])
    def test_visual_jobs_create_a_missing_direction_first(self):
        self.assertFalse(self.batch_request('all')[1]['summary'])
        # An outdated direction stays until it is regenerated on purpose: a new one outdates every visual.
        state = self.studio.state(self.p); state['summary_stale'] = True; self.studio.persist(self.p, state)
        self.assertFalse(self.batch_request('all')[1]['summary'])
        state.pop('summary_stale'); self.studio.persist(self.p, state); (self.p/'text/mini_summary.json').unlink()
        job, request = self.batch_request('all')
        self.assertTrue(request['summary']); self.assertTrue(job['summary'])
    def test_explicit_summary_job_does_not_start_visual_generation(self):
        from unittest.mock import patch
        with patch('server.subprocess.Popen') as spawn, patch('server.threading.Thread'):
            job = self.studio.run_job(self.p.name, {'step':'4', 'mode':'summary'})
            request = json.loads(spawn.call_args.args[0][-1])
        self.assertEqual(job['mode'], 'summary')
        self.assertTrue(request['summary'])
        self.assertNotIn('motion_folders', request)
    def test_manuscript_edit_outdates_the_direction_and_a_new_direction_outdates_only_visuals(self):
        d = self.studio.detail(self.p.name); value = copy.deepcopy(RAW); value['content'] = 'GUI 新版本。'
        after = self.studio.save(self.p.name, {'kind':'raw','value':value,'expected_hash':d['hashes']['raw']})
        self.assertTrue(after['state']['summary_stale'])
        self.studio.persist(self.p, {**self.studio.state(self.p), 'stale': {}})
        after = self.studio.save(self.p.name, {'kind':'summary','value':{'summary':'新的画面基调'},'expected_hash':after['hashes']['summary']})
        self.assertNotIn('summary_stale', after['state'])
        self.assertEqual(sorted(after['state']['stale']), ['4','5']); self.assertEqual(after['state']['stale']['4']['reason'], 'Content summary changed')
        restored = self.studio.restore(self.p.name, {'revision': after['state']['events'][0]['id']})
        self.assertEqual(restored['summary']['summary'], '上下文'); self.assertEqual(sorted(restored['state']['stale']), ['4','5'])
    def test_direction_job_outdates_visuals_and_clears_its_marker(self):
        self.studio.detail(self.p.name)
        state = self.studio.state(self.p); state['summary_stale'] = True; self.studio.persist(self.p, state)
        before = fingerprint(self.p/'text/mini_summary.json'); atomic_json(self.p/'text/mini_summary.json', {'summary':'重新生成的基调'})
        process = subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":true}\')'],stdout=subprocess.PIPE,text=True)
        job = {'id':'direction','project':self.p.name,'step':'4','status':'running','log':[],'result':None,'scope':None,'mode':'summary','opening':False,'summary':True,'summary_before':before}
        self.studio.observe_job(job, process)
        after = self.studio.detail(self.p.name)
        self.assertNotIn('summary_stale', after['state']); self.assertEqual(sorted(after['state']['stale']), ['4','5'])
    def test_settings_reach_the_engine_under_its_own_section_names(self):
        from server import engine_settings
        self.assertEqual(engine_settings({'step2':{'split_mode':'agent'}, 'step4_summary':{'llm_server':'mimo'}, 'step1':{'writing_mode':'direct', 'agent_skill':'x'}}),
                         {'step1_5':{'split_mode':'agent'}, 'step2':{'llm_server':'mimo'}, 'step1':{'agent_skill':'x'}})
        (self.engine/'config.example.yaml').write_text('step1_5:\n  num_segments: 9\nstep2:\n  llm_server: mimo\n')
        self.assertEqual(self.studio.defaults(), {'step2':{'num_segments':9}, 'step4_summary':{'llm_server':'mimo'}, 'agents':{'default':'agy'}})
    def test_motion_agent_requires_a_direction(self):
        (self.p/'text/mini_summary.json').unlink()
        with self.assertRaisesRegex(Conflict, 'content summary'):
            self.studio.prepare_agent(self.p.name, {'step':'4','indices':[1]})

    def test_retired_language_providers_fall_back_to_defaults_without_outdating_work(self):
        (self.engine / 'config.example.yaml').write_text(
            'step2: {llm_server: deepseek, llm_model: deepseek-flash}\n'
            'step4: {llm_server: deepseek, llm_model: deepseek-flash}\n'
        )
        state = self.studio.detail(self.p.name)['state']
        state['settings'] = {
            'step4_summary': {'llm_server': ' Kimi ', 'llm_model': 'old-summary-model'},
            'step4': {'llm_server': 'openrouter', 'llm_model': 'old-image-prompt-model', 'image_size': '1280x720'},
        }
        state['reviewed'] = {'4': 'reviewed'}
        state['stale'] = {}
        atomic_json(self.p / '.studio/state.json', state)

        detail = self.studio.detail(self.p.name)
        self.assertEqual(detail['state']['settings']['step4'], {'image_size': '1280x720'})
        for section in ('step4_summary', 'step4'):
            self.assertEqual(self.studio.effective(detail['state'])[section]['llm_server'], 'deepseek')
            self.assertEqual(self.studio.effective(detail['state'])[section]['llm_model'], 'deepseek-flash')
        self.assertEqual(detail['state']['reviewed'], {'4': 'reviewed'})
        self.assertEqual(detail['state']['stale'], {})
        self.assertEqual(detail['summary']['summary'], '上下文')
    def test_completed_static_batch_keeps_motion_outdated(self):
        script = copy.deepcopy(SCRIPT)
        script['segments'].append({'index':3,'content':'Motion','visualizer':'hf'})
        atomic_json(self.p/'text/script.json',script)
        self.studio.detail(self.p.name)
        state = self.studio.state(self.p)
        state['settings'] = {'global': {}}
        state['stale']['4'] = {'reason':'Edited style','segments':[]}
        self.studio.persist(self.p,state)
        process = subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":true}\')'],stdout=subprocess.PIPE,text=True)
        job = {'id':'batch','project':self.p.name,'step':'4','status':'running','log':[],'result':None,'scope':[1,2],'mode':'static','opening':False}
        self.studio.observe_job(job,process)
        self.assertEqual(self.studio.state(self.p)['stale']['4']['segments'],[3])
    def test_visual_type_edit_preserves_recording_currency(self):
        d=self.studio.detail(self.p.name);value=copy.deepcopy(SCRIPT);value['segments'][0]['visualizer']='hf'
        after=self.studio.save(self.p.name,{'kind':'script','value':value,'expected_hash':d['hashes']['script'],'segments':[1]})
        self.assertNotIn('3',after['state']['stale']);self.assertIn('4',after['state']['stale']);self.assertIn('5',after['state']['stale'])
    def test_scoped_media_revision_preserves_unselected_outputs(self):
        paths=list((self.p/'images').rglob('*'))+list((self.p/'voice').rglob('*'))
        chosen=self.studio.scoped_media(paths,self.p,[1])
        self.assertTrue(chosen);self.assertTrue(all('_1.' in p.name for p in chosen));self.assertFalse(any('_2.' in p.name for p in chosen))
    def test_covers_run_with_outdated_segments(self):
        state=self.studio.state(self.p);state['stale']['2']={'reason':'Title edit','segments':[]};self.studio.persist(self.p,state)
        self.assertEqual(self.spawn_job({'step':'6'})['step'],'6')
    def test_covers_run_beside_recordings_visuals_and_assembly(self):
        running=lambda step:self.studio.jobs.update({'other':{'id':'other','project':self.p.name,'step':step,'status':'running'}})
        for step in ['3','4','5']:
            running(step);self.assertEqual(self.spawn_job({'step':'6'})['step'],'6')
        running('6')
        for step in ['3','5']:
            self.assertEqual(self.spawn_job({'step':step})['step'],step);running('6')
        with self.assertRaises(Conflict):self.studio.run_job(self.p.name,{'step':'6'})
        # Segmenting rewrites the text a cover prints.
        with self.assertRaises(Conflict):self.studio.run_job(self.p.name,{'step':'2'})
        running('2')
        with self.assertRaises(Conflict):self.studio.run_job(self.p.name,{'step':'6'})
        # Cover choices stay open while the video renders; other settings and text edits still wait.
        running('5');(self.p/'cover_a.png').write_bytes(b'a');(self.p/'cover_b.png').write_bytes(b'b')
        self.assertIn('6',self.post_settings({'step6':{'cover_image_size_keys':['16:9','1:1']}})['stale'])
        self.assertEqual(self.studio.delete_cover(self.p.name,{'path':'cover_a.png'})['covers'],['cover_b.png'])
        self.assertTrue(self.studio.busy(self.p.name));self.assertTrue(self.studio.busy(self.p.name,'2'))
        self.studio.jobs.clear()
    def finish_segmentation(self, before, after):
        atomic_json(self.p/'text/script.json', after)
        process=subprocess.Popen([sys.executable,'-c','print(\'STUDIO_RESULT:{"success":true}\')'],stdout=subprocess.PIPE,text=True)
        job={'id':'seg','project':self.p.name,'step':'2','status':'running','log':[],'result':None,'scope':None,'mode':None,'opening':False,'_script_before':before}
        self.studio.observe_job(job,process)
        return self.studio.state(self.p)
    def test_segmentation_outdates_only_segments_whose_text_changed(self):
        self.studio.detail(self.p.name)
        state=self.studio.state(self.p);state['stale']={'2':{'reason':'Production settings changed','segments':[]}};self.studio.persist(self.p,state)
        state=self.finish_segmentation(copy.deepcopy(SCRIPT), copy.deepcopy(SCRIPT))
        self.assertEqual(state['stale'], {})
        changed=copy.deepcopy(SCRIPT);changed['segments'][1]['content']='第2段改了一个词。'
        state=self.finish_segmentation(copy.deepcopy(SCRIPT), changed)
        self.assertEqual(state['stale']['3']['segments'],[2]);self.assertEqual(state['stale']['4']['segments'],[2])
        self.assertIn('5',state['stale']);self.assertNotIn('6',state['stale']);self.assertNotIn('2',state['stale'])
    def save_raw(self, **fields):
        d=self.studio.detail(self.p.name);state=self.studio.state(self.p);state['stale']={};state.pop('three_by_four_stale',None);self.studio.persist(self.p,state)
        value={**copy.deepcopy(d['raw']),**fields}
        return self.studio.save(self.p.name,{'kind':'raw','value':value,'expected_hash':self.studio.detail(self.p.name)['hashes']['raw']})['state']
    def test_metadata_outdates_only_the_outputs_that_print_it(self):
        atomic_json(self.p/'text/script.json',{**copy.deepcopy(SCRIPT),**{k:RAW[k] for k in ('video_titles','cover_titles','cover_subtitles','golden_quotes')}})
        self.studio.detail(self.p.name)
        # The cover shows its own title and subtitle; the video title only stands in for a missing one.
        state=self.save_raw(video_titles=['新的视频标题'])
        self.assertEqual(state['stale'],{});self.assertNotIn('three_by_four_stale',state)
        state=self.save_raw(cover_subtitles=['新的副标题'])
        self.assertEqual(sorted(state['stale']),['6']);self.assertTrue(state['three_by_four_stale'])
        state=self.save_raw(cover_subtitles=[])
        state=self.save_raw(video_titles=['又一个视频标题'])
        self.assertEqual(sorted(state['stale']),['6'])
        # Only the chosen quote is spoken; alternatives change nothing.
        state=self.save_raw(golden_quotes=['开场金句','备选金句'])
        self.assertEqual(state['stale'],{})
    def test_settings_outdate_only_their_own_step(self):
        self.studio.detail(self.p.name)
        state=self.studio.state(self.p);state['stale']={};self.studio.persist(self.p,state)
        state=self.post_settings({'step2':{'split_mode':'manual'}})
        self.assertEqual(sorted(state['stale']),['2'])
        state=self.post_settings({'step3':{'speech_rate':10}})
        self.assertEqual(sorted(state['stale']),['2','3'])
    def test_legacy_smart_segmentation_falls_back_to_punctuation_without_outdating_outputs(self):
        previous = (self.p / 'text/script.json').read_bytes()
        state = self.studio.state(self.p)
        state['settings'] = {'step2': {'split_mode': 'agent', 'num_segments': 50, 'llm_server': 'kimi'}}
        state['stale'] = {}; self.studio.persist(self.p, state)
        self.assertEqual(self.studio.state(self.p)['settings']['step2'], {'split_mode': 'punctuation'})
        self.assertEqual((self.p / 'text/script.json').read_bytes(), previous)
        self.assertNotIn('2', self.studio.state(self.p)['stale'])
        self.assertIn('2', self.post_settings({'step2': {'split_mode': 'manual'}})['stale'])

    def test_keep_current_clears_needs_rebuild(self):
        state=self.studio.state(self.p);state['stale']={'3':{'reason':'Edit','segments':[1]},'4':{'reason':'Edit','segments':[]}};state['summary_stale']=True;self.studio.persist(self.p,state)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.studio=self.studio;server.token='test-token'
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            for body in [{'step':'3'},{'step':'4','summary':True}]:
                conn=http.client.HTTPConnection('127.0.0.1',server.server_port)
                route='/api/projects/'+__import__('urllib.parse',fromlist=['quote']).quote(self.p.name)+'/keep-current'
                conn.request('POST',route,body=json.dumps(body),headers={'Authorization':'Bearer test-token','Content-Type':'application/json'})
                self.assertEqual(conn.getresponse().status,200);conn.close()
        finally:server.shutdown();server.server_close()
        state=self.studio.state(self.p)
        self.assertEqual(state['stale'],{});self.assertNotIn('summary_stale',state)
    def test_keep_only_existing_recordings(self):
        (self.p / "voice/voice_2.wav").unlink()
        self.studio.detail(self.p.name)
        state = self.studio.state(self.p)
        state["stale"] = {"3": {"reason": "Edit", "segments": [1, 2]}}
        self.studio.persist(self.p, state)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.studio = self.studio
        server.token = "test-token"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            from urllib.parse import quote
            for expected in (200, 409):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port)
                conn.request("POST", "/api/projects/"+quote(self.p.name)+"/keep-current",
                             body=json.dumps({"step": "3"}), headers={"Authorization": "Bearer test-token", "Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(response.status, expected, response.read())
                conn.close()
                self.assertEqual(self.studio.state(self.p)["stale"]["3"]["segments"], [2])
        finally:
            server.shutdown()
            server.server_close()

    def test_media_auth_and_byte_ranges(self):
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.studio=self.studio;server.token='test-token'
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            conn=http.client.HTTPConnection('127.0.0.1',server.server_port)
            conn.request('GET','/api/projects');self.assertEqual(conn.getresponse().status,401)
            from urllib.parse import urlencode
            route='/api/media?'+urlencode({'project':self.p.name,'path':'voice/voice_1.wav','token':'test-token'})
            conn.request('GET',route,headers={'Range':'bytes=0-3'});response=conn.getresponse()
            self.assertEqual(response.status,206);self.assertEqual(response.read(),b'RIFF')
            conn.request('GET',route,headers={'Range':'bytes=999999-'});self.assertEqual(conn.getresponse().status,416)
            conn.close()
        finally:server.shutdown();server.server_close()

    def test_unchanged_script_save_keeps_later_steps_current(self):
        detail=self.studio.detail(self.p.name);state=self.studio.state(self.p);state['stale']={};self.studio.persist(self.p,state)
        events=len(state['events'])
        after=self.studio.save(self.p.name,{'kind':'script','value':detail['script'],'expected_hash':detail['hashes']['script'],'segments':[1]})
        self.assertEqual(after['state']['stale'],{});self.assertEqual(len(after['state']['events']),events)

    def test_settings_change_marks_only_the_affected_step(self):
        state=self.studio.state(self.p);state['settings']={'step1':{'llm_model':'chosen-model'},'step4':{'image_size':'1280x720'}};state['stale']={}
        self.studio.persist(self.p,state)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.studio=self.studio;server.token='test-token'
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            conn=http.client.HTTPConnection('127.0.0.1',server.server_port)
            body={'settings':{'step1':{'llm_model':'chosen-model'},'step4':{'image_style_preset':'style07'}}}
            route='/api/projects/'+__import__('urllib.parse',fromlist=['quote']).quote(self.p.name)+'/settings'
            conn.request('POST',route,body=json.dumps(body),headers={'Authorization':'Bearer test-token','Content-Type':'application/json'})
            self.assertEqual(conn.getresponse().status,200);conn.close()
        finally:server.shutdown();server.server_close()
        state=self.studio.state(self.p)
        self.assertEqual(state['settings']['step4'],{'image_size':'1280x720','image_style_preset':'style07'})
        self.assertIn('4',state['stale']);self.assertNotIn('1',state['stale']);self.assertNotIn('2',state['stale'])

    def test_new_providers_and_models_keep_finished_work_current(self):
        state=self.studio.state(self.p);state['stale']={};state['reviewed']={'2':'reviewed','4':'reviewed'};self.studio.persist(self.p,state)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.studio=self.studio;server.token='test-token'
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            conn=http.client.HTTPConnection('127.0.0.1',server.server_port)
            body={'settings':{'step2':{'llm_server':'deepseek','llm_model':'deepseek-flash'},'step3':{'tts_model':'seed-tts-2.0-standard'},
                              'step4':{'image_server':'google_adc','image_model':'gemini-3.1-flash-image','llm_server':'mimo','llm_model':'mimo-v2-flash'},
                              'step4_summary':{'llm_server':'deepseek','llm_model':'deepseek-flash'},'step6':{'cover_image_server':'doubao','cover_image_model':'seedream'}}}
            route='/api/projects/'+__import__('urllib.parse',fromlist=['quote']).quote(self.p.name)+'/settings'
            conn.request('POST',route,body=json.dumps(body),headers={'Authorization':'Bearer test-token','Content-Type':'application/json'})
            self.assertEqual(conn.getresponse().status,200);conn.close()
        finally:server.shutdown();server.server_close()
        state=self.studio.state(self.p)
        self.assertEqual(state['settings']['step4']['image_model'],'gemini-3.1-flash-image');self.assertEqual(state['settings']['step4_summary']['llm_model'],'deepseek-flash')
        self.assertEqual(state['stale'],{});self.assertNotIn('summary_stale',state);self.assertEqual(state['reviewed'],{'2':'reviewed','4':'reviewed'})

    def test_switching_the_writing_agent_keeps_the_manuscript_current(self):
        state=self.studio.state(self.p);state['stale']={};state['reviewed']={'1':'reviewed'};self.studio.persist(self.p,state)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.studio=self.studio;server.token='test-token'
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            conn=http.client.HTTPConnection('127.0.0.1',server.server_port)
            body={'settings':{'step1':{'agent_cli':'agy'}}}
            route='/api/projects/'+__import__('urllib.parse',fromlist=['quote']).quote(self.p.name)+'/settings'
            conn.request('POST',route,body=json.dumps(body),headers={'Authorization':'Bearer test-token','Content-Type':'application/json'})
            self.assertEqual(conn.getresponse().status,200);conn.close()
        finally:server.shutdown();server.server_close()
        state=self.studio.state(self.p)
        self.assertEqual(state['settings']['step1'],{'agent_cli':'agy'})
        self.assertEqual(state['stale'],{});self.assertEqual(state['reviewed'],{'1':'reviewed'})

    def test_saved_keys_override_environment_without_entering_project_data(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'test-environment-fallback'}), patch('server.subprocess.Popen') as spawn, patch('server.threading.Thread'):
            self.studio.set_credentials({'DEEPSEEK_API_KEY': 'test-saved-secret', 'YOUTUBE_API_KEY': 'discovery-only'})
            result = self.studio.run_job(self.p.name, {'step': '3', 'indices': [1]})
            first_environment = spawn.call_args.kwargs['env']
            self.assertEqual(first_environment['DEEPSEEK_API_KEY'], 'test-environment-fallback')
            pipe = spawn.return_value.stdin
            self.assertEqual(json.loads(pipe.write.call_args.args[0]), {'DEEPSEEK_API_KEY': 'test-saved-secret'})
            self.assertNotIn('test-saved-secret', json.dumps(result))
            self.assertNotIn('test-saved-secret', json.dumps(spawn.call_args.args))
            self.assertNotIn('test-saved-secret', json.dumps(self.studio.detail(self.p.name)))
            for path in (self.p / '.studio').rglob('*.json'):
                self.assertNotIn('test-saved-secret', path.read_text())
            self.studio.set_credentials({})
            self.studio.jobs.clear()
            self.studio.run_job(self.p.name, {'step': '3'})
            self.assertEqual(spawn.call_args.kwargs['env']['DEEPSEEK_API_KEY'], 'test-environment-fallback')
            self.assertEqual(json.loads(pipe.write.call_args.args[0]), {})

    def test_credential_updates_reject_unknown_variables_and_invalid_values(self):
        for keys in [{'PATH': 'anything'}, {'DEEPSEEK_API_KEY': ''}, {'DEEPSEEK_API_KEY': 'bad\nvalue'}, {'DEEPSEEK_API_KEY': 1}, []]:
            with self.assertRaises(ValueError): self.studio.set_credentials(keys)
        self.assertEqual(self.studio.credentials, {})

    def test_credential_transfer_is_authenticated_native_only_and_not_readable(self):
        from unittest.mock import patch
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.studio = self.studio; server.token = 'test-token'
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port)
            payload = json.dumps({'DEEPSEEK_API_KEY': 'test-saved-secret'})
            headers = {'Authorization': 'Bearer test-token', 'Content-Type': 'application/json'}
            conn.request('POST', '/api/credentials', payload)
            response = conn.getresponse(); self.assertEqual(response.status, 401); response.read()
            with patch.dict(os.environ, {'STUDIO_NATIVE_HOST': '0'}):
                conn.request('POST', '/api/credentials', payload, headers)
                response = conn.getresponse(); self.assertEqual(response.status, 400); response.read()
            with patch.dict(os.environ, {'STUDIO_NATIVE_HOST': '1'}):
                conn.request('POST', '/api/credentials', payload, headers)
                response = conn.getresponse(); self.assertEqual(response.status, 200)
                self.assertNotIn(b'test-saved-secret', response.read())
            self.assertEqual(self.studio.credentials['DEEPSEEK_API_KEY'], 'test-saved-secret')
            conn.request('GET', '/api/credentials', headers=headers)
            response = conn.getresponse(); self.assertEqual(response.status, 404); self.assertNotIn(b'test-saved-secret', response.read())
            conn.close()
        finally: server.shutdown(); server.server_close()

    def test_worker_logs_redact_saved_keys(self):
        process = subprocess.Popen([sys.executable, '-c', "print('Provider rejected test-saved-secret')"], stdout=subprocess.PIPE, text=True)
        job = {'id': 'test', 'project': self.p.name, 'step': '3', 'status': 'running', 'log': [], 'result': None, '_secrets': ['test-saved-secret']}
        self.studio.observe_job(job, process)
        self.assertEqual(job['log'], ['Provider rejected [hidden API key]'])
        self.assertNotIn('test-saved-secret', json.dumps(self.studio.public_job(job)))

class PipelineTests(unittest.TestCase):
    def setUp(self):
        if not ENGINE.exists():self.skipTest('Sibling CLI engine is not installed')
        self.temp=tempfile.TemporaryDirectory();self.p=Path(self.temp.name)/'GUI 验证 with spaces'
        for folder in ['text','images','voice','.studio']:(self.p/folder).mkdir(parents=True)
        atomic_json(self.p/'text/raw.json',copy.deepcopy(RAW))
    def tearDown(self):
        if hasattr(self,'temp'):self.temp.cleanup()
    def run_worker(self,step,settings):
        request={'engine':str(ENGINE),'project':str(self.p),'step':step,'settings':settings}
        result=subprocess.run([sys.executable,'-u',str(DESKTOP/'backend/runner.py'),json.dumps(request,ensure_ascii=False)],stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=90)
        self.assertEqual(result.returncode,0,result.stdout[-4000:]+result.stderr[-2000:])
        return result
    def test_worker_punctuation_splits_both_languages_and_ignores_target(self):
        raw = {**copy.deepcopy(RAW), 'content': '中文。English. Why?真的？Go!好！Next;最后；尾声'}
        atomic_json(self.p/'text/raw.json', raw)
        self.run_worker('2', {'step1': {'writing_mode': 'direct'}, 'step2': {'split_mode': 'punctuation', 'num_segments': 1}})
        script = json.loads((self.p/'text/script.json').read_text())
        self.assertEqual([s['content'] for s in script['segments']], ['中文。', 'English.', 'Why?', '真的？', 'Go!', '好！', 'Next;', '最后；', '尾声'])

    def test_selected_boxes_reach_script_cover_and_opening_inputs(self):
        # Exercise the real worker without calling a provider.
        studio = object.__new__(Studio)
        studio.engine = ENGINE; studio.workspace = self.p.parent.resolve(); studio.data = Path(self.temp.name)/'data'
        studio.lock = threading.RLock(); studio.jobs = {}; studio.autoruns = {}; studio.credentials = {}
        detail = studio.detail(self.p.name)
        value = copy.deepcopy(RAW)
        value.update(video_titles=['原视频标题', '选择的视频标题', '备选视频标题'],
                     cover_titles=['原封面标题', '备选封面标题', '选择的封面标题'],
                     cover_subtitles=['原封面副标题', '选择的封面副标题'],
                     golden_quotes=['原开场金句', '选择的开场金句。\n这是同一个候选项的第二行。'])
        studio.save(self.p.name, {'kind': 'raw', 'value': value,
                    'selections': {'video_titles': 1, 'cover_titles': 2, 'cover_subtitles': 1, 'golden_quotes': 1},
                    'expected_hash': detail['hashes']['raw']})
        sys.path.insert(0, str(ENGINE))
        self.run_worker('2', {'step2': {'num_segments': 2, 'split_mode': 'manual'}})
        script = json.loads((self.p/'text/script.json').read_text())
        raw = json.loads((self.p/'text/raw.json').read_text())
        from core.domain.metadata import get_primary_video_title, get_primary_cover_title, get_primary_cover_subtitle, get_primary_golden_quote
        from core.infra.media.three_by_four import select_cover_copy
        self.assertEqual(get_primary_video_title(script), value['video_titles'][1])
        self.assertEqual(get_primary_cover_title(script), value['cover_titles'][2])
        self.assertEqual(get_primary_cover_subtitle(script), value['cover_subtitles'][1])
        self.assertEqual(get_primary_golden_quote(script), value['golden_quotes'][1])
        self.assertEqual(select_cover_copy(script), (value['cover_titles'][2], value['cover_subtitles'][1]))
        for field in ['video_titles', 'cover_titles', 'cover_subtitles', 'golden_quotes']:
            self.assertCountEqual(script[field], value[field])
            self.assertEqual(raw[field], script[field])
    def assert_h264(self, path):
        codec = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", str(path)
        ], text=True).strip()
        self.assertEqual(codec, "h264")

    def test_real_offline_assembly_produces_both_deliverables(self):
        from PIL import Image
        from moviepy import VideoFileClip
        script = {**copy.deepcopy(SCRIPT), 'golden_quotes': RAW['golden_quotes']}
        atomic_json(self.p/'text/script.json',script)
        for i in [1,2]:
            Image.new('RGB',(320,180),(30*i,80,100)).save(self.p/f'images/segment_{i}.png');recording(self.p/f'voice/voice_{i}.wav')
        Image.new('RGB',(320,180),(210,45,30)).save(self.p/'images/opening_bg.png'); recording(self.p/'voice/opening.wav')
        # The opening clip a previous assembly rendered from this background; this one reuses it.
        import yaml, opening
        clip=self.p/opening.CLIP;clip.parent.mkdir(parents=True)
        subprocess.run([shutil.which('ffmpeg'),'-v','error','-f','lavfi','-i','color=c=0xd22d1e:s=320x180:d=2:r=12','-pix_fmt','yuv420p',str(clip)],check=True)
        motion=yaml.safe_load((ENGINE/'config.example.yaml').read_text())['motion_opening']
        (self.p/opening.RECORD).write_text(json.dumps({'signature':opening.signature(self.p,motion)}))
        for enabled in [True, False]:
            with self.subTest(opening=enabled):
                self.run_worker('5',{'global':{'opening_quote':enabled},'step5':{'video_size':'320x180','video_output_fps':12,'video_codec':'hevc','enable_subtitles':False,'bgm_filename':None,'narration_speed_factor':1.0,'image_zoom_in_ratio':1.0,'ending_fade_seconds':0.0},'three_by_four':{'enabled':True}})
                for name in ['final_video.mp4','final_video_3x4.mp4']:
                    target=self.p/name;self.assertGreater(target.stat().st_size,1000);self.assertAlmostEqual(duration(target),3.0 if enabled else 2.0,delta=.5)
                    self.assert_h264(target)
                with VideoFileClip(str(self.p/'final_video.mp4')) as video:
                    red, green, blue = video.get_frame(.2)[20,20]
                    self.assertEqual(bool(red > blue), enabled)
                self.assertTrue((self.p/'voice/opening.wav').exists())
                self.assertTrue((self.p/'images/opening_bg.png').exists())
    def test_three_by_four_copy_is_optional_rebuildable_and_previewable(self):
        from PIL import Image
        atomic_json(self.p/'text/script.json',{**copy.deepcopy(SCRIPT),'cover_titles':['封面'],'golden_quotes':['开场金句']})
        for i in [1,2]:
            Image.new('RGB',(320,180),(30*i,80,100)).save(self.p/f'images/segment_{i}.png');recording(self.p/f'voice/voice_{i}.wav')
        step5={'video_size':'320x180','video_output_fps':12,'video_codec':'hevc','enable_subtitles':False,'bgm_filename':None,'narration_speed_factor':1.0,'image_zoom_in_ratio':1.0,'ending_fade_seconds':0.0}
        request=lambda settings, **extra: {'engine':str(ENGINE),'project':str(self.p),'step':'5','settings':settings,**extra}
        def worker(body):
            result=subprocess.run([sys.executable,'-u',str(DESKTOP/'backend/runner.py'),json.dumps(body,ensure_ascii=False)],stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=120)
            self.assertEqual(result.returncode,0,result.stdout[-4000:]+result.stderr[-2000:])
        # The layout preview works before anything is assembled, from a segment's image.
        worker(request({'global':{'opening_quote':False},'step5':step5},mode='preview',output='.studio/preview_3x4.png'))
        with Image.open(self.p/'.studio/preview_3x4.png') as preview:self.assertEqual(preview.size,(320,428))
        (self.p/'final_video_3x4.mp4').write_bytes(b'outdated copy')
        worker(request({'global':{'opening_quote':False},'step5':step5,'three_by_four':{'enabled':False}}))
        self.assertTrue((self.p/'final_video.mp4').is_file());self.assertFalse((self.p/'final_video_3x4.mp4').exists())
        master=(self.p/'final_video.mp4').read_bytes()
        worker(request({'global':{'opening_quote':False},'step5':step5,'three_by_four':{'theme':'blur','top_share':0.3}},mode='three_by_four'))
        self.assertEqual((self.p/'final_video.mp4').read_bytes(),master)
        self.assertAlmostEqual(duration(self.p/'final_video_3x4.mp4'),2.0,delta=.5)
        self.assert_h264(self.p/'final_video_3x4.mp4')


class AgentContextTests(unittest.TestCase):
    setUp=PipelineTests.setUp
    tearDown=PipelineTests.tearDown
    def test_real_stage_context_contracts(self):
        from server import Studio
        from context import prepare
        studio=object.__new__(Studio);studio.engine=studio.library_root=ENGINE
        studio.data = self.p.parent / "data"
        source=self.p/'source.txt';source.write_text('Verification source')
        atomic_json(self.p/'.studio/state.json',{'settings':{},'source':str(source),'stale':{},'reviewed':{},'events':[]})
        atomic_json(self.p/'text/script.json',copy.deepcopy(SCRIPT));atomic_json(self.p/'text/mini_summary.json',{'summary':'Shared context'})
        recording(self.p/'voice/voice_1.wav')
        for step in ['1','4']:
            launch=prepare(studio,self.p,{'step':step,'indices':[1],'folders':{1:self.p/'images/takes/segment_1/motion-test'}})
            context=Path(launch['context']).read_text()
            self.assertEqual(launch['agent'], 'agy');self.assertNotIn('{output_json}',context)
            if step=='4':
                self.assertIn('时长：1 秒',context)
                payload=json.loads((self.p/'images/takes/segment_1/motion-test/studio-payload.json').read_text())
                self.assertEqual(payload['descriptionSummary'],'Shared context')
    def test_direct_context_excludes_previous_source_and_keeps_output_contract(self):
        from context import prepare
        studio = object.__new__(Studio); studio.engine = studio.library_root = ENGINE
        studio.data = self.p.parent / "data"
        for source in ['', str(self.p/'missing-old-manuscript.txt')]:
            with self.subTest(source=source):
                atomic_json(self.p/'.studio/state.json', {'settings': {'step1': {'writing_mode': 'direct'}}, 'source': source})
                launch = prepare(studio, self.p, {'step': '1'})
                prompt = Path(launch['context']).read_text()
                self.assertIn(studio.library.prompt('step1_agent.md', 'direct').strip(), prompt)
                self.assertIn(str(self.p/'text/raw.json'), prompt)
                self.assertIn(str(ENGINE/'skills/step1'), prompt)
                for field in RAW:
                    self.assertIn(field, prompt)
                self.assertNotIn('missing-old-manuscript.txt', prompt)
                self.assertNotIn('{input_file}', prompt)
    def test_source_context_requires_source_and_grants_its_folder(self):
        from context import prepare
        studio = object.__new__(Studio); studio.engine = studio.library_root = ENGINE
        studio.data = self.p.parent / "data"
        atomic_json(self.p/'.studio/state.json', {'settings': {'step1': {'writing_mode': 'source'}}, 'source': ''})
        with self.assertRaisesRegex(ValueError, 'top of Writing'):
            prepare(studio, self.p, {'step': '1'})
        source = self.p/'资料 folder'/'input.txt'; source.parent.mkdir(); source.write_text('input')
        atomic_json(self.p/'.studio/state.json', {'settings': {}, 'source': str(source)})
        launch = prepare(studio, self.p, {'step': '1'})
        self.assertIn(str(source), Path(launch['context']).read_text())
        self.assertNotIn(studio.library.prompt('step1_agent.md', 'direct').strip(), Path(launch['context']).read_text())

class MotionRenderTests(unittest.TestCase):
    setUp=PipelineTests.setUp
    tearDown=PipelineTests.tearDown
    def test_saved_composition_is_rendered_without_agent_rewrite(self):
        from unittest.mock import patch
        import runner
        script=copy.deepcopy(SCRIPT);script['segments'][0]['visualizer']='hf';atomic_json(self.p/'text/script.json',script)
        work=self.p/'images/takes/segment_1/motion-20260101-000000-000-abcd';work.mkdir(parents=True)
        html='<!DOCTYPE html><p>Existing user composition</p>';(work/'index.html').write_text(html)
        atomic_json(work/'studio-payload.json',{'durationSeconds':99,'content':'Old narration'})
        recording(self.p/'voice/voice_1.wav');(self.p/'images/segment_1.png').write_bytes(b'previous image')
        calls=[]
        def render(work_dir,payload,output,**kwargs):
            calls.append((work_dir,payload,output,kwargs));Path(output).write_bytes(b'rendered media')
            return str(output)
        original=Path.cwd()
        try:
            with patch('core.infra.motion.renderer.render_clip',side_effect=render),patch('server.duration',return_value=1.0):
                result=runner.run({'engine':str(ENGINE),'project':str(self.p),'step':'4','mode':'render','indices':[1],'settings':{},'folders':{'1':str(work)}})
        finally:os.chdir(original)
        self.assertTrue(result['success']);self.assertEqual((work/'index.html').read_text(),html)
        self.assertEqual(len(calls),1);self.assertEqual(calls[0][0],work)
        payload=calls[0][1];self.assertEqual(payload['durationSeconds'],1.0);self.assertEqual(payload['content'],script['segments'][0]['content'])
        # The clip keeps its own video; the still in the engine's place is left to Studio.
        self.assertEqual((work/'video.mp4').read_bytes(),b'rendered media');self.assertEqual((self.p/'images/segment_1.png').read_bytes(),b'previous image')
    def test_assembly_renders_the_opening_over_the_chosen_background_and_reuses_it(self):
        from unittest.mock import patch
        import opening
        if str(ENGINE) not in sys.path:sys.path.insert(0,str(ENGINE))
        (self.p/'images/opening_bg.png').write_bytes(b'chosen background')
        atomic_json(self.p/'text/script.json',{**copy.deepcopy(SCRIPT),'golden_quotes':['开场金句']})
        calls=[]
        def render(**kwargs):
            calls.append(kwargs);target=Path(kwargs['output_dir'])/'opening.mp4';target.write_bytes(b'opening video');return str(target)
        motion={'duration_seconds':5.0}
        with patch('core.infra.motion.opening_renderer.render_opening_video',side_effect=render):
            for _ in range(2):self.assertEqual(opening.ensure(self.p,motion,'1280x720'),self.p/opening.CLIP)
            # A new background, or other opening timing, makes the next assembly render it again.
            (self.p/'images/opening_bg.png').write_bytes(b'another background');opening.ensure(self.p,motion,'1280x720')
            opening.ensure(self.p,{'duration_seconds':4.0},'1280x720')
        self.assertEqual(len(calls),3);self.assertEqual(calls[0]['opening_bg_path'],str(self.p/'images/opening_bg.png'))
        self.assertEqual(Path(calls[0]['output_dir']),self.p/'.studio/opening')
        # Visuals' outputs stay as they were: the clip is assembly's working file.
        self.assertFalse((self.p/'images/opening.mp4').exists())
    def test_a_clip_without_a_composition_is_refused(self):
        import runner
        script=copy.deepcopy(SCRIPT);script['segments'][0]['visualizer']='hf';atomic_json(self.p/'text/script.json',script)
        original=Path.cwd()
        try:
            with self.assertRaisesRegex(ValueError,'no saved composition'):
                runner.run({'engine':str(ENGINE),'project':str(self.p),'step':'4','mode':'render','indices':[1],'settings':{},'folders':{}})
        finally:os.chdir(original)

    def test_covers_are_made_in_every_chosen_size(self):
        from unittest.mock import patch
        import runner
        calls=[]
        atomic_json(self.p/'text/mini_summary.json', {'summary':'两种尺寸共用同一篇文章的摘要。'})
        def generate(project,server,model,size,style,count,title,subtitle,*,summary):
            calls.append((size,summary));return {'success':True,'cover_paths':[f'cover_{size}.png'],'failures':[],'style_id':style}
        original=Path.cwd()
        try:
            with patch('core.pipeline.steps.generate_cover_images',side_effect=generate):
                result=runner.run({'engine':str(ENGINE),'project':str(self.p),'step':'6','settings':{'step6':{
                    'cover_image_size_keys':['16:9','3:4','unknown'],'cover_image_server':'google_adc','cover_image_model':'gemini-3.1-flash-image'}}})
        finally:os.chdir(original)
        self.assertTrue(result['success'], result)
        self.assertEqual(calls, [('3200x1800','两种尺寸共用同一篇文章的摘要。'), ('2250x3000','两种尺寸共用同一篇文章的摘要。')])
        self.assertEqual(result['cover_paths'],['cover_3200x1800.png','cover_2250x3000.png'])

class ImageModelTests(unittest.TestCase):
    """A model left over from another image service is refused before any provider is called."""
    setUp=PipelineTests.setUp
    tearDown=PipelineTests.tearDown
    def run_job(self,step,section,settings):
        from unittest.mock import patch
        import runner
        atomic_json(self.p/'text/script.json',copy.deepcopy(SCRIPT))
        original=Path.cwd()
        try:
            with patch('core.infra.ai.llm_client.text_to_image_google') as google:
                with self.assertRaisesRegex(ValueError,'doubao-seedream-4-0-250828 does not work with google_adc'):
                    runner.run({'engine':str(ENGINE),'project':str(self.p),'step':step,'settings':{section:settings}})
                google.assert_not_called()
        finally:os.chdir(original)
    def test_segment_images(self):
        self.run_job('4','step4',{'image_server':'google_adc','image_model':'doubao-seedream-4-0-250828'})
    def test_covers(self):
        self.run_job('6','step6',{'cover_image_server':'google_adc','cover_image_model':'doubao-seedream-4-0-250828'})

class GoogleLoginCheckTests(unittest.TestCase):
    """The Settings check of the Google Cloud login keeps its last result across restarts."""
    setUp=ProjectTests.setUp
    open=ProjectTests.open
    tearDown=ProjectTests.tearDown
    def test_result_and_time_are_kept(self):
        from unittest.mock import patch
        self.assertEqual(self.studio.google_adc_status(),{})
        output=json.dumps({'ok':True,'project':'p','location':'global','models':[{'model':'gemini-3.1-flash-image','ok':True}]})
        with patch('server.subprocess.run',return_value=subprocess.CompletedProcess([],0,output+'\n','')) as run:
            result=self.studio.check_google_adc({'models':['gemini-3.1-flash-image','gemini-3.1-flash-image',' ']})
        self.assertEqual(json.loads(run.call_args.args[0][-1])['models'],['gemini-3.1-flash-image'])
        self.assertEqual(run.call_args.kwargs['stdin'],subprocess.DEVNULL)
        self.assertTrue(result['ok']);self.assertIn('T',result['checked'])
        self.assertEqual(self.open().google_adc_status(),result)
    def test_a_stalled_check_is_reported(self):
        from unittest.mock import patch
        with patch('server.subprocess.run',side_effect=subprocess.TimeoutExpired('google_check',90)):
            result=self.studio.check_google_adc({})
        self.assertFalse(result['ok']);self.assertIn('90 seconds',result['message']);self.assertIn('checked',result)

class VoiceJobTests(unittest.TestCase):
    """The voice job gets the TTS service, and a project saved with an empty voice uses the default one."""
    setUp=PipelineTests.setUp
    tearDown=PipelineTests.tearDown
    def test_service_and_default_voice(self):
        from unittest.mock import patch
        import runner
        atomic_json(self.p/'text/script.json',copy.deepcopy(SCRIPT))
        import functools
        sys.path.insert(0,str(ENGINE));from core.pipeline import steps
        captured={}
        @functools.wraps(steps.run_step_3)  # the runner passes what the real signature accepts
        def fake(**kwargs):
            captured.update(kwargs);return {'success':True}
        original=Path.cwd()
        try:
            with patch.object(steps,'run_step_3',fake):
                runner.run({'engine':str(ENGINE),'project':str(self.p),'step':'3','settings':{'step3':{'voice':''}}})
        finally:os.chdir(original)
        self.assertEqual(captured['tts_server'],'bytedance')
        self.assertTrue(captured['voice'])

class MotionContextTests(unittest.TestCase):
    """A session for several motion segments lists every target; a missing composition is reported when it ends."""
    def setUp(self):
        if not ENGINE.exists():self.skipTest('Sibling CLI engine is not installed')
        self.temp=tempfile.TemporaryDirectory();root=Path(self.temp.name)
        self.studio=Studio(ENGINE,root/'data',root/'workspace')
        created=self.studio.create({'name':'Motion','source':'','settings':{'step1':{'writing_mode':'direct'}}})
        self.id,self.p=created['id'],Path(created['path'])
        script={'segments':[{'index':i,'content':f'第{i}段','visualizer':'hf'} for i in (1,2,3)]}
        atomic_json(self.p/'text/script.json',script);atomic_json(self.p/'text/mini_summary.json',{'summary':'基调'})
        for i in (1,2,3):recording(self.p/f'voice/voice_{i}.wav')
        self.studio.detail(self.id)
    def tearDown(self):
        if hasattr(self,'temp'):self.temp.cleanup()
    def clip(self,index):
        return self.p/'images/takes'/f'segment_{index}'/self.studio.state(self.p)['takes'][str(index)]
    def test_task_list_and_missing_composition_warning(self):
        launch=self.studio.prepare_agent(self.id,{'step':'4','indices':[1,3]})
        context=Path(launch['context']).read_text()
        for i in (1,3):
            self.assertIn(f'### 段落 {i}',context);self.assertIn(f"`{self.clip(i)}`",context)
        self.assertNotIn('segment_2/',context)
        self.assertEqual(launch['cwd'],str(self.p/'images/takes'))
        (self.clip(3)/'index.html').write_text('<!DOCTYPE html>')
        finished=self.studio.finish_agent(self.id,{})
        self.assertIn('segment 1.',finished['warning']);self.assertNotIn('3',finished['warning'])
        # The new clip Claude Code never composed is gone; the composed one is the segment's visual.
        self.assertEqual(finished['segments'][0]['takes'],[]);self.assertIsNone(finished['segments'][0]['take'])
        self.assertEqual([t['kind'] for t in finished['segments'][2]['takes']],['motion'])
        self.assertEqual(finished['segments'][2]['take'],finished['segments'][2]['takes'][0]['id'])
    def test_single_segment_keeps_its_own_instructions(self):
        launch=self.studio.prepare_agent(self.id,{'step':'4','indices':[2]})
        context=Path(launch['context']).read_text()
        self.assertTrue(context.startswith('# 通用规则'));self.assertIn('为下面 1 个段落',context);self.assertNotIn('### 段落 1',context)
        task=json.loads(Path(launch['task']).read_text());self.assertEqual(task['facts']['selected_segments'],[2])
        work=self.clip(2)
        self.assertEqual(launch['cwd'],str(work));self.assertIn(f'工作目录：`{work}`',context)
        self.assertIn('结束会话不会重新渲染',context);self.assertIn('这是新片段',context)
        self.studio.finish_agent(self.id,{})
    def test_revising_a_clip_works_in_its_folder_and_a_new_clip_keeps_it(self):
        self.studio.prepare_agent(self.id,{'step':'4','indices':[1]})
        first=self.clip(1);(first/'index.html').write_text('<!DOCTYPE html><p>first</p>')
        self.studio.finish_agent(self.id,{})
        launch=self.studio.prepare_agent(self.id,{'step':'4','indices':[1],'take':first.name})
        self.assertEqual(launch['cwd'],str(first));self.assertNotIn('这是新片段',Path(launch['context']).read_text())
        self.studio.finish_agent(self.id,{})
        launch=self.studio.prepare_agent(self.id,{'step':'4','indices':[1],'take':'new'})
        second=self.clip(1);self.assertNotEqual(second,first);self.assertEqual(launch['cwd'],str(second))
        (second/'index.html').write_text('<!DOCTYPE html><p>second</p>')
        finished=self.studio.finish_agent(self.id,{})
        self.assertEqual([t['id'] for t in finished['segments'][0]['takes']],[first.name,second.name])
        self.assertEqual(finished['segments'][0]['take'],second.name)
        self.assertEqual((first/'index.html').read_text(),'<!DOCTYPE html><p>first</p>')
    def test_an_abandoned_new_clip_restores_the_previous_visual(self):
        (self.p/'images/segment_1.png').write_bytes(b'still');self.studio.detail(self.id)
        still=self.studio.state(self.p)['takes']['1']
        self.studio.prepare_agent(self.id,{'step':'4','indices':[1],'take':'new'})
        self.assertFalse((self.p/'images/segment_1.png').exists())
        finished=self.studio.finish_agent(self.id,{})
        self.assertEqual(finished['segments'][0]['take'],still);self.assertEqual((self.p/'images/segment_1.png').read_bytes(),b'still')
        self.assertEqual(finished['segments'][0]['visualizer'],'image');self.assertEqual(len(finished['segments'][0]['takes']),1)
    def test_revising_a_missing_clip_is_refused(self):
        with self.assertRaisesRegex(ValueError,'no longer in the project'):
            self.studio.prepare_agent(self.id,{'step':'4','indices':[1],'take':'motion-19990101-000000-000-dead'})
        with self.assertRaisesRegex(ValueError,'one segment'):
            self.studio.prepare_agent(self.id,{'step':'4','indices':[1,2],'take':'new'})

class SegmentTakeTests(unittest.TestCase):
    """Each segment keeps every still and motion clip it has had; the selected one is in the engine's place."""
    setUp=ProjectTests.setUp
    open=ProjectTests.open
    tearDown=ProjectTests.tearDown
    def takes(self,index=1):
        return self.studio.detail(self.p.name)['segments'][index-1]['takes']
    def select(self,take,index=1):
        return self.studio.select_take(self.p.name,{'index':index,'take':take})
    def clip(self,index=1,frames=2,video=None,composed=1000):
        """A motion clip as a Agent session leaves it, optionally rendered."""
        self.studio.detail(self.p.name)
        work=self.p/'images/takes'/f'segment_{index}'/'motion-20260101-000000-000-abcd';(work/'snapshots').mkdir(parents=True,exist_ok=True)
        (work/'index.html').write_text('<!DOCTYPE html>');(work/'studio-payload.json').write_text('{}')
        for n in range(frames):(work/'snapshots'/f'frame-0{n}-at-{n}.0s.png').write_bytes(b'frame')
        os.utime(work/'index.html',(composed,composed))
        if video:(work/'video.mp4').write_bytes(video)
        return work
    def test_hf_visual_selection_and_delivery_refresh(self):
        script=copy.deepcopy(SCRIPT);script['segments'][0]['visualizer']='hf';atomic_json(self.p/'text/script.json',script)
        # The engine renders an animated segment's clip in place of its still.
        (self.p/'images/segment_1.png').unlink();(self.p/'images/segment_1.mp4').write_bytes(b'video')
        d=self.studio.detail(self.p.name);self.assertEqual(d['segments'][0]['visual'],'images/segment_1.mp4')
        self.assertFalse((self.p/'images/segment_1.png').exists())
        (self.p/'final_video.mp4').write_bytes(b'export')
        self.assertNotEqual(d['revision'],self.studio.detail(self.p.name)['revision'])
    def test_a_new_image_becomes_a_take_and_the_old_one_is_kept(self):
        first=self.takes()[0]['id']
        (self.p/'images/segment_1.png').write_bytes(b'new visual')
        segment=self.studio.detail(self.p.name)['segments'][0]
        self.assertEqual(len(segment['takes']),2);self.assertEqual(segment['take'],segment['takes'][1]['id'])
        self.assertIn('5',self.studio.state(self.p)['stale'])
        after=self.select(first)
        self.assertEqual((self.p/'images/segment_1.png').read_bytes(),b'visual');self.assertEqual(after['segments'][0]['take'],first)
        self.assertEqual(len(after['segments'][0]['takes']),2)
    def test_a_new_image_replaces_a_motion_clip_as_the_visual(self):
        work=self.clip(video=b'video');self.select(work.name)
        (self.p/'images/segment_1.png').write_bytes(b'regenerated')
        segment=self.studio.detail(self.p.name)['segments'][0]
        self.assertEqual(segment['visualizer'],'image');self.assertEqual(segment['visual'],'images/segment_1.png')
        self.assertFalse((self.p/'images/segment_1.mp4').exists());self.assertEqual(len(segment['takes']),3)
    def test_rendered_motion_and_still_trade_places(self):
        still=self.takes()[0]['id'];work=self.clip(video=b'video')
        after=self.select(work.name);segment=after['segments'][0]
        self.assertEqual(segment['visual'],'images/segment_1.mp4');self.assertTrue(segment['motion']['video_current'])
        self.assertEqual((self.p/'images/segment_1.mp4').read_bytes(),b'video');self.assertFalse((self.p/'images/segment_1.png').exists())
        self.assertEqual(json.loads((self.p/'text/script.json').read_text())['segments'][0]['visualizer'],'hf')
        self.assertNotIn('4',after['state']['stale']);self.assertIn('5',after['state']['stale'])
        self.assertNotIn('2',after['state']['stale'])
        back=self.select(still)
        self.assertEqual(back['segments'][0]['visual'],'images/segment_1.png');self.assertEqual((self.p/'images/segment_1.png').read_bytes(),b'visual')
        self.assertFalse((self.p/'images/segment_1.mp4').exists());self.assertNotIn('4',back['state']['stale'])
        self.assertEqual(json.loads((self.p/'text/script.json').read_text())['segments'][0]['visualizer'],'image')
    def test_motion_without_a_render_shows_no_video_but_keeps_the_still(self):
        work=self.clip()
        after=self.select(work.name);segment=after['segments'][0]
        self.assertIsNone(segment['visual']);self.assertEqual(segment['motion']['composition'],f'images/takes/segment_1/{work.name}/index.html')
        self.assertEqual(len(segment['motion']['keyframes']),2);self.assertTrue(segment['motion']['keyframes_current'])
        self.assertIsNone(segment['motion']['video']);self.assertIn('snapshots/frame-01',segment['poster'])
        self.assertEqual(after['state']['stale']['4']['segments'],[1]);self.assertFalse(after['ready']['4'])
        self.assertFalse((self.p/'images/segment_1.png').exists());self.assertEqual(len(segment['takes']),2)
    def test_an_edited_composition_outdates_its_render(self):
        work=self.clip(video=b'video');os.utime(work/'video.mp4',(500,500))
        segment=self.select(work.name)['segments'][0]
        self.assertFalse(segment['motion']['video_current']);self.assertEqual(self.studio.detail(self.p.name)['state']['stale']['4']['segments'],[1])
        os.utime(work/'snapshots/frame-00-at-0.0s.png',(10,10))
        self.assertFalse(self.studio.detail(self.p.name)['segments'][0]['motion']['keyframes_current'])
    def test_a_rendered_clip_reaches_the_engine_when_selected(self):
        work=self.clip();self.select(work.name)
        (work/'video.mp4').write_bytes(b'fresh render')
        segment=self.studio.detail(self.p.name)['segments'][0]
        self.assertEqual(segment['visual'],'images/segment_1.mp4');self.assertEqual((self.p/'images/segment_1.mp4').read_bytes(),b'fresh render')
    def test_selection_is_refused_during_a_job_or_a_session_on_that_segment(self):
        work=self.clip(video=b'video')
        with self.assertRaisesRegex(ValueError,'no longer in the project'):self.select('still-19990101-000000-000-dead')
        state=self.studio.state(self.p);state['agent_active']={'step':'4','indices':[1]};self.studio.persist(self.p,state)
        with self.assertRaises(Conflict):self.select(work.name)
        # Other segments can still change their visual while Claude Code works on segment 1.
        self.select(self.takes(2)[0]['id'],index=2)
        state=self.studio.state(self.p);state.pop('agent_active');self.studio.persist(self.p,state)
        self.studio.jobs['j']={'project':self.p.name,'status':'running'}
        with self.assertRaises(Conflict):self.select(work.name)
    def test_a_version_that_is_not_in_use_can_be_deleted_and_restored(self):
        work=self.clip(video=b'video');still=next(t['id'] for t in self.takes() if t['kind']=='still')
        after=self.studio.delete_take(self.p.name,{'index':1,'take':work.name})
        self.assertFalse(work.exists());self.assertEqual([t['id'] for t in after['segments'][0]['takes']],[still])
        event=after['state']['events'][0];self.assertEqual(event['label'],'Before deleting a version of segment 1')
        self.assertIn(f'images/takes/segment_1/{work.name}/video.mp4',event['files'])
        # Revision history brings it back.
        restored=self.studio.restore(self.p.name,{'revision':event['id']})
        self.assertIn(work.name,[t['id'] for t in restored['segments'][0]['takes']])
    def test_the_version_in_use_and_the_opening_background_in_use_cannot_be_deleted(self):
        still=self.takes()[0]['id']
        with self.assertRaisesRegex(Conflict,'in use'):self.studio.delete_take(self.p.name,{'index':1,'take':still})
        (self.p/'images/opening_bg.png').write_bytes(b'background')
        background=next(t for t in self.studio.detail(self.p.name)['opening']['takes'] if t['kind']=='background')
        with self.assertRaisesRegex(Conflict,'in use'):self.studio.delete_take(self.p.name,{'index':0,'take':background['id']})
        with self.assertRaisesRegex(ValueError,'no longer in the project'):self.studio.delete_take(self.p.name,{'index':1,'take':'still-19990101-000000-000-dead'})
        work=self.clip(video=b'video')
        state=self.studio.state(self.p);state['agent_active']={'step':'4','indices':[1]};self.studio.persist(self.p,state)
        with self.assertRaises(Conflict):self.studio.delete_take(self.p.name,{'index':1,'take':work.name})
    def test_a_cover_other_than_the_chosen_one_can_be_deleted(self):
        for name in ['cover_a.png','cover_b.png']:(self.p/name).write_bytes(name.encode())
        after=self.studio.delete_cover(self.p.name,{'path':'cover_b.png'})
        self.assertEqual(after['covers'],['cover_a.png']);self.assertFalse((self.p/'cover_b.png').exists())
        self.assertEqual(after['state']['events'][0]['label'],'Before deleting a cover');self.assertNotIn('6',after['state']['stale'])
        with self.assertRaisesRegex(ValueError,'no longer in the project'):self.studio.delete_cover(self.p.name,{'path':'cover_b.png'})
    def test_deleting_the_chosen_cover_selects_a_remaining_cover_and_keeps_history(self):
        for name in ['cover_a.png', 'cover_b.png', 'cover_c.png']:
            (self.p/name).write_bytes(name.encode())
        for selected in [None, 'cover_b.png']:
            with self.subTest(selected=selected):
                state=self.studio.state(self.p)
                state['reviewed']['6']='reviewed';state['reviewed']['5']='assembly reviewed'
                if selected:state['selected_cover']=selected
                else:state.pop('selected_cover',None)
                self.studio.persist(self.p,state)
                path=selected or 'cover_a.png'
                after=self.studio.delete_cover(self.p.name,{'path':path})
                self.assertNotIn(path,after['covers'])
                self.assertEqual(after['state']['selected_cover'],after['covers'][0])
                self.assertEqual(self.studio.detail(self.p.name)['state']['selected_cover'],after['covers'][0])
                self.assertNotIn('6',after['state']['reviewed'])
                self.assertEqual(after['state']['reviewed']['5'],'assembly reviewed')
                event=after['state']['events'][0]
                self.assertEqual((self.p/'.studio/history'/event['id']/path).read_bytes(),path.encode())
    def test_deleting_the_last_cover_clears_selection_and_can_be_restored(self):
        path='cover_only.png';(self.p/path).write_bytes(b'only cover')
        state=self.studio.state(self.p);state['selected_cover']=path;state['reviewed']['6']='reviewed'
        self.studio.persist(self.p,state)
        after=self.studio.delete_cover(self.p.name,{'path':path})
        self.assertEqual(after['covers'],[]);self.assertFalse(after['ready']['6'])
        self.assertNotIn('selected_cover',after['state']);self.assertNotIn('6',after['state']['reviewed'])
        restored=self.studio.restore(self.p.name,{'revision':after['state']['events'][0]['id']})
        self.assertEqual(restored['covers'],[path]);self.assertTrue(restored['ready']['6'])
        self.assertEqual((self.p/path).read_bytes(),b'only cover')
    def test_cover_deletion_waits_for_jobs_and_agents(self):
        (self.p/'cover_a.png').write_bytes(b'cover')
        self.studio.jobs['cover-job']={'project':self.p.name,'step':'6','status':'running'}
        with self.assertRaisesRegex(Conflict,'running job'):
            self.studio.delete_cover(self.p.name,{'path':'cover_a.png'})
        self.studio.jobs.clear()
        state=self.studio.state(self.p);state['agent_active']={'step':'1','indices':[]}
        self.studio.persist(self.p,state)
        with self.assertRaisesRegex(Conflict,'Agent session'):
            self.studio.delete_cover(self.p.name,{'path':'cover_a.png'})
        self.assertTrue((self.p/'cover_a.png').exists())
    def test_switching_type_in_segments_uses_the_newest_take_of_that_type(self):
        work=self.clip(video=b'video')
        d=self.studio.detail(self.p.name);value=copy.deepcopy(SCRIPT);value['segments'][0]['visualizer']='hf'
        after=self.studio.save(self.p.name,{'kind':'script','value':value,'expected_hash':d['hashes']['script'],'segments':[1]})
        self.assertEqual(after['segments'][0]['take'],work.name);self.assertEqual(after['segments'][0]['visual'],'images/segment_1.mp4')
        value=copy.deepcopy(SCRIPT);value['segments'][1]['visualizer']='hf'
        after=self.studio.save(self.p.name,{'kind':'script','value':value,'expected_hash':after['hashes']['script'],'segments':[2]})
        # No clip yet: segment 2 waits for one, its still kept among its takes.
        self.assertIsNone(after['segments'][1]['take']);self.assertIsNone(after['segments'][1]['visual'])
        self.assertEqual(after['segments'][1]['visualizer'],'hf');self.assertEqual(len(after['segments'][1]['takes']),1)
        self.assertEqual(after['segments'][0]['visualizer'],'image')
    def test_ending_a_motion_session_keeps_other_outdated_segments(self):
        work=self.clip()
        state=self.studio.state(self.p);state['stale']['4']={'reason':'Visual type changed','segments':[2]}
        state['agent_active']={'step':'4','indices':[1],'launch':'x','owner':0,'raw_before':'','takes':{'1':work.name},'created':[],'previous':{}};self.studio.persist(self.p,state)
        finished=self.studio.finish_agent(self.p.name,{})
        self.assertEqual(finished['finished'],{'step':'4','indices':[1]});self.assertIsNone(finished['warning'])
        self.assertEqual(finished['state']['stale']['4']['segments'],[1,2])
    def test_an_interrupted_session_keeps_other_outdated_segments(self):
        state=self.studio.state(self.p);state['stale']['4']={'reason':'Visual type changed','segments':[2]}
        state['agent_active']={'step':'4','indices':[1],'launch':'x','owner':999999,'raw_before':''};self.studio.persist(self.p,state)
        reopened=self.open().state(self.p)
        self.assertNotIn('agent_active',reopened);self.assertEqual(reopened['stale']['4']['segments'],[1,2])
    def test_an_interrupted_new_clip_is_dropped_and_the_still_returns(self):
        self.studio.detail(self.p.name);still=self.studio.state(self.p)['takes']['1']
        empty=self.p/'images/takes/segment_1/motion-20260101-000000-000-beef';empty.mkdir()
        state=self.studio.state(self.p);state['takes']['1']=empty.name
        state['agent_active']={'step':'4','indices':[1],'launch':'x','owner':999999,'raw_before':'','takes':{'1':empty.name},'created':[1],'previous':{'1':still}};self.studio.persist(self.p,state)
        self.open()
        self.assertFalse(empty.exists());self.assertEqual(self.studio.state(self.p)['takes']['1'],still)
    def test_every_opening_background_is_kept_and_the_newest_is_used(self):
        (self.p/'images/opening_bg.png').write_bytes(b'first background');os.utime(self.p/'images/opening_bg.png',(1000,1000))
        first=self.studio.detail(self.p.name)['opening']
        (self.p/'images/opening_bg.png').write_bytes(b'second background')
        opening=self.studio.detail(self.p.name)['opening']
        self.assertEqual([t['kind'] for t in opening['takes']],['background','background'])
        self.assertEqual(opening['take'],opening['takes'][1]['id']);self.assertEqual(opening['visual'],'images/opening_bg.png')
        self.assertEqual(opening['poster'],opening['takes'][1]['path']);self.assertEqual(first['take'],first['takes'][0]['id'])
    def test_choosing_a_kept_background_places_it_without_a_render(self):
        (self.p/'images/opening_bg.png').write_bytes(b'first background');os.utime(self.p/'images/opening_bg.png',(1000,1000))
        first=self.studio.detail(self.p.name)['opening']['take']
        (self.p/'images/opening_bg.png').write_bytes(b'second background');self.studio.detail(self.p.name)
        state=self.studio.state(self.p);state['stale']={};self.studio.persist(self.p,state)
        after=self.select(first,index=0)
        self.assertEqual((self.p/'images/opening_bg.png').read_bytes(),b'first background');self.assertEqual(after['opening']['take'],first)
        self.assertEqual(self.studio.jobs,{});self.assertIn('5',after['state']['stale'])
        self.assertEqual(len(after['opening']['takes']),2)
    def test_an_earlier_rendered_opening_is_not_a_version_of_the_opening(self):
        # Projects from before Assembly rendered the opening keep their clips, but the opening's visual is its background.
        (self.p/'images/opening_bg.png').write_bytes(b'background')
        old=self.p/'images/takes/opening/motion-20260101-000000-000-abcd';old.mkdir(parents=True);(old/'video.mp4').write_bytes(b'old clip')
        (self.p/'images/opening.mp4').write_bytes(b'old clip')
        opening=self.studio.detail(self.p.name)['opening']
        self.assertEqual([t['kind'] for t in opening['takes']],['background']);self.assertEqual(opening['visual'],'images/opening_bg.png')
        self.assertTrue(old.is_dir());self.assertTrue((self.p/'images/opening.mp4').is_file())

class WorkspaceTests(unittest.TestCase):
    """Projects live in the workspace folder or at any location picked at creation."""
    setUp=ProjectTests.setUp
    open=ProjectTests.open
    tearDown=ProjectTests.tearDown
    def elsewhere(self):
        folder=Path(self.temp.name)/'别处 elsewhere';folder.mkdir();return folder
    def test_default_location_is_the_workspace_outside_the_engine(self):
        location=Path(self.studio.bootstrap()['default_location'])
        self.assertEqual(location,(Path(self.temp.name)/'Grist').resolve());self.assertFalse(location.is_relative_to(self.engine))
    def test_projects_in_earlier_default_folders_stay_listed_where_they_are(self):
        legacy=Path(self.temp.name)/'Stuff 2 Video'/'旧项目';(legacy/'text').mkdir(parents=True)
        shutil.rmtree(self.studio.workspace)
        self.assertEqual([p.resolve() for p in self.open().roots()],[legacy.resolve()])
        # Adopted once: a project taken off the list later does not return.
        atomic_json(self.studio.links_path,{})
        self.assertEqual(self.open().roots(),[])
        self.assertTrue((legacy/'text').is_dir())
    def test_new_project_without_location_goes_in_the_workspace_with_a_clean_name(self):
        created=self.studio.create({'name':'自由写作'})
        self.assertEqual(created['id'],'自由写作');self.assertEqual(Path(created['path']),self.studio.workspace/'自由写作')
        self.assertEqual(self.studio.create({'name':'自由写作'})['id'],'自由写作_2')
    def test_new_project_at_a_chosen_location_is_linked_and_listed(self):
        place=self.elsewhere()
        created=self.studio.create({'name':'Remote book','location':str(place)})
        project=place/'Remote book'
        self.assertEqual(Path(created['path']),project.resolve());self.assertTrue((project/'text').is_dir())
        self.assertNotEqual(created['id'],'Remote book');self.assertEqual(self.studio.project(created['id']),project.resolve())
        self.assertEqual(self.studio.detail(created['id'])['path'],str(project.resolve()))
        listed={p['id']:p for p in self.studio.projects()}
        self.assertTrue(listed[created['id']]['linked']);self.assertFalse(listed[self.p.name]['linked'])
        # The link survives a restart of the service, and a repeat name does not reuse the folder.
        self.assertEqual(self.open().project(created['id']),project.resolve())
        self.assertEqual(Path(self.studio.create({'name':'Remote book','location':str(place)})['path']).name,'Remote book_2')
        self.assertEqual(self.studio.link(project),created['id'])
    def test_project_location_must_be_a_real_absolute_folder(self):
        for location in ['relative/folder',str(Path(self.temp.name)/'missing'),str(self.p/'text/raw.json')]:
            with self.subTest(location=location),self.assertRaises(ValueError):self.studio.create({'name':'x','location':location})
    def test_project_name_cannot_escape_its_location(self):
        place=self.elsewhere()
        for name in ['../escape','..','a/b','.']:
            created=self.studio.create({'name':name,'location':str(place)})
            self.assertEqual(Path(created['path']).parent,place.resolve())
    def test_restart_keeps_the_project_location(self):
        place=self.elsewhere()
        created=self.studio.create({'name':'Remote book','location':str(place)})
        restarted=self.studio.restart(created['id'],{})
        self.assertEqual(Path(restarted['path']).parent,place.resolve());self.assertNotEqual(restarted['id'],created['id'])
    def test_linked_projects_stay_confined_to_registered_folders(self):
        place=self.elsewhere();(place/'unregistered'/'text').mkdir(parents=True)
        for name in [str(place/'unregistered'),'ext-deadbeef-unregistered','../'+place.name]:
            with self.assertRaises(ValueError):self.studio.project(name)
        created=self.studio.create({'name':'Remote book','location':str(place)})
        import shutil;shutil.rmtree(created['path'])
        with self.assertRaises(ValueError):self.studio.project(created['id'])
        self.assertNotIn(created['id'],[p['id'] for p in self.studio.projects()])
    def test_project_id_round_trips_for_agent_launches(self):
        # Launch manifests name the project by id, so the id must resolve back to the folder.
        place=self.elsewhere();created=self.studio.create({'name':'Remote book','location':str(place)})
        for project_id in [created['id'],self.p.name]:
            self.assertEqual(self.studio.project_id(self.studio.project(project_id)),project_id)
        bare=object.__new__(Studio);self.assertEqual(bare.project_id(self.p),self.p.name)

    def test_bootstrap_reports_components_and_no_engine_input_folder(self):
        result=self.studio.bootstrap()
        self.assertNotIn('inputs',result);self.assertNotIn('engine',result)
        self.assertEqual(result['library_folder'],str(self.studio.library_root))
        python=next(c for c in result['components'] if c['name']=='Python')
        self.assertEqual(python['path'],sys.executable)
    def test_existing_project_folder_can_be_opened_and_listed(self):
        place=self.elsewhere();project=place/'旧项目';(project/'text').mkdir(parents=True)
        opened=self.studio.open_existing({'path':str(project)})
        self.assertEqual(self.studio.project(opened['id']),project.resolve())
        self.assertEqual(self.studio.open_existing({'path':str(project)})['id'],opened['id'])
        self.assertEqual(self.studio.open_existing({'path':str(self.p)})['id'],self.p.name)
        for path in ['',str(place),'relative/folder']:
            with self.subTest(path=path),self.assertRaises(ValueError):self.studio.open_existing({'path':path})
    @unittest.skipIf(os.name=='nt','POSIX chmod(0) permission semantics')
    def test_unreadable_project_does_not_stop_the_service(self):
        # For example, a linked project on the Desktop when folder access was not granted.
        place=self.elsewhere();created=self.studio.create({'name':'Private','location':str(place)})
        state=Path(created['path'])/'.studio/state.json';state.chmod(0)
        try:
            listed={p['id']:p for p in self.open().projects()}
            self.assertEqual(listed[created['id']]['problem'],'Cannot open this folder')
            self.assertNotIn('problem',listed[self.p.name])
        finally:state.chmod(0o644)

class RemoveProjectTests(unittest.TestCase):
    """The project list can be cleaned up one by one or all at once, with or without the files."""
    setUp=ProjectTests.setUp
    open=ProjectTests.open
    tearDown=ProjectTests.tearDown
    def listed(self,studio=None):return [p['id'] for p in (studio or self.studio).projects()]
    def remote(self,name='Remote book'):
        place=Path(self.temp.name)/'别处';place.mkdir(exist_ok=True);return self.studio.create({'name':name,'location':str(place)})
    def test_removing_a_workspace_project_hides_it_and_keeps_its_files(self):
        result=self.studio.remove_projects({'ids':[self.p.name]})
        self.assertEqual(result['removed'],[self.p.name]);self.assertNotIn(self.p.name,self.listed())
        self.assertTrue((self.p/'text/raw.json').exists())
        self.assertNotIn(self.p.name,self.listed(self.open()))  # stays removed after a restart
    def test_removing_a_linked_project_drops_the_link_and_keeps_its_files(self):
        created=self.remote();self.studio.remove_projects({'ids':[created['id']]})
        self.assertNotIn(created['id'],self.listed());self.assertTrue((Path(created['path'])/'text').is_dir())
        with self.assertRaises(ValueError):self.studio.project(created['id'])
    def test_a_removed_project_comes_back_when_opened_again(self):
        self.studio.remove_projects({'ids':[self.p.name]})
        self.assertEqual(self.studio.open_existing({'path':str(self.p)})['id'],self.p.name);self.assertIn(self.p.name,self.listed())
    def test_deleting_files_removes_the_folder_and_does_not_hide_a_new_project_of_that_name(self):
        created=self.remote();other=self.studio.create({'name':'Other'})
        self.studio.remove_projects({'ids':[self.p.name,created['id']],'delete_files':True})
        self.assertFalse(self.p.exists());self.assertFalse(Path(created['path']).exists())
        self.assertEqual(self.listed(),[other['id']])
        self.assertEqual(self.studio.create({'name':self.p.name})['id'],self.p.name);self.assertIn(self.p.name,self.listed())
    def test_remove_all_clears_the_list(self):
        self.remote();self.studio.create({'name':'Other'})
        result=self.studio.remove_projects({'ids':self.listed()})
        self.assertEqual(result['projects'],[]);self.assertEqual(self.listed(),[])
    def test_busy_or_unknown_projects_are_refused_without_changing_anything(self):
        other=self.studio.create({'name':'Other'})
        self.studio.jobs['j']={'id':'j','project':self.p.name,'step':'3','status':'running','log':[],'result':None}
        with self.assertRaises(Conflict):self.studio.remove_projects({'ids':[other['id'],self.p.name],'delete_files':True})
        self.assertTrue((self.p/'text').is_dir());self.assertTrue(Path(other['path']).is_dir());self.assertIn(other['id'],self.listed())
        for ids in [[],'x',[1],['no-such-project'],[other['id'],'../escape']]:
            with self.subTest(ids=ids),self.assertRaises(ValueError):self.studio.remove_projects({'ids':ids})
        self.assertIn(other['id'],self.listed())
    def test_delete_files_only_applies_to_the_given_project_folders(self):
        outside=Path(self.temp.name)/'unrelated.txt';outside.write_text('keep')
        # A project folder holding the user data folder is never deleted, even if it is linked.
        data=self.studio.data;(data/'text').mkdir(exist_ok=True)
        self.studio.link(data)
        with self.assertRaises(ValueError):self.studio.remove_projects({'ids':[self.studio.project_id(data)],'delete_files':True})
        self.assertTrue(data.is_dir());self.assertTrue(outside.exists())
    def test_remove_endpoint_confirms_the_request_shape(self):
        # delete_files must be the boolean true; anything else only removes from the list.
        self.studio.remove_projects({'ids':[self.p.name],'delete_files':'yes'})
        self.assertTrue((self.p/'text').is_dir());self.assertNotIn(self.p.name,self.listed())

if __name__=='__main__':unittest.main()
