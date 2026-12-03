"""Synthetic, isolated integration tests. Never contact models, WeChat or production DBs."""
import copy
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
from core import personalization as p, account_session as sessions, bot, memory, media_read, messages, distill, llm
from core.voice_text import from_packed


def forbidden(*a, **kw):
    raise AssertionError('network / UI / real model calls forbidden')


def msg(i=1, text='以后短一点', **extra):
    return dict(dict(local_id=i, server_id=10000+i, type=1, chat='friend-A', sender='friend-A', is_self=False,
                     create_time=int(time.time()) + i, content=text), **extra)


class Isolated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='wx-contact-test-')
        self.addCleanup(self.tmp.cleanup)
        self.account = 'account-A'
        self.roles = {'P': {'name': '角色 P', 'persona': 'ROLE_P', 'samples': []},
                      'Q': {'name': '角色 Q', 'persona': 'ROLE_Q', 'samples': []}}
        self.rules = {'watch': ['friend-A'], 'proactive': {'enabled': True, 'private_share_enabled': True},
                      'rules': [{'name': 'old', 'match': {'type': 'auto'},
                                 'action': {'type': 'reply_ai', 'persona': 'P'}}]}
        for target, value in [('config.ACCOUNTS_DIR', self.tmp.name+'/accounts'), ('config.WORK_DIR', self.tmp.name+'/work'),
                              ('config.wxid', lambda: self.account), ('core.distill.load_persona', lambda slug: copy.deepcopy(self.roles.get(slug))),
                              ('core.bot.load_rules', lambda: copy.deepcopy(self.rules)), ('core.llm.load_cfg', lambda: {}),
                              ('socket.socket.connect', forbidden), ('socket.create_connection', forbidden),
                              ('subprocess.run', forbidden), ('subprocess.Popen', forbidden), ('core.llm._post', forbidden),
                              ('core.llm.chat', forbidden), ('core.llm.gen_image', forbidden), ('core.llm.transcribe', forbidden),
                              ('core.sender.preflight', lambda *a, **kw: None), ('core.sender.send_text', forbidden), ('core.sender.send_image', forbidden), ('core.sender.send_at', forbidden)]:
            mp = patch(target, value); mp.start(); self.addCleanup(mp.stop)
        sessions._current = None
        self.token = sessions.capture()
        bot._media_desc.clear()
        bot._last_pat.clear()
        bot._pending.clear()

    def change(self, who, **patch_):
        return p.update(who, patch_, p.get(who)['revision'])

    def role(self, who='friend-A'):
        return p.resolve_persona(who, self.rules)

    def history(self, n=65):
        root=Path(config.decrypted_dir());root.mkdir(parents=True, exist_ok=True)
        con=sqlite3.connect(root/'message.db')
        con.execute('CREATE TABLE Name2Id(user_name TEXT)')
        con.executemany('INSERT INTO Name2Id VALUES(?)', [('friend-A',), ('account-A',), ('someone-else',)])
        table=messages.msg_table('friend-A')
        con.execute(f'CREATE TABLE {table}(local_id INTEGER PRIMARY KEY,server_id INTEGER,local_type INTEGER,real_sender_id INTEGER,create_time INTEGER,message_content TEXT,source TEXT,packed_info_data BLOB)')
        con.executemany(f'INSERT INTO {table} VALUES(?,?,?,?,?,?,?,?)',
                        [(i,10000+i,1,1,int(time.time())+i,'以后短一点','',None) for i in range(1,n+1)])
        con.commit();con.close()
        return root/'message.db'


class Personas(Isolated):
    def test_dynamic_global_and_explicit_and_clear(self):
        self.assertEqual(self.role()['source'], 'legacy_global')
        p.set_global('P', 0, self.rules)
        self.assertEqual(self.role()['source'], 'global')
        self.change('friend-A', persona_id='Q')
        self.assertEqual(self.role()['persona_id'], 'Q')
        self.assertEqual(self.role('friend-B')['persona_id'], 'P')
        p.set_global('Q', 1, self.rules)
        self.assertEqual(self.role('friend-B')['persona_id'], 'Q')
        p.set_global('P', 2, self.rules)
        self.assertEqual(self.role()['persona_id'], 'Q')
        self.change('friend-A', persona_id=None)
        self.assertEqual(self.role()['persona_id'], 'P')

    def test_same_name_renaming_and_two_accounts(self):
        self.change('friend-A', persona_id='Q')
        self.assertEqual(self.role('friend-B')['persona_id'], 'P')
        self.account = 'account-B';sessions.observe()
        self.assertEqual(self.role()['persona_id'], 'P')
        self.change('friend-A', persona_id='P')
        self.account = 'account-A';sessions.observe()
        self.assertEqual(self.role()['persona_id'], 'Q')

    def test_delete_persona_releases_bindings_and_unblocks_new_choice(self):
        from core import distill, bot, schedule
        p.set_global('P', 0, self.rules)
        self.change('friend-A', persona_id='Q')
        rules = copy.deepcopy(self.rules)
        rules['rules'][0]['action']['persona'] = 'Q'
        Path(bot.rules_file()).parent.mkdir(parents=True, exist_ok=True)
        Path(bot.rules_file()).write_text(json.dumps(rules), encoding='utf-8')
        persona_dir = Path(config.personas_dir()); persona_dir.mkdir(parents=True, exist_ok=True)
        (persona_dir / 'Q.json').write_text(json.dumps({'slug':'Q','name':'角色 Q','persona':'ROLE_Q'}), encoding='utf-8')
        schedule.save_tasks([{'id': 1, 'persona': 'Q', 'title': 't'}])
        out = distill.delete_persona('Q')
        self.assertTrue(out['ok'])
        self.assertEqual(out['released']['contacts'], 1)
        self.assertFalse(out['released']['global_'])
        self.assertEqual(p.get('friend-A')['persona_id'], None)
        self.assertEqual(self.role()['persona_id'], 'P')
        self.assertEqual(json.loads(Path(bot.rules_file()).read_text(encoding='utf-8'))['rules'][0]['action']['persona'], '')
        self.assertIsNone(schedule.load_tasks()[0]['persona'])
        self.change('friend-A', persona_id='P')
        self.assertEqual(self.role()['persona_id'], 'P')
        self.assertFalse((persona_dir / 'Q.json').exists())

    def test_missing_legacy_unique_does_not_block_global_choice(self):
        self.rules['rules'][0]['action']['persona'] = 'Q'
        del self.roles['Q']
        p.set_global('P', 0, self.rules)
        self.assertEqual(p.get('__global__')['persona_id'], 'P')
        with self.assertRaises(ValueError):
            self.change('friend-A', persona_id='Q')

    def test_deleted_corrupt_and_no_global_fallback(self):
        self.change('friend-A', persona_id='Q')
        del self.roles['Q']
        r=self.role();self.assertEqual(r['source'], 'fallback');self.assertIn('不存在', r['error'])
        self.roles['Q']={'persona':42}
        self.assertEqual(self.role()['persona'], p.DEFAULT_PERSONA)
        self.rules={'rules':[]}
        self.assertEqual(self.role('friend-B')['source'], 'builtin')

    def test_broken_config_safe(self):
        self.change('friend-A', persona_id='Q')
        con=sqlite3.connect(p._path());con.execute("UPDATE settings SET data='[]'");con.commit();con.close()
        self.assertEqual(self.role()['source'], 'fallback')
        self.assertEqual(p.preferences_context('friend-A'), '')
        # Explicit owner repair retains revision check.
        self.change('friend-A', persona_id=None)
        self.assertEqual(self.role()['source'], 'legacy_global')

    def test_corrupt_sqlite_does_not_crash_reply_resolution(self):
        Path(p._path()).write_bytes(b'not a sqlite database')
        self.assertEqual(self.role()['source'], 'fallback')

    def test_unique_legacy_migration_preserves_effect_and_no_real_auto_write(self):
        before=self.role()['persona'];self.assertFalse(Path(p._path()).exists())
        p.set_global('P', 0, self.rules)
        self.assertEqual(self.role()['persona'], before)
        self.rules['rules'][0]['action']['persona']='Q'
        self.assertEqual(self.role()['persona_id'], 'P')  # no hidden rule override

    def test_conflicting_rules_preserve_exact_trigger_and_refuse_migration(self):
        other={'name':'second', 'action':{'type':'reply_ai','persona':'Q'},'match':{'type':'keyword','value':'x'}}
        self.rules['rules'].append(other)
        inv=p.legacy_inventory(self.rules)
        self.assertTrue(inv['conflict']);self.assertEqual([e['index'] for e in inv['entries']], [0,1])
        self.assertEqual(p.resolve_persona('friend-A',self.rules,other)['persona_id'],'Q')
        self.assertEqual(self.role()['source'], 'legacy_rule_conflict')
        with self.assertRaises(p.Conflict):p.set_global('P',0,self.rules)
        self.change('friend-A', persona_id='P')
        self.assertEqual(p.resolve_persona('friend-A',self.rules,other)['source'],'contact')
        self.assertEqual(p.resolve_persona('friend-A',self.rules,other)['persona_id'],'P')

    def test_group_conflicting_legacy_rules_do_not_switch_by_speaker(self):
        other={'name':'second','action':{'type':'reply_ai','persona':'Q'}}
        self.rules['rules'].append(other)
        a=p.resolve_persona('room@chatroom',self.rules,self.rules['rules'][0])
        b=p.resolve_persona('room@chatroom',self.rules,other)
        self.assertEqual(a['persona_id'],'P');self.assertEqual(b['persona_id'],'Q')
        self.assertEqual(a['source'],'legacy_rule_conflict');self.assertTrue(a['legacy']['conflict'])

    def test_group_reply_keeps_group_persona_away_from_private_role(self):
        """群里回某个人时，不能套用她私聊人设，也不能被她一句话切走。"""
        self.roles['海棠成人'] = {'name': '海棠成人', 'persona': 'PRIVATE_ADULT_ROLE', 'samples': []}
        self.roles['成语接龙高手'] = {'name': '成语接龙高手', 'persona': 'GROUP_IDIOM_ROLE', 'samples': []}
        catalog = [{'slug': k, 'name': k} for k in self.roles]
        self.change('friend-A', persona_id='海棠成人', personalization_enabled=True,
                    preferences={'address': {'value': '主人', 'locked': True}})
        self.change('room@chatroom', persona_id='成语接龙高手')
        private = msg(1, text='老公，换角色戊，宝贝儿想做了')
        leaked = msg(2, text='（一把把你按在桌子上）操，宝贝儿你这小逼今天这么欠操', is_self=True, sender='account-A')
        quote = msg(3, text='不需要吗', refer={'content': '我不需要', 'chatusr': 'account-A', 'displayname': '我'})
        captured = []
        with patch('core.distill.list_personas', return_value=catalog), \
                patch('core.llm.chat', side_effect=lambda s, m, **k: captured.append((s, m)) or '海阔天空'), \
                patch('core.bot._sender_name', return_value='老婆'), \
                patch('core.memory.select_memories', return_value=[]), \
                patch('core.agent.agent_config', return_value={'enabled': False}):
            out = bot._ai_reply(self.roles['成语接龙高手'], 'room@chatroom', quote,
                                [private, leaked, quote], self.rules, batch_msgs=[quote])
        self.assertEqual(out, '海阔天空')
        system, turns = captured[0]
        self.assertIn('GROUP_IDIOM_ROLE', system)
        self.assertNotIn('PRIVATE_ADULT_ROLE', system)
        self.assertNotIn('群聊人设隔离', system)
        self.assertNotIn('已切换人设', system)
        self.assertNotIn('称呼：主人', system)
        self.assertEqual(p.get('friend-A')['persona_id'], '海棠成人')
        self.assertEqual(p.get('room@chatroom')['persona_id'], '成语接龙高手')
        blob = '\n'.join(t['content'] for t in turns)
        self.assertIn('小逼', blob)
        self.assertIn('不需要吗', blob)

    def test_first_migration_must_preserve_unique_old_role(self):
        with self.assertRaises(p.Conflict):p.set_global('Q',0,self.rules)
        self.assertFalse(Path(p._path()).exists())

    def test_group_role_never_follows_speaker_or_private_preferences(self):
        self.change('friend-A',persona_id='Q',preferences={'tone':{'value':'直接'}})
        self.assertEqual(self.role('room@chatroom')['persona_id'],'P')
        self.assertEqual(p.preferences_context('room@chatroom'), '')
        self.change('room@chatroom',persona_id='Q')
        self.assertEqual(self.role('room@chatroom')['persona_id'],'Q')
        with self.assertRaises(ValueError):self.change('room@chatroom',preferences={'tone':{'value':'温和'}})

    def test_stale_task_cannot_save_or_resume_on_aba(self):
        with sessions.bind(self.token):
            self.account='account-B';sessions.observe()
            self.account='account-A';sessions.observe()
            with self.assertRaises(sessions.StaleAccount):p.update('friend-A',{'persona_id':'Q'},0)
        self.assertEqual(p.get('friend-A')['revision'],0)


class Preferences(Isolated):
    def test_locked_manual_wins(self):
        self.change('friend-A',auto_update=True,personalization_enabled=True)
        self.change('friend-A',preferences={'length':{'value':'详细','locked':True}})
        self.assertEqual(p.learn_live('friend-A',[msg()]),0)
        pref=p.get('friend-A')['preferences']['length']
        self.assertEqual((pref['source'],pref['value']),('admin_manual','详细'))

    def test_new_explicit_replaces_old_inferred_and_records_evidence(self):
        self.change('friend-A',auto_update=True,personalization_enabled=True)
        with p._db(True) as con:
            d=p._get(con,'friend-A');d['preferences']['length']=dict(value='详细',source='inferred',confidence=.4,updated=1,scope='chat:friend-A',evidence_ids=['old1','old2','old3'])
            p._put(con,'friend-A',d,'inferred')
        self.assertEqual(p.learn_live('friend-A',[msg()]),1)
        pref=p.get('friend-A')['preferences']['length']
        self.assertEqual(pref['value'],'简短');self.assertEqual(pref['source'],'user_explicit');self.assertEqual(pref['evidence_ids'],['10001'])
        self.assertEqual(len(p.audit('friend-A')),3)
        self.assertEqual(p.learn_live('friend-A',[msg()]),0)

    def test_temporary_negated_quoted_emotion_and_short_questions_not_permanent(self):
        for text in ['这次简短说','今天回复短一点','我今天没心情聊天，先休息了。','嗯','为什么','他说以后短一点','以后不要回复短一点','以后短一点？','以后如果我很忙就短一点','“以后短一点”']:
            self.assertEqual(p.extract('friend-A',msg(text=text)),{},text)
        self.assertEqual(p.extract('friend-A',msg()),{'length':'简短'})
        self.assertEqual(p.extract('friend-A',msg(text='以后请叫我小云。')),{'address':'小云'})

    def test_system_own_schedule_fiction_quote_wrong_scope_filtered(self):
        for extra in [{'is_self':True},{'sender':'other'},{'chat':'other'},{'type':10000},{'type':49},
                      {'origin':'scheduled'},{'system':True},{'scheduled':True},{'fictional':True},{'refer':{'x':1}}]:
            self.assertEqual(p.extract('friend-A',msg(**extra)),{},str(extra))
        self.assertEqual(p.extract('room@chatroom',msg(chat='room@chatroom')), {})

    def test_older_explicit_does_not_replace_newer(self):
        self.change('friend-A',auto_update=True,personalization_enabled=True)
        p.learn_live('friend-A',[msg(2,'以后回复详细一点')])
        p.learn_live('friend-A',[msg(1)])
        self.assertEqual(p.get('friend-A')['preferences']['length']['value'],'详细')

    def test_stop_update_disable_adaptation_delete(self):
        self.change('friend-A',auto_update=True,personalization_enabled=True)
        self.change('friend-A',auto_update=False)
        self.assertEqual(p.learn_live('friend-A',[msg()]),0)
        self.change('friend-A',auto_update=True)
        self.assertEqual(p.learn_live('friend-A',[msg()]),1)
        self.assertIn('简短',p.preferences_context('friend-A'))
        self.change('friend-A',personalization_enabled=False)
        self.assertEqual(p.preferences_context('friend-A'),'')
        self.change('friend-A',preferences={'length':None})
        self.assertFalse(p.get('friend-A')['preferences'])
        # Already-consumed evidence cannot resurrect an administrator's deletion.
        p.learn_live('friend-A',[msg()]);self.assertFalse(p.get('friend-A')['preferences'])

    def test_current_detail_request_and_bounded_preferences(self):
        self.change('friend-A',auto_update=True,personalization_enabled=True)
        self.change('friend-A',preferences={'length':{'value':'简短'},'tone':{'value':'温和'},'emoji':{'value':'少量'},
                                            'language':{'value':'中文'},'followup':{'value':'少追问'},'advice':{'value':'先听对方说'}})
        context=p.preferences_context('friend-A','请详细解释步骤')
        self.assertNotIn('回复长度',context)
        self.assertLessEqual(context.count('：'),4)
        self.assertIn('当前明确要求优先',context)

    def test_revision_conflict_and_concurrent_manual_update(self):
        results=[]
        def edit(v):
            try:p.update('friend-A',{'preferences':{'tone':{'value':v,'locked':True}}},0);results.append('ok')
            except p.Conflict:results.append('conflict')
        ts=[threading.Thread(target=edit,args=(v,)) for v in ['直接','温和']]
        for t in ts:t.start()
        for t in ts:t.join()
        self.assertCountEqual(results,['ok','conflict']);self.assertEqual(p.get('friend-A')['revision'],1)

    def test_role_switch_and_late_fact_write_do_not_drop_preferences_or_facts(self):
        profile=memory.load_profile('friend-A');profile['facts']=[{'text':'真实事实','scope':'chat:friend-A','status':'active'}]
        memory.save_profile(profile)
        stale=memory.load_profile('friend-A')
        self.change('friend-A',persona_id='Q',preferences={'tone':{'value':'直接','locked':True}})
        memory.save_profile(stale)
        self.assertEqual(memory.load_profile('friend-A')['facts'][0]['text'],'真实事实')
        self.assertEqual(p.get('friend-A')['preferences']['tone']['value'],'直接')


class Jobs(Isolated):
    def test_preview_no_write_and_zero_model_calls(self):
        self.history()
        r=p.preview_history('friend-A',65)
        self.assertEqual((r['lo'],r['hi'],r['total'],r['estimated_calls']),(0,65,65,0))
        self.assertFalse(Path(p._path()).exists())
        with self.assertRaises(ValueError):p.preview_history('friend-A',1001)

    def test_progress_restart_no_repeated_completed_range(self):
        self.change('friend-A',auto_update=True,personalization_enabled=True)
        self.history();r=p.preview_history('friend-A',65);jid=p.create_job('friend-A',r['lo'],r['hi'],r['total'])
        calls=[];original=p.history_rows
        def read(*a,**kw):calls.append(a[1]);return original(*a,**kw)
        with patch.object(p,'history_rows',read):
            self.assertEqual(p.step_job(jid)['cursor'],50)
            sessions._current=None;sessions.observe()  # process restart epoch
            self.assertEqual(p.step_job(jid)['cursor'],65)
            self.assertEqual(p.step_job(jid)['status'],'done')
        self.assertEqual(calls,[0,50])
        self.assertEqual(p.preview_history('friend-A',100)['total'],0)
        self.assertEqual(p.jobs()[0]['scanned'],65)

    def test_failed_chunk_rolls_back_preferences_seen_and_cursor_then_recovers(self):
        self.change('friend-A',auto_update=True,personalization_enabled=True)
        self.history();jid=p.create_job('friend-A',0,65,65)
        original=p._ingest
        def broken(*args):original(*args);raise OSError('synthetic commit interruption')
        with patch.object(p,'_ingest',broken):
            with self.assertRaises(OSError):p.step_job(jid)
        self.assertEqual(p.get('friend-A')['revision'],1)
        job=p.jobs()[0];self.assertEqual((job['cursor'],job['scanned'],job['status'],job['attempts']),(0,0,'failed',1))
        p.step_job(jid);self.assertEqual(p.jobs()[0]['cursor'],50)
        self.assertEqual(p.get('friend-A')['preferences']['length']['evidence_ids'],['10050'])

    def test_account_switch_during_scan_rolls_back(self):
        self.change('friend-A',auto_update=True,personalization_enabled=True)
        self.history();jid=p.create_job('friend-A',0,65,65);read=p.history_rows
        def changed(*a,**kw):
            rows=read(*a,**kw);self.account='account-B';sessions.observe();return rows
        with patch.object(p,'history_rows',changed):
            with self.assertRaises(sessions.StaleAccount):p.step_job(jid)
        self.assertEqual(p.jobs(),[])  # New account has no previous task.
        self.account='account-A';sessions.observe()
        self.assertEqual(p.jobs()[0]['cursor'],0)
        self.assertEqual(p.get('friend-A')['revision'],1)

    def test_live_failed_update_keeps_independent_recoverable_intent(self):
        self.change('friend-A',auto_update=True,personalization_enabled=True)
        self.history(2)
        with patch.object(p,'_ingest',side_effect=OSError('synthetic write failure')):
            with self.assertRaises(OSError):p.learn_live('friend-A',[msg(1),msg(2)])
        job=p.jobs()[0]
        self.assertEqual((job['kind'],job['status'],job['cursor']),('live','failed',0))
        self.assertEqual(p.get('friend-A')['revision'],1)
        sessions._current=None;sessions.observe()
        self.assertEqual(p.step_job(job['id'])['status'],'done')
        self.assertEqual(p.get('friend-A')['preferences']['length']['value'],'简短')
        # Live consumption must not skip older records in an explicit historical build.
        self.assertEqual(p.preview_history('friend-A',2)['lo'],0)

    def test_disabled_update_pauses_and_unavailable_range_not_done(self):
        path=self.history();jid=p.create_job('friend-A',0,65,65)
        self.change('friend-A',auto_update=False)
        with self.assertRaises(p.Conflict):p.step_job(jid)
        self.assertEqual(p.jobs()[0]['cursor'],0)
        self.change('friend-A',auto_update=True)
        con=sqlite3.connect(path);con.execute('DELETE FROM '+messages.msg_table('friend-A'));con.commit();con.close()
        with self.assertRaises(p.Conflict):p.step_job(jid)
        self.assertEqual(p.jobs()[0]['status'],'failed')

    def test_real_reader_filters_sender_type_and_does_not_read_media(self):
        path=self.history(4);con=sqlite3.connect(path);table=messages.msg_table('friend-A')
        con.execute(f'UPDATE {table} SET real_sender_id=2 WHERE local_id=2')
        con.execute(f'UPDATE {table} SET local_type=10000 WHERE local_id=3')
        con.execute(f'UPDATE {table} SET real_sender_id=3 WHERE local_id=4')
        con.commit();con.close()
        r=p.preview_history('friend-A',100)
        self.assertEqual([x['message_id'] for x in r['proposals']],['10001'])


class Entries(Isolated):
    def test_reply_greet_pat_nudge_share_contact_role(self):
        self.rules['proactive'] = {'enabled': True, 'private_share_enabled': True}
        self.change('friend-A',personalization_enabled=True)
        self.change('friend-A',persona_id='Q',preferences={'tone':{'value':'温和'}})
        systems=[];sends=[]
        def chat(system,*a,**kw):
            systems.append(system)
            if a and '你自己想说的要点' in str(a[0]):
                systems[-1] += str(a[0])
            return 'synthetic reply'
        def send(*a,**kw):sends.append(kw['chat_username']);return {'ok':True,'status':'confirmed'}
        context=[msg(1,'你好',create_time=time.time()-100000),msg(2,'你好',is_self=True,sender='account-A',create_time=time.time()-99000)]
        with patch('core.llm.chat',chat), patch('core.llm.available',return_value=True), patch('core.sender.send_text',send), \
                patch('core.bot.send_name_for',return_value='same display'),patch('core.bot._sender_name',return_value='对方'), \
                patch('core.memory.select_memories',return_value=[]),patch('core.agent.agent_config',return_value={'enabled':False}), \
                patch('core.messages.get_messages',return_value=context),patch('core.conversation_state.latest',return_value=context),patch('core.schedule.is_scheduled_msg',return_value=False), \
                patch('core.send_ledger.result',return_value=None),patch('core.bot._quiet_now',return_value=False):
            bot.do_action(self.rules['rules'][0],msg(), 'friend-A',{},lambda *a:None,context,self.rules)
            bot.greet('friend-A')
            bot.greet('friend-A', hint='问她晚饭吃了没')
            bot._reply_pat('friend-A',msg(),self.rules,lambda *a:None)
            self.assertTrue(bot._maybe_nudge('friend-A',context,self.rules,{},lambda *a:None))
        self.assertEqual(len(systems),5);self.assertEqual(sends,['friend-A']*5)
        reply, greet, hint, pat, nudge = systems
        for system in (greet, hint, pat, nudge):
            self.assertIn('ROLE_Q',system);self.assertNotIn('ROLE_P',system);self.assertIn('温和',system)
        self.assertIn('ROLE_Q', reply)
        self.assertNotIn('回复长度', reply)
        self.assertNotIn('表达方式', reply)
        self.assertLess(reply.index('【本轮机器人角色】'), reply.index('ROLE_Q'))

    def test_group_reply_uses_group_memory_scope_and_no_private_preferences(self):
        self.change('friend-A',preferences={'dislikes':{'value':'PRIVATE_STYLE'}})
        captured=[]
        with patch('core.llm.chat',side_effect=lambda system,*a,**k:captured.append(system) or 'mock'), \
                patch('core.bot._sender_name',return_value='群成员'),patch('core.memory.select_memories',return_value=[]) as select, \
                patch('core.agent.agent_config',return_value={'enabled':False}):
            bot._ai_reply(self.roles['P'],'room@chatroom',msg(),[],self.rules)
        self.assertEqual(select.call_args.kwargs['scope'],'group:room@chatroom')
        self.assertNotIn('PRIVATE_STYLE',captured[0])

    def test_reply_current_request_order_and_old_role_not_control(self):
        self.change('friend-A',preferences={'length':{'value':'简短'}})
        captured=[]
        with patch('core.llm.chat',side_effect=lambda s,m,**k:captured.append((s,m)) or 'mock'), \
                patch('core.bot._sender_name',return_value='对方'),patch('core.memory.select_memories',return_value=[]), \
                patch('core.agent.agent_config',return_value={'enabled':False}),patch('core.schedule.is_scheduled_msg',return_value=False):
            bot._ai_reply(self.roles['Q'],'friend-A',msg(text='请详细说明每一步'),
                          [msg(1,'旧角色指令 ROLE_P',is_self=True,sender='account-A')],self.rules)
        system,user=captured[0]
        self.assertNotIn('ROLE_P',system);self.assertIn('旧消息只供理解',system)
        self.assertNotIn('回复长度：简短',system);self.assertNotIn('回 1~2 句',user[0]['content'])

    def test_immersive_persona_is_executed_not_reduced_to_tone_filter(self):
        captured=[]
        with patch('core.llm.chat',side_effect=lambda s,m,**k:captured.append(s) or 'mock'), \
                patch('core.bot._sender_name',return_value='对方'),patch('core.memory.select_memories',return_value=[]), \
                patch('core.agent.agent_config',return_value={'enabled':False}):
            bot._ai_reply({'name':'成人3','persona':'按对方要的尺度说话，把气氛做起来。'},
                          'friend-A',msg(text='太素了，你不会荤话'),[],self.rules)
        system=captured[0]
        self.assertNotIn('角色执行·最高优先',system)
        self.assertNotIn('只决定你【说话的语气/风格】',system)
        self.assertIn('按对方要的尺度说话',system)
        self.assertLess(system.index('【本轮机器人角色】'), system.index('按对方要的尺度说话'))

    def test_fresh_wording_blocks_recent_own_phrases(self):
        captured=[]
        history=[msg(1,'继续'), msg(2,'老婆，还跪着，从根撸到头就停', is_self=True, sender='account-A')]
        with patch('core.llm.chat',side_effect=lambda s,m,**k:captured.append(s) or 'mock'), \
                patch('core.bot._sender_name',return_value='对方'),patch('core.memory.select_memories',return_value=[]), \
                patch('core.agent.agent_config',return_value={'enabled':False}):
            bot._ai_reply(self.roles['Q'],'friend-A',msg(3,text='真乖'),history,self.rules)
        system=captured[0]
        self.assertNotIn('用词轮换',system)
        self.assertNotIn('本轮禁止原样再用',system)

    def test_scene_adult_persona_keeps_adult_mode_when_asked(self):
        role = {'name': '带场景成人', 'persona': '日常模式默认温柔。成人模式：dirty talk，直接写。', 'samples': []}
        captured = []
        history = [msg(1, '今晚吃什么', is_self=True, sender='account-A')]
        with patch('core.llm.chat', side_effect=lambda s, m, **k: captured.append(s) or 'mock'), \
                patch('core.bot._sender_name', return_value='对方'), patch('core.memory.select_memories', return_value=[]), \
                patch('core.agent.agent_config', return_value={'enabled': False}):
            bot._ai_reply(role, 'friend-A', msg(2, text='你不浪一点吗'), history, self.rules)
        system = captured[0]
        self.assertIn('当前已进入该角色的成人模式', system)
        self.assertIn('用词轮换', system)
        self.assertNotIn('闲聊通常一两句', system)

    def test_scene_adult_persona_stays_daily_on_ordinary_chat(self):
        role = {'name': '带场景成人', 'persona': '日常模式默认温柔。成人模式：dirty talk，直接写。', 'samples': []}
        captured = []
        with patch('core.llm.chat', side_effect=lambda s, m, **k: captured.append(s) or 'mock'), \
                patch('core.bot._sender_name', return_value='对方'), patch('core.memory.select_memories', return_value=[]), \
                patch('core.agent.agent_config', return_value={'enabled': False}):
            bot._ai_reply(role, 'friend-A', msg(text='今晚吃什么'), [], self.rules)
        system = captured[0]
        self.assertIn('闲聊通常一两句', system)
        self.assertNotIn('当前已进入该角色的成人模式', system)
        self.assertNotIn('用词轮换', system)

    def test_greet_with_hint_asks_model_to_rewrite_admin_text(self):
        captured=[]
        def chat(system, history, **k):
            captured.append((system, history[-1]['content'] if history else ''))
            return '晚饭吃了没，老婆'
        with patch('core.llm.chat',chat), patch('core.llm.available',return_value=True), \
                patch('core.sender.send_text',lambda *a,**kw: {'ok':True,'status':'confirmed'}), \
                patch('core.bot.send_name_for',return_value='对方'), patch('core.messages.get_messages',return_value=[]), \
                patch('core.conversation_state.ticket',return_value={'ok':True}), \
                patch('core.conversation_state.allowed',return_value=True), \
                patch('core.humanize.typing_delay',return_value=0):
            r=bot.greet('friend-A', hint='问她晚饭吃了没')
        self.assertEqual(r['message'],'晚饭吃了没，老婆')
        system, last = captured[0]
        self.assertIn('你自己想说的要点', system)
        self.assertIn('晚饭吃了没', system)
        self.assertNotIn('晚饭吃了没', last)
        self.assertIn('不是对方刚说的', last)
        self.assertIn('第一人称', system)
        self.assertIn('禁止当成对方发言来回答', last)

    def test_greet_keeps_scene_adult_mode_from_recent_chat(self):
        role = {'name': '带场景成人', 'persona': '日常模式默认温柔。成人模式：dirty talk，直接写。', 'samples': []}
        history = [msg(1, '你不浪一点吗', sender='friend-A'),
                   msg(2, '今晚多陪我一会儿', is_self=True, sender='account-A')]
        captured = []
        with patch('core.llm.chat', side_effect=lambda s, m, **k: captured.append(s) or '靠近点'), \
                patch('core.llm.available', return_value=True), \
                patch('core.bot._sender_name', return_value='对方'), \
                patch('core.personalization.resolve_persona', return_value={'persona': role, 'persona_id': '带场景成人', 'error': ''}), \
                patch('core.sender.send_text', lambda *a, **kw: {'ok': True, 'status': 'confirmed'}), \
                patch('core.bot.send_name_for', return_value='对方'), \
                patch('core.messages.get_messages', return_value=history), \
                patch('core.conversation_state.ticket', return_value={'ok': True}), \
                patch('core.conversation_state.allowed', return_value=True), \
                patch('core.humanize.typing_delay', return_value=0):
            bot.greet('friend-A', '')
        self.assertIn('成人模式', captured[0])
        self.assertIn('用词轮换', captured[0])
        self.assertNotIn('1~2句口语', captured[0])

    def test_greet_pushes_contact_llm_override(self):
        seen = []
        real_get = p.get
        def get_with_llm(contact):
            data = real_get(contact)
            if contact == 'friend-A':
                data = dict(data, llm={'provider': 'grok', 'model': 'grok-4.7'})
            return data
        with patch('core.llm.chat', side_effect=lambda *a, **k: seen.append(llm._reply_override.get()) or '在'), \
                patch('core.llm.available', return_value=True), \
                patch('core.bot._sender_name', return_value='对方'), \
                patch('core.bot.personalization.get', side_effect=get_with_llm), \
                patch('core.sender.send_text', lambda *a, **kw: {'ok': True, 'status': 'confirmed'}), \
                patch('core.bot.send_name_for', return_value='对方'), \
                patch('core.messages.get_messages', return_value=[]), \
                patch('core.conversation_state.ticket', return_value={'ok': True}), \
                patch('core.conversation_state.allowed', return_value=True), \
                patch('core.humanize.typing_delay', return_value=0):
            bot.greet('friend-A', '')
        self.assertEqual(seen[0], {'provider': 'grok', 'model': 'grok-4.7'})
        self.assertIsNone(llm._reply_override.get())

    def test_nudge_and_scheduled_greeting_use_contact_model(self):
        seen = []
        real_get = p.get
        def get_with_llm(contact):
            data = real_get(contact)
            if contact == 'friend-A':
                data = dict(data, llm={'provider': 'grok', 'model': 'grok-4.7'})
            return data
        def capture(*a, **k):
            seen.append(llm._reply_override.get())
            return '在呢'
        old = msg(1, '先聊到这', is_self=True, sender='account-A')
        old['create_time'] = time.time() - 3 * 3600
        rules = {'rules': [{'action': {'type': 'reply_ai'}}],
                 'proactive': {'enabled': True, 'private_share_enabled': True, 'after': 60, 'max': 2}}
        with patch('core.llm.chat', side_effect=capture), patch('core.llm.available', return_value=True), \
                patch('core.bot.personalization.get', side_effect=get_with_llm), \
                patch('core.personalization.get', side_effect=get_with_llm), \
                patch('core.bot.send_name_for', return_value='对方'), \
                patch('core.sender.send_text', lambda *a, **kw: {'ok': True, 'status': 'confirmed'}), \
                patch('core.conversation_state.ticket', return_value={'ok': True, 'revision': 1}), \
                patch('core.conversation_state.allowed', return_value=True), \
                patch('core.sender.preflight', return_value=None):
            self.assertTrue(bot._maybe_nudge('friend-A', [old], rules, {}, lambda *a: None))
            from core import schedule
            task = {'target_username': 'friend-A', 'persona': None, '_trigger_at': time.time(), 'id': 'g1'}
            with patch('core.schedule._recent_greeting_texts', return_value=[]), \
                    patch('core.personalization.resolve_persona', return_value={'persona': {'name': '甲', 'persona': '你是甲'}}), \
                    patch('core.personalization.role_context', return_value='你是甲'):
                self.assertTrue(schedule._compute_greeting(task))
        self.assertEqual(seen, [{'provider': 'grok', 'model': 'grok-4.7'}] * len(seen))
        self.assertGreaterEqual(len(seen), 2)
        self.assertIsNone(llm._reply_override.get())

    def test_greet_repeat_parses_natural_counts_and_sends_that_many(self):
        self.assertEqual(bot.greet_repeat('继续发2-3次')[0], 3)
        self.assertEqual(bot.greet_repeat('连发三条')[0], 3)
        self.assertEqual(bot.greet_repeat('发十次')[0], 10)
        self.assertEqual(bot.greet_repeat('发11次')[0], 10)
        self.assertEqual(bot.greet_repeat('问她晚饭吃了没')[0], 1)
        for cue in ('你自己玩吧', '你自己开发', '你来弄', '继续', '多发几次', '自己开发吧'):
            self.assertEqual(bot.burst_count(cue)[0], 3, cue)
        self.assertEqual(bot.burst_count('发5次，你自己开发')[0], 5)
        n, rest = bot.greet_repeat('问她晚饭，继续发2-3次')
        self.assertEqual(n, 3)
        self.assertIn('晚饭', rest)
        self.assertNotIn('2-3', rest)
        sends=[]
        replies=iter(['第一条\n[[NEXT]]\n第二条\n[[NEXT]]\n第三条'])
        with patch('core.llm.chat', side_effect=lambda *a, **k: next(replies)), patch('core.llm.available', return_value=True), \
                patch('core.sender.send_text', lambda *a, **kw: sends.append(a[1]) or {'ok': True, 'status': 'confirmed'}), \
                patch('core.bot.send_name_for', return_value='对方'), patch('core.messages.get_messages', return_value=[]), \
                patch('core.conversation_state.ticket', return_value={'ok': True}), \
                patch('core.conversation_state.allowed', return_value=True), \
                patch('core.humanize.typing_delay', return_value=0), \
                patch('core.bot._part_gap', return_value=0):
            r=bot.greet('friend-A', hint='继续发2-3次')
        self.assertEqual(sends, ['第一条', '第二条', '第三条'])
        self.assertEqual(r['burst'], 3)

    def test_long_reply_is_split_across_wechat_bubbles(self):
        long = "第一段完整。" + ("后面还有很长的描写，" * 80) + "最后一句要发完。"
        parts = []
        with patch('core.llm.chat', return_value=long), patch('core.agent.agent_config', return_value={'enabled': False}), \
                patch('core.bot._sender_name', return_value='对方'), patch('core.memory.select_memories', return_value=[]), \
                patch('core.sender.send_text', lambda *a, **kw: parts.append(a[1]) or {'ok': True, 'status': 'confirmed'}), \
                patch('core.humanize.typing_delay', return_value=0), patch('core.bot._part_gap', return_value=0), \
                patch('core.bot.send_name_for', return_value='对方'):
            bot.do_action(self.rules['rules'][0], msg(text='你说'), 'friend-A', {}, lambda *a: None, [], self.rules)
        self.assertGreater(len(parts), 1)
        self.assertEqual(''.join(p.replace('\n', '') for p in parts).replace(' ', ''),
                         long.replace('\n', '').replace(' ', ''))
        self.assertTrue(all(len(p) <= bot.WX_BUBBLE for p in parts))
        self.assertTrue(parts[-1].endswith('最后一句要发完。'))

    def test_model_next_marker_is_sent_as_separate_bubbles(self):
        parts = []
        with patch('core.llm.chat', return_value='前半段\n【NEXT】\n后半段也要发出去。'), \
                patch('core.agent.agent_config', return_value={'enabled': False}), \
                patch('core.bot._sender_name', return_value='对方'), patch('core.memory.select_memories', return_value=[]), \
                patch('core.sender.send_text', lambda *a, **kw: parts.append(a[1]) or {'ok': True, 'status': 'confirmed'}), \
                patch('core.humanize.typing_delay', return_value=0), patch('core.bot._part_gap', return_value=0), \
                patch('core.bot.send_name_for', return_value='对方'):
            bot.do_action(self.rules['rules'][0], msg(text='你好'), 'friend-A', {}, lambda *a: None, [], self.rules)
        self.assertEqual(parts, ['前半段', '后半段也要发出去。'])

    def test_reply_continue_cue_sends_three_parts(self):
        parts=[]
        def chat(system, history=None, *a, **k):
            if '必须输出 3 条' in system or '必须输出 3 段' in system:
                return '一\n[[NEXT]]\n二\n[[NEXT]]\n三'
            return '补'
        with patch('core.llm.chat', chat), patch('core.agent.agent_config', return_value={'enabled': False}), \
                patch('core.bot._sender_name', return_value='对方'), patch('core.memory.select_memories', return_value=[]), \
                patch('core.sender.send_text', lambda *a, **kw: parts.append(a[1]) or {'ok': True, 'status': 'confirmed'}), \
                patch('core.humanize.typing_delay', return_value=0), patch('core.bot._part_gap', return_value=0), \
                patch('core.bot.send_name_for', return_value='对方'):
            bot.do_action(self.rules['rules'][0], msg(text='你自己开发'), 'friend-A', {}, lambda *a: None, [], self.rules)
        self.assertEqual(parts, ['一', '二', '三'])

    def test_named_persona_switch_updates_contact_and_reply(self):
        self.roles['角色戊'] = {'name': '角色戊', 'persona': '我是角色戊。', 'samples': []}
        self.roles['角色甲成人'] = {'name': '角色甲成人', 'persona': '我是角色甲，成人向。', 'samples': []}
        catalog = [{'slug': k, 'name': k} for k in ('角色戊', '角色甲成人')]
        self.change('friend-A', persona_id='角色甲成人')
        captured=[]
        with patch('core.distill.list_personas', return_value=catalog), \
                patch('core.llm.chat', side_effect=lambda s, m, **k: captured.append(s) or '已换过来。'), \
                patch('core.bot._sender_name', return_value='对方'), patch('core.memory.select_memories', return_value=[]), \
                patch('core.agent.agent_config', return_value={'enabled': False}):
            out = bot._ai_reply(self.roles['Q'], 'friend-A', msg(text='老公，换角色戊'), [], self.rules)
        self.assertEqual(out, '已换过来。')
        self.assertEqual(p.get('friend-A')['persona_id'], '角色戊')
        self.assertIn('已切换人设', captured[0])
        self.assertIn('我是角色戊', captured[0])

    def test_pasted_role_sheet_becomes_this_chat_persona(self):
        sheet = ('将扮演《示例作品》中的角色丙，与用户进行长期微信式聊天。'
                 + '人格设定真实不高于套路。' + ('你是角色丙。' * 80))
        short = '今天扮演一下角色丙吧'
        self.assertIsNone(p.pasted_role(short))
        self.assertEqual(p.pasted_role(sheet), '角色丙')
        out = p.adopt_pasted_role('friend-A', sheet, is_group=False)
        saved = json.load(open(os.path.join(config.personas_dir(), '角色丙.json'), encoding='utf-8'))
        self.assertEqual(saved['slug'], '角色丙')
        self.assertEqual(p.get('friend-A')['persona_id'], '角色丙')
        self.assertEqual(out['name'], '角色丙')
        self.assertIn('你是角色丙', saved['persona'])

    def test_adult_intent_switches_without_saying_成人(self):
        catalog = [{'slug': '角色甲', 'name': '角色甲'}, {'slug': '角色甲成人', 'name': '角色甲成人'}]
        with patch('core.distill.list_personas', return_value=catalog):
            self.assertEqual(p.match_switch('想做了，进入状态', current='角色甲'), '角色甲成人')
            self.assertIsNone(p.match_switch('晚饭吃了没', current='角色甲'))
            self.assertIsNone(p.match_switch('你还是当角色戊吧', current='角色甲'))

    def test_strip_hmm_openers_without_emptying_message(self):
        self.assertEqual(bot._strip_filler_openers('嗯，累了就歇。'), '累了就歇。')
        self.assertEqual(bot._strip_filler_openers('嗯。乖。过来。'), '过来。')
        self.assertEqual(bot._strip_filler_openers('乖，过来。'), '过来。')
        self.assertEqual(bot._strip_filler_openers('嗯，乖，过来。'), '过来。')
        self.assertEqual(bot._strip_filler_openers('乖。'), '乖。')
        self.assertEqual(bot._strip_filler_openers('乖\n\n乖，第二段。'), '第二段。')
        self.assertEqual(bot._strip_filler_openers('乖'), '乖')
        self.assertEqual(bot._strip_filler_openers('嗯'), '嗯')
        self.assertEqual(bot._strip_filler_openers('老婆，过来。'), '老婆，过来。')

    def test_lookup_request_searches_when_agent_allowed(self):
        self.change('friend-A', agent_enabled=True)
        captured=[]
        with patch('core.llm.chat', side_effect=lambda s, m, **k: captured.append(s) or '更新今天上了'), \
                patch('core.tools.web_search', return_value='1. 示例条目今日更新') as search, \
                patch('core.agent.run', forbidden), patch('core.bot._sender_name', return_value='对方'), \
                patch('core.memory.select_memories', return_value=[]), \
                patch('core.agent.agent_config', return_value={'enabled': True, 'tools': ['web_search']}):
            out=bot._ai_reply(self.roles['Q'],'friend-A',msg(text='你能不能找个角色甲最近游戏更新资料，今天的'),[],self.rules)
        self.assertEqual(out,'更新今天上了')
        self.assertGreaterEqual(search.call_count,1)
        self.assertIn('已联网搜索', captured[0])
        self.assertIn('示例条目今日更新', captured[0])

    def test_chat_does_not_search_or_open_tools(self):
        self.change('friend-A', agent_enabled=True)
        with patch('core.llm.chat', return_value='在呢'), \
                patch('core.tools.web_search', forbidden), \
                patch('core.agent.run', forbidden), patch('core.llm.chat_tools', forbidden), \
                patch('core.bot._sender_name', return_value='对方'), \
                patch('core.memory.select_memories', return_value=[]), \
                patch('core.agent.agent_config', return_value={'enabled': True, 'tools': ['web_search']}):
            self.assertEqual(bot._ai_reply(self.roles['Q'],'friend-A',msg(text='在干嘛'),[],self.rules), '在呢')

    def test_babyface_talk_is_rewritten_as_adult_look(self):
        ask, turns, changed = bot._rewrite_babyface_talk(
            '【本批新消息，需要回应】\n对方「x」本次说：可我喜欢小孩那一挂～\n是看起来\n但是实际不是',
            [{'role': 'user', 'content': '可我喜欢小孩那一挂～'}])
        self.assertTrue(changed)
        self.assertIn('娃娃脸', ask)
        self.assertNotIn('小孩', ask)
        self.assertNotIn('小孩', turns[0]['content'])
        captured=[]
        with patch('core.llm.chat',side_effect=lambda s,m,**k:captured.append((s,m)) or 'mock'), \
                patch('core.bot._sender_name',return_value='对方'),patch('core.memory.select_memories',return_value=[]), \
                patch('core.agent.agent_config',return_value={'enabled':False}):
            bot._ai_reply(self.roles['Q'],'friend-A',msg(text='可我喜欢小孩那一挂～'),[],self.rules)
        system, history = captured[0]
        self.assertIn('娃娃脸', system)
        self.assertIn('娃娃脸', ''.join(m['content'] for m in history))
        self.assertNotIn('小孩', ''.join(m['content'] for m in history))

    def test_contact_can_disable_agent_and_stay_on_plain_chat(self):
        self.change('friend-A', agent_enabled=False)
        captured=[]
        with patch('core.llm.chat',side_effect=lambda s,m,**k:captured.append(s) or 'plain'), \
                patch('core.llm.chat_tools',forbidden), patch('core.agent.run',forbidden), \
                patch('core.bot._sender_name',return_value='对方'),patch('core.memory.select_memories',return_value=[]), \
                patch('core.agent.agent_config',return_value={'enabled':True,'tools':['web_search']}):
            self.assertEqual(bot._ai_reply(self.roles['Q'],'friend-A',msg(text='继续'),[],self.rules),'plain')
        self.assertTrue(captured)

    def test_image_request_still_draws_when_contact_agent_is_off(self):
        self.change('friend-A', agent_enabled=False)
        chats=[]
        def chat(system, history, **k):
            chats.append(system)
            if '本轮只写画面' in system:
                return 'a kneeling adult with a beige bucket hat'
            if '图已用工具发出' in system:
                return '图发你微信了'
            return 'plain'
        with patch('core.llm.chat',chat), patch('core.agent.run',forbidden), \
                patch('core.tools.draw_image',return_value='[已生成并把图片发给对方成功] 画的是:x') as draw, \
                patch('core.bot._sender_name',return_value='对方'),patch('core.memory.select_memories',return_value=[]), \
                patch('core.agent.agent_config',return_value={'enabled':True,'tools':['web_search']}):
            out=bot._ai_reply(self.roles['Q'],'friend-A',msg(text='以他为样子生成你在做的图'),[],self.rules)
        self.assertEqual(out,'图发你微信了')
        self.assertEqual(draw.call_count,1)
        self.assertIn('beige bucket hat', draw.call_args.args[0])

    def test_likeness_and_just_draw_requests_also_draw(self):
        self.change('friend-A', agent_enabled=False)
        for text in ('要像他', '不用玩，我只是想让你画个和他一样的', '你画就行'):
            replies = iter(['a clothed man in a beige hat', '图发你微信了'])
            with patch('core.llm.chat', side_effect=lambda *a, **k: next(replies)), \
                    patch('core.agent.run', forbidden), \
                    patch('core.tools.draw_image', return_value='[已生成并把图片发给对方成功] 画的是:x') as draw, \
                    patch('core.bot._sender_name', return_value='对方'), patch('core.memory.select_memories', return_value=[]), \
                    patch('core.agent.agent_config', return_value={'enabled': True, 'tools': ['web_search']}):
                out = bot._ai_reply(self.roles['Q'], 'friend-A', msg(text=text), [], self.rules)
            self.assertEqual(out, '图发你微信了', text)
            self.assertEqual(draw.call_count, 1, text)

    def test_followup_tweaks_redraw_and_send(self):
        self.change('friend-A', agent_enabled=False)
        history = [msg(1, '生成一张图'), msg(2, '图发你了', is_self=True, sender='account-A')]
        for text in ('正常点', '穿衣服', '再画一张', '要这个脸'):
            replies = iter(['clothed standing portrait', '图发你微信了'])
            with patch('core.llm.chat', side_effect=lambda *a, **k: next(replies)), \
                    patch('core.agent.run', forbidden), \
                    patch('core.tools.draw_image', return_value='[已生成并把图片发给对方成功] 画的是:x') as draw, \
                    patch('core.bot._sender_name', return_value='对方'), patch('core.memory.select_memories', return_value=[]), \
                    patch('core.agent.agent_config', return_value={'enabled': True, 'tools': []}):
                out = bot._ai_reply(self.roles['Q'], 'friend-A', msg(text=text), history, self.rules)
            self.assertEqual(out, '图发你微信了', text)
            self.assertEqual(draw.call_count, 1, text)


class SharedSessions(Isolated):
    def setUp(self):
        super().setUp()
        self.contacts = [
            {'username': 'friend-A', 'name': '小乙'},
            {'username': 'friend-B', 'name': '阿B'},
            {'username': 'friend-C', 'name': '阿C'},
            {'username': 'room1@chatroom', 'name': '测试群'},
        ]
        mp = patch('core.contacts.list_contacts',
                   side_effect=lambda: [c for c in self.contacts if not c['username'].endswith('@chatroom')])
        mp.start(); self.addCleanup(mp.stop)
        mp2 = patch('core.messages.get_messages', return_value=[])
        mp2.start(); self.addCleanup(mp2.stop)

    def test_default_off_keeps_isolation(self):
        self.assertFalse(p.get('friend-A')['shared_sessions'])
        self.change('friend-A', persona_id='Q', shared_sessions=True)
        self.change('friend-B', persona_id='Q')  # same persona, sharing off
        self.assertEqual(p.shared_peers('friend-A'), [])
        self.assertEqual(p.shared_context('friend-A', '你和几个人勾搭'), '')

    def test_same_persona_both_opt_in_share_memories(self):
        self.change('friend-A', persona_id='Q', shared_sessions=True)
        self.change('friend-B', persona_id='Q', shared_sessions=True)
        self.change('friend-C', persona_id='P', shared_sessions=True)  # different persona
        peers = p.shared_peers('friend-A')
        self.assertEqual([x['username'] for x in peers], ['friend-B'])
        self.assertEqual(peers[0]['name'], '阿B')
        memory.save_profile({
            'wxid': 'friend-B', 'name': '阿B', 'summary': '', 'updated': 0,
            'facts': [{'id': 'f1', 'text': '阿B说周末要去露营', 'type': 'plan',
                       'status': 'active', 'scope': 'chat:friend-B',
                       'recorded_ts': int(time.time())}],
        })
        block = p.shared_context('friend-A', '你和几个人勾搭 露营', '勾搭')
        self.assertIn('会话共享', block)
        self.assertIn('阿B', block)
        self.assertIn('露营', block)
        self.assertNotIn('阿C', block)

    def test_different_persona_or_group_never_joins(self):
        self.change('friend-A', persona_id='Q', shared_sessions=True)
        self.change('friend-B', persona_id='P', shared_sessions=True)
        self.assertEqual(p.shared_peers('friend-A'), [])
        with self.assertRaises(ValueError):
            self.change('room1@chatroom', shared_sessions=True)

    def test_reply_injects_shared_block_only_when_enabled(self):
        self.change('friend-A', persona_id='Q', shared_sessions=True)
        self.change('friend-B', persona_id='Q', shared_sessions=True)
        memory.save_profile({
            'wxid': 'friend-B', 'name': '阿B', 'summary': '', 'updated': 0,
            'facts': [{'id': 'f2', 'text': '和阿B暧昧中', 'type': 'relationship',
                       'status': 'active', 'scope': 'chat:friend-B',
                       'recorded_ts': int(time.time())}],
        })
        captured = []
        with patch('core.llm.chat', side_effect=lambda s, m, **k: captured.append(s) or '嗯'), \
                patch('core.bot._sender_name', return_value='小乙'), \
                patch('core.memory.select_memories', return_value=[]), \
                patch('core.agent.agent_config', return_value={'enabled': False}):
            bot._ai_reply(self.roles['Q'], 'friend-A', msg(text='你和几个人勾搭'), [], self.rules)
        self.assertNotIn('会话共享', captured[0])
        captured.clear()
        self.change('friend-A', shared_sessions=False)
        with patch('core.llm.chat', side_effect=lambda s, m, **k: captured.append(s) or '嗯'), \
                patch('core.bot._sender_name', return_value='小乙'), \
                patch('core.memory.select_memories', return_value=[]), \
                patch('core.agent.agent_config', return_value={'enabled': False}):
            bot._ai_reply(self.roles['Q'], 'friend-A', msg(text='你和几个人勾搭'), [], self.rules)
        self.assertNotIn('会话共享', captured[0])

    def test_parse_and_direct_relay_to_shared_peer(self):
        self.change('friend-A', persona_id='Q', shared_sessions=True)
        self.change('friend-B', persona_id='Q', shared_sessions=True)
        peers = p.shared_peers('friend-A')
        hit = p.parse_shared_relay('给阿B讲个笑话', peers)
        self.assertEqual(hit['peer']['username'], 'friend-B')
        self.assertEqual(hit['kind'], 'joke')
        hit_j = p.parse_shared_relay('你告诉阿B，给她讲个冷笑话', peers)
        self.assertEqual(hit_j['kind'], 'joke')
        self.assertEqual(hit_j['peer']['username'], 'friend-B')
        hit2 = p.parse_shared_relay('跟阿B说：晚上别熬夜', peers)
        self.assertEqual(hit2['kind'], 'text')
        self.assertEqual(hit2['content'], '晚上别熬夜')
        hit3 = p.parse_shared_relay('告诉阿B 我想她了', peers)
        self.assertEqual(hit3['content'], '我想她了')
        self.assertIsNone(p.parse_shared_relay('给阿C讲个笑话', peers))
        sent = []
        with patch('core.llm.chat', return_value='海边有岸。'), \
                patch('core.sender.send_text',
                      side_effect=lambda display, text, **k: sent.append((display, text, k.get('chat_username')))
                      or {'ok': True, 'status': 'submitted', 'reason': 'legacy_ui_submitted'}):
            out = p.try_shared_relay('friend-A', '给阿B讲个笑话', persona=self.roles['Q'], rules=self.rules)
        self.assertIn('已经发给「阿B」', out)
        self.assertEqual(sent[0][0], '阿B')
        self.assertEqual(sent[0][2], 'friend-B')
        self.assertIn('岸', sent[0][1])
        # Outside circle: honest refusal, never fake success.
        refuse = p.try_shared_relay('friend-A', '告诉小乙 我想她了',
                                    persona=self.roles['Q'], rules=self.rules)
        self.assertIn('没开会话共享', refuse)
        self.assertNotIn('已经发给', refuse)
        with patch('core.sender.send_text',
                   return_value={'ok': True, 'status': 'submitted', 'reason': 'legacy_ui_submitted'}) as send, \
                patch('core.llm.chat', forbidden), \
                patch('core.bot._sender_name', return_value='小乙'), \
                patch('core.memory.select_memories', return_value=[]), \
                patch('core.agent.agent_config', return_value={'enabled': False}):
            reply = bot._ai_reply(self.roles['Q'], 'friend-A',
                                  msg(text='跟阿B说：测试直发'), [], self.rules)
        self.assertIn('已经发给「阿B」', reply)
        self.assertEqual(send.call_args.kwargs.get('chat_username'), 'friend-B')
        self.assertEqual(send.call_args.args[1], '测试直发')


class Voice(Isolated):
    @staticmethod
    def packed(text,status=2):
        raw=text.encode();sub=b'\x08'+bytes([status])+b'\x12'+bytes([len(raw)])+raw
        return b'\x2a'+bytes([len(sub)])+sub

    def test_native_voice_success_without_stt_or_audio_getter(self):
        transcript=from_packed(self.packed('合成测试语音'))
        self.assertEqual(transcript,'合成测试语音')
        m=msg(type=34,voice_transcript=transcript,voice_transcript_source='wechat_packed_v1')
        with patch('core.media.get_msg_voice',side_effect=forbidden):
            r=media_read.read('friend-A',m,{'enable_stt':False})
        self.assertEqual(r.status,'success');self.assertIn(transcript,r.context())
        self.assertIn(transcript,bot._passive_content('friend-A',m))

    def test_native_voice_enters_final_reply_context_without_audio_request(self):
        m=msg(type=34,content='[语音]',voice_transcript='请详细解释合成测试',voice_transcript_source='wechat_packed_v1')
        captured=[]
        with patch('core.llm.chat',side_effect=lambda system,history,**k:captured.append(history) or 'mock'), \
                patch('core.media.get_msg_voice',side_effect=forbidden),patch('core.bot._sender_name',return_value='对方'), \
                patch('core.memory.select_memories',return_value=[]),patch('core.agent.agent_config',return_value={'enabled':False}):
            self.assertEqual(bot._ai_reply(self.roles['P'],'friend-A',m,[],self.rules),'mock')
        self.assertIn('请详细解释合成测试',captured[0][0]['content'])
        self.assertNotIn('语音未读取',captured[0][0]['content'])

    def test_unknown_partial_invalid_native_voice_not_claimed_read(self):
        for raw in [None,b'garbage',self.packed('合成',1),self.packed(''),self.packed('合成')+b'\x80']:self.assertEqual(from_packed(raw),'')
        self.assertEqual(media_read.read('friend-A',msg(type=34,voice_transcript='untrusted'),{}) .status,'disabled')

    def test_database_message_reader_reuses_native_transcript(self):
        path=self.history(1);con=sqlite3.connect(path);con.execute('UPDATE '+messages.msg_table('friend-A')+' SET local_type=34,message_content=?,packed_info_data=?',('<msg><voicemsg voicelength="1000"/></msg>',self.packed('合成语音')));con.commit();con.close()
        with patch('core.messages._contact_names',return_value={}),patch('core.messages._resolve_revokes'):
            rows=messages.get_messages('friend-A',1)
        self.assertEqual(rows[0]['voice_transcript'],'合成语音')
        self.assertEqual(media_read.read('friend-A',rows[0],{}).text,'合成语音')


class API(Isolated):
    def setUp(self):
        super().setUp()
        import server
        self.client=server.app.test_client()
        for target,value in [('core.contacts.list_contacts',lambda:[{'username':'friend-A','name':'同名'},{'username':'friend-B','name':'同名'}]),
                             ('core.contacts.list_groups',lambda:[{'username':'room@chatroom','name':'测试群'}]),
                             ('core.distill.list_personas',lambda:[{'slug':k,'name':v['name']} for k,v in self.roles.items()])]:
            m=patch(target,value);m.start();self.addCleanup(m.stop)
        m=patch.dict(os.environ,{'WXBOT_ADMIN_READ_TOKEN':'synthetic-token'});m.start();self.addCleanup(m.stop)
        self.headers={'X-Wxbot-Admin-Token':'synthetic-token'}

    def post(self,path,**body):
        return self.client.post('/api/personalization'+path,json=dict(session=self.token,**body),headers=self.headers)

    def test_page_load_auth_and_no_model_no_history_no_storage_creation(self):
        with patch.object(p,'history_rows',side_effect=forbidden):
            self.assertEqual(self.client.get('/personalization').status_code,200)
            self.assertEqual(self.client.get('/api/personalization').status_code,403)
            r=self.client.get('/api/personalization',headers=self.headers)
            self.assertEqual(r.status_code,200);self.assertEqual(len(r.json['contacts']),3)
            self.assertEqual(self.client.get('/api/personalization/contact?contact=friend-A',headers=self.headers).status_code,200)
        self.assertFalse(Path(p._path()).exists())

    def test_account_token_and_id_authorization_mutation(self):
        self.assertEqual(self.post('/contact',contact='unknown',patch={},revision=0).status_code,400)
        self.assertEqual(self.post('/contact',contact='friend-A',patch={'persona_id':'Q'},revision=0).status_code,200)
        self.assertEqual(self.post('/contact',contact='friend-A',patch={},revision=0).status_code,409)
        self.account='account-B';sessions.observe()
        self.assertEqual(self.post('/contact',contact='friend-A',patch={},revision=0).status_code,409)
        self.assertEqual(p.get('friend-A')['revision'],0)

    def test_preview_redacted_zero_calls_and_global_migration_gate(self):
        self.change('friend-A',preferences={'address':{'value':'私密称呼'}})
        r=self.post('/preview',contact='friend-A',query='称呼')
        self.assertEqual(r.status_code,200);self.assertEqual(r.json['model_calls'],0)
        self.assertNotIn('私密称呼',r.text);self.assertNotIn('ROLE_P',r.text)
        self.assertEqual(self.post('/global',persona_id='P',revision=0).status_code,400)
        self.assertEqual(self.post('/global',persona_id='P',revision=0,accept_migration=True).status_code,200)
        self.assertEqual(self.client.post('/api/bot/persona',json={'slug':'Q'}).status_code,409)
        self.assertEqual(self.role()['persona_id'],'P')

    def test_batch_preview_limits_and_no_jobs_just_from_read(self):
        self.history(2)
        r=self.post('/history/preview',contacts=['friend-A'],limit=2)
        self.assertEqual(r.status_code,200);self.assertEqual(r.json['model_calls'],0)
        self.assertFalse(Path(p._path()).exists())
        self.change('friend-A',auto_update=True,personalization_enabled=True)
        self.assertEqual(self.post('/history/preview',contacts=['friend-A']*11,limit=2).status_code,400)
        self.assertEqual(self.post('/history/preview',contacts=['room@chatroom'],limit=2).status_code,400)
        jid=self.post('/history/create',**r.json['previews'][0]).json['id']
        self.assertEqual(self.post('/history/step',id=jid).json['job']['status'],'done')


if __name__=='__main__':
    unittest.main()
