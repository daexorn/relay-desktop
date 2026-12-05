import base64
import importlib.util
import io
import json
import socket
import stat
import threading
import os
from pathlib import Path
import queue
import tempfile
import time
import threading
import unittest
from unittest import mock
import uuid

SPEC = importlib.util.spec_from_file_location("relay_bridge", Path(__file__).parents[1] / "bridge/relay_bridge.py")
bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bridge)

class HistoryCompletenessTest(unittest.TestCase):
    def test_primary_chain_stitches_compaction_but_drops_retry(self):
        rows = [
            {"type": "user", "uuid": "u1", "parentUuid": None, "message": {"role": "user", "content": "first"}},
            {"type": "assistant", "uuid": "a1_retry", "parentUuid": "u1", "message": {"role": "assistant", "content": "abandoned"}},
            {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "message": {"role": "assistant", "content": "kept1"}},
            {"type": "system", "uuid": "cb", "parentUuid": None, "subtype": "compact_boundary"},
            {"type": "user", "uuid": "u2", "parentUuid": "cb", "message": {"role": "user", "content": "second"}},
            {"type": "assistant", "uuid": "a2", "parentUuid": "u2", "message": {"role": "assistant", "content": "kept2"}},
        ]
        uuids = [r["uuid"] for r in bridge.primary_chain(rows)]
        self.assertEqual(uuids, ["u1", "a1", "u2", "a2"])

    def test_history_window_preserves_all_dialogue(self):
        msgs = []
        for i in range(5):
            msgs.append({"role": "user", "text": f"prompt-{i}"})
            for j in range(400):
                msgs.append({"role": "tool", "tool": "Read", "input": {}, "tool_id": f"t-{i}-{j}"})
                msgs.append({"role": "tool_result", "text": "x" * 2000, "failed": False, "tool_id": f"t-{i}-{j}"})
            msgs.append({"role": "assistant", "text": f"reply-{i}"})
        out = bridge.history_window(msgs)
        users = [m["text"] for m in out if m["role"] == "user"]
        assistants = [m["text"] for m in out if m["role"] == "assistant"]
        self.assertEqual(users, [f"prompt-{i}" for i in range(5)])
        self.assertEqual(assistants, [f"reply-{i}" for i in range(5)])
        tools = [m for m in out if m["role"] in ("tool", "tool_result")]
        self.assertEqual(len(tools), bridge.HISTORY_KEEP_TOOLS)


class UsageResetAndTitlesTest(unittest.TestCase):
    def test_reset_uses_only_the_credit_previewed_in_this_chat(self):
        host = bridge.Bridge.__new__(bridge.Bridge)
        host.reset_lock = threading.Lock()
        host.pending_resets = {}
        credit = {"id": "test-credit", "resetType": "codexRateLimits", "status": "available"}
        consume = mock.Mock(return_value={"outcome": "reset"})
        host.codex = {"consume_reset_credit": consume,
                      "probe_rate_limits": mock.Mock(return_value={"rateLimitResetCredits": {"availableCount": 1, "credits": [credit]}})}
        self.assertIn("Сначала", host._reset_limits("a", "codex", "confirm"))
        self.assertIn("confirm", host._reset_limits("a", "codex", ""))
        self.assertIn("Сначала", host._reset_limits("b", "codex", "confirm"))
        self.assertIn("claude.ai", host._reset_limits("a", "claude", "confirm"))
        consume.assert_not_called()
        self.assertIn("подтвердил", host._reset_limits("a", "codex", "confirm"))
        self.assertIn("Сначала", host._reset_limits("a", "codex", "confirm"))
        consume.assert_called_once_with("test-credit")

    def test_generated_headers_and_commands_are_not_session_names(self):
        title = bridge.relay_title_text("<environment_context>internal cwd</environment_context>\n# Работа с каталогом\nподробности")
        self.assertEqual(title, "Работа с каталогом")
        self.assertEqual(bridge.relay_title_text('<relay-shared-history v=1> truncated'), "")
        self.assertEqual(bridge.relay_title_text('/reset-limits confirm'), "")


class PeerReconnectTest(unittest.TestCase):
    def test_peer_keeps_receiving_after_read_timeouts_and_split_frames(self):
        conn = mock.Mock()
        conn.recv.side_effect = [
            b'{"type":"run_state",', socket.timeout(),
            b'"sid":"s","busy":true}\n', socket.timeout(), socket.timeout(),
            b'{"type":"claude","sid":"s","data":{"type":"result"}}\n'
            b'{"type":"run_state","sid":"s","busy":false}\n', b'',
        ]
        host = mock.Mock()
        peer = bridge.Peer(host, conn)
        peer.watch()
        events = [call.args[0] for call in host.route.call_args_list]
        self.assertEqual([event["type"] for event in events], ["run_state", "claude", "run_state"])
        self.assertEqual([events[0]["busy"], events[-1]["busy"]], [True, False])
        host.drop_peer.assert_called_once_with(peer)


FAKE = '''#!/usr/bin/env python3
import json,sys
def send(x):print(json.dumps(x),flush=True)
for line in sys.stdin:
 r=json.loads(line)
 if r.get('type')=='control_request':
  send({'type':'control_response','response':{'subtype':'success','request_id':r['request_id'],'response':{}}})
 elif r.get('type')=='user':
  send({'type':'control_request','request_id':'test-permission','request':{'subtype':'can_use_tool','tool_name':('mcp__relay_desktop__run_local_command' if r.get('message',{}).get('content',[{}])[0].get('text')=='relay-pc-tool' else 'Edit'),'input':{'file_path':'/tmp/a'}}})
 elif r.get('type')=='control_response':
  send({'type':'assistant','message':{'content':[{'type':'text','text':r['response']['response']['behavior']}]}})
  send({'type':'result','is_error':False,'result':'done'})
'''


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / '-opt-project'
        self.project.mkdir()
        self.sid = str(uuid.uuid4())
        self.path = self.project / (self.sid + '.jsonl')
        self.store = bridge.Transcripts(self.root)

    def write(self, rows):
        self.path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')

    def test_history_follows_parent_links_through_progress(self):
        self.write([
            {'type':'user','uuid':'a','parentUuid':None,'cwd':'/opt/project','message':{'role':'user','content':'Привет'}},
            {'type':'assistant','uuid':'discarded','parentUuid':'a','message':{'role':'assistant','content':'old branch'}},
            {'type':'progress','uuid':'p','parentUuid':'a'},
            {'type':'assistant','uuid':'b','parentUuid':'p','message':{'role':'assistant','content':[{'type':'text','text':'Ответ'}]}},
            {'type':'assistant','uuid':'sub','parentUuid':'b','isSidechain':True,'message':{'role':'assistant','content':'not the main conversation'}},
        ])
        self.assertEqual([m['text'] for m in self.store.history(self.sid)], ['Привет','Ответ'])

    def test_slash_commands_show_as_actions_in_history(self):
        self.write([
            {'type':'user','uuid':'a','message':{'role':'user','content':'Привет'}},
            {'type':'user','uuid':'b','parentUuid':'a','message':{'role':'user','content':'<local-command-caveat>The command below was run directly</local-command-caveat>'}},
            {'type':'user','uuid':'c','parentUuid':'b','message':{'role':'user','content':'<command-name>/model</command-name>\n <command-message>model</command-message>\n <command-args>opus</command-args>'}},
            {'type':'user','uuid':'d','parentUuid':'c','message':{'role':'user','content':'<local-command-stdout>Set model to `opus`</local-command-stdout>'}},
        ])
        rows=self.store.history(self.sid)
        self.assertEqual([r['role'] for r in rows],['user','tool','tool_result'])
        self.assertEqual(rows[1]['input']['command'],'/model opus');self.assertEqual(rows[1]['tool'],'SlashCommand')
        self.assertEqual(rows[2]['text'],'Set model to `opus`');self.assertEqual(rows[2]['tool_id'],rows[1]['tool_id'])

    def test_cached_metadata_refreshes_after_append(self):
        self.write([{'type':'user','uuid':'a','cwd':'/opt/project','message':{'content':'Первая задача'}}])
        self.assertEqual(self.store.sessions()[0]['title'],'Первая задача')
        with self.path.open('a') as f:f.write(json.dumps({'type':'custom-title','customTitle':'Новое название'})+'\n')
        self.assertEqual(self.store.sessions()[0]['title'],'Новое название')
        self.assertEqual(self.store.sessions()[0]['cwd'],'/opt/project')

    def test_partial_last_line_is_ignored(self):
        self.write([{'type':'user','uuid':'a','parentUuid':None,'message':{'role':'user','content':'valid'}}])
        with self.path.open('a') as f:f.write('{"type":"assistant"')
        self.assertEqual(self.store.history(self.sid)[0]['text'],'valid')

    def test_missing_and_injected_session_ids_rejected(self):
        for value in ['../../secret','x; echo no','',str(uuid.uuid4())]:
            with self.assertRaises(ValueError):self.store.path(value)

    def test_user_images_arrive_as_attachments_not_text(self):
        self.write([{'type':'user','uuid':'a','parentUuid':None,'message':{'role':'user','content':[{'type':'text','text':'смотри'},{'type':'image','source':{'media_type':'image/png','data':'aW1n'}}]}}])
        history=self.store.history(self.sid)
        self.assertEqual(history[0]['text'],'смотри')
        self.assertEqual(history[0]['images'],[{'media_type':'image/png','data':'aW1n'}])

    def test_images_beyond_the_budget_become_placeholders(self):
        with mock.patch.object(bridge,'MAX_HISTORY_IMAGES',6):
            self.write([{'type':'user','uuid':'a','parentUuid':None,'message':{'role':'user','content':[{'type':'image','source':{'data':'old-old-old'}}]}},
                        {'type':'user','uuid':'b','parentUuid':'a','message':{'role':'user','content':[{'type':'image','source':{'data':'new'}}]}}])
            history=self.store.history(self.sid)
        self.assertEqual([h['images'][0]['data'] for h in history],['','new'])

    def test_interrupts_and_meta_rows_are_hidden(self):
        self.write([{'type':'user','uuid':'a','parentUuid':None,'message':{'role':'user','content':'вопрос'}},
                    {'type':'user','uuid':'b','parentUuid':'a','message':{'role':'user','content':[{'type':'text','text':'[Request interrupted by user]'}]}},
                    {'type':'assistant','uuid':'c','parentUuid':'b','message':{'role':'assistant','content':[{'type':'text','text':'No response requested.'}]}},
                    {'type':'user','uuid':'d','parentUuid':'c','isMeta':True,'message':{'role':'user','content':[{'type':'text','text':'[Image: source: /tmp/x.png]'}]}},
                    {'type':'user','uuid':'e','parentUuid':'d','message':{'role':'user','content':'[Request interrupted by user for tool use]'}},
                    {'type':'assistant','uuid':'f','parentUuid':'e','message':{'role':'assistant','content':[{'type':'text','text':'ответ'}]}}])
        self.assertEqual([h['text'] for h in self.store.history(self.sid)],['вопрос','ответ'])

    def test_session_meta_is_shared_and_survives_bad_input(self):
        meta=bridge.SessionMeta(self.root/'shared/sessions.json')
        folder=meta.folder(name='Корабли')
        meta.session(self.sid,title='  Якорь   и цепь ',pinned=True,folder=folder,actor='champ')
        with self.assertRaises(ValueError):meta.folder(name='корабли')
        with self.assertRaises(ValueError):meta.session(self.sid,folder='f-missing')
        rows,folders=bridge.SessionMeta(self.root/'shared/sessions.json').apply([{'id':self.sid,'title':'auto','cwd':'/','modified':1}])
        self.assertEqual((rows[0]['title'],rows[0]['auto_title'],rows[0]['folder']),('Якорь и цепь','auto',folder))
        self.assertGreater(rows[0]['pinned'],0)
        self.assertEqual(folders[0]['name'],'Корабли')
        meta.folder(folder,name='Флот');meta.session(self.sid,title='',pinned=False)
        rows,folders=meta.apply([{'id':self.sid,'title':'auto','cwd':'/','modified':1}])
        self.assertEqual((rows[0]['title'],rows[0]['pinned'],rows[0]['folder'],folders[0]['name']),('auto',0.0,folder,'Флот'))
        meta.folder(folder,delete=True)
        rows,folders=meta.apply([{'id':self.sid,'title':'auto','cwd':'/','modified':1}])
        self.assertEqual((rows[0]['folder'],folders),('',[]))

    def test_existing_sessions_are_never_rewritten(self):
        self.write([{'type':'user','uuid':'a','message':{'content':'x'}}])
        original=self.path.read_bytes();self.store.sessions();self.store.history(self.sid)
        self.assertEqual(original,self.path.read_bytes())

    def test_resume_flags_are_not_session_titles(self):
        self.write([{'type':'user','uuid':'a','cwd':'/opt/project','message':{'content':'--resume'}},
                    {'type':'user','uuid':'b','message':{'content':'Сделай удобный интерфейс'}},
                    {'type':'custom-title','customTitle':'--resume'}])
        self.assertEqual(self.store.sessions()[0]['title'],'Сделай удобный интерфейс')
        self.assertEqual(bridge.visible_text('--resume'),'')

    def test_attachment_metadata_is_readable_without_cache_paths(self):
        text='Проверь файл\n<relay-files>'+json.dumps([{'name':'notes.md','path':'/private/cache/notes.md'}])+'</relay-files>'
        visible=bridge.visible_text(text)
        self.assertIn('notes.md',visible)
        self.assertNotIn('/private/cache',visible)

    def test_delete_removes_one_conversation_and_its_subagents_only(self):
        self.write([{'type':'user','uuid':'a','message':{'content':'delete me'}}])
        self.store.sessions()  # Cached metadata must not bring it back.
        other = self.project / (str(uuid.uuid4()) + '.jsonl')
        other.write_text('{"type":"user","message":{"content":"keep me"}}\n')
        children = self.path.with_suffix('') / 'subagents'; children.mkdir(parents=True)
        (children / 'agent.jsonl').write_text('subagent data')
        project_file = self.project / 'source.rs'; project_file.write_text('project file')
        before = self.path.read_bytes()
        self.store.delete(self.sid)
        self.assertIsNone(self.store.find(self.sid))
        self.assertEqual([s['id'] for s in self.store.sessions()], [other.stem])
        self.assertEqual(other.read_text(), '{"type":"user","message":{"content":"keep me"}}\n')
        self.assertEqual(project_file.read_text(), 'project file')
        archives = list((self.project / '.relay-deleted').glob('*/' + self.path.name))
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0].read_bytes(), before)
        self.assertEqual((archives[0].parent / self.sid / 'subagents/agent.jsonl').read_text(), 'subagent data')
        self.store.delete(self.sid)  # Retry after a lost acknowledgement is safe.

    def test_invalid_delete_never_touches_an_unrelated_path(self):
        self.write([{'type':'user','message':{'content':'keep'}}])
        original = self.path.read_bytes()
        for value in ['../../secret', '', None]:
            with self.assertRaises(ValueError): self.store.delete(value)
        self.assertEqual(self.path.read_bytes(), original)

    def test_delete_rolls_back_if_subagent_move_fails(self):
        self.write([{'type':'user','message':{'content':'keep'}}])
        children = self.path.with_suffix(''); children.mkdir()
        original = self.path.read_bytes()
        rename = bridge.os.rename
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2: raise PermissionError('fixture')
            return rename(*args, **kwargs)
        with mock.patch.object(bridge.os, 'rename', side_effect=fail_second):
            with self.assertRaises(PermissionError): self.store.delete(self.sid)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertTrue(children.is_dir())


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.cli=self.root/'claude'
        self.cli.write_text(FAKE);self.cli.chmod(0o700)
        self.events=queue.Queue()
        self.host=bridge.Bridge(send=self.events.put,transcripts=bridge.Transcripts(self.root/'transcripts'),binary=str(self.cli))
        def cleanup_host():
            self.host.close()
            for run in self.host.runs.values():
                for stream in [run.process.stdin,run.process.stdout,run.process.stderr]:
                    stream.close()
        self.addCleanup(cleanup_host)
        self.sid=str(uuid.uuid4())

    def wait(self, kind):
        end=time.monotonic()+5
        while time.monotonic()<end:
            try:event=self.events.get(timeout=.2)
            except queue.Empty:continue
            if event.get('type')==kind:return event
        self.fail('Timed out waiting for '+kind)

    def prompt(self):
        self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'test','mode':'manual'})

    def test_initialize_permission_and_continuation(self):
        self.prompt();event=self.wait('permission');self.assertEqual(event['tool'],'Edit')
        self.host.dispatch({'op':'permission','sid':self.sid,'id':event['id'],'allow':True})
        result=self.wait('claude');self.assertEqual(result['data']['message']['content'][0]['text'],'allow')
        self.wait('claude')
        self.assertFalse(self.host.runs[self.sid].busy)
        # Same process accepts another turn, rather than accidentally forking the conversation.
        pid=self.host.runs[self.sid].process.pid
        self.prompt();self.wait('permission');self.assertEqual(pid,self.host.runs[self.sid].process.pid)

    def test_claude_receives_shared_context_after_switching_back(self):
        path = self.host.transcripts.import_native(self.sid, str(self.root), "agy", [
            {"role": "user", "text": "Проверь редактор"},
            {"role": "assistant", "text": "Тесты редактора прошли"},
        ])
        before = path.read_bytes()
        with mock.patch.object(bridge.Run, "write", autospec=True, side_effect=bridge.Run.write) as write:
            self.host.dispatch({"op": "prompt", "backend": "claude", "sid": self.sid,
                                "cwd": str(self.root), "text": "Что было сделано?"})
            self.wait("permission")
            packet = next(call.args[1] for call in write.call_args_list if call.args[1].get("type") == "user")
            text = packet["message"]["content"][0]["text"]
        self.assertEqual(packet["session_id"], self.sid)
        self.assertIn("Тесты редактора прошли", text)
        self.assertEqual(bridge.visible_text(text), "Что было сделано?")
        self.assertEqual(path.read_bytes(), before)

    def test_desktop_tool_permission_is_delegated_to_native_client(self):
        source=(Path(__file__).parents[1]/'bridge/desktop_mcp.py').read_text()
        with mock.patch.object(bridge,'DESKTOP_SOURCE',source,create=True):
            self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'relay-pc-tool','mode':'manual','desktop_enabled':True})
        event=self.wait('claude')
        self.assertEqual(event['data']['message']['content'][0]['text'],'allow')

    def test_board_ops_and_session_mcp_config(self):
        source=(Path(__file__).parents[1]/'bridge/board.py').read_text()
        with mock.patch.dict('os.environ',{'RELAY_BOARD_DIR':str(self.root/'board'),'HOME':str(self.root)}),mock.patch.object(bridge,'BOARD_SOURCE',source,create=True):
            host=bridge.Bridge(send=self.events.put,transcripts=bridge.Transcripts(self.root/'transcripts'),binary=str(self.cli))
            self.assertTrue(host.board_file.exists())
            # An older Relay must not replace a newer board.py next to the data.
            host.board_file.write_text("BOARD_VERSION = 99\n# newer\n")
            bridge.load_board();self.assertIn('newer',host.board_file.read_text())
            host.board_file.write_text("BOARD_VERSION = 1\n")
            bridge.load_board();self.assertIn('BOARD_VERSION = 3',host.board_file.read_text())
            host.dispatch({'op':'board_apply','actor':'champ','host':'pc','ops':[{'op':'create','title':'Плавильня','status':'todo'}]})
            state=self.wait('board')['state'];self.assertEqual(state['tasks'][0]['title'],'Плавильня');self.assertEqual(state['activity'][0]['actor'],'champ')
            host.dispatch({'op':'board','since':state['rev']});self.assertTrue(self.wait('board')['state']['unchanged'])
            host.dispatch({'op':'board_apply','ops':[{'op':'move','id':'T-404','status':'done'}]})
            self.assertIn('T-404',self.wait('board_error')['message'])
            with mock.patch.object(bridge.subprocess,'Popen',side_effect=OSError('stop')) as popen:
                with self.assertRaises(OSError):bridge.Run(host,self.sid,str(self.root),'default','manual',False)
            args=popen.call_args[0][0];config=json.loads(args[args.index('--mcp-config')+1])
            self.assertEqual(config['mcpServers']['relay_board']['args'],[str(host.board_file),'mcp'])
    def test_cluster_role_is_passed_to_the_system_prompt_not_user_text(self):
        self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'test','mode':'manual','agent_role':'reviewer'})
        self.wait('permission')
        run=self.host.runs[self.sid]
        self.assertEqual(run.agent_role,'reviewer')
        args=run.process.args
        self.assertIn('review agent',args[args.index('--append-system-prompt')+1])
        self.assertNotIn('renders LaTeX',args[args.index('--append-system-prompt')+1])

    def test_plain_session_gets_no_system_prompt(self):
        self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'test','mode':'manual'})
        self.wait('permission')
        self.assertNotIn('--append-system-prompt',self.host.runs[self.sid].process.args)

    def test_leader_gets_cluster_tools_and_custom_prompt_but_workers_do_not(self):
        source=(Path(__file__).parents[1]/'bridge/cluster_mcp.py').read_text()
        run_id=str(uuid.uuid4())
        with mock.patch.object(bridge,'CLUSTER_SOURCE',source,create=True):
            self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'test','mode':'manual','cluster_context':{'run':run_id,'role':'leader'},'custom_prompt':'Follow my project conventions.'})
            self.wait('permission');leader=self.host.runs[self.sid]
            self.assertIn('Follow my project conventions.',leader.process.args[leader.process.args.index('--append-system-prompt')+1])
            configs=json.loads(leader.process.args[leader.process.args.index('--mcp-config')+1])
            self.assertIn('relay_cluster',configs['mcpServers'])
            sid=str(uuid.uuid4())
            self.host.dispatch({'op':'prompt','sid':sid,'cwd':str(self.root),'text':'test','mode':'manual','cluster_context':{'run':run_id,'role':'worker'}})
            self.wait('permission');worker=self.host.runs[sid]
            if '--mcp-config' in worker.process.args:
                self.assertNotIn('relay_cluster',json.loads(worker.process.args[worker.process.args.index('--mcp-config')+1])['mcpServers'])
            self.assertIn('worker directed by the lead',worker.process.args[worker.process.args.index('--append-system-prompt')+1])

    def test_worker_returns_questions_to_the_leader_instead_of_prompting_the_user(self):
        question=FAKE.replace("else 'Edit'", "else ('AskUserQuestion' if r.get('message',{}).get('content',[{}])[0].get('text')=='worker-question' else 'Edit')")
        self.cli.write_text(question)
        self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'worker-question','mode':'manual','cluster_context':{'run':str(uuid.uuid4()),'role':'worker'}})
        event=self.wait('claude')
        self.assertEqual(event['data']['message']['content'][0]['text'],'deny')
        self.assertFalse(self.host.runs[self.sid].pending)

    def test_unknown_cluster_role_does_not_start_a_process(self):
        self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'test','agent_role':'unknown'})
        event=self.wait('error')
        self.assertIn('роль',event['message'])
        self.assertNotIn(self.sid,self.host.runs)

    def test_prompt_during_an_answer_steers_the_same_turn(self):
        self.prompt();self.wait('permission')
        run=self.host.runs[self.sid]
        written=[]
        write=run.write
        run.write=lambda obj:(written.append(obj),write(obj))
        self.prompt()
        self.assertIs(self.host.runs[self.sid],run)
        # Claude Code takes it in at its next step: same turn, one result for both.
        self.assertEqual(written[-1]['priority'],'next');self.assertEqual(written[-1]['type'],'user')
        self.assertEqual(run.turns,1);self.assertTrue(run.busy)
        self.assertEqual(self.host.running(),{self.sid})

    def test_claude_carrying_on_by_itself_is_running_again(self):
        self.prompt();self.wait('permission')
        run=self.host.runs[self.sid]
        self.host.dispatch({'op':'permission','sid':self.sid,'id':'test-permission','allow':True})
        while self.wait('run_state')['busy']:pass
        self.assertFalse(run.busy)
        # A background task finished: Claude Code starts a turn nobody sent.
        stdout=run.process.stdout
        import io
        run.process.stdout=io.StringIO('\n'.join(json.dumps(x) for x in [
            {'type':'system','subtype':'background_tasks_changed','tasks':[{'description':'Сборка мода'}]},
            {'type':'result','result':'started'},
            {'type':'system','subtype':'task_notification','status':'completed'},
            {'type':'system','subtype':'background_tasks_changed','tasks':[]},
            {'type':'assistant','message':{'content':[{'type':'text','text':'Фоновая команда закончилась'}]}},
            {'type':'result','result':'ok'}])+'\n')
        run.closed=False
        threading.Thread(target=run.read,daemon=True).start()
        state=self.wait('run_state');self.assertTrue(state['busy']);self.assertEqual(state['background'],['Сборка мода'])
        # The turn ends but the build still runs: the session stays running.
        self.assertTrue(self.wait('run_state')['busy'])
        # No gap between the command finishing and Claude answering it.
        states=[self.wait('run_state') for _ in range(2)]
        self.assertEqual([x['busy'] for x in states],[True,False])
        run.process.stdout=stdout

    def test_model_switches_live_during_an_answer(self):
        self.prompt();self.wait('permission')
        run=self.host.runs[self.sid]
        with mock.patch.object(run,'control') as control:
            self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'ещё','mode':'auto','model':'opus'})
            control.assert_any_call('set_model',model='opus');control.assert_any_call('set_permission_mode',mode='auto')
            self.host.dispatch({'op':'control','sid':self.sid,'action':'model','value':'default'})
            control.assert_called_with('set_model',model=None)
        self.assertIs(self.host.runs[self.sid],run)

    def test_claude_update_reports_the_new_version(self):
        calls=[]
        def run(args,**kw):
            calls.append(args);return mock.Mock(returncode=0,stdout='Updated to 2.2.0',stderr='')
        versions=iter(['2.1.0 (Claude Code)','2.2.0 (Claude Code)'])
        with mock.patch.object(bridge.subprocess,'run',side_effect=run),mock.patch.object(self.host,'claude_version',side_effect=lambda:next(versions)),mock.patch.object(self.host,'probe_catalog'):
            self.host.dispatch({'op':'claude_update'})
        self.assertTrue(self.wait('claude_update')['running'])
        event=self.wait('claude_update')
        self.assertEqual(calls[0][1:],['update']);self.assertTrue(event['ok']);self.assertTrue(event['changed']);self.assertEqual(event['version'],'2.2.0 (Claude Code)')

    def test_model_command_switches_without_claude(self):
        self.host.catalog={'type':'catalog','models':[{'value':'default','displayName':'Default'},{'value':'claude-fable-5-2','displayName':'Fable 5.2'}],'commands':[]}
        self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'/model fable','mode':'manual'})
        self.assertEqual(self.wait('model_changed')['model'],'claude-fable-5-2')
        self.assertIn('Fable 5.2',self.wait('claude')['data']['message']['content'][0]['text'])
        self.assertEqual(self.wait('claude')['data']['type'],'result')
        self.assertNotIn(self.sid,self.host.runs)  # No Claude process was started for it.
        self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'/model gpt','mode':'manual'})
        self.assertIn('Нет модели',self.wait('claude')['data']['message']['content'][0]['text'])

    def test_catalog_comes_from_initialize(self):
        self.host.learn_catalog({'models':[{'value':'claude-fable-5-2','displayName':'Fable 5.2','description':'x','supportsEffort':True}],
                                 'commands':[{'name':'compact','description':'Сжать','argumentHint':'[focus]'},{'name':'__internal'}],'claude_code_version':'2.1'})
        event=self.wait('catalog')
        self.assertEqual(event['models'],[{'value':'claude-fable-5-2','displayName':'Fable 5.2','description':'x'}])
        self.assertEqual(event['commands'],[{'name':'compact','description':'Сжать','hint':'[focus]'}])

    def test_permission_decline_is_sent_to_claude(self):
        self.prompt();event=self.wait('permission')
        self.host.dispatch({'op':'permission','sid':self.sid,'id':event['id'],'allow':False})
        result=self.wait('claude');self.assertEqual(result['data']['message']['content'][0]['text'],'deny')

    def test_shell_metacharacters_in_model_are_an_argument(self):
        args=bridge.command('/bin/claude',self.sid,True,'name; $(no)','manual')
        self.assertIn('name; $(no)',args);self.assertIn('--resume='+self.sid,args)
        self.assertNotIn('--dangerously-skip-permissions',args)

    def test_invented_permission_mode_rejected(self):
        with self.assertRaises(ValueError):bridge.command('claude',self.sid,False,'default','bypassPermissions')

    def test_native_auto_mode_does_not_skip_permissions(self):
        args=bridge.command('claude',self.sid,False,'default','auto')
        self.assertEqual(args[args.index('--permission-mode')+1],'auto')
        self.assertNotIn('--dangerously-skip-permissions',args)

    def test_effort_default_and_supported_cli_arguments(self):
        default=bridge.command('claude',self.sid,False,'default','manual')
        self.assertNotIn('--effort',default)
        for effort in ['low','medium','high','xhigh','max']:
            with self.subTest(effort=effort):
                args=bridge.command('claude',self.sid,True,'default','auto',effort)
                self.assertEqual(args[args.index('--effort')+1],effort)
                self.assertIn('--resume='+self.sid,args)
                self.assertNotIn('--dangerously-skip-permissions',args)

    def test_invalid_effort_is_rejected_before_starting_claude(self):
        for effort in ['ultra','',None,[],{'level':'high'}]:
            with self.subTest(effort=effort):
                with self.assertRaises(ValueError):
                    bridge.command('claude',self.sid,False,'default','manual',effort)
                with mock.patch.object(bridge,'Run') as constructor:
                    self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'test','effort':effort})
                    event=self.wait('error')
                    self.assertIn('усилий',event['message'])
                    constructor.assert_not_called()
                self.assertFalse(self.host.runs)

    def test_effort_change_waits_for_idle_and_resumes_same_session(self):
        def cleanup(run):
            run.close()
            for stream in [run.process.stdin,run.process.stdout,run.process.stderr]:
                stream.close()
        request={'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'test','mode':'manual','effort':'low'}
        self.host.dispatch(request)
        permission=self.wait('permission')
        first=self.host.runs[self.sid]
        self.addCleanup(cleanup,first)
        self.host.dispatch({'op':'permission','sid':self.sid,'id':permission['id'],'allow':True})
        self.wait('claude');self.wait('claude')
        self.assertFalse(first.busy)
        # The real CLI persists the transcript before returning the turn's result.
        project=self.host.transcripts.root/'project';project.mkdir(parents=True)
        (project/(self.sid+'.jsonl')).write_text(json.dumps({'type':'user','uuid':'first','cwd':str(self.root),'message':{'content':'test'}})+'\n')
        self.host.dispatch(dict(request,effort='high',cwd=str(self.root/'stale')))
        self.wait('permission')
        second=self.host.runs[self.sid]
        self.addCleanup(cleanup,second)
        self.assertTrue(first.closed)
        self.assertNotEqual(first.process.pid,second.process.pid)
        self.assertEqual(second.effort,'high')
        self.assertIn('--resume='+str(self.host.transcripts.find(self.sid)),second.process.args)
        self.assertEqual(second.process.args[second.process.args.index('--effort')+1],'high')

    def save_transcript(self):
        project=self.host.transcripts.root/'project';project.mkdir(parents=True,exist_ok=True)
        (project/(self.sid+'.jsonl')).write_text(json.dumps({'type':'user','uuid':'first','cwd':str(self.root),'message':{'content':'test'}})+'\n')

    def finish_permission(self):
        event=self.wait('permission')
        self.host.dispatch({'op':'permission','sid':self.sid,'id':event['id'],'allow':True})
        self.wait('claude');self.wait('claude')

    def test_external_login_change_restarts_only_idle_process_and_resumes_history(self):
        with mock.patch.object(bridge,'credential_stamp',return_value=('original',)) as stamp:
            self.prompt();self.finish_permission()
            first=self.host.runs[self.sid]
            self.save_transcript()
            stamp.return_value=('new-login',)
            self.prompt();self.wait('permission')
            second=self.host.runs[self.sid]
            self.assertTrue(first.closed)
            self.assertNotEqual(first.process.pid,second.process.pid)
            self.assertIn('--resume='+str(self.host.transcripts.find(self.sid)),second.process.args)
            self.assertEqual(second.turns,1)
            for stream in (first.process.stdin,first.process.stdout,first.process.stderr):stream.close()

    def test_external_login_change_does_not_interrupt_an_active_answer(self):
        with mock.patch.object(bridge,'credential_stamp',return_value=('original',)) as stamp:
            self.prompt();self.wait('permission')
            first=self.host.runs[self.sid]
            stamp.return_value=('new-login',)
            self.prompt();self.wait('permission')
            self.assertIs(self.host.runs[self.sid],first)
            self.assertFalse(first.closed)
            self.assertIsNone(first.process.poll())

    def test_prompt_reserves_turn_before_cli_can_reply_and_rolls_back_failed_write(self):
        self.prompt()
        self.wait("permission")
        run = self.host.runs[self.sid]
        turns = run.turns

        def failed_flush(message):
            self.assertTrue(run.busy)
            self.assertEqual(run.turns, turns + 1)
            raise BrokenPipeError("closed")

        with mock.patch.object(run, "write", side_effect=failed_flush), self.assertRaises(BrokenPipeError):
            run.prompt("next turn")
        self.assertEqual(run.turns, turns)
        self.assertTrue(run.busy)

    def test_auth_error_pauses_even_a_successful_cli_result_without_retrying(self):
        self.cli.write_text(FAKE.replace("elif r.get('type')=='user':", """elif r.get('type')=='user':
  if r['message']['content'][0].get('text')=='auth-failure':
   send({'type':'assistant','error':'authentication_failed','message':{'model':'<synthetic>','content':[{'type':'text','text':'OAuth session expired and could not be refreshed'}]}})
   send({'type':'result','is_error':False,'result':'done'})
   continue"""))
        self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'auth-failure'})
        self.wait('claude')
        result=self.wait('claude')['data']
        first=self.host.runs[self.sid]
        self.assertTrue(result['is_error'])
        self.assertIn('История сохранена',result['errors'][0])
        self.assertTrue(first.auth_failed)
        # The result frame is published before the subsequent run-state update.
        while self.wait('run_state')['busy']:
            pass
        self.assertFalse(first.busy)
        self.assertEqual(len(self.host.runs),1)
        # No automatic repeat. Only the next explicit user prompt starts a fresh CLI.
        self.save_transcript()
        self.prompt();self.wait('permission')
        second=self.host.runs[self.sid]
        self.assertTrue(first.closed)
        self.assertNotEqual(first.process.pid,second.process.pid)
        self.assertIn('--resume='+str(self.host.transcripts.find(self.sid)),second.process.args)
        for stream in (first.process.stdin,first.process.stdout,first.process.stderr):stream.close()

    def test_idle_cleanup_keeps_active_background_pending_and_cluster_work(self):
        self.prompt();permission=self.wait('permission')
        run=self.host.runs[self.sid]
        run.last_activity=time.monotonic()-bridge.IDLE_CLAUDE_SECONDS-1
        self.host.reap_idle_runs()
        self.assertFalse(run.closed)
        self.host.dispatch({'op':'permission','sid':self.sid,'id':permission['id'],'allow':True})
        self.wait('claude');self.wait('claude')
        run.last_activity=time.monotonic()-bridge.IDLE_CLAUDE_SECONDS-1
        for field,value in [('background',['task']),('pending',{'p':{}}),('cluster_context',{'role':'leader'})]:
            original=getattr(run,field);setattr(run,field,value)
            self.host.reap_idle_runs();self.assertFalse(run.closed)
            setattr(run,field,original)
        self.save_transcript()
        self.host.reap_idle_runs()
        self.assertTrue(run.closed)
        self.assertNotIn(self.sid,self.host.runs)
        self.prompt();self.wait('permission')
        self.assertIn('--resume='+str(self.host.transcripts.find(self.sid)),self.host.runs[self.sid].process.args)
        for stream in (run.process.stdin,run.process.stdout,run.process.stderr):stream.close()

    def test_catalog_probe_never_starts_alongside_a_conversation(self):
        self.prompt();self.wait('permission')
        with mock.patch.object(bridge.subprocess,'Popen') as popen:
            self.host.probe_catalog()
            end=time.monotonic()+3
            while self.host.catalog_probe and time.monotonic()<end:time.sleep(.01)
            self.assertFalse(self.host.catalog_probe)
            popen.assert_not_called()

    def test_catalog_probe_finishes_with_eof_without_killing_claude(self):
        process=mock.Mock()
        process.stdin=io.StringIO()
        process.stdout=io.StringIO(json.dumps({'type':'control_response','response':{'response':{'models':[{'value':'opus'}]}}})+'\n')
        with mock.patch.object(bridge.subprocess,'Popen',return_value=process):
            self.host.probe_catalog()
            self.wait('catalog')
            end=time.monotonic()+3
            while self.host.catalog_probe and time.monotonic()<end:time.sleep(.01)
        self.assertFalse(self.host.catalog_probe)
        self.assertTrue(process.stdin.closed)
        process.terminate.assert_not_called();process.kill.assert_not_called()

    def test_user_cli_start_waits_for_catalog_probe_to_finish(self):
        started=threading.Event();release=threading.Event()
        class ProbeOutput:
            def __iter__(self):
                started.set()
                if not release.wait(3):raise RuntimeError('probe release timed out')
                yield json.dumps({'type':'control_response','response':{'response':{'models':[{'value':'opus'}]}}})+'\n'
            def close(self):pass
        probe=mock.Mock();probe.stdin=io.StringIO();probe.stdout=ProbeOutput()
        real_popen=bridge.subprocess.Popen
        calls=[]
        def popen(args,**kwargs):
            calls.append(args)
            return probe if len(calls)==1 else real_popen(args,**kwargs)
        with mock.patch.object(bridge.subprocess,'Popen',side_effect=popen):
            self.host.probe_catalog()
            self.assertTrue(started.wait(3))
            prompt=threading.Thread(target=self.prompt,daemon=True);prompt.start()
            try:
                prompt.join(.1)
                self.assertTrue(prompt.is_alive())
                self.assertEqual(len(calls),1)
            finally:
                release.set()
            prompt.join(3)
            self.assertFalse(prompt.is_alive())
            self.wait('permission')
        self.assertEqual(len(calls),2)

    def test_files_are_saved_outside_the_project_without_overwrite(self):
        files=bridge.decode_files([{'type':'file','name':'../../notes.txt','data':base64.b64encode(b'first').decode()},
                                  {'type':'file','name':'notes.txt','data':base64.b64encode(b'second').decode()}])
        saved=bridge.store_files(self.sid,files,self.root/'uploads')
        self.assertEqual([Path(f['path']).read_bytes() for f in saved],[b'first',b'second'])
        self.assertTrue(all(Path(f['path']).is_relative_to(self.root/'uploads') for f in saved))
        self.assertNotEqual(saved[0]['path'],saved[1]['path'])

    def test_file_only_message_is_accepted(self):
        original=bridge.store_files
        with mock.patch.object(bridge,'store_files',side_effect=lambda sid,files:original(sid,files,self.root/'uploads')):
            self.host.dispatch({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'','files':[{'type':'file','name':'data.txt','data':base64.b64encode(b'hello').decode()}],'mode':'auto'})
            self.wait('permission')
        self.assertEqual(next((self.root/'uploads').glob('*/*/*.txt')).read_bytes(),b'hello')

    def test_invalid_files_are_rejected(self):
        for files in [[{}],[{'type':'file','name':'..','data':''}],[{'type':'file','name':'x','data':'%%%'}]]:
            with self.assertRaises(ValueError):bridge.decode_files(files)

    def test_busy_session_cannot_be_deleted(self):
        self.prompt(); self.wait('permission')
        run = self.host.runs[self.sid]
        self.host.dispatch({'op':'delete_session','sid':self.sid})
        event = self.wait('error')
        self.assertEqual(event['op'], 'delete_session')
        self.assertIs(self.host.runs[self.sid], run)
        self.assertFalse(run.closed)

    def test_idle_session_closes_its_child_before_deletion(self):
        self.prompt(); permission = self.wait('permission')
        run = self.host.runs[self.sid]
        self.addCleanup(lambda: [stream.close() for stream in [run.process.stdin, run.process.stdout, run.process.stderr]])
        self.host.dispatch({'op':'permission','sid':self.sid,'id':permission['id'],'allow':True})
        self.wait('claude'); self.wait('claude')
        project = self.host.transcripts.root / 'project'; project.mkdir(parents=True)
        path = project / (self.sid + '.jsonl'); path.write_text('{"type":"user","message":{"content":"test"}}\n')
        self.host.dispatch({'op':'delete_session','sid':self.sid})
        self.assertEqual(self.wait('session_deleted')['sid'], self.sid)
        self.assertNotIn(self.sid, self.host.runs)
        self.assertTrue(run.closed)
        self.assertFalse(path.exists())

    def test_images_are_bounded(self):
        bridge.validate_images([{'type':'base64','media_type':'image/png','data':base64.b64encode(b'png bytes').decode()}])
        for value in ['bad',{},[{}],[{'type':'base64','media_type':'image/png','data':'%%%'}]]:
            with self.assertRaises(ValueError):bridge.validate_images(value)


class UsageTests(unittest.TestCase):
    def test_stream_values_are_real_fractions_without_raw_data_leaks(self):
        state=bridge.UsageState()
        self.assertFalse(state.snapshot()['available'])
        self.assertEqual(state.snapshot()['updated_at'],0)
        state.observe({'type':'rate_limit_event','rate_limit_info':{'status':'allowed_warning','rateLimitType':'five_hour','utilization':.42,'resetsAt':time.time()+3600,'secret':'do-not-forward'}})
        result=state.snapshot()
        self.assertEqual(result['windows'][0]['utilization'],42)
        self.assertEqual(result['status'],'allowed_warning')
        self.assertNotIn('do-not-forward',json.dumps(result))
        state.observe({'type':'rate_limit_event','rate_limit_info':{'status':'allowed','rateLimitType':'seven_day','utilization':True}})
        self.assertIsNone(state.snapshot()['windows'][1]['utilization'])
        state.observe({'type':'rate_limit_event','rate_limit_info':{'status':'rejected','rateLimitType':'five_hour','resetsAt':time.time()-1}})
        self.assertNotIn('five_hour',[window['id'] for window in state.snapshot()['windows']])

    def test_oauth_uses_only_fixed_endpoint_and_sanitized_windows(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder,'.credentials.json').write_text(json.dumps({'claudeAiOauth':{'accessToken':'fixture-only-secret','expiresAt':(time.time()+3600)*1000,'subscriptionType':'max','scopes':['user:profile']}}))
            response={'five_hour':{'utilization':37.5,'resets_at':'2099-01-01T10:00:00Z'},'seven_day':{'utilization':0,'resets_at':'2099-01-07T10:00:00Z'},'accessToken':'not-for-ui'}
            state=bridge.UsageState()
            with mock.patch.dict(bridge.os.environ,{'CLAUDE_CONFIG_DIR':folder}),mock.patch.object(bridge.urllib.request,'build_opener') as factory:
                factory.return_value.open.return_value=io.BytesIO(json.dumps(response).encode())
                state.fetch_oauth()
                request=factory.return_value.open.call_args.args[0]
                self.assertEqual(request.full_url,'https://api.anthropic.com/api/oauth/usage')
                self.assertEqual(factory.return_value.open.call_args.kwargs['timeout'],6)
            result=state.snapshot()
            self.assertEqual([window['utilization'] for window in result['windows']],[37.5,0])
            self.assertIsInstance(result['windows'][0]['resets_at'],int)
            self.assertNotIn('fixture-only-secret',json.dumps(result))
            self.assertNotIn('not-for-ui',json.dumps(result))
            self.assertIsNone(bridge.UsageNoRedirect().redirect_request(None,None,302,'',{},'https://other.invalid/'))

    def test_expired_or_wrong_scope_credentials_never_send_request(self):
        with tempfile.TemporaryDirectory() as folder:
            for expires,scopes in [(0,['user:profile']),((time.time()+3600)*1000,['user:inference'])]:
                Path(folder,'.credentials.json').write_text(json.dumps({'claudeAiOauth':{'accessToken':'fixture-only-secret','expiresAt':expires,'subscriptionType':'pro','scopes':scopes}}))
                with mock.patch.dict(bridge.os.environ,{'CLAUDE_CONFIG_DIR':folder}),mock.patch.object(bridge.urllib.request,'build_opener') as factory:
                    bridge.UsageState().fetch_oauth()
                    factory.assert_not_called()

    def test_refresh_runs_in_background_and_is_cached_for_sixty_seconds(self):
        state=bridge.UsageState();done=threading.Event()
        with mock.patch.object(state,'fetch_oauth') as fetch:
            state.refresh_async(lambda result:done.set())
            self.assertTrue(done.wait(2))
            state.refresh_async(lambda result:None)
            self.assertEqual(fetch.call_count,1)

    def test_agy_oauth_quota_summary_and_sanitization(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder,'antigravity-oauth-token').write_text(json.dumps({
                'auth_method':'oauth-personal',
                'token':{'access_token':'agy-fixture-secret','expiry':'2099-01-01T13:59:39.985059589Z','refresh_token':'do-not-leak'}
            }))
            summary={'groups':[{'displayName':'Claude and GPT models','buckets':[
                {'bucketId':'3p-weekly','window':'weekly','displayName':'Weekly Limit Remaining','resetTime':'2099-01-07T10:00:00Z','remainingFraction':0.0109},
                {'bucketId':'3p-5h','window':'5h','displayName':'Five Hour Limit Remaining','resetTime':'2099-01-01T18:00:00Z','remainingFraction':1},
            ]}],'secret':'do-not-forward'}
            buckets={'buckets':[
                {'modelId':'gemini-2.5-pro','window':'weekly','remainingFraction':0.1574,'resetTime':'2099-01-05T10:00:00Z'},
                {'modelId':'claude-opus-5-5-high','remainingFraction':0.0109,'resetTime':'2099-01-07T10:00:00Z'},
                {'modelId':'tab_jump_flash_lite_preview','remainingFraction':1},
            ]}
            state=bridge.AgyUsageState()
            with mock.patch.dict(bridge.os.environ,{'AGY_DATA_DIR':folder}),mock.patch.object(bridge.urllib.request,'build_opener') as factory:
                factory.return_value.open.side_effect=[io.BytesIO(json.dumps(summary).encode()),io.BytesIO(json.dumps(buckets).encode())]
                state.fetch_oauth()
                urls=[call.args[0].full_url for call in factory.return_value.open.call_args_list]
                self.assertEqual(urls,[bridge.AgyUsageState.QUOTA_URL,bridge.AgyUsageState.BUCKETS_URL])
                self.assertEqual(factory.return_value.open.call_args_list[0].kwargs['timeout'],6)
            short_snap=state.snapshot(short=True)
            self.assertTrue(short_snap['available'])
            self.assertEqual(short_snap['backend'],'agy')
            self.assertEqual([w['id'] for w in short_snap['windows']],['agy_gemini_weekly','agy_3p_weekly'])
            self.assertEqual([w['utilization'] for w in short_snap['windows']],[84.3,98.9])
            self.assertEqual([w['label'] for w in short_snap['windows']],['Gemini · нед','Claude/GPT · нед'])
            full_snap=state.snapshot(short=False)
            self.assertEqual(full_snap['windows'][0]['label'],'Gemini · Неделя')
            self.assertEqual(full_snap['windows'][1]['label'],'Claude и GPT · Неделя')
            dumped=json.dumps(short_snap)+json.dumps(full_snap)
            self.assertNotIn('agy-fixture-secret',dumped)
            self.assertNotIn('do-not-leak',dumped)
            self.assertNotIn('do-not-forward',dumped)

    def test_unknown_quota_period_is_not_weekly(self):
        windows, _ = bridge.AgyUsageState._parse_quota_buckets({"buckets": [
            {"modelId": "gemini-pro", "remainingFraction": .2, "resetTime": "2099-01-05T10:00:00Z"}]}, time.time())
        self.assertEqual(windows, [])

    def test_agy_expired_token_never_sends_request(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder,'antigravity-oauth-token').write_text(json.dumps({
                'token':{'access_token':'agy-expired','expiry':'2020-01-01T00:00:00.123456789Z'}
            }))
            with mock.patch.dict(bridge.os.environ,{'AGY_DATA_DIR':folder}),mock.patch.object(bridge.urllib.request,'build_opener') as factory:
                state=bridge.AgyUsageState()
                state.fetch_oauth()
                factory.assert_not_called()
                self.assertFalse(state.snapshot()['available'])

    def test_agy_falls_back_to_available_models_when_summary_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder,'antigravity-oauth-token').write_text(json.dumps({
                'token':{'access_token':'agy-fixture','expiry':'2099-01-01T00:00:00Z'}
            }))
            models_resp={'models':{
                'claude-opus':{'displayName':'Claude Opus','modelProvider':'MODEL_PROVIDER_ANTHROPIC','quotaInfo':{'window':'weekly','remainingFraction':0.6,'resetTime':'2099-01-05T00:00:00Z'}},
                'gemini-pro':{'displayName':'Gemini Pro','modelProvider':'MODEL_PROVIDER_GOOGLE','quotaInfo':{'window':'weekly','remainingFraction':0.9,'resetTime':'2099-01-05T00:00:00Z'}},
            }}
            state=bridge.AgyUsageState()
            with mock.patch.dict(bridge.os.environ,{'AGY_DATA_DIR':folder}),mock.patch.object(bridge.urllib.request,'build_opener') as factory:
                factory.return_value.open.side_effect=[io.BytesIO(b'{"groups":[]}'),io.BytesIO(b'{"buckets":[]}'),io.BytesIO(json.dumps(models_resp).encode())]
                state.fetch_oauth()
            snap=state.snapshot()
            self.assertTrue(snap['available'])
            self.assertEqual(snap['source'],'agy_available_models')
            self.assertEqual([(w['id'],w['utilization']) for w in snap['windows']],[('agy_gemini_weekly',10.0),('agy_3p_weekly',40.0)])


if __name__=='__main__':unittest.main()

class FolderAccessTests(unittest.TestCase):
    def test_folder_password_is_connection_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = bridge.SessionMeta(Path(tmp) / "meta.json")
            fid = meta.folder(name="Private")
            sid = str(uuid.uuid4())
            meta.session(sid, folder=fid)
            rows = [{"id": sid, "title": "secret", "cwd": tmp, "modified": 0}]
            grants = set()
            meta.folder_access(fid, "set", "passphrase", grants)
            with self.assertRaises(ValueError):
                meta.folder_access(fid, "open", "bad", grants)
            with self.assertRaises(ValueError):
                meta.folder(fid, delete=True)
            with self.assertRaises(ValueError):
                meta.session(sid, folder="")
            meta.folder_access(fid, "open", "passphrase", grants)
            self.assertEqual(meta.apply(rows, grants)[0][0]["title"], "secret")
            hidden, folders = meta.apply(rows, set())
            self.assertNotIn("secret", json.dumps(hidden))
            self.assertNotIn("password", folders[0])
            self.assertTrue(folders[0]["closed"])
            meta.folder_access(fid, "close", None, grants)
            self.assertTrue(meta.apply(rows, grants)[1][0]["closed"])
            meta.folder_access(fid, "remove", "passphrase", grants)
            self.assertEqual(meta.apply(rows)[0][0]["title"], "secret")


class LegacySessionTests(unittest.TestCase):
    def test_corrupt_rows_do_not_hide_other_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);project=root/'-root';project.mkdir()
            valid=str(uuid.uuid4());legacy=str(uuid.uuid4())
            (project/(valid+'.jsonl')).write_text(json.dumps({'type':'user','cwd':'/tmp','message':{'role':'user','content':'Keep this session'},'uuid':'u'})+'\n')
            (project/(legacy+'.jsonl')).write_bytes(b'[]\nnull\n{"message":null}\n\xff\n'+json.dumps({'type':'user','cwd':'/tmp','message':{'content':'Legacy title'}}).encode()+b'\n{"partial":')
            store=bridge.Transcripts(root)
            self.assertEqual({row['id'] for row in store.sessions()},{valid,legacy})
            self.assertEqual(store.history(legacy)[0]['text'],'Legacy title')

class FileTransferTests(unittest.TestCase):
    def test_real_bytes_are_streamed_with_a_checksum_and_no_cli_prompt(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'mod with spaces.jar';body=bytes(range(256))*1600;path.write_bytes(body)
            events=[];transfer=bridge.FileTransfers(events.append);ident=str(uuid.uuid4())
            transfer.info(ident,str(path),folder)
            self.assertEqual(events[0]['type'],'artifact_info');self.assertEqual(events[0]['size'],len(body))
            self.assertEqual(len(events),1)
            transfer.stream(ident)
            chunks=[e for e in events if e['type']=='desktop_chunk']
            self.assertEqual([e['sequence'] for e in chunks],list(range(len(chunks))))
            self.assertEqual(b''.join(base64.b64decode(e['data']) for e in chunks),body)
            import hashlib
            self.assertEqual(events[-1]['sha256'],hashlib.sha256(body).hexdigest());self.assertFalse(transfer.items)
    def test_missing_file_returns_an_explicit_error(self):
        with tempfile.TemporaryDirectory() as folder:
            events=[];transfer=bridge.FileTransfers(events.append)
            transfer.info(str(uuid.uuid4()),str(Path(folder)/'absent.jar'),folder)
            self.assertIn('не найден',events[0]['error']);self.assertFalse(transfer.items)
    def test_bare_filename_uses_unique_build_output_and_cancellation_closes_it(self):
        with tempfile.TemporaryDirectory() as folder:
            output=Path(folder)/'build/libs';output.mkdir(parents=True);(output/'mod.jar').write_bytes(b'jar')
            events=[];transfer=bridge.FileTransfers(events.append);ident=str(uuid.uuid4())
            transfer.info(ident,'mod.jar',folder);self.assertEqual(events[0]['path'],str(output/'mod.jar'))
            source=transfer.items[ident]['file'];transfer.cancel(ident);self.assertTrue(source.closed);self.assertFalse(transfer.items)
    def test_directory_is_not_offered_as_a_download(self):
        with tempfile.TemporaryDirectory() as folder:
            events=[];transfer=bridge.FileTransfers(events.append)
            transfer.info(str(uuid.uuid4()),folder,folder);self.assertIn('error',events[0]);self.assertFalse(transfer.items)


class HostTests(unittest.TestCase):
    """Claude keeps working when the app disconnects; the next app sees it running."""
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);cli=self.root/'claude'
        cli.write_text(FAKE);cli.chmod(0o700)
        transcripts=bridge.Transcripts(self.root/'transcripts')
        self.host=bridge.Host(lambda send:bridge.Bridge(send=send,transcripts=transcripts,binary=str(cli)))
        self.host.bridge.catalog={'type':'catalog','models':[],'commands':[]}
        self.path=str(self.root/'host.sock')
        threading.Thread(target=self.host.serve,args=(self.path,),daemon=True).start()
        end=time.monotonic()+5
        while not os.path.exists(self.path) and time.monotonic()<end:time.sleep(.02)
        self.addCleanup(self.host.bridge.close)
        self.sid=str(uuid.uuid4())

    def app(self):
        conn=socket.socket(socket.AF_UNIX);conn.connect(self.path);conn.settimeout(5)
        return conn,conn.makefile('rb')

    def next(self,stream,kind):
        while True:
            event=json.loads(stream.readline())
            if event.get('type')==kind:return event

    def test_run_survives_the_app_and_is_replayed(self):
        conn,stream=self.app()
        self.assertEqual(self.next(stream,'hello')['protocol'],4)
        self.assertTrue(stat.S_IMODE(os.stat(self.path).st_mode)&0o077==0)
        conn.sendall((json.dumps({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'test','mode':'manual'})+'\n').encode())
        permission=self.next(stream,'permission')
        conn.close()
        time.sleep(.3)
        run=self.host.bridge.runs[self.sid]
        self.assertTrue(run.busy);self.assertIsNone(run.process.poll())
        other,events=self.app()
        self.assertTrue(self.next(events,'run_state')['busy'])
        self.assertEqual(self.next(events,'permission')['id'],permission['id'])
        other.sendall((json.dumps({'op':'sessions'})+'\n').encode())
        other.sendall((json.dumps({'op':'permission','sid':self.sid,'id':permission['id'],'allow':True})+'\n').encode())
        self.assertEqual(self.next(events,'claude')['data']['message']['content'][0]['text'],'allow')
        self.assertFalse(self.next(events,'run_state')['busy'])
        other.close()

    def test_pc_tools_go_only_to_the_app_that_asked(self):
        first,a=self.app();second,b=self.app()
        self.next(a,'hello');self.next(b,'hello')
        first.sendall((json.dumps({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'test','mode':'manual'})+'\n').encode())
        self.next(a,'permission');self.next(b,'permission')
        owner=self.host.owners[self.sid]
        seen=[]
        with mock.patch.object(owner,'send',side_effect=seen.append):
            self.host.route({'type':'desktop_request','id':'x','sid':self.sid,'tool':'run_local_command','input':{}})
        self.assertEqual([e['id'] for e in seen],['x'])
        first.close();second.close()

    def test_phone_command_returns_through_a_connected_desktop(self):
        def send(conn, value):
            conn.sendall((json.dumps(value) + '\n').encode())
        pc, events = self.app()
        phone, replies = self.app()
        for resource in (pc, events, phone, replies):
            self.addCleanup(resource.close)
        self.next(events, "hello")
        self.next(replies, "hello")
        source = (Path(__file__).parents[1] / "bridge/desktop_mcp.py").read_text()
        with mock.patch.object(bridge, "DESKTOP_SOURCE", source, create=True):
            service = self.host.bridge.desktop_adapter()
        service.can_save_phone_result = lambda sid: False
        send(pc, {"op":"desktop_available","run_local_command":True})
        send(pc, {"op":"phone_tests","sid":self.sid})
        self.assertTrue(self.next(events, "phone_tests")["window_online"])
        config = json.loads(service.config(self.sid, window=True))["mcpServers"]["relay_desktop"]["env"]
        with socket.socket(socket.AF_UNIX) as agent:
            agent.settimeout(4)
            agent.connect(config["RELAY_DESKTOP_SOCKET"])
            send(agent, {"token":config["RELAY_DESKTOP_TOKEN"], "tool":"run_local_command",
                         "input":{"command":"cargo test"}})
            request = self.next(events, "desktop_request")
            self.assertTrue(request["phone_window"])
            send(phone, {"op":"desktop_result","id":request["id"],"result":{"ok":False}})
            send(phone, {"op":"phone_tests","sid":self.sid})
            self.assertEqual(self.next(replies,"phone_tests")["jobs"][0]["stage"], "running")
            send(pc, {"op":"desktop_result","id":request["id"],"result":{"ok":True,"stdout":"passed"}})
            with agent.makefile("rb") as stream:
                self.assertEqual(json.loads(stream.readline())["stdout"], "passed")
        send(phone, {"op":"phone_tests","sid":self.sid})
        self.assertEqual(self.next(replies,"phone_tests")["jobs"][0]["stage"], "done")

    def test_android_appearance_only_routes_to_phone_that_enabled_this_chat(self):
        phone, replies = self.app()
        self.addCleanup(phone.close)
        self.addCleanup(replies.close)
        self.next(replies, "hello")
        source = (Path(__file__).parents[1] / "bridge/desktop_mcp.py").read_text()
        with mock.patch.object(bridge, "DESKTOP_SOURCE", source, create=True):
            service = self.host.bridge.desktop_adapter()
        def access(enabled):
            for value in ({"op":"android_appearance_access","sid":self.sid,"enabled":enabled},
                          {"op":"phone_tests","sid":self.sid}):
                phone.sendall((json.dumps(value) + '\n').encode())
            self.next(replies, "phone_tests")
        access(True)
        self.assertEqual(len(self.host.appearance_clients(self.sid)), 1)
        self.assertFalse(self.host.appearance_clients(str(uuid.uuid4())))
        ident = str(uuid.uuid4())
        self.host.route({"type":"desktop_request","tool":"android_appearance","sid":self.sid,"id":ident})
        self.assertEqual(self.next(replies, "desktop_request")["id"], ident)
        access(False)
        with mock.patch.object(service, "result") as failed:
            self.host.route({"type":"desktop_request","tool":"android_appearance","sid":self.sid,"id":"second"})
            self.assertFalse(failed.call_args.args[1]["ok"])

    def test_new_version_adopts_answers_running_in_the_old_host(self):
        conn,stream=self.app();self.next(stream,'hello')
        conn.sendall((json.dumps({'op':'prompt','sid':self.sid,'cwd':str(self.root),'text':'test','mode':'manual'})+'\n').encode())
        permission=self.next(stream,'permission')
        conn.close()
        # Relay was updated: a host of the new version starts next to the old one.
        cli=self.root/'claude'
        transcripts=bridge.Transcripts(self.root/'transcripts')
        newer=bridge.Host(lambda send:bridge.Bridge(send=send,transcripts=transcripts,binary=str(cli)))
        newer.bridge.catalog={'type':'catalog','models':[],'commands':[]}
        path=str(self.root/'newer.sock')
        threading.Thread(target=newer.serve,args=(path,),daemon=True).start()
        self.addCleanup(newer.bridge.close)
        end=time.monotonic()+5
        while self.sid not in newer.bridge.running() and time.monotonic()<end:time.sleep(.05)
        self.assertIn(self.sid,newer.bridge.running())
        self.assertTrue(self.host.retiring)
        app=socket.socket(socket.AF_UNIX);app.connect(path);app.settimeout(5);events=app.makefile('rb')
        self.assertTrue(self.next(events,'run_state')['busy'])
        self.assertEqual(self.next(events,'permission')['id'],permission['id'])
        # The answer to the permission reaches the old host, its result comes back through the new one.
        app.sendall((json.dumps({'op':'permission','sid':self.sid,'id':permission['id'],'allow':True})+'\n').encode())
        self.assertEqual(self.next(events,'claude')['data']['message']['content'][0]['text'],'allow')
        self.assertFalse(self.next(events,'run_state')['busy'])
        end=time.monotonic()+8
        while self.sid in newer.bridge.running() and time.monotonic()<end:time.sleep(.05)
        self.assertNotIn(self.sid,newer.bridge.running())
        self.assertFalse(self.host.idle())  # The old app still holds its socket through stream.
        stream.close()
        end = time.monotonic() + 5
        while not self.host.idle() and time.monotonic() < end:
            time.sleep(.02)
        self.assertTrue(self.host.idle())
        app.close()

