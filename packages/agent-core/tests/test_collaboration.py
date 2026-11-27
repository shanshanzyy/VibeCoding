import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from agent_core.collaboration.service import (
    CollaborationError,
    CollaborationService,
    run_local_checks,
)


def task(key, deps=None, resources=None, **extra):
    data = dict(id=key, goal=key, dependsOn=deps or [], resources=resources or [],
                outputs=[key + '.txt'], acceptance=['文件包含任务结果'], timeout=60)
    data.update(extra)
    return data


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.services = []

    def tearDown(self):
        for service in self.services:
            service.close()
        self.tmp.cleanup()

    def service(self, runner, **kwargs):
        service = CollaborationService(Path(self.tmp.name), runner, **kwargs)
        self.services.append(service)
        return service

    def finish(self, service, key):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = service.get(key)
            # 调度线程先落终态再退出 active，两个动作之间有极短窗口；等它真正
            # 退出再断言，避免归档/修订类用例撞上「仍在执行」。
            if result['state'] != 'running' and key not in service.active:
                return result
            time.sleep(.01)
        self.fail('scheduler did not finish')

    def test_parallel_dependencies_and_durable_artifacts(self):
        barrier = threading.Barrier(2)
        def runner(project, current, directory, deps, stop):
            if current['id'] in ('a', 'b'):
                barrier.wait(timeout=2)
            else:
                self.assertEqual(len(deps), 2)
                self.assertTrue((directory / 'inputs/a/a.txt').is_file())
            (directory / (current['id'] + '.txt')).write_text(current['id'])
            return dict(accepted=True, summary='done')
        service = self.service(runner)
        project = service.create('project', [task('a'), task('b'), task('c', ['a', 'b'])], 'r1')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'succeeded', str(result))
        self.assertEqual(service.create('project', [task('a')], 'r1')['id'], project['id'])
        self.assertEqual(len(result['tasks'][2]['artifacts'][0]['sha256']), 64)

    def test_three_independent_tasks_run_concurrently(self):
        barrier = threading.Barrier(3)
        def runner(project, current, directory, deps, stop):
            barrier.wait(timeout=5)   # 三个任务必须同时在跑，否则抛 BrokenBarrierError
            (directory / (current['id'] + '.txt')).write_text('ok')
            return dict(accepted=True)
        service = self.service(runner)
        project = service.create('p', [task('a'), task('b'), task('c')], 'r')
        service.start(project['id'])
        self.assertEqual(self.finish(service, project['id'])['state'], 'succeeded')

    def test_task_finishing_within_budget_succeeds(self):
        def runner(project, current, directory, deps, stop):
            time.sleep(.2)
            self.assertFalse(stop())
            (directory / 'a.txt').write_text('done')
            return dict(accepted=True)
        service = self.service(runner)
        project = service.create('p', [task('a')], 'r')
        service.start(project['id'])
        self.assertEqual(self.finish(service, project['id'])['state'], 'succeeded')

    def test_stop_cancels_running_and_queued_tasks(self):
        """停止只发信号：执行中的任务转 cancelled，排队中的任务同样作废。"""
        def runner(project, current, directory, deps, stop):
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if stop():
                    return dict(accepted=False, reason='已停止')
                time.sleep(.01)
            (directory / (current['id'] + '.txt')).write_text('late')
            return dict(accepted=True)
        service = self.service(runner)
        project = service.create('p', [task('a'), task('b', ['a'])], 'r')
        service.start(project['id'])
        time.sleep(.1)
        service.stop(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'cancelled')
        self.assertEqual([t['state'] for t in result['tasks']], ['cancelled', 'cancelled'])

    def test_uploaded_attachment_reaches_isolated_attempt(self):
        """用户上传的文档必须出现在隔离目录 attachments/，否则子智能体会说「没有文档」。"""
        uploads = Path(self.tmp.name) / '.vibe' / 'uploads'
        uploads.mkdir(parents=True)
        (uploads / 'doc.md').write_text('源文档正文', encoding='utf-8')
        seen = {}
        def runner(project, current, directory, deps, stop):
            path = directory / 'attachments' / 'doc.md'
            seen['text'] = path.read_text(encoding='utf-8') if path.is_file() else None
            (directory / (current['id'] + '.txt')).write_text('ok')
            return dict(accepted=True)
        service = self.service(runner)
        project = service.create('p', [task('a')], 'r', attachments=['.vibe/uploads/doc.md'])
        service.start(project['id'])
        self.assertEqual(self.finish(service, project['id'])['state'], 'succeeded')
        self.assertEqual(seen['text'], '源文档正文')

    def test_attachment_paths_are_bounded(self):
        service = self.service(None)
        with self.assertRaises(CollaborationError):
            service.create('p', [task('a')], 'r', attachments=['../outside.md'])
        with self.assertRaises(CollaborationError):
            service._attachment_path('.vibe/audit.jsonl')
        with self.assertRaises(CollaborationError):
            service._attachment_path('.vibe/uploads/missing.md')

    def test_exclusive_resources_and_independent_retry(self):
        active = 0
        lock = threading.Lock()
        def runner(project, current, directory, deps, stop):
            nonlocal active
            with lock:
                active += 1
                self.assertEqual(active, 1)
            time.sleep(.03)
            with lock:
                active -= 1
            if current['id'] == 'b' and current['attempt'] == 1:
                raise ValueError('retry')
            (directory / (current['id'] + '.txt')).write_text('ok')
            return dict(accepted=True)
        service = self.service(runner)
        project = service.create('p', [task('a', resources=['app']), task('b', resources=['app'])], 'r')
        service.start(project['id'])
        self.assertEqual(self.finish(service, project['id'])['state'], 'failed')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'succeeded', str(result))
        self.assertEqual([t['attempt'] for t in result['tasks']], [1, 2])

    def test_reject_cycle_and_escape(self):
        service = self.service(None)
        with self.assertRaises(CollaborationError):
            service.create('p', [task('a', ['b']), task('b', ['a'])], 'r')
        bad = task('a'); bad['outputs'] = ['../escape']
        with self.assertRaises(CollaborationError):
            service.create('p', [bad], 'r')

    def test_failed_validation_blocks_dependents(self):
        service = self.service(lambda *args: dict(accepted=False, reason='missing evidence'))
        project = service.create('p', [task('a'), task('b', ['a'])], 'r')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual([t['state'] for t in result['tasks']], ['failed', 'blocked'])

    def test_new_requirement_requires_revision(self):
        service = self.service(None)
        project = service.create('p', [task('a')], 'r')
        service.message(project['id'], 'new requirement')
        with self.assertRaises(CollaborationError):
            service.start(project['id'])
        revised = service.revise(project['id'], [task('a')], 1)
        self.assertEqual(revised['revision'], 2)
        self.assertFalse(revised['requiresRevision'])

    def test_reopen_marks_abandoned_running_as_interrupted(self):
        service = self.service(None)
        project = service.create('p', [task('a')], 'r')
        project['state'] = 'running'; project['tasks'][0]['state'] = 'running'
        service._save(project)
        reopened = self.service(None)
        self.assertEqual(reopened.get(project['id'])['state'], 'interrupted')

    def test_delivery_requires_approval_and_preserves_source(self):
        def runner(project, current, directory, deps, stop):
            (directory / 'a.txt').write_text('approved artifact')
            return dict(accepted=True)
        service = self.service(runner)
        project = service.create('p', [task('a')], 'r')
        service.start(project['id']); self.finish(service, project['id'])
        with self.assertRaises(CollaborationError):
            service.deliver(project['id'], lambda *args: False, lambda path: None)
        result = service.deliver(project['id'], lambda *args: True, lambda path: None)
        self.assertEqual((Path(self.tmp.name) / result['path'] / 'a/a.txt').read_text(), 'approved artifact')
        with self.assertRaises(CollaborationError):
            service.deliver(project['id'], lambda *args: True, lambda path: None)

    def test_tampered_artifact_cannot_be_delivered(self):
        def runner(project, current, directory, deps, stop):
            (directory / 'a.txt').write_text('ok')
            return dict(accepted=True)
        service = self.service(runner)
        project = service.create('p', [task('a')], 'r')
        service.start(project['id']); result = self.finish(service, project['id'])
        (service.root / result['tasks'][0]['artifacts'][0]['path']).write_text('changed')
        with self.assertRaises(CollaborationError):
            service.deliver(project['id'], lambda *args: True, lambda path: None)

    def test_agent_writes_and_verifier_gets_artifact_content(self):
        from agent_core.config import Config
        from agent_core.loop.agent import Agent
        from agent_core.llm import ChatResponse, ToolCall
        from agent_core.collaboration.agent import AgentRunner
        seen = []
        class Client:
            supports_native_tools = True
            def __init__(self): self.calls = 0
            def chat(self, messages, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return ChatResponse(tool_calls=[ToolCall('w', 'write_file', {'path':'a.txt','content':'verified output'})])
                if self.calls == 2: return ChatResponse(content='created')
                # 验收只有一次调用：材料随提示给到，不再自己开工具读文件。
                seen.append(messages[-1]['content'])
                return ChatResponse(content='{"accepted":true,"reason":"read actual output","checks":["file checked"]}')
        parent = Agent(Config.load(Path(self.tmp.name), memory_enabled=False, audit_enabled=False), client=Client())
        approvals = []
        def approve(request):
            approvals.append(request.tool)
            return 'approve'
        service = self.service(AgentRunner(parent, approve))
        project = service.create('p', [task('a')], 'r')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'succeeded', str(result))
        self.assertEqual(approvals, ['write_file'])
        self.assertFalse((Path(self.tmp.name) / 'a.txt').exists())
        self.assertIn('verified output', seen[0])   # 验收者看得到真实交付物

    def test_tool_activity_is_forwarded_from_worker(self):
        from agent_core.config import Config
        from agent_core.loop.agent import Agent
        from agent_core.llm import ChatResponse, ToolCall
        from agent_core.collaboration.agent import AgentRunner
        class Client:
            supports_native_tools = True
            def __init__(self): self.calls = 0
            def chat(self, messages, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return ChatResponse(tool_calls=[ToolCall('w', 'write_file', {'path':'a.txt','content':'out'})])
                if self.calls == 2: return ChatResponse(content='created')
                return ChatResponse(content='{"accepted":true,"reason":"ok","checks":[]}')
        parent = Agent(Config.load(Path(self.tmp.name), memory_enabled=False, audit_enabled=False), client=Client())
        events = []
        service = self.service(AgentRunner(parent, lambda request: 'approve', activity=events.append))
        project = service.create('p', [task('a')], 'r')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'succeeded', str(result))
        # collaboration.call 是模型调用起止（供卡死判定），不推送界面，也不属于工具流水。
        events = [item for item in events if item['type'] != 'collaboration.call']
        self.assertTrue(events)
        self.assertTrue(all(item['type'] == 'collaboration.tool' for item in events))
        # 验收改成单次调用后不再产生工具事件，流水只来自执行者。
        self.assertEqual({item['kind'] for item in events}, {'worker'})
        self.assertEqual({item['phase'] for item in events}, {'call', 'result'})
        self.assertEqual({item['projectId'] for item in events}, {project['id']})
        self.assertEqual({item['taskId'] for item in events}, {'a'})
        self.assertEqual({item['role'] for item in events}, {'执行者'})

    def test_summaries_are_compact_and_follow_updates(self):
        def runner(project, current, directory, deps, stop):
            (directory / (current['id'] + '.txt')).write_text('ok')
            return dict(accepted=True)
        service = self.service(runner)
        first = service.create('第一条', [task('a')], 'r1')
        time.sleep(.05)   # Windows 时钟粒度较粗，太短的间隔会拿到相同时间戳
        second = service.create('第二条', [task('b')], 'r2')
        rows = service.summaries()
        self.assertEqual([row['id'] for row in rows], [second['id'], first['id']])
        row = rows[0]
        self.assertNotIn('tasks', row)          # 瘦身投影：任务正文只在详情里
        self.assertEqual(row['counts']['total'], 1)
        self.assertEqual(row['goal'], '第二条')
        # 更新旧项目后应排到最前，排序依据是 updated_at 而不是写入顺序
        service.revise(first['id'], [task('a')], first['revision'])
        self.assertEqual(service.summaries()[0]['id'], first['id'])

    def test_summary_cursor_pagination_has_no_overlap(self):
        service = self.service(None)
        created = []
        for index in range(3):
            created.append(service.create(f'p{index}', [task(f't{index}')], f'r{index}'))
            time.sleep(.05)
        page = service.summaries(limit=2)
        self.assertEqual(len(page), 2)
        rest = service.summaries(before=page[-1]['updatedAt'], limit=2)
        self.assertEqual([row['id'] for row in rest], [created[0]['id']])
        self.assertFalse(set(row['id'] for row in page) & set(row['id'] for row in rest))

    def test_archive_hides_from_list_but_keeps_detail(self):
        def runner(project, current, directory, deps, stop):
            (directory / (current['id'] + '.txt')).write_text('ok')
            return dict(accepted=True)
        service = self.service(runner)
        project = service.create('p', [task('a')], 'r')
        service.start(project['id'])
        self.finish(service, project['id'])
        self.assertEqual(service.archive(project['id'])['archived'], True)
        self.assertEqual(service.list(), [])
        self.assertEqual([row['id'] for row in service.summaries(archived=True)], [project['id']])
        self.assertEqual(service.get(project['id'])['state'], 'succeeded')   # 详情仍可查
        service.archive(project['id'], False)
        self.assertEqual([row['id'] for row in service.summaries()], [project['id']])

    def test_legacy_database_is_migrated_in_place(self):
        """旧库只有三列：启动后要能补 updated_at/archived 并回填时间戳。"""
        root = Path(self.tmp.name)
        folder = root / '.vibe' / 'collaborations'; folder.mkdir(parents=True)
        legacy = {'id': 'old', 'requestId': 'r', 'goal': '旧记录', 'state': 'succeeded',
                  'revision': 1, 'createdAt': 111.0, 'requiresRevision': False, 'messages': [],
                  'tasks': [{'id': 'a', 'role': '执行者', 'state': 'succeeded'}]}
        connection = sqlite3.connect(folder / 'projects.db')
        connection.execute('CREATE TABLE projects (id TEXT PRIMARY KEY, request_id TEXT UNIQUE, body TEXT NOT NULL)')
        connection.execute('INSERT INTO projects VALUES (?, ?, ?)', ('old', 'r', json.dumps(legacy)))
        connection.commit(); connection.close()
        service = self.service(None)
        row = service.summaries()[0]
        self.assertEqual(row['id'], 'old')
        self.assertEqual(row['updatedAt'], 111.0)
        self.assertFalse(row['archived'])
        self.assertEqual(service.get('old')['goal'], '旧记录')

    def test_archive_rejects_running_and_survives_resave(self):
        service = self.service(None)
        project = service.create('p', [task('a')], 'r')
        project['state'] = 'running'
        service._save(project)
        with self.assertRaises(CollaborationError):
            service.archive(project['id'])
        draft = service.create('d', [task('b')], 'r2')
        service.archive(draft['id'])
        service.revise(draft['id'], [task('b')], draft['revision'])   # 再次落盘不得抹掉归档位
        self.assertEqual([row['id'] for row in service.summaries(archived=True)], [draft['id']])


class CollaborationUpgradeTests(unittest.TestCase):
    """M32：档案绑定 / 事实包 / 结构化验收 / 失败回流 / 计划校验。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.services = []

    def tearDown(self):
        for service in self.services:
            service.close()
        self.tmp.cleanup()

    def service(self, runner, **kwargs):
        service = CollaborationService(Path(self.tmp.name), runner, **kwargs)
        self.services.append(service)
        return service

    def finish(self, service, key):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = service.get(key)
            # 调度线程先落终态再退出 active，两个动作之间有极短窗口；等它真正
            # 退出再断言，避免归档/修订类用例撞上「仍在执行」。
            if result['state'] != 'running' and key not in service.active:
                return result
            time.sleep(.01)
        self.fail('scheduler did not finish')

    def test_duplicate_outputs_and_self_dependency_are_rejected(self):
        service = self.service(None)
        with self.assertRaises(CollaborationError):
            service.create('p', [task('a', outputs=['same.md']), task('b', outputs=['same.md'])], 'r1')
        with self.assertRaises(CollaborationError):
            service.create('p', [task('a', ['a'])], 'r2')

    def test_structured_acceptance_is_validated_and_normalized(self):
        service = self.service(None)
        project = service.create('p', [task('a', acceptance=[
            '旧计划的字符串条件',
            {'text': '文件必须存在', 'check': {'type': 'file_exists', 'path': 'a.txt'}},
        ])], 'r1')
        acceptance = project['tasks'][0]['acceptance']
        self.assertIsNone(acceptance[0]['check'])
        self.assertEqual(acceptance[1]['check'], {'type': 'file_exists', 'path': 'a.txt'})
        for bad in (
            {'type': 'shell', 'path': 'a.txt'},
            {'type': 'file_exists', 'path': 'other.txt'},
            {'type': 'regex', 'path': 'a.txt', 'pattern': '('},
            {'type': 'file_min_bytes', 'path': 'a.txt', 'bytes': -1},
        ):
            with self.assertRaises(CollaborationError):
                service.create('p', [task('a', acceptance=[{'text': 'x', 'check': bad}])], 'r-bad')

    def test_local_checks_cover_all_five_types(self):
        root = Path(self.tmp.name) / 'attempt'
        root.mkdir()
        (root / 'a.txt').write_text('hello world\n', encoding='utf-8')
        good = {'acceptance': [
            {'text': '存在', 'check': {'type': 'file_exists', 'path': 'a.txt'}},
            {'text': '大小', 'check': {'type': 'file_min_bytes', 'path': 'a.txt', 'bytes': 5}},
            {'text': '包含', 'check': {'type': 'file_contains', 'path': 'a.txt', 'text': 'hello'}},
            {'text': '不含', 'check': {'type': 'file_not_contains', 'path': 'a.txt', 'text': 'bye'}},
            {'text': '正则', 'check': {'type': 'regex', 'path': 'a.txt', 'pattern': r'w.rld'}},
        ]}
        result = run_local_checks(good, root)
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(result['checks']), 5)
        bad = {'acceptance': [
            {'text': '存在', 'check': {'type': 'file_exists', 'path': 'missing.txt'}},
            {'text': '大小', 'check': {'type': 'file_min_bytes', 'path': 'a.txt', 'bytes': 999}},
            {'text': '包含', 'check': {'type': 'file_contains', 'path': 'a.txt', 'text': 'absent'}},
            {'text': '不含', 'check': {'type': 'file_not_contains', 'path': 'a.txt', 'text': 'hello'}},
            {'text': '正则', 'check': {'type': 'regex', 'path': 'a.txt', 'pattern': 'zzz'}},
        ]}
        result = run_local_checks(bad, root)
        self.assertFalse(result['ok'])
        self.assertEqual(len(result['checks']), 5)
        self.assertFalse(any(item['ok'] for item in result['checks']))

    def test_max_attempts_follow_retry_config(self):
        plain = self.service(None).create('p', [task('a')], 'r1')
        self.assertEqual(plain['tasks'][0]['maxAttempts'], 1)
        retried = self.service(None, retries=1).create('p', [task('b', maxAttempts=3)], 'r2')
        self.assertEqual(retried['tasks'][0]['maxAttempts'], 2)

    def test_retry_after_failure_then_success(self):
        seen, events = [], []
        def runner(project, current, directory, deps, stop):
            seen.append((current['attempt'], current.get('lastFailure', '')))
            if current['attempt'] == 1:
                return dict(accepted=False, reason='第一次不合格')
            (directory / (current['id'] + '.txt')).write_text('fixed', encoding='utf-8')
            return dict(accepted=True, summary='已修正')
        service = self.service(runner, retries=1, emit=events.append)
        project = service.create('p', [task('a')], 'r')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'succeeded', str(result))
        self.assertEqual(result['tasks'][0]['attempt'], 2)
        self.assertEqual(seen[1][0], 2)
        self.assertEqual(seen[1][1], '第一次不合格')
        self.assertEqual(result['tasks'][0]['lastFailure'], '第一次不合格')
        self.assertTrue(any(event.get('retrying') is True for event in events))

    def test_retry_exhaustion_stops_dispatching(self):
        seen = []
        def runner(project, current, directory, deps, stop):
            seen.append(current['attempt'])
            raise RuntimeError('boom')
        service = self.service(runner, retries=1)
        project = service.create('p', [task('a')], 'r')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(result['tasks'][0]['attempt'], 2)
        self.assertEqual(seen, [1, 2])
        self.assertIn('boom', result['tasks'][0]['error'])

    def test_stop_disables_automatic_retry(self):
        def runner(project, current, directory, deps, stop):
            time.sleep(.05)
            return dict(accepted=False, reason='bad')
        service = self.service(runner, retries=2)
        project = service.create('p', [task('a')], 'r')
        service.start(project['id'])
        time.sleep(.01)
        service.stop(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'cancelled')
        self.assertEqual(result['tasks'][0]['state'], 'cancelled')
        self.assertEqual(result['tasks'][0]['attempt'], 1)

    def test_state_event_carries_attempt_and_profile(self):
        events = []
        def runner(project, current, directory, deps, stop):
            (directory / (current['id'] + '.txt')).write_text('ok', encoding='utf-8')
            return dict(accepted=True, summary='done')
        service = self.service(runner, emit=events.append)
        project = service.create('p', [task('a', profileId='architect')], 'r')
        service.start(project['id'])
        self.finish(service, project['id'])
        running = [event for event in events
                   if event.get('taskId') == 'a' and event.get('taskState') == 'running']
        self.assertTrue(running)
        self.assertEqual(running[0]['attempt'], 1)
        self.assertEqual(running[0]['profileId'], 'architect')
        self.assertIs(running[0]['retrying'], False)

    def test_context_pack_is_stored_and_evidence_ids_bounded(self):
        from agent_core.agents.context_pack import ContextItem, ContextPack, evidence_id
        item_id = evidence_id('notes.md', 3, '协作升级要点')
        pack = ContextPack(items=[ContextItem(item_id, 'notes.md', 3, '协作升级要点')],
                           tree=['notes.md'], stats={'tree': 1}, digest='d')
        service = self.service(None)
        project = service.create('p', [task('a', evidenceIds=[item_id, 'ev-deadbeef'])], 'r',
                                 context_pack=pack.to_dict())
        stored = service.get(project['id'])
        self.assertEqual(stored['contextPack']['items'][0]['evidenceId'], item_id)
        self.assertEqual(stored['tasks'][0]['evidenceIds'], [item_id, 'ev-deadbeef'])
        with self.assertRaises(CollaborationError):
            service.create('p', [task('b', evidenceIds=['not-an-evidence'])], 'r2')
        with self.assertRaises(CollaborationError):
            service.create('p', [task('c', evidenceIds=['ev-a'] * 13)], 'r3')


class AgentRunnerUpgradeTests(unittest.TestCase):
    """M32：档案提示注入、事实包注入与本地预检不消耗验收调用。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.services = []

    def tearDown(self):
        for service in self.services:
            service.close()
        self.tmp.cleanup()

    def service(self, runner):
        service = CollaborationService(Path(self.tmp.name), runner)
        self.services.append(service)
        return service

    def finish(self, service, key):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = service.get(key)
            # 调度线程先落终态再退出 active，两个动作之间有极短窗口；等它真正
            # 退出再断言，避免归档/修订类用例撞上「仍在执行」。
            if result['state'] != 'running' and key not in service.active:
                return result
            time.sleep(.01)
        self.fail('scheduler did not finish')

    def parent(self, client):
        from agent_core.config import Config
        from agent_core.loop.agent import Agent
        return Agent(Config.load(Path(self.tmp.name), memory_enabled=False, audit_enabled=False),
                     client=client)

    def _client(self, content='verified output', prompts=None, systems=None):
        from agent_core.llm import ChatResponse, ToolCall
        class Client:
            supports_native_tools = True
            def __init__(self): self.calls = 0
            def chat(self, messages, **kwargs):
                self.calls += 1
                if systems is not None:
                    systems.append(messages[0]['content'])
                if prompts is not None:
                    prompts.append("\n".join(str(item.get('content', '')) for item in messages))
                if self.calls == 1:
                    return ChatResponse(tool_calls=[ToolCall(
                        'w', 'write_file', {'path': 'a.txt', 'content': content})])
                if self.calls == 2:
                    return ChatResponse(content='created')
                return ChatResponse(content='{"accepted":true,"reason":"ok","checks":["file checked"]}')
        return Client()

    def test_bound_profile_system_prompt_reaches_worker(self):
        from agent_core.collaboration.agent import AgentRunner
        systems = []
        profiles = {'questioner': {'name': '质疑者', 'role': '找漏洞',
                                   'systemPrompt': '专门寻找反例与未验证假设。'}}
        client = self._client(systems=systems)
        runner = AgentRunner(self.parent(client), lambda request: 'approve',
                             profiles=lambda: profiles)
        service = self.service(runner)
        project = service.create('p', [task('a', profileId='questioner', profileName='质疑者')], 'r')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'succeeded', str(result))
        self.assertTrue(any('专门寻找反例与未验证假设' in text for text in systems))
        self.assertFalse(result['tasks'][0].get('profileMissing', False))

    def test_unknown_profile_falls_back_and_is_recorded(self):
        from agent_core.collaboration.agent import AgentRunner
        systems = []
        client = self._client(systems=systems)
        runner = AgentRunner(self.parent(client), lambda request: 'approve', profiles=lambda: {})
        service = self.service(runner)
        project = service.create('p', [task('a', profileId='ghost')], 'r')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'succeeded', str(result))
        self.assertIs(result['tasks'][0].get('profileMissing'), True)
        self.assertFalse(any('ghost' in text for text in systems))

    def test_local_check_failure_skips_verifier(self):
        from agent_core.collaboration.agent import AgentRunner
        client = self._client(content='wrong content')
        runner = AgentRunner(self.parent(client), lambda request: 'approve')
        service = self.service(runner)
        conditions = [{'text': '必须包含 expected',
                       'check': {'type': 'file_contains', 'path': 'a.txt', 'text': 'expected'}}]
        project = service.create('p', [task('a', acceptance=conditions)], 'r')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(client.calls, 2)   # 只有执行者的两次调用，验收模型未被消耗
        self.assertIn('未包含', result['tasks'][0]['error'])
        checks = result['tasks'][0]['validation']['checks']
        self.assertFalse(checks[0]['ok'])

    def test_worker_sees_context_and_last_failure(self):
        from agent_core.agents.context_pack import ContextItem, ContextPack, evidence_id
        from agent_core.collaboration.agent import AgentRunner
        item_id = evidence_id('notes.md', 3, '协作升级要点')
        pack = ContextPack(items=[ContextItem(item_id, 'notes.md', 3, '协作升级要点')],
                           tree=['notes.md'], stats={'tree': 1}, digest='d')
        prompts = []
        client = self._client(prompts=prompts)
        runner = AgentRunner(self.parent(client), lambda request: 'approve')
        service = self.service(runner)
        project = service.create('p', [task('a', evidenceIds=[item_id, 'ev-deadbeef'])], 'r',
                                 context_pack=pack.to_dict())
        project['tasks'][0]['lastFailure'] = '上次验收缺少结论'
        service._save(project)
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'succeeded', str(result))
        self.assertTrue(any(item_id in text for text in prompts))
        self.assertTrue(any('上次验收缺少结论' in text for text in prompts))
        self.assertEqual(result['tasks'][0]['evidenceMissing'], 1)

    def test_named_source_file_is_inlined_for_worker(self):
        """目标点名的源文件必须进 materials：否则隔离目录里看不到就成了「材料缺失」。"""
        from agent_core.collaboration.agent import AgentRunner
        (Path(self.tmp.name) / 'notes.md').write_text(
            '关键事实：M32 支持自动重试。', encoding='utf-8')
        prompts = []
        client = self._client(prompts=prompts)
        runner = AgentRunner(self.parent(client), lambda request: 'approve')
        service = self.service(runner)
        project = service.create('p', [task('a', goal='阅读 notes.md 并总结')], 'r')
        service.start(project['id'])
        result = self.finish(service, project['id'])
        self.assertEqual(result['state'], 'succeeded', str(result))
        self.assertIn('关键事实：M32 支持自动重试', prompts[0])
        self.assertIn('read_source', prompts[0])

    def test_planned_tasks_are_repaired_before_strict_validation(self):
        """模型幻觉不应让整份计划失效：非法证据标识/核验参数/档案 id 就地降级。"""
        import json
        from agent_core.collaboration.agent import AgentRunner
        from agent_core.llm import ChatResponse

        class Client:
            supports_native_tools = True
            def chat(self, messages, **kwargs):
                return ChatResponse(content=json.dumps({'tasks': [{
                    'id': 'analysis', 'goal': '整理材料', 'profileId': '分析师',
                    'outputs': ['analysis.md'],
                    'evidenceIds': ['notes.md', 'ev-1234abcd', 'ev-1234abcd'] * 10,
                    'acceptance': [
                        {'text': '文件存在',
                         'check': {'type': 'file_exists', 'path': 'analysis.md'}},
                        {'text': '至少 1KB',
                         'check': {'type': 'file_not_empty', 'path': './analysis.md',
                                   'bytes': '1KB'}},
                        {'text': '另一份文件存在',
                         'check': {'type': 'file_exists', 'path': 'other.md'}},
                    ],
                }]}, ensure_ascii=False))

        runner = AgentRunner(self.parent(Client()), lambda request: 'approve',
                             profiles=lambda: {'analyst': {'name': '分析师', 'role': '阅读',
                                                           'systemPrompt': ''}})
        tasks = runner.plan('整理材料')
        self.assertEqual(tasks[0]['profileId'], '')          # 写名称不能当 id
        self.assertEqual(tasks[0]['evidenceIds'], ['ev-1234abcd'])
        self.assertEqual(tasks[0]['acceptance'][1]['check'],
                         {'type': 'file_min_bytes', 'path': 'analysis.md', 'bytes': 1024})
        self.assertNotIn('check', tasks[0]['acceptance'][2])  # 非法路径退化为文本验收
        self.assertEqual(tasks[0]['acceptance'][0]['check'],
                         {'type': 'file_exists', 'path': 'analysis.md'})
        self.assertFalse(tasks[0].get('profileName'))


class CollaborationApplyTests(unittest.TestCase):
    """M33-A：把已验收成果落盘到工作区（预览/冲突/审批/回滚）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.services = []

    def tearDown(self):
        for service in self.services:
            service.close()
        self.tmp.cleanup()

    def service(self, runner=None, **kwargs):
        service = CollaborationService(self.root, runner, **kwargs)
        self.services.append(service)
        return service

    def finish(self, service, key):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = service.get(key)
            if result['state'] != 'running' and key not in service.active:
                return result
            time.sleep(.01)
        self.fail('scheduler did not finish')

    def succeeded(self, content='hello'):
        def runner(project, current, directory, deps, stop):
            (directory / 'a.txt').write_text(content, encoding='utf-8')
            return {'accepted': True, 'summary': 'done'}
        service = self.service(runner)
        project = service.create('project', [task('a', acceptance=['文件存在'])], 'r1')
        service.start(project['id'])
        self.assertEqual(self.finish(service, project['id'])['state'], 'succeeded')
        return service, project

    def test_preview_apply_and_rollback_restore_workspace(self):
        service, project = self.succeeded(content='hello')
        preview = service.preview_apply(project['id'])
        self.assertEqual(preview['files'][0]['status'], 'new')
        self.assertFalse(preview['blocked'])
        self.assertFalse((self.root / 'a.txt').exists())      # 预览不落盘
        result = service.apply(project['id'], '', 'fail', lambda *args: True, lambda rel: None)
        self.assertTrue(result['ok'])
        self.assertEqual((self.root / 'a.txt').read_text(encoding='utf-8'), 'hello')
        self.assertEqual(service.get(project['id'])['applied']['count'], 1)
        # 再预览：内容一致，不会重复写
        self.assertEqual(service.preview_apply(project['id'])['files'][0]['status'], 'same')
        service.rollback(project['id'], result['record'], lambda *args: True, lambda rel: None)
        self.assertFalse((self.root / 'a.txt').exists())
        self.assertTrue(service.get(project['id'])['applied'].get('rolledBackAt'))

    def test_conflict_strategy_fail_skip_overwrite_and_backup(self):
        (self.root / 'a.txt').write_text('old', encoding='utf-8')
        service, project = self.succeeded(content='hello')
        preview = service.preview_apply(project['id'])
        self.assertEqual(preview['files'][0]['status'], 'changed')
        self.assertTrue(preview['blocked'])
        with self.assertRaises(CollaborationError):
            service.apply(project['id'], '', 'fail', lambda *args: True, lambda rel: None)
        service.apply(project['id'], '', 'skip', lambda *args: True, lambda rel: None)
        self.assertEqual((self.root / 'a.txt').read_text(encoding='utf-8'), 'old')
        result = service.apply(project['id'], '', 'overwrite', lambda *args: True, lambda rel: None)
        self.assertEqual((self.root / 'a.txt').read_text(encoding='utf-8'), 'hello')
        service.rollback(project['id'], result['record'], lambda *args: True, lambda rel: None)
        self.assertEqual((self.root / 'a.txt').read_text(encoding='utf-8'), 'old')

    def test_apply_records_verification_and_does_not_rollback_on_failure(self):
        service, project = self.succeeded()
        calls = []
        service.verify = lambda: (calls.append(1) or {
            "status": "failed", "command": "python -m nope", "exitCode": 1,
            "outputTail": "boom", "durationMs": 5,
        })
        result = service.apply(project['id'], '', 'fail', lambda *args: True, lambda rel: None)
        self.assertEqual(result['verification']['status'], 'failed')
        self.assertEqual(calls, [1])
        # 验证失败不回滚：落盘结果保留，结论写进交付记录与项目详情。
        self.assertEqual((self.root / 'a.txt').read_text(encoding='utf-8'), 'hello')
        record = json.loads((self.root / '.vibe' / 'collaborations' / 'applied'
                             / f"{result['record']}.json").read_text(encoding='utf-8'))
        self.assertEqual(record['verification']['status'], 'failed')
        self.assertEqual(service.get(project['id'])['applied']['verification']['exitCode'], 1)

    def test_no_files_written_skips_verification(self):
        service, project = self.succeeded()
        service.apply(project['id'], '', 'fail', lambda *args: True, lambda rel: None)
        calls = []
        service.verify = lambda: (calls.append(1) or {"status": "passed"})
        result = service.apply(project['id'], '', 'fail', lambda *args: True, lambda rel: None)
        # 第二次全部相同、没有实际写入：没必要再跑一遍验证。
        self.assertIsNone(result['verification'])
        self.assertEqual(calls, [])

    def test_apply_and_rollback_write_audit_events(self):
        events = []
        class Spy:
            def record(self, event, **payload):
                events.append((event, payload.get('status')))
        def runner(project, current, directory, deps, stop):
            (directory / 'a.txt').write_text('hello', encoding='utf-8')
            return {'accepted': True, 'summary': 'done'}
        service = self.service(runner, audit=Spy())
        project = service.create('project', [task('a', acceptance=['文件存在'])], 'r1')
        service.start(project['id'])
        self.assertEqual(self.finish(service, project['id'])['state'], 'succeeded')
        result = service.apply(project['id'], '', 'fail', lambda *args: True, lambda rel: None)
        service.rollback(project['id'], result['record'], lambda *args: True, lambda rel: None)
        with self.assertRaises(CollaborationError):
            service.apply(project['id'], '', 'fail', lambda *args: False, lambda rel: None)
        self.assertIn(('collaboration.apply', 'applied'), events)
        self.assertIn(('collaboration.rollback', 'rolled-back'), events)
        self.assertIn(('collaboration.apply', 'rejected'), events)

    def test_symlink_target_is_refused_without_following_it(self):
        (self.root / 'real.txt').write_text('keep', encoding='utf-8')
        try:
            (self.root / 'a.txt').symlink_to(self.root / 'real.txt')
        except (OSError, NotImplementedError):
            self.skipTest('当前平台不允许创建符号链接')
        service, project = self.succeeded()
        with self.assertRaises(CollaborationError):
            service.preview_apply(project['id'])
        # 预览被拒绝，真实文件一个字节都没动
        self.assertEqual((self.root / 'real.txt').read_text(encoding='utf-8'), 'keep')

    def test_approval_required_target_escape_and_modified_rollback(self):
        service, project = self.succeeded()
        with self.assertRaises(CollaborationError):
            service.preview_apply(project['id'], '../outside')
        with self.assertRaises(CollaborationError):
            service.apply(project['id'], '', 'fail', lambda *args: False, lambda rel: None)
        self.assertFalse((self.root / 'a.txt').exists())
        result = service.apply(project['id'], '', 'fail', lambda *args: True, lambda rel: None)
        (self.root / 'a.txt').write_text('user edit', encoding='utf-8')
        with self.assertRaises(CollaborationError):
            service.rollback(project['id'], result['record'], lambda *args: True, lambda rel: None)
        self.assertEqual((self.root / 'a.txt').read_text(encoding='utf-8'), 'user edit')


class ToolHooksTests(unittest.TestCase):
    def test_call_and_result_are_clipped_metadata(self):
        from agent_core.collaboration.agent import _ToolHooks
        from agent_core.llm import ToolCall
        from agent_core.sandbox import Risk
        from agent_core.tools.base import ToolResult
        events = []
        hooks = _ToolHooks(events.append, {'id': 'p1'}, {'id': 'a', 'role': '探索者'}, 'worker')
        call = ToolCall('c1', 'read_file', {'path': 'x.txt'})
        hooks.on_tool_call(call, Risk.SAFE, '只读检查')
        hooks.on_tool_result(call, ToolResult(True, 'A' * 900))
        self.assertEqual([item['phase'] for item in events], ['call', 'result'])
        first, second = events
        self.assertEqual(first['type'], 'collaboration.tool')
        self.assertEqual((first['projectId'], first['taskId'], first['kind']), ('p1', 'a', 'worker'))
        self.assertEqual(first['tool'], 'read_file')
        self.assertIn('x.txt', first['arguments'])
        self.assertEqual(second['ok'], True)
        self.assertTrue(second['clipped'])
        self.assertEqual(len(second['content']), 500)

    def test_assistant_delta_is_batched_into_tail_summary(self):
        from agent_core.collaboration.agent import _ToolHooks
        events = []
        hooks = _ToolHooks(events.append, {'id': 'p1'}, {'id': 'a', 'role': '探索者'}, 'worker')
        hooks.on_assistant_delta('第一段' * 40)   # 达到 120 字阈值，立即吐一次
        self.assertEqual(len(events), 1)
        first = events[0]
        self.assertEqual(first['type'], 'collaboration.stream')
        self.assertEqual((first['projectId'], first['taskId'], first['kind']), ('p1', 'a', 'worker'))
        self.assertTrue(first['delta'])
        hooks.on_assistant_delta('尾巴')          # 未达阈值且未满 0.7s，暂不发送
        self.assertEqual(len(events), 1)
        hooks.flush()                             # 任务收尾强制补一条
        self.assertEqual(len(events), 2)
        self.assertTrue(events[1]['text'].endswith('尾巴'))
        self.assertLessEqual(len(events[1]['text']), 600)

    def test_bounded_stream_falls_back_without_chat_stream(self):
        from agent_core.collaboration.agent import BoundedClient
        from agent_core.llm import ChatResponse
        class Client:
            def chat(self, *args, **kwargs):
                self.seen = kwargs
                return ChatResponse(content='ok')
        client = Client()
        bounded = BoundedClient(client, lambda: False, 60, 2)
        result = bounded.chat_stream([], on_delta=lambda text: None, should_stop=lambda: False)
        self.assertEqual(result.content, 'ok')
        self.assertNotIn('on_delta', client.seen)


class TimeoutPolicyTests(unittest.TestCase):
    """超时策略：任务有硬预算，但卡死判定看「多久没进展」。"""

    def test_task_timeout_upper_bound_is_300s(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = CollaborationService(Path(tmp), None)
            bad = task('a'); bad['timeout'] = 1800
            with self.assertRaises(CollaborationError):
                service.create('p', [bad], 'r')
            service.close()

    def test_watchdog_abandons_hung_task_instead_of_hanging(self):
        """线程卡住不返回时，项目必须收尾为 failed，而不是永远 running。"""
        entered = threading.Event()
        def runner(project, current, directory, deps, stop):
            entered.set()
            time.sleep(3)          # 模拟阻塞在模型调用里，不响应 stop
            return dict(accepted=True)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = CollaborationService(Path(tmp), runner, idle_timeout=.3, hard_cap=5)
            project = service.create('p', [task('a')], 'r')
            service.start(project['id'])
            deadline = time.monotonic() + 8
            result = service.get(project['id'])
            while time.monotonic() < deadline and result['state'] == 'running':
                time.sleep(.05)
                result = service.get(project['id'])
            self.assertTrue(entered.is_set())
            self.assertEqual(result['state'], 'failed', str(result))
            self.assertIn('没有任何进展', result['tasks'][0]['error'])
            service.close()

    def test_heartbeat_keeps_long_task_alive(self):
        """只要子智能体还在吐事件，跑得久也不算卡死。"""
        def runner(project, current, directory, deps, stop):
            for _ in range(6):
                time.sleep(.1)
                service.touch(project['id'], current['id'])
            (directory / (current['id'] + '.txt')).write_text('ok')
            return dict(accepted=True)
        with tempfile.TemporaryDirectory() as tmp:
            service = CollaborationService(Path(tmp), runner, idle_timeout=.3, hard_cap=5)
            project = service.create('p', [task('a')], 'r')
            service.start(project['id'])
            deadline = time.monotonic() + 8
            result = service.get(project['id'])
            while time.monotonic() < deadline and result['state'] == 'running':
                time.sleep(.05)
                result = service.get(project['id'])
            self.assertEqual(result['state'], 'succeeded', str(result))
            service.close()

    def test_silent_model_call_is_not_mistaken_for_hang(self):
        """一次静默的长调用（无任何增量）不算卡死：静默是慢端点的正常表现。"""
        def runner(project, current, directory, deps, stop):
            service.call_state(project['id'], current['id'], phase='start', timeout=1.5)
            time.sleep(1.0)        # 远超 idle_timeout=.3，但仍在一次调用之内
            service.call_state(project['id'], current['id'], phase='end')
            (directory / (current['id'] + '.txt')).write_text('ok')
            return dict(accepted=True)
        with tempfile.TemporaryDirectory() as tmp:
            service = CollaborationService(Path(tmp), runner, idle_timeout=.3, hard_cap=5)
            project = service.create('p', [task('a')], 'r')
            service.start(project['id'])
            deadline = time.monotonic() + 8
            result = service.get(project['id'])
            while time.monotonic() < deadline and result['state'] == 'running':
                time.sleep(.05)
                result = service.get(project['id'])
            self.assertEqual(result['state'], 'succeeded', str(result))
            service.close()

    def test_plain_client_stops_at_deadline(self):
        from agent_core.collaboration.agent import BoundedClient
        class Client:
            def chat(self, *args, **kwargs):
                return 'ok'
        bounded = BoundedClient(Client(), lambda: False, .01, 5)
        time.sleep(.02)
        with self.assertRaises(CollaborationError):
            bounded.chat([])


class ApplyRetentionTests(unittest.TestCase):
    """M35-H1：过期应用记录清理。只清 applied，审计日志永不删。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.services = []

    def tearDown(self):
        for service in self.services:
            service.close()
        self.tmp.cleanup()

    def service(self, **kwargs):
        service = CollaborationService(self.root, None, **kwargs)
        self.services.append(service)
        return service

    def write_record(self, record_id, *, at=None, status="applied"):
        applied = self.root / '.vibe' / 'collaborations' / 'applied'
        applied.mkdir(parents=True, exist_ok=True)
        record = {'id': record_id, 'projectId': 'p', 'status': status,
                  'at': time.time() if at is None else at, 'files': []}
        path = applied / f'{record_id}.json'
        path.write_text(json.dumps(record), encoding='utf-8')
        folder = applied / record_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'a.txt').write_text('backup', encoding='utf-8')
        return path

    def test_disabled_keeps_everything(self):
        service = self.service(retention_days=0)
        path = self.write_record('p-old', at=time.time() - 90 * 86400)
        result = service.purge_applied()
        self.assertTrue(result['disabled'])
        self.assertEqual(result['removed'], 0)
        self.assertTrue(path.is_file())
        self.assertTrue((path.parent / 'p-old').is_dir())

    def test_removes_expired_and_keeps_fresh(self):
        service = self.service(retention_days=0)
        service.retention_days = 30
        old = self.write_record('p-old', at=time.time() - 40 * 86400)
        fresh = self.write_record('p-fresh', at=time.time() - 1 * 86400)
        result = service.purge_applied()
        self.assertEqual(result['removed'], 1)
        self.assertFalse(old.exists())
        self.assertFalse((old.parent / 'p-old').exists())
        self.assertTrue(fresh.is_file())
        self.assertTrue((fresh.parent / 'p-fresh').is_dir())

    def test_referenced_record_is_kept(self):
        service = self.service(retention_days=0)
        service.retention_days = 30
        old = self.write_record('p-keep', at=time.time() - 40 * 86400)
        project = service.create('g', [task('a')], 'r')
        project['applied'] = {'id': 'p-keep', 'at': 0}
        service._save(project)
        result = service.purge_applied()
        self.assertEqual(result['removed'], 0)
        self.assertTrue(old.is_file())

    def test_init_cleanup_runs_when_enabled(self):
        applied = self.root / '.vibe' / 'collaborations' / 'applied'
        applied.mkdir(parents=True, exist_ok=True)
        record = applied / 'p-old.json'
        record.write_text(json.dumps({'id': 'p-old', 'status': 'applied',
                                      'at': time.time() - 40 * 86400}), encoding='utf-8')
        self.service(retention_days=30)
        self.assertFalse(record.exists())

    def test_audit_log_survives_and_event_is_metadata_only(self):
        audit_path = self.root / '.vibe' / 'audit.jsonl'
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_text('{"event":"seed"}\n', encoding='utf-8')
        before = audit_path.read_text(encoding='utf-8')
        events = []

        class Audit:
            def record(self, event, **payload):
                events.append((event, payload))

        service = self.service(retention_days=0, audit=Audit())
        service.retention_days = 30
        self.write_record('p-old', at=time.time() - 40 * 86400)
        service.purge_applied()
        self.assertEqual(audit_path.read_text(encoding='utf-8'), before)
        self.assertEqual(events[0][0], 'collaboration.cleanup')
        self.assertEqual(events[0][1],
                         {'records': 1, 'skipped': 0, 'retention_days': 30})
