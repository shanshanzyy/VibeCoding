"""Real host API coverage for collaboration gating and lifecycle."""
import json
import os
import tempfile
import time
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from dataclasses import replace
from agent_core.config import Config
from agent_core.host.server import HostServer
from agent_core.host.store import SessionStore
from agent_core.llm import ChatResponse


class Client:
    supports_native_tools = True
    def chat(self, *args, **kwargs):
        return ChatResponse(content='{"accepted":true,"reason":"reviewed","checks":["ok"]}')


class PlanningClient:
    """草案阶段返回一份带结构化验收的计划，其余调用当作验收结论。"""
    supports_native_tools = True
    def chat(self, *args, **kwargs):
        return ChatResponse(content=json.dumps({'tasks': [{
            'id': 'analysis', 'goal': '分析 runbook 配置', 'role': '执行者',
            'outputs': ['analysis.md'],
            'acceptance': [{'text': '文件存在',
                            'check': {'type': 'file_exists', 'path': 'analysis.md'}}],
        }]}))


class CollaborationHttpTests(unittest.TestCase):
    def test_host_gate_plan_execution_and_source_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / 'workspace'; workspace.mkdir()
            store = SessionStore(root / 'sessions.db')
            host = HostServer(Config.load(workspace, collaboration_enabled=True, index_watch=False, memory_enabled=False), port=0, store=store, client=Client())
            host.start_background()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            def request(method, path, body=None):
                req = urllib.request.Request(f'http://127.0.0.1:{host.port}/api/collaborations' + path,
                    data=None if body is None else json.dumps(body).encode(), method=method,
                    headers={'X-Vibe-Token':host.guard.token,'Content-Type':'application/json'})
                with opener.open(req, timeout=5) as response:
                    return json.loads(response.read())
            try:
                task = {'id':'analysis', 'goal':'分析测试任务', 'outputs':[], 'acceptance':['给出分析结果']}
                project = request('POST', '', {'goal':'测试协作', 'tasks':[task], 'requestId':'r'})
                self.assertEqual(project['state'], 'draft')
                request('POST', '/' + project['id'] + '/start', {})
                for _ in range(100):
                    result = request('GET', '/' + project['id'])
                    if result['state'] != 'running': break
                    time.sleep(.02)
                self.assertEqual(result['state'], 'succeeded')
                self.assertFalse((workspace / 'analysis.txt').exists())
                self.assertTrue(request('GET', '')['projects'])
                self.assertTrue(any(e['type'] == 'collaboration.state' for e in host.ctx.session.bus.snapshot()))
            finally:
                host.shutdown()

    def test_list_summaries_archive_and_detail_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / 'workspace'; workspace.mkdir()
            host = HostServer(Config.load(workspace, collaboration_enabled=True, index_watch=False, memory_enabled=False), port=0, client=Client())
            host.start_background()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            def request(method, path, body=None):
                req = urllib.request.Request(f'http://127.0.0.1:{host.port}/api/collaborations' + path,
                    data=None if body is None else json.dumps(body).encode(), method=method,
                    headers={'X-Vibe-Token':host.guard.token,'Content-Type':'application/json'})
                with opener.open(req, timeout=5) as response:
                    return json.loads(response.read())
            try:
                task = {'id':'analysis', 'goal':'分析测试任务', 'outputs':[], 'acceptance':['给出分析结果']}
                project = request('POST', '', {'goal':'列表瘦身', 'tasks':[task], 'requestId':'r'})
                request('POST', '/' + project['id'] + '/start', {})
                for _ in range(100):
                    result = request('GET', '/' + project['id'])
                    if result['state'] != 'running': break
                    time.sleep(.02)
                row = request('GET', '')['projects'][0]
                self.assertNotIn('tasks', row)          # 列表只回摘要
                self.assertEqual(row['counts']['total'], 1)
                self.assertIsNotNone(row['updatedAt'])
                archived = request('POST', '/' + project['id'] + '/archive', {})
                self.assertTrue(archived['archived'])
                self.assertEqual(request('GET', '')['projects'], [])
                self.assertEqual([item['id'] for item in request('GET', '?archived=1')['projects']], [project['id']])
                # 归档只影响列表可见性，详情与交付目录仍然可查
                detail = request('GET', '/' + project['id'])
                self.assertEqual(len(detail['tasks']), 1)
                self.assertTrue(detail['archived'])
                self.assertFalse(request('POST', '/' + project['id'] + '/archive', {'archived': False})['archived'])
                self.assertEqual(len(request('GET', '')['projects']), 1)
            finally:
                host.shutdown()

    def test_draft_plan_includes_context_pack_and_structured_acceptance(self):
        from agent_core.agents.context_pack import ContextPack
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / 'workspace'; workspace.mkdir()
            (workspace / 'runbook.md').write_text('runbook 配置说明：协作升级要点', encoding='utf-8')
            host = HostServer(Config.load(workspace, collaboration_enabled=True, index_watch=False, memory_enabled=False), port=0, client=PlanningClient())
            host.start_background()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            def request(method, path, body=None):
                req = urllib.request.Request(f'http://127.0.0.1:{host.port}/api/collaborations' + path,
                    data=None if body is None else json.dumps(body).encode(), method=method,
                    headers={'X-Vibe-Token':host.guard.token,'Content-Type':'application/json'})
                with opener.open(req, timeout=5) as response:
                    return json.loads(response.read())
            try:
                project = request('POST', '', {'goal': '分析 runbook 配置', 'requestId': 'r'})
                self.assertEqual(project['state'], 'draft')
                self.assertIn('contextPack', project)
                pack = ContextPack.from_dict(project['contextPack'])
                self.assertTrue(pack.items or pack.tree)
                detail = request('GET', '/' + project['id'])
                acceptance = detail['tasks'][0]['acceptance']
                self.assertEqual(acceptance[0]['check'], {'type': 'file_exists', 'path': 'analysis.md'})
                self.assertEqual(detail['tasks'][0]['maxAttempts'], 2)   # 默认重试 1 次
            finally:
                host.shutdown()

    def test_context_pack_can_be_disabled_per_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / 'workspace'; workspace.mkdir()
            (workspace / 'runbook.md').write_text('runbook 配置说明', encoding='utf-8')
            host = HostServer(Config.load(workspace, collaboration_enabled=True,
                                          collaboration_context_pack=False,
                                          index_watch=False, memory_enabled=False),
                              port=0, client=PlanningClient())
            host.start_background()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            def request(method, path, body=None):
                req = urllib.request.Request(f'http://127.0.0.1:{host.port}/api/collaborations' + path,
                    data=None if body is None else json.dumps(body).encode(), method=method,
                    headers={'X-Vibe-Token':host.guard.token,'Content-Type':'application/json'})
                with opener.open(req, timeout=5) as response:
                    return json.loads(response.read())
            try:
                project = request('POST', '', {'goal': '分析 runbook 配置', 'requestId': 'r'})
                self.assertNotIn('contextPack', project)
            finally:
                host.shutdown()

    def test_apply_to_workspace_and_rollback_over_http(self):
        """M33-A：预览 → 应用到子目录 → 回滚，全部走真实 HTTP 路由。"""
        from agent_core.llm import ChatResponse, ToolCall

        class WritingClient:
            supports_native_tools = True
            def __init__(self):
                self.calls = 0
            def chat(self, *args, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return ChatResponse(tool_calls=[ToolCall(
                        'w', 'write_file', {'path': 'analysis.md', 'content': 'delivered'})])
                if self.calls == 2:
                    return ChatResponse(content='created')
                return ChatResponse(content='{"accepted":true,"reason":"ok","checks":["ok"]}')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / 'workspace'; workspace.mkdir()
            verify_command = 'where python' if os.name == 'nt' else 'which python3'
            host = HostServer(Config.load(workspace, collaboration_enabled=True,
                                          index_watch=False, memory_enabled=False,
                                          verify_command=verify_command),
                              port=0, client=WritingClient())
            host.ctx.session._approve = lambda request: 'approve_all'
            host.start_background()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            def request(method, path, body=None):
                req = urllib.request.Request(f'http://127.0.0.1:{host.port}/api/collaborations' + path,
                    data=None if body is None else json.dumps(body).encode(), method=method,
                    headers={'X-Vibe-Token':host.guard.token,'Content-Type':'application/json'})
                with opener.open(req, timeout=10) as response:
                    return json.loads(response.read())
            try:
                task = {'id': 'analysis', 'goal': '产出交付文件', 'outputs': ['analysis.md'],
                        'acceptance': ['文件存在']}
                project = request('POST', '', {'goal': '测试落盘', 'tasks': [task], 'requestId': 'r'})
                request('POST', '/' + project['id'] + '/start', {})
                for _ in range(200):
                    current = request('GET', '/' + project['id'])
                    if current['state'] != 'running': break
                    time.sleep(.02)
                self.assertEqual(current['state'], 'succeeded', str(current))
                self.assertEqual(request('GET', '/' + project['id'])[
                    'tasks'][0]['artifacts'][0]['name'], 'analysis.md')
                preview = request('POST', '/' + project['id'] + '/apply-preview',
                                  {'target': 'out', 'strategy': 'fail'})
                self.assertEqual(preview['files'][0]['status'], 'new')
                applied = request('POST', '/' + project['id'] + '/apply',
                                  {'target': 'out', 'strategy': 'fail'})
                self.assertTrue(applied['ok'])
                # 配置了验证命令：HTTP 应用返回真实执行结果，而不是 skipped。
                self.assertEqual(applied['verification']['status'], 'passed',
                                 applied['verification'])
                self.assertEqual(applied['verification']['exitCode'], 0)
                delivered = workspace / 'out' / 'analysis.md'
                self.assertEqual(delivered.read_text(encoding='utf-8'), 'delivered')
                request('POST', '/' + project['id'] + '/rollback',
                        {'recordId': applied['record']})
                self.assertFalse(delivered.exists())
                # 改盘动作必须留痕：apply 与 rollback 都要有审计事件。
                audit = workspace / '.vibe' / 'audit.jsonl'
                events = [json.loads(line)['event'] for line in
                          audit.read_text(encoding='utf-8').splitlines() if line.strip()]
                self.assertIn('collaboration.apply', events)
                self.assertIn('collaboration.rollback', events)
            finally:
                host.shutdown()

    def test_apply_verify_runs_real_command(self):
        """P1：宿主 `_apply_verify()` 真跑 verify_command，并按 exit code 判成败。"""
        if os.name == 'nt':
            passing = 'where python'
            failing = 'where definitely-not-installed-xyz'
        else:
            passing = 'which python3'
            failing = 'which definitely-not-installed-xyz'
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / 'workspace'; workspace.mkdir()
            host = HostServer(Config.load(workspace, collaboration_enabled=True,
                                          index_watch=False, memory_enabled=False,
                                          verify_command=failing),
                              port=0, client=Client())
            host.start_background()
            try:
                session = host.ctx.session
                result = session._apply_verify()
                self.assertEqual(result['status'], 'failed', result)
                self.assertNotEqual(result['exitCode'], 0)
                session.agent.config = replace(session.agent.config, verify_command=passing)
                result = session._apply_verify()
                self.assertEqual(result['status'], 'passed', result)
                self.assertEqual(result['exitCode'], 0)
                self.assertTrue(result['outputTail'])
            finally:
                host.shutdown()

    def test_stale_interrupt_is_cleared_when_collaboration_starts(self):
        """主对话按过停止后启动协作：残留中断标记不得让协作审批全部秒拒。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / 'workspace'; workspace.mkdir()
            host = HostServer(Config.load(workspace, collaboration_enabled=True, index_watch=False, memory_enabled=False), port=0, client=Client())
            host.start_background()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            def request(method, path, body=None):
                req = urllib.request.Request(f'http://127.0.0.1:{host.port}/api/collaborations' + path,
                    data=None if body is None else json.dumps(body).encode(), method=method,
                    headers={'X-Vibe-Token':host.guard.token,'Content-Type':'application/json'})
                with opener.open(req, timeout=5) as response:
                    return json.loads(response.read())
            try:
                task = {'id':'analysis', 'goal':'分析测试任务', 'outputs':[], 'acceptance':['给出分析结果']}
                project = request('POST', '', {'goal':'中断残留', 'tasks':[task], 'requestId':'r'})
                session = host.ctx.session
                session._interrupt.set()      # 模拟主对话按过一次「停止」
                request('POST', '/' + project['id'] + '/start', {})
                self.assertFalse(session._interrupt.is_set())
                for _ in range(100):
                    result = request('GET', '/' + project['id'])
                    if result['state'] != 'running': break
                    time.sleep(.02)
                self.assertEqual(result['state'], 'succeeded')
            finally:
                host.shutdown()

    def test_approval_outside_run_restores_idle_state(self):
        """协作审批不隶属主对话 run：批完必须回到 idle，不能一直显示「执行中」。"""
        import threading
        from agent_core.loop.agent import ApprovalRequest
        from agent_core.sandbox import Risk
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / 'workspace'; workspace.mkdir()
            host = HostServer(Config.load(workspace, index_watch=False, memory_enabled=False), port=0, client=Client())
            host.start_background()
            try:
                session = host.ctx.session
                result = {}
                request = ApprovalRequest(tool='write_file', arguments={}, risk=Risk.REVIEW, reason='test')
                thread = threading.Thread(target=lambda: result.setdefault('decision', session._approve(request)), daemon=True)
                thread.start()
                for _ in range(200):
                    if session.pending_approval: break
                    time.sleep(.01)
                self.assertEqual(session.state, 'awaiting_approval')
                session.resolve_approval(session.pending_approval['approvalId'], 'approve_all')
                thread.join(timeout=3)
                self.assertEqual(result.get('decision'), 'approve_all')
                self.assertEqual(session.state, 'idle')
            finally:
                host.shutdown()

    def test_disabled_feature_rejects_api_without_creating_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host = HostServer(Config.load(root, collaboration_enabled=False, index_watch=False, memory_enabled=False), port=0, client=Client())
            host.start_background()
            try:
                request = urllib.request.Request(f'http://127.0.0.1:{host.port}/api/collaborations',
                    headers={'X-Vibe-Token':host.guard.token})
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with self.assertRaises(urllib.error.HTTPError) as error:
                    opener.open(request, timeout=5)
                self.assertEqual(error.exception.code, 400)
                self.assertFalse((root / '.vibe/collaborations').exists())
            finally:
                host.shutdown()

    def test_pending_approval_does_not_block_project_queries(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host = HostServer(Config.load(root, collaboration_enabled=True, index_watch=False, memory_enabled=False), port=0, client=Client())
            entered, release, queried = threading.Event(), threading.Event(), threading.Event()
            try:
                session = host.ctx.session
                def approve(request):
                    entered.set()
                    release.wait(3)
                    return 'deny'
                session._approve = approve
                service = session.collaboration_service()
                worker = threading.Thread(target=lambda: service.runner.approver(None))
                worker.start()
                self.assertTrue(entered.wait(1))
                query = threading.Thread(target=lambda: (session.collaboration_service().list(), queried.set()))
                query.start()
                self.assertTrue(queried.wait(1), 'query blocked behind pending approval')
            finally:
                release.set()
                worker.join(3)
                query.join(3)
                session.close()
                host._server.server_close()
