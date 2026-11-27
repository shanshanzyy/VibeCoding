"""语言服务器（E1–E6）测试。

这一层的风险不在「能不能连上 pyright」——本机装没装是环境问题。
真正的风险是三件**静默错**，都不报错、只出错：

1. **分帧**。LSP 的正文里含换行是常态。按行读会把一条消息拆成好几截，
   而症状是「偶尔解析失败」——最难复现的那类 bug。所以这里起一个**假语言
   服务器**（同进程的 Python 子进程），它按 `Content-Length` 精确回帧，
   把「客户端有没有按字节数读满」钉死。
2. **生命周期**。常驻进程 + 空闲不回收 = 用户机器上多出一串孤儿进程。
   假服务器把 `initialize`/`didOpen`/`didChange`/`shutdown`/`exit` 逐条写进
   日志文件，回收、重启、退出的行为因此可断言，而不是「看起来没崩」。
3. **降级**。没有语言服务器、或 `lsp_mode=off` 时必须返回
   `{available: false, reason}` 而不是抛异常 —— 界面要显示原因，不是 500。

假服务器用 `sys.executable` 启动，因此**任何装了 Python 的机器都能跑**，
不需要真的语言服务器，也就不存在「CI 上被跳过」的测试空洞。
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from agent_core.host.session import BusyError, Session, StaleFileError  # noqa: E402
from agent_core.lsp import servers  # noqa: E402
from agent_core.lsp.manager import (  # noqa: E402
    LspManager,
    _completion_result,
    _highlight_ranges,
    _hover_contents,
    _signature_result,
    _snippet_to_plain,
    _uri_to_path,
    set_manager,
)
from agent_core.lsp.servers import ServerInfo  # noqa: E402
from agent_core.tools import build_default_registry  # noqa: E402
from tests.test_agent_loop import FakeClient  # noqa: E402

# --------------------------------------------------------------------------- 假语言服务器
# 只做我们实际用到的这几件事；每收一条消息写一行 JSONL 日志，
# 于是「有没有发 didOpen / didChange」「有没有优雅退出」都能被断言。
FAKE_SERVER = r'''
import json, os, sys

LOG, MODE, DEF_URI, RENAME_URI, MARKER = sys.argv[1:6]
# 同目录的另一个文件：跨文件引用与调用关系都回它，用来验证相对化基准是
# **工作区根**而不是当前文件目录。
DEFS_URI = RENAME_URI[: -len("ren.py")] + "defs.py"


def item(name, uri, line, char, kind=12):
    """`CallHierarchyItem` 的最小形态（名称 + uri + selectionRange）。"""
    return {
        "name": name,
        "detail": "",
        "kind": kind,
        "uri": uri,
        "range": {"start": {"line": line, "character": 0},
                  "end": {"line": line, "character": char + len(name)}},
        "selectionRange": {"start": {"line": line, "character": char},
                           "end": {"line": line, "character": char + len(name)}},
    }


def log(event, **extra):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": event, **extra}, ensure_ascii=False) + "\n")


def send(message):
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    sys.stdout.buffer.flush()


def read_exactly(stream, size):
    chunks = []
    while size > 0:
        chunk = stream.read(size)
        if not chunk:
            return None
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def read_message():
    length = -1
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        key, _, value = line.decode("ascii", "replace").partition(":")
        if key.strip().lower() == "content-length":
            length = int(value.strip())
    if length <= 0:
        return None
    body = read_exactly(sys.stdin.buffer, length)
    if body is None:
        return None
    return json.loads(body.decode("utf-8"))


def diagnostics_for(text):
    items = []
    for index, line in enumerate(text.split("\n")):
        if "bad" in line:
            items.append({
                "range": {"start": {"line": index, "character": 2},
                          "end": {"line": index, "character": 5}},
                "severity": 1, "message": "调用了不存在的名字", "source": "fake", "code": "E001",
            })
        if "TODO" in line:
            items.append({
                "range": {"start": {"line": index, "character": 0},
                          "end": {"line": index, "character": 4}},
                "severity": 2, "message": "遗留 TODO", "source": "fake",
            })
    return items


def handle(message):
    method = message.get("method")
    rid = message.get("id")
    params = message.get("params") or {}
    doc = params.get("textDocument") or {}

    if method == "initialize":
        log("initialize")
        caps = {"textDocumentSync": 1, "definitionProvider": True,
                "renameProvider": True, "referencesProvider": True,
                "documentSymbolProvider": True, "callHierarchyProvider": True,
                "codeActionProvider": True}
        # `nocaps` 用来验证：服务器没声明的能力要直接不发请求（M25）。
        if MODE != "nocaps":
            caps.update({"implementationProvider": True,
                         "typeDefinitionProvider": True,
                         "workspaceSymbolProvider": True,
                         "hoverProvider": True,
                         "signatureHelpProvider": {"triggerCharacters": ["(", ","]},
                         "documentHighlightProvider": True,
                         "completionProvider": {"triggerCharacters": [".", ":"]}})
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "capabilities": caps,
            "serverInfo": {"name": "fake-lsp", "version": "0.1"},
        }})
    elif method == "initialized":
        log("initialized")
    elif method == "shutdown":
        log("shutdown")
        send({"jsonrpc": "2.0", "id": rid, "result": None})
    elif method == "exit":
        log("exit")
        sys.exit(0)
    elif method == "textDocument/didOpen":
        log("didOpen", uri=doc.get("uri"), languageId=doc.get("languageId"),
            version=doc.get("version"))
        send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
              "params": {"uri": doc.get("uri") or "",
                         "diagnostics": diagnostics_for(doc.get("text") or "")}})
    elif method == "textDocument/didChange":
        changes = params.get("contentChanges") or []
        text = (changes[0] or {}).get("text") if changes else ""
        log("didChange", uri=doc.get("uri"), version=doc.get("version"))
        send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
              "params": {"uri": doc.get("uri") or "",
                         "diagnostics": diagnostics_for(text or "")}})
    elif method == "textDocument/definition":
        log("definition", uri=doc.get("uri"), position=params.get("position"))
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "uri": DEF_URI,
            "range": {"start": {"line": 4, "character": 1},
                      "end": {"line": 4, "character": 8}},
        }})
    elif method == "textDocument/implementation":
        log("implementation", uri=doc.get("uri"), position=params.get("position"))
        hit = {"uri": DEFS_URI,
               "range": {"start": {"line": 1, "character": 0},
                         "end": {"line": 1, "character": 4}}}
        send({"jsonrpc": "2.0", "id": rid, "result": [
            hit,
            dict(hit),  # 重复位置：归一化时去重
            {"uri": RENAME_URI,
             "range": {"start": {"line": 2, "character": 8},
                       "end": {"line": 2, "character": 13}}},
        ]})
    elif method == "textDocument/typeDefinition":
        log("typeDefinition", uri=doc.get("uri"), position=params.get("position"))
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "uri": DEFS_URI,
            "range": {"start": {"line": 0, "character": 0},
                      "end": {"line": 0, "character": 6}},
        }})
    elif method == "workspace/symbol":
        log("workspaceSymbol", query=params.get("query"))
        send({"jsonrpc": "2.0", "id": rid, "result": [
            {"name": "helper", "kind": 12, "containerName": "target",
             "location": {"uri": DEF_URI, "range": {
                 "start": {"line": 0, "character": 0},
                 "end": {"line": 0, "character": 6}}}},
            {"name": "gamma", "kind": 13,
             "location": {"uri": RENAME_URI, "range": {
                 "start": {"line": 2, "character": 0},
                 "end": {"line": 2, "character": 5}}}},
        ]})
    elif method == "textDocument/hover":
        log("hover", uri=doc.get("uri"), position=params.get("position"))
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "contents": {"kind": "markdown", "value": "**concat** 拼接两个字符串"},
            "range": {"start": {"line": 1, "character": 0},
                      "end": {"line": 1, "character": 6}},
        }})
    elif method == "textDocument/signatureHelp":
        log("signatureHelp", uri=doc.get("uri"), position=params.get("position"))
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "signatures": [
                {"label": "concat(a: str, b: str) -> str",
                 "documentation": {"kind": "markdown", "value": "拼接两个字符串"},
                 "parameters": [{"label": "a: str"}, {"label": [7, 13]}]},
                {"label": "concat(items: list) -> str",
                 "parameters": [{"label": "items: list"}]},
            ],
            "activeSignature": 0,
            "activeParameter": 1,
        }})
    elif method == "textDocument/documentHighlight":
        log("documentHighlight", uri=doc.get("uri"), position=params.get("position"))
        send({"jsonrpc": "2.0", "id": rid, "result": [
            {"range": {"start": {"line": 2, "character": 8},
                       "end": {"line": 2, "character": 13}}, "kind": 2},
            {"range": {"start": {"line": 1, "character": 0},
                       "end": {"line": 1, "character": 4}}, "kind": 1},
            {"range": {"start": {"line": 3, "character": 0},
                       "end": {"line": 3, "character": 4}}},
        ]})
    elif method == "textDocument/completion":
        # M28：混合 plain / textEdit / snippet / deprecated / 非法项，
        # 归一化层必须在同一条回包里全部处理掉。
        log("completion", uri=doc.get("uri"), position=params.get("position"),
            context=params.get("context"))
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "isIncomplete": False,
            "itemDefaults": {"insertTextFormat": 1},
            "items": [
                {"label": "concat", "kind": 3,
                 "detail": "def concat(a, b)",
                 "documentation": {"kind": "markdown", "value": "拼接两个字符串"},
                 "insertText": "concat"},
                {"label": "concat_all", "kind": 3,
                 "textEdit": {
                     "range": {"start": {"line": 1, "character": 0},
                               "end": {"line": 1, "character": 4}},
                     "newText": "concat_all"},
                 "sortText": "0002"},
                {"label": "for_loop", "kind": 15,
                 "insertText": "for ${1:item} in ${2:items}:",
                 "insertTextFormat": 2},
                {"label": "old_api", "kind": 3, "insertText": "old_api",
                 "deprecated": True},
                {"label": "   ", "kind": 3, "insertText": "blank"},
            ],
        }})
    elif method == "textDocument/rename":
        log("rename", newName=params.get("newName"))
        send({"jsonrpc": "2.0", "id": rid, "result": {"changes": {RENAME_URI: [
            {"range": {"start": {"line": 2, "character": 8},
                       "end": {"line": 2, "character": 13}}, "newText": params.get("newName")},
            {"range": {"start": {"line": 0, "character": 0},
                       "end": {"line": 0, "character": 5}}, "newText": params.get("newName")},
        ]}}})
    elif method == "textDocument/references":
        log("references", uri=doc.get("uri"),
            includeDeclaration=(params.get("context") or {}).get("includeDeclaration"))
        uri = doc.get("uri") or ""
        hit = {"uri": RENAME_URI,
               "range": {"start": {"line": 1, "character": 0},
                         "end": {"line": 1, "character": 4}}}
        send({"jsonrpc": "2.0", "id": rid, "result": [
            {"uri": uri, "range": {"start": {"line": 1, "character": 0},
                                   "end": {"line": 1, "character": 4}}},
            hit,
            dict(hit),  # 部分服务器会重复回同一条：归一化时按位置去重
            {"uri": DEFS_URI, "range": {"start": {"line": 0, "character": 0},
                                        "end": {"line": 0, "character": 6}}},
        ]})
    elif method == "textDocument/documentSymbol":
        log("documentSymbol", uri=doc.get("uri"))
        uri = doc.get("uri") or ""
        if "flat" in uri:
            # 扁平 `SymbolInformation`：自带 location 与 containerName
            result = [
                {"name": "flat_fn", "kind": 12, "containerName": "modA",
                 "location": {"uri": uri, "range": {
                     "start": {"line": 0, "character": 0},
                     "end": {"line": 0, "character": 7}}}},
                {"name": "flat_var", "kind": 13,
                 "location": {"uri": uri, "range": {
                     "start": {"line": 2, "character": 4},
                     "end": {"line": 2, "character": 8}}}},
            ]
        else:
            # 层级 `DocumentSymbol`：位置取 selectionRange，children 递归
            result = [
                {"name": "alpha", "kind": 13, "detail": "int",
                 "range": {"start": {"line": 0, "character": 0},
                           "end": {"line": 2, "character": 10}},
                 "selectionRange": {"start": {"line": 0, "character": 0},
                                    "end": {"line": 0, "character": 5}},
                 "children": [
                     {"name": "nested", "kind": 12,
                      "selectionRange": {"start": {"line": 1, "character": 0},
                                         "end": {"line": 1, "character": 6}}},
                 ]},
            ]
        send({"jsonrpc": "2.0", "id": rid, "result": result})
    elif method == "textDocument/prepareCallHierarchy":
        log("prepareCallHierarchy", uri=doc.get("uri"), position=params.get("position"))
        uri = doc.get("uri") or ""
        if "nocalls" in uri:
            result = []  # 当前位置不是可分析符号
        else:
            result = [item("boom" if "boom" in uri else "gamma", uri, 2, 8)]
        send({"jsonrpc": "2.0", "id": rid, "result": result})
    elif method == "callHierarchy/incomingCalls":
        name = ((params.get("item") or {}).get("name")) or ""
        log("incomingCalls", name=name)
        if name == "boom":
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32601, "message": "sub request unavailable"}})
        elif name == "gamma":
            result = [{"from": item("beta", RENAME_URI, 1, 0), "fromRanges": []}]
        elif name == "beta":
            result = [{"from": item("alpha", RENAME_URI, 0, 0), "fromRanges": []},
                      {"from": item("gamma", RENAME_URI, 2, 8), "fromRanges": []}]
        else:
            result = []
        if name != "boom":
            send({"jsonrpc": "2.0", "id": rid, "result": result})
    elif method == "callHierarchy/outgoingCalls":
        name = ((params.get("item") or {}).get("name")) or ""
        log("outgoingCalls", name=name)
        result = (
            [{"to": item("delta", RENAME_URI, 0, 4), "fromRanges": []}]
            if name == "gamma"
            else []
        )
        send({"jsonrpc": "2.0", "id": rid, "result": result})
    elif method == "textDocument/codeAction":
        log("codeAction", uri=doc.get("uri"))
        uri = doc.get("uri") or ""
        send({"jsonrpc": "2.0", "id": rid, "result": [
            {"title": "修复：beta 改为 42", "kind": "quickfix", "isPreferred": True,
             "edit": {"changes": {uri: [
                 {"range": {"start": {"line": 1, "character": 0},
                            "end": {"line": 1, "character": 8}},
                  "newText": "beta = 42"},
             ]}}},
            {"title": "整理导入", "kind": "source.organizeImports",
             "command": {"title": "organize", "command": "fake.organize"}},
            {"title": "修复并执行", "kind": "quickfix.fixall",
             "edit": {"changes": {uri: [
                 {"range": {"start": {"line": 0, "character": 0},
                            "end": {"line": 0, "character": 5}},
                  "newText": "first"},
             ]}},
             "command": {"title": "after", "command": "fake.after"}},
            {"title": "提取函数", "kind": "refactor.extract",
             "disabled": {"reason": "需要索引就绪"}},
        ]})
    elif rid is not None:
        send({"jsonrpc": "2.0", "id": rid, "result": None})


# 崩溃模拟：crash_once 首次退出（用来验证「重启一次」），always_crash 每次都退。
if MODE == "always_crash" or (MODE == "crash_once" and not os.path.exists(MARKER)):
    if MODE == "crash_once":
        open(MARKER, "a").close()
    log("crash")
    sys.exit(3)

while True:
    message = read_message()
    if message is None:
        log("eof")
        break
    handle(message)
'''


class _Clock:
    """可拨动的单调时钟。空闲回收是按时间判定的，真实 sleep 太慢也不稳定。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class LspTestCase(unittest.TestCase):
    """共同夹具：临时工作区 + 假语言服务器脚本 + 注入式 manager。"""

    MODE = "ok"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self._managers: list[LspManager] = []
        self.script = self.ws / "fake_lsp.py"
        self.script.write_text(FAKE_SERVER, encoding="utf-8", newline="")
        self.log = self.ws / "fake_lsp.log"
        self.marker = self.ws / "fake_lsp.crash"
        self.target = self.ws / "target.py"
        self.target.write_text("def helper():\n    pass\n", encoding="utf-8", newline="")

        (self.ws / "diag.py").write_text("bad = 1\nTODO fix\nok = 2\n", encoding="utf-8", newline="")
        (self.ws / "defs.py").write_text("import target\ntarget.helper()\n", encoding="utf-8", newline="")
        (self.ws / "ren.py").write_text(
            "alpha = 1\nbeta = 2\ngamma = alpha\n", encoding="utf-8", newline=""
        )
        # 代码智能（M19）用的样例文件：扁平大纲、无调用符号、子请求失败、子目录文件
        (self.ws / "flat.py").write_text("flat_fn()\n", encoding="utf-8", newline="")
        (self.ws / "nocalls.py").write_text("x = 1\n", encoding="utf-8", newline="")
        (self.ws / "boom.py").write_text("boom()\n", encoding="utf-8", newline="")
        (self.ws / "sub").mkdir()
        (self.ws / "sub" / "inner.py").write_text("inner = 1\n", encoding="utf-8", newline="")

    def tearDown(self) -> None:
        # 顺序要紧：unittest 的 tearDown **先于** addCleanup 执行，而假语言服务器
        # 子进程的 cwd 就在临时工作区里。若先 rmtree，会因目录被占用而失败。
        # 所以这里显式收尾：先停子进程，再删目录。
        host = getattr(self, "host", None)
        if host is not None:
            host.shutdown()
        for manager in getattr(self, "_managers", []):
            manager.shutdown()
        set_manager(None)
        self._tmp.cleanup()

    # ---- 夹具工具 ---------------------------------------------------------
    def server_info(self) -> ServerInfo:
        return ServerInfo(
            language="python",
            available=True,
            argv=(
                sys.executable,
                str(self.script),
                str(self.log),
                self.MODE,
                self.target.as_uri(),
                (self.ws / "ren.py").as_uri(),
                str(self.marker),
            ),
            command="fake-lsp",
        )

    def resolver(self, path, *, language: str = "") -> ServerInfo:
        """永远返回假服务器 —— 探测本身归 `LspServersTests` 管。"""
        return self.server_info()

    def manager(self, *, idle_seconds: int = 300, clock=None, timeout: float = 10.0) -> LspManager:
        manager = LspManager(
            idle_seconds=idle_seconds,
            resolver=self.resolver,
            clock=clock or time.monotonic,
            request_timeout=timeout,
        )
        # 由 tearDown 统一收尾（见那里的顺序说明），不用 addCleanup
        self._managers.append(manager)
        return manager

    def events(self) -> list[str]:
        if not self.log.exists():
            return []
        return [
            json.loads(line)["event"]
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def records(self, event: str) -> list[dict]:
        if not self.log.exists():
            return []
        return [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line)["event"] == event
        ]

    def config(self, *, mode: str = "on", **overrides) -> Config:
        base = Config.load(self.ws)
        return replace(base, lsp_mode=mode, **overrides)


# --------------------------------------------------------------------------- E2 协议帧
class ProtocolFrameTests(LspTestCase):
    """JSON-RPC over stdio：分帧、配对、通知切分。"""

    def test_diagnostics_parsed_from_published_notification(self) -> None:
        """诊断是「服务器主动推」的通知，必须在没有请求等待时也能被读到。"""
        manager = self.manager()
        result = manager.diagnostics(self.config(), self.ws / "diag.py", "diag.py")

        self.assertTrue(result["available"])
        self.assertEqual(result["language"], "python")
        self.assertEqual(result["counts"]["error"], 1)
        self.assertEqual(result["counts"]["warning"], 1)
        first, second = result["diagnostics"][:2]
        self.assertEqual((first["line"], first["char"]), (0, 2))
        self.assertEqual(first["severity"], "error")
        self.assertEqual(first["message"], "调用了不存在的名字")
        self.assertEqual(first["code"], "E001")
        self.assertEqual((second["line"], second["severity"]), (1, "warning"))

    def test_frames_survive_multiline_payload(self) -> None:
        """正文里含换行/中文（UTF-8 多字节）时长度按**字节**算，不是字符数。

        源文件内容整段塞在 `didOpen` 的 text 里，含换行与中文；假服务器按
        `len(body)` 回帧，客户端只有按字节读满才不会切歪。
        """
        (self.ws / "diag.py").write_text(
            "bad = 1\n# 中文注释换行\n中文 = '值'\n", encoding="utf-8", newline=""
        )
        manager = self.manager()
        result = manager.diagnostics(self.config(), self.ws / "diag.py", "diag.py")

        self.assertTrue(result["available"])
        self.assertEqual(result["diagnostics"][0]["line"], 0)
        opened = self.records("didOpen")
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0]["uri"].endswith("diag.py"))

    def test_did_change_on_second_query(self) -> None:
        """同一文件内容变了走 didChange；没变才不该重复发。"""
        manager = self.manager()
        config = self.config()
        manager.diagnostics(config, self.ws / "diag.py", "diag.py")
        self.assertEqual(self.events().count("didOpen"), 1)

        manager.diagnostics(config, self.ws / "diag.py", "diag.py")
        self.assertEqual(self.events().count("didChange"), 0, "内容未变不该发 didChange")

        (self.ws / "diag.py").write_text("bad = 2\n", encoding="utf-8", newline="")
        manager.diagnostics(config, self.ws / "diag.py", "diag.py")
        self.assertEqual(self.events().count("didChange"), 1)

    def test_definition_and_rename_requests_are_paired(self) -> None:
        """请求要按 id 配对回来 —— 两个连续请求各自拿到自己的结果。"""
        manager = self.manager()
        config = self.config()

        definition = manager.definition(config, self.ws / "defs.py", "defs.py", 1, 7)
        self.assertTrue(definition["available"])
        location = definition["locations"][0]
        self.assertEqual(location["path"], "target.py")
        self.assertFalse(location["outside"])
        self.assertEqual((location["line"], location["char"]), (4, 1))

        rename = manager.rename(config, self.ws / "ren.py", "ren.py", 0, 3, "delta")
        self.assertTrue(rename["available"])
        edits = rename["edits"][0]["edits"]
        self.assertEqual(len(edits), 2)
        # 落盘侧依赖「从后往前」的顺序，这里把它钉住
        self.assertGreater(edits[0]["startLine"], edits[1]["startLine"])

    def test_uri_to_path_rejects_foreign_scheme(self) -> None:
        self.assertEqual(_uri_to_path("untitled:Untitled-1"), None)
        self.assertEqual(_uri_to_path(""), None)
        path = _uri_to_path((self.ws / "diag.py").as_uri())
        self.assertIsNotNone(path)


# --------------------------------------------------------------------------- E3 生命周期
class LifecycleTests(LspTestCase):
    """启停：握手、空闲回收、崩溃重启一次、退出收尾。"""

    def test_handshake_and_graceful_shutdown(self) -> None:
        manager = self.manager()
        manager.diagnostics(self.config(), self.ws / "diag.py", "diag.py")
        events = self.events()
        self.assertEqual(events[0], "initialize")
        self.assertIn("initialized", events)
        self.assertIn("didOpen", events)
        self.assertEqual(len(manager.running()), 1)

        manager.shutdown()
        events = self.events()
        self.assertIn("shutdown", events)
        self.assertEqual(events[-1], "exit")
        self.assertEqual(manager.running(), [])

    def test_instance_reused_across_queries(self) -> None:
        """同一 `(工作区, 语言)` 复用同一个进程 —— 不能每问一次起一个。"""
        manager = self.manager()
        config = self.config()
        manager.diagnostics(config, self.ws / "diag.py", "diag.py")
        manager.diagnostics(config, self.ws / "defs.py", "defs.py")
        self.assertEqual(self.events().count("initialize"), 1)
        self.assertEqual(len(manager.running()), 1)

    def test_idle_instance_is_reaped(self) -> None:
        """空闲超过 `lsp_idle_seconds` 就 shutdown —— 不常驻。"""
        clock = _Clock()
        manager = self.manager(idle_seconds=1, clock=clock)
        config = self.config(lsp_idle_seconds=1)

        manager.diagnostics(config, self.ws / "diag.py", "diag.py")
        self.assertEqual(len(manager.running()), 1)

        clock.advance(5)
        manager.diagnostics(config, self.ws / "diag.py", "diag.py")

        self.assertEqual(self.events().count("exit"), 1, "空闲实例必须被回收")
        self.assertEqual(self.events().count("initialize"), 2, "回收后按需重起")
        self.assertEqual(len(manager.running()), 1)

    def test_restart_once_after_crash(self) -> None:
        """崩溃后自动重启一次：多数情况是首次索引把进程搞挂了。"""
        self.MODE = "crash_once"
        manager = self.manager()
        result = manager.diagnostics(self.config(), self.ws / "diag.py", "diag.py")

        self.assertTrue(result["available"], "重启一次后应当恢复")
        self.assertEqual(self.events().count("crash"), 1, "只崩了第一个进程")
        self.assertEqual(self.events().count("initialize"), 1)
        again = manager.diagnostics(self.config(), self.ws / "diag.py", "diag.py")
        self.assertTrue(again["available"], "恢复后不该被标记为不可用")

    def test_broken_after_two_crashes_and_no_more_spawn(self) -> None:
        """重启一次仍失败 → 标记不可用，且**不再**spawn（否则每次请求都卡）。"""
        self.MODE = "always_crash"
        manager = self.manager()
        config = self.config()

        first = manager.diagnostics(config, self.ws / "diag.py", "diag.py")
        self.assertFalse(first["available"])
        self.assertIn("调用失败", first["reason"])
        spawned = self.events().count("crash")
        self.assertEqual(spawned, 2, "首次请求只重试一次")

        second = manager.diagnostics(config, self.ws / "diag.py", "diag.py")
        self.assertFalse(second["available"])
        self.assertIn("已标记不可用", second["reason"])
        self.assertEqual(self.events().count("crash"), spawned, "标记后不该再起进程")

        manager.reset_availability()
        third = manager.diagnostics(config, self.ws / "diag.py", "diag.py")
        self.assertIn("调用失败", third["reason"], "重置后应当重新尝试")
        self.assertEqual(self.events().count("crash"), spawned + 2)


# --------------------------------------------------------------------------- E1 探测
class LspServersTests(unittest.TestCase):
    """探测表：`shutil.which` 命中就用、没命中给原因；argv 里不许有用户输入。"""

    def test_language_buckets_by_suffix(self) -> None:
        self.assertEqual(servers.language_for("a.py"), "python")
        self.assertEqual(servers.language_for("a.pyi"), "python")
        self.assertEqual(servers.language_for("a.ts"), "typescript")
        self.assertEqual(servers.language_for("a.js"), "javascript")
        self.assertEqual(servers.language_for("a.go"), "go")
        self.assertEqual(servers.language_for("a.rs"), "rust")
        self.assertEqual(servers.language_for("a.md"), "")
        self.assertEqual(servers.language_for("noext"), "")

    def test_resolve_uses_which_result_verbatim(self) -> None:
        """命中的绝对路径直接进 argv —— 不拼接、不改写。"""
        with mock.patch("shutil.which", return_value=r"C:\tools\gopls.exe"):
            info = servers.resolve("main.go")
        self.assertTrue(info.available)
        self.assertEqual(info.language, "go")
        self.assertEqual(info.command, "gopls")
        self.assertEqual(info.argv, (r"C:\tools\gopls.exe",))

    def test_resolve_prefers_first_candidate(self) -> None:
        """python 桶按 pyright → pylsp 的优先级取第一个命中的。"""
        def fake_which(name: str):
            return "/usr/bin/pylsp" if name == "pylsp" else None

        with mock.patch("shutil.which", side_effect=fake_which):
            info = servers.resolve("a.py")
        self.assertTrue(info.available)
        self.assertEqual(info.argv, ("/usr/bin/pylsp",))

    def test_resolve_fallback_carries_args(self) -> None:
        with mock.patch("shutil.which", return_value="/usr/bin/pyright-langserver"):
            info = servers.resolve("a.py")
        self.assertEqual(info.argv, ("/usr/bin/pyright-langserver", "--stdio"))

    def test_missing_server_reports_human_reason(self) -> None:
        with mock.patch("shutil.which", return_value=None):
            info = servers.resolve("a.unknownlang")
            self.assertFalse(info.available)
            self.assertTrue(info.reason)

            missing = servers.resolve("a.go")
        self.assertFalse(missing.available)
        self.assertIn("gopls", missing.reason)
        self.assertIn("未安装或不在 PATH 中", missing.reason)

    def test_unknown_suffix_never_touches_path(self) -> None:
        """不认识的后缀连 which 都不该查，更不该进 argv。"""
        with mock.patch("shutil.which") as which:
            info = servers.resolve("notes.txt")
        which.assert_not_called()
        self.assertFalse(info.available)
        self.assertEqual(info.argv, ())
        self.assertTrue(info.reason)

    def test_user_path_never_leaks_into_argv(self) -> None:
        """用户名/路径里的怪字符串不能出现在命令里（argv 只来自常量+which）。"""
        weird = "…; rm -rf / ;.py"
        with mock.patch("shutil.which", return_value="/usr/bin/pyright-langserver"):
            info = servers.resolve(weird)
        self.assertTrue(info.available)
        self.assertEqual(info.argv, ("/usr/bin/pyright-langserver", "--stdio"))
        self.assertNotIn(weird, " ".join(info.argv))

    def test_detect_all_covers_every_language(self) -> None:
        with mock.patch("shutil.which", return_value=None):
            listing = servers.detect_all()
            self.assertFalse(servers.any_available())
        self.assertEqual(
            {item.language for item in listing},
            {"python", "javascript", "typescript", "go", "rust"},
        )
        self.assertTrue(all(item.reason for item in listing))


# --------------------------------------------------------------------------- E4 配置
class ConfigTests(unittest.TestCase):
    """`VIBE_LSP` / `VIBE_LSP_IDLE` 的接线与校验。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_defaults(self) -> None:
        config = Config.load(self.ws)
        self.assertEqual(config.lsp_mode, "auto")
        self.assertEqual(config.lsp_idle_seconds, 300)
        self.assertEqual(config.lsp_references_max, 500)
        self.assertEqual(config.lsp_symbols_max, 500)
        self.assertEqual(config.lsp_call_depth, 3)
        self.assertEqual(config.lsp_actions_max, 50)

    def test_env_overrides(self) -> None:
        with mock.patch.dict(
            "os.environ", {"VIBE_LSP": "OFF", "VIBE_LSP_IDLE": "45"}, clear=False
        ):
            config = Config.load(self.ws)
        self.assertEqual(config.lsp_mode, "off")
        self.assertEqual(config.lsp_idle_seconds, 45)

    def test_code_intel_env_overrides(self) -> None:
        with mock.patch.dict(
            "os.environ",
            {
                "VIBE_LSP_REFS_MAX": "12",
                "VIBE_LSP_SYMBOLS_MAX": "34",
                "VIBE_LSP_CALL_DEPTH": "5",
                "VIBE_LSP_ACTIONS_MAX": "7",
            },
            clear=False,
        ):
            config = Config.load(self.ws)
        self.assertEqual(config.lsp_references_max, 12)
        self.assertEqual(config.lsp_symbols_max, 34)
        self.assertEqual(config.lsp_call_depth, 5)
        self.assertEqual(config.lsp_actions_max, 7)

    def test_code_intel_values_are_clamped(self) -> None:
        """0 会让列表恒为空，过大则回包失控 —— 两端都要夹住。"""
        with mock.patch.dict(
            "os.environ",
            {
                "VIBE_LSP_REFS_MAX": "0",
                "VIBE_LSP_SYMBOLS_MAX": "999999",
                "VIBE_LSP_CALL_DEPTH": "99",
                "VIBE_LSP_ACTIONS_MAX": "0",
            },
            clear=False,
        ):
            config = Config.load(self.ws)
        self.assertEqual(config.lsp_references_max, 1)
        self.assertEqual(config.lsp_symbols_max, 5000)
        self.assertEqual(config.lsp_call_depth, 5)
        self.assertEqual(config.lsp_actions_max, 1)

    def test_bad_mode_is_rejected(self) -> None:
        with mock.patch.dict("os.environ", {"VIBE_LSP": "maybe"}, clear=False):
            with self.assertRaises(Exception) as ctx:
                Config.load(self.ws)
        self.assertIn("VIBE_LSP", str(ctx.exception))


# --------------------------------------------------------------------------- E5 会话层
class SessionLspTests(LspTestCase):
    """五个端点的会话层：诊断/定义/重命名预览与落盘、降级。"""

    def setUp(self) -> None:
        super().setUp()
        self.manager_ = self.manager()
        set_manager(self.manager_)

    def _session(self, **overrides) -> Session:
        return Session(self.config(**overrides), client=FakeClient([]))

    def test_status_payload(self) -> None:
        with mock.patch("agent_core.lsp.servers.shutil.which", return_value="/usr/bin/fake"):
            status = self._session().lsp_status()
        self.assertEqual(status["mode"], "on")
        self.assertEqual(status["idleSeconds"], 300)
        self.assertTrue(status["available"])
        self.assertEqual(
            {item["language"] for item in status["servers"]},
            {"python", "javascript", "typescript", "go", "rust"},
        )

    def test_diagnostics_line_is_one_based(self) -> None:
        """LSP 是 0 基行号，接口对前端是 1 基 —— 与 gutter / rewrite 同一口径。"""
        data = self._session().lsp_diagnostics("diag.py")
        self.assertTrue(data["available"])
        self.assertEqual(data["path"], "diag.py")
        self.assertEqual(data["server"], "fake-lsp")
        self.assertEqual(data["counts"]["error"], 1)
        self.assertEqual(data["diagnostics"][0]["line"], 1)
        self.assertEqual(data["diagnostics"][1]["line"], 2)

    def test_definition_off_by_one_translated(self) -> None:
        data = self._session().lsp_definition("defs.py", 2, 7)
        self.assertTrue(data["available"])
        location = data["locations"][0]
        self.assertEqual(location["path"], "target.py")
        self.assertEqual(location["line"], 5, "内部 0 基 +1 回到前端 1 基")
        self.assertFalse(location["outside"])
        # 发给服务器的是 0 基行号
        self.assertEqual(self.records("definition")[0]["position"]["line"], 1)

    def test_rename_preview_then_apply_writes_files(self) -> None:
        session = self._session()
        preview = session.lsp_rename_preview("ren.py", 1, 3, "delta")
        self.assertTrue(preview["available"])
        self.assertEqual(preview["edits"], 2)
        self.assertFalse(preview["noChange"])
        self.assertEqual(len(preview["files"]), 1)
        self.assertEqual(preview["files"][0]["path"], "ren.py")
        self.assertIn("+gamma = delta", preview["files"][0]["diff"])
        # 预览绝不落盘
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"), "alpha = 1\nbeta = 2\ngamma = alpha\n"
        )

        applied = session.lsp_rename_apply(preview["token"])
        self.assertTrue(applied["changed"])
        self.assertEqual(applied["paths"], ["ren.py"])
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"),
            "delta = 1\nbeta = 2\ngamma = delta\n",
        )
        # 同一 token 只能落一次
        with self.assertRaises(ValueError):
            session.lsp_rename_apply(preview["token"])

    def test_rename_token_is_required_and_single_use(self) -> None:
        session = self._session()
        with self.assertRaises(ValueError):
            session.lsp_rename_apply("nonexistent")

    def test_rename_preview_rejects_bad_names(self) -> None:
        session = self._session()
        for bad in ("", "   ", "has space", "x" * 80):
            with self.assertRaises(ValueError):
                session.lsp_rename_preview("ren.py", 1, 3, bad)

    def test_rename_records_audit_without_name(self) -> None:
        """审计只记元数据（ADR-006）：新名称留指纹与长度，不留正文。"""
        session = self._session()
        preview = session.lsp_rename_preview("ren.py", 1, 3, "delta")
        session.lsp_rename_apply(preview["token"])

        lines = [
            json.loads(line)
            for line in session.agent.audit.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        events = [entry["event"] for entry in lines]
        self.assertIn("lsp.rename.preview", events)
        self.assertIn("lsp.rename.apply", events)
        entries = [entry for entry in lines if entry["event"].startswith("lsp.rename.")]
        self.assertTrue(entries)
        for entry in entries:
            self.assertNotIn("delta", json.dumps(entry, ensure_ascii=False))
        preview_entry = next(e for e in entries if e["event"] == "lsp.rename.preview")
        self.assertEqual(preview_entry["new_name_chars"], 5)
        self.assertTrue(preview_entry["new_name_digest"])
        apply_entry = next(e for e in entries if e["event"] == "lsp.rename.apply")
        self.assertEqual(apply_entry["strategy"], "lsp-rename")

    def test_rename_apply_conflicts_when_stale(self) -> None:
        """预览之后文件被改过 → 整批拒收（409 语义），不写一半。"""
        session = self._session()
        preview = session.lsp_rename_preview("ren.py", 1, 3, "delta")
        (self.ws / "ren.py").write_text("someone else\n", encoding="utf-8", newline="")
        with self.assertRaises(Exception) as ctx:
            session.lsp_rename_apply(preview["token"])
        self.assertIn("已被改动", str(ctx.exception))
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"), "someone else\n"
        )

    def test_mode_off_degrades_without_spawning(self) -> None:
        """`lsp_mode=off`：三个查询都返回 `{available: false, reason}`，不起进程。"""
        session = self._session(mode="off")
        data = session.lsp_diagnostics("diag.py")
        self.assertFalse(data["available"])
        self.assertIn("关闭", data["reason"])
        self.assertEqual(data["diagnostics"], [])

        definition = session.lsp_definition("defs.py", 1, 0)
        self.assertFalse(definition["available"])
        self.assertIn("关闭", definition["reason"])

        rename = session.lsp_rename_preview("ren.py", 1, 3, "delta")
        self.assertFalse(rename["available"])
        self.assertEqual(rename["files"], [])

        self.assertFalse(session.lsp_status()["available"])
        self.assertEqual(self.events(), [], "off 模式下不该起任何语言服务器")

    def test_unavailable_server_degrades(self) -> None:
        """探测不到服务器时同样只降级不报错。"""
        self.manager_._resolver = lambda path, **kwargs: ServerInfo(
            language="go", available=False, reason="未找到 go 语言服务器（gopls）"
        )
        data = self._session().lsp_diagnostics("diag.py")
        self.assertFalse(data["available"])
        self.assertIn("gopls", data["reason"])

    def test_path_outside_workspace_is_rejected(self) -> None:
        session = self._session()
        with self.assertRaises(Exception):
            session.lsp_diagnostics("../outside.py")


# --------------------------------------------------------------------------- M19 代码智能
class CodeIntelTests(LspTestCase):
    """引用 / 大纲 / 调用关系 / 影响分析：归一化、上限、深度、降级。"""

    def setUp(self) -> None:
        super().setUp()
        self.manager_ = self.manager()
        set_manager(self.manager_)

    def _session(self, **overrides) -> Session:
        return Session(self.config(**overrides), client=FakeClient([]))

    def test_references_dedupe_sorted_and_one_based(self) -> None:
        data = self._session().lsp_references("ren.py", 2, 4)
        self.assertTrue(data["available"])
        self.assertEqual(data["total"], 2, "同位置重复回包只算一次")
        self.assertFalse(data["truncated"])
        self.assertEqual(
            data["files"],
            [{"path": "defs.py", "count": 1}, {"path": "ren.py", "count": 1}],
        )
        first, second = data["locations"]
        self.assertEqual((first["path"], first["line"]), ("defs.py", 1))
        self.assertEqual((second["path"], second["line"]), ("ren.py", 2))
        # 发给服务器的是 0 基行号
        self.assertEqual(self.records("references")[0]["includeDeclaration"], False)

    def test_references_limit_reports_truncated(self) -> None:
        data = self._session(lsp_references_max=1).lsp_references("ren.py", 2, 4)
        self.assertEqual(data["total"], 2)
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["locations"]), 1, "超上限只截断，不丢 total")

    def test_references_outside_workspace_is_flagged(self) -> None:
        """相对化基准是**工作区根**：子目录文件引用兄弟目录不算 outside。"""
        cfg = replace(self.config(), workspace=str(self.ws / "sub"))
        data = self.manager_.references(
            cfg, self.ws / "sub" / "inner.py", "sub/inner.py", 1, 0
        )
        self.assertEqual(data["total"], 3)
        outside = [item for item in data["locations"] if item["outside"]]
        self.assertEqual(len(outside), 2)
        inside = next(item for item in data["locations"] if not item["outside"])
        self.assertEqual(inside["path"], "inner.py")

    def test_symbols_hierarchical_flattened(self) -> None:
        data = self._session().lsp_symbols("ren.py")
        self.assertTrue(data["available"])
        self.assertEqual(data["total"], 2)
        parent, child = data["symbols"]
        self.assertEqual(
            (parent["name"], parent["kindLabel"], parent["depth"]), ("alpha", "变量", 0)
        )
        self.assertEqual((parent["line"], parent["container"]), (1, ""))
        self.assertEqual(
            (child["name"], child["kindLabel"], child["depth"]),
            ("nested", "函数", 1),
        )
        self.assertEqual(child["container"], "alpha")

    def test_symbols_flat_form_kept(self) -> None:
        """`SymbolInformation`（带 location / containerName）同样拍平。"""
        data = self._session().lsp_symbols("flat.py")
        self.assertEqual([item["name"] for item in data["symbols"]], ["flat_fn", "flat_var"])
        self.assertEqual(data["symbols"][0]["container"], "modA")
        self.assertEqual(data["symbols"][0]["depth"], 0)
        self.assertEqual(data["symbols"][0]["line"], 1)

    def test_symbols_limit_reports_truncated(self) -> None:
        data = self._session(lsp_symbols_max=1).lsp_symbols("ren.py")
        self.assertEqual(data["total"], 2)
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["symbols"]), 1)

    def test_calls_depth_and_cycle_guard(self) -> None:
        session = self._session()
        shallow = session.lsp_calls("ren.py", 3, 9, "in", 1)
        self.assertTrue(shallow["available"])
        self.assertEqual({item["name"] for item in shallow["nodes"]}, {"gamma", "beta"})
        self.assertEqual(len(shallow["edges"]), 1)
        root = next(item for item in shallow["nodes"] if item["root"])
        self.assertEqual((root["name"], root["line"]), ("gamma", 3))

        deep = session.lsp_calls("ren.py", 3, 9, "in")
        self.assertEqual(
            {item["name"] for item in deep["nodes"]}, {"gamma", "beta", "alpha"}
        )
        # 环（beta 的调用者里又出现 gamma）只多一条边，不会无限展开
        self.assertEqual(len(deep["edges"]), 3)
        self.assertEqual(len(deep["nodes"]), 3)

    def test_calls_outgoing_direction(self) -> None:
        data = self._session().lsp_calls("ren.py", 3, 9, "out", 2)
        self.assertEqual({item["name"] for item in data["nodes"]}, {"gamma", "delta"})
        self.assertEqual(len(data["edges"]), 1)

    def test_calls_without_symbol_degrades_softly(self) -> None:
        data = self._session().lsp_calls("nocalls.py", 1, 0, "in")
        self.assertTrue(data["available"])
        self.assertEqual(data["nodes"], [])
        self.assertIn("没有可分析", data["reason"])

    def test_calls_subrequest_failure_keeps_root(self) -> None:
        """子请求失败只降级这一块：根节点照常返回并给出原因。"""
        data = self._session().lsp_calls("boom.py", 1, 0, "in")
        self.assertTrue(data["available"])
        self.assertEqual(len(data["nodes"]), 1)
        self.assertIn("调用关系不可用", data["reason"])

    def test_calls_node_limit_reports_truncated(self) -> None:
        data = self._session(lsp_references_max=1).lsp_calls("ren.py", 3, 9, "in")
        self.assertEqual(len(data["nodes"]), 1)
        self.assertTrue(data["truncated"])

    def test_impact_aggregates_references_and_callers(self) -> None:
        data = self._session().lsp_impact("ren.py", 2, 4)
        self.assertTrue(data["available"])
        self.assertEqual(
            data["totals"], {"files": 2, "references": 2, "callers": 2, "outside": 0}
        )
        self.assertEqual(data["files"][0]["path"], "ren.py")
        self.assertEqual(data["files"][0]["references"], 1)
        self.assertEqual(data["files"][0]["callers"], 2)
        self.assertEqual(data["files"][1]["path"], "defs.py")

    def test_actions_normalized_and_safe(self) -> None:
        data = self._session().lsp_actions("ren.py", 2, 3)
        self.assertTrue(data["available"])
        self.assertEqual((data["total"], len(data["actions"])), (4, 4))
        by_title = {item["title"]: item for item in data["actions"]}
        fix = by_title["修复：beta 改为 42"]
        self.assertEqual((fix["kindLabel"], fix["hasEdit"], fix["isPreferred"]),
                         ("快速修复", True, True))
        self.assertNotIn("edit", fix, "列表端点不携带编辑正文")
        command = by_title["整理导入"]
        self.assertFalse(command["hasEdit"])
        self.assertIn("安全策略", command["reason"])
        self.assertTrue(by_title["提取函数"]["disabled"])
        self.assertEqual(by_title["提取函数"]["reason"], "需要索引就绪")
        mixed = by_title["修复并执行"]
        self.assertTrue(mixed["hasEdit"])
        self.assertEqual(mixed["kindLabel"], "快速修复")
        self.assertEqual(
            len({item["id"] for item in data["actions"]}), 4, "id 不重复"
        )

    def test_actions_limit_reports_truncated(self) -> None:
        data = self._session(lsp_actions_max=2).lsp_actions("ren.py", 2, 3)
        self.assertEqual(data["total"], 4)
        self.assertEqual(len(data["actions"]), 2)
        self.assertTrue(data["truncated"])

    def test_mode_off_degrades_for_all_five(self) -> None:
        session = self._session(mode="off")
        for data in (
            session.lsp_references("ren.py", 2, 4),
            session.lsp_symbols("ren.py"),
            session.lsp_calls("ren.py", 3, 9, "in"),
            session.lsp_impact("ren.py", 2, 4),
            session.lsp_actions("ren.py", 2, 3),
        ):
            self.assertFalse(data["available"])
            self.assertIn("关闭", data["reason"])
        self.assertEqual(self.events(), [], "off 模式下不该起任何语言服务器")


class NavigationTests(LspTestCase):
    """M25：全仓符号 / 跳实现 / 跳类型定义。能力协商、上限、降级。"""

    def setUp(self) -> None:
        super().setUp()
        self.manager_ = self.manager()
        set_manager(self.manager_)

    def _session(self, **overrides) -> Session:
        return Session(self.config(**overrides), client=FakeClient([]))

    def test_workspace_symbols_lsp_shape(self) -> None:
        data = self._session().lsp_workspace_symbols("ren.py", "help")
        self.assertTrue(data["available"])
        self.assertEqual(data["degraded"], "")
        self.assertEqual(data["total"], 2)
        self.assertEqual(
            [item["name"] for item in data["symbols"]], ["gamma", "helper"]
        )
        by_name = {item["name"]: item for item in data["symbols"]}
        self.assertEqual(by_name["helper"]["path"], "target.py")
        self.assertEqual((by_name["helper"]["line"], by_name["helper"]["char"]), (1, 0))
        self.assertEqual(by_name["helper"]["kindLabel"], "函数")
        self.assertEqual(by_name["helper"]["container"], "target")
        self.assertEqual(by_name["gamma"]["path"], "ren.py")
        self.assertEqual(by_name["gamma"]["line"], 3)
        self.assertEqual(self.records("workspaceSymbol")[0]["query"], "help")

    def test_workspace_symbols_limit_reports_truncated(self) -> None:
        data = self._session(lsp_symbols_max=1).lsp_workspace_symbols("ren.py", "a")
        self.assertEqual(data["total"], 2)
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["symbols"]), 1)

    def test_workspace_symbols_empty_query_skips_server(self) -> None:
        data = self._session().lsp_workspace_symbols("ren.py", "   ")
        self.assertTrue(data["available"])
        self.assertEqual(data["symbols"], [])
        self.assertIn("请输入符号名", data["reason"])
        self.assertEqual(self.events(), [], "空查询不该启动语言服务器")

    def test_implementation_dedupes_and_one_based(self) -> None:
        data = self._session().lsp_implementation("ren.py", 3, 2)
        self.assertTrue(data["available"])
        self.assertEqual(data["total"], 2, "重复位置只算一次")
        self.assertEqual(
            [(item["path"], item["line"], item["char"]) for item in data["locations"]],
            [("defs.py", 2, 0), ("ren.py", 3, 8)],
        )
        self.assertEqual(
            self.records("implementation")[0]["position"],
            {"line": 2, "character": 2},
        )

    def test_type_definition_single_location(self) -> None:
        data = self._session().lsp_type_definition("ren.py", 2, 4)
        self.assertTrue(data["available"])
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["locations"][0]["path"], "defs.py")
        self.assertEqual(data["locations"][0]["line"], 1)

    def test_implementation_limit_reports_truncated(self) -> None:
        data = self._session(lsp_references_max=1).lsp_implementation("ren.py", 3, 2)
        self.assertEqual(data["total"], 2)
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["locations"]), 1)

    def test_mode_off_degrades_without_spawning(self) -> None:
        session = self._session(mode="off")
        for data in (
            session.lsp_implementation("ren.py", 3, 2),
            session.lsp_type_definition("ren.py", 2, 4),
        ):
            self.assertFalse(data["available"])
            self.assertIn("关闭", data["reason"])
        self.assertEqual(self.events(), [])


class ReadingAssistTests(LspTestCase):
    """M26：悬停文档 / 参数提示 / 同名标记。能力协商、上限、1 基行号。"""

    def setUp(self) -> None:
        super().setUp()
        self.manager_ = self.manager()
        set_manager(self.manager_)

    def _session(self, **overrides) -> Session:
        return Session(self.config(**overrides), client=FakeClient([]))

    def test_hover_shape_and_position(self) -> None:
        data = self._session().lsp_hover("ren.py", 2, 4)
        self.assertTrue(data["available"])
        self.assertEqual(data["language"], "python")
        self.assertEqual(data["server"], "fake-lsp")
        self.assertEqual(
            data["contents"],
            [{"kind": "markdown", "text": "**concat** 拼接两个字符串"}],
        )
        self.assertEqual(data["total"], 1)
        self.assertFalse(data["truncated"])
        self.assertEqual(
            self.records("hover")[0]["position"], {"line": 1, "character": 4}
        )

    def test_signature_shape_slices_range_labels(self) -> None:
        data = self._session().lsp_signature("ren.py", 2, 4)
        self.assertTrue(data["available"])
        self.assertEqual(data["total"], 2)
        first = data["signatures"][0]
        self.assertEqual(first["label"], "concat(a: str, b: str) -> str")
        self.assertEqual(first["documentation"], "拼接两个字符串")
        self.assertEqual(
            [item["label"] for item in first["parameters"]], ["a: str", "a: str"]
        )
        self.assertEqual((data["activeSignature"], data["activeParameter"]), (0, 1))

    def test_highlight_one_based_lines_and_kinds(self) -> None:
        data = self._session().lsp_highlight("ren.py", 2, 4)
        self.assertTrue(data["available"])
        self.assertEqual(data["total"], 3)
        self.assertEqual(
            [
                (
                    item["line"], item["char"],
                    item["endLine"], item["endChar"], item["kind"],
                )
                for item in data["ranges"]
            ],
            [(2, 0, 2, 4, "read"), (3, 8, 3, 13, "write"), (4, 0, 4, 4, "text")],
        )

    def test_highlight_limit_reports_truncated(self) -> None:
        data = self._session(lsp_references_max=1).lsp_highlight("ren.py", 2, 4)
        self.assertEqual(data["total"], 3)
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["ranges"]), 1)

    def test_mode_off_degrades_without_spawning(self) -> None:
        session = self._session(mode="off")
        for data in (
            session.lsp_hover("ren.py", 2, 4),
            session.lsp_signature("ren.py", 2, 4),
            session.lsp_highlight("ren.py", 2, 4),
        ):
            self.assertFalse(data["available"])
            self.assertIn("关闭", data["reason"])
        self.assertEqual(self.events(), [])


class CompletionTests(LspTestCase):
    """M28：符号补全的形状、位置、上下文与诚实降级。"""

    def setUp(self) -> None:
        super().setUp()
        self.manager_ = self.manager()
        set_manager(self.manager_)

    def _session(self, **overrides) -> Session:
        return Session(self.config(**overrides), client=FakeClient([]))

    def test_completion_shape_and_position(self) -> None:
        data = self._session().lsp_completion("ren.py", 2, 4)
        self.assertTrue(data["available"])
        self.assertEqual(data["language"], "python")
        self.assertEqual(data["server"], "fake-lsp")
        self.assertEqual(data["total"], 4)
        self.assertFalse(data["truncated"])
        self.assertFalse(data["isIncomplete"])
        self.assertEqual(
            [item["label"] for item in data["items"]],
            ["concat", "concat_all", "for_loop", "old_api"],
        )
        first = data["items"][0]
        self.assertEqual(first["kind"], 3)
        self.assertEqual(first["detail"], "def concat(a, b)")
        self.assertEqual(first["documentation"], "拼接两个字符串")
        self.assertEqual(first["insertText"], "concat")
        self.assertNotIn("range", first)
        self.assertEqual(
            data["items"][1]["range"],
            {"line": 2, "char": 0, "endLine": 2, "endChar": 4},
        )
        self.assertEqual(data["items"][2]["insertText"], "for item in items:")
        self.assertTrue(data["items"][2]["snippet"])
        self.assertTrue(data["items"][3]["deprecated"])
        self.assertEqual(
            self.records("completion")[0]["position"], {"line": 1, "character": 4}
        )
        self.assertEqual(
            self.records("completion")[0]["context"], {"triggerKind": 1}
        )

    def test_trigger_character_enters_context(self) -> None:
        data = self._session().lsp_completion("ren.py", 2, 4, ".")
        self.assertTrue(data["available"])
        self.assertEqual(
            self.records("completion")[-1]["context"],
            {"triggerKind": 2, "triggerCharacter": "."},
        )

    def test_trigger_is_sanitized(self) -> None:
        self._session().lsp_completion("ren.py", 2, 4, "..")
        self.assertEqual(
            self.records("completion")[-1]["context"], {"triggerKind": 1}
        )

    def test_mode_off_degrades_without_spawning(self) -> None:
        data = self._session(mode="off").lsp_completion("ren.py", 2, 4)
        self.assertFalse(data["available"])
        self.assertIn("关闭", data["reason"])
        self.assertEqual(data["items"], [])
        self.assertEqual(self.events(), [])


class CompletionNormalizationTests(unittest.TestCase):
    """M28：数组 / CompletionList / snippet / textEdit / itemDefaults 全部抹平。"""

    def test_accepts_array_and_completion_list(self) -> None:
        array = _completion_result([{"label": "a", "kind": 3}])
        listed = _completion_result(
            {"isIncomplete": True, "items": [{"label": "a", "kind": 3}]}
        )
        self.assertEqual(array["total"], 1)
        self.assertTrue(listed["isIncomplete"])
        self.assertEqual(listed["items"][0]["label"], "a")

    def test_text_edit_wins_over_insert_text(self) -> None:
        data = _completion_result([{
            "label": "x",
            "insertText": "ignored",
            "textEdit": {
                "newText": "xx",
                "range": {
                    "start": {"line": 0, "character": 1},
                    "end": {"line": 0, "character": 3},
                },
            },
        }])
        item = data["items"][0]
        self.assertEqual(item["insertText"], "xx")
        self.assertEqual(item["range"]["char"], 1)

    def test_snippet_placeholders_become_plain_text(self) -> None:
        self.assertEqual(
            _snippet_to_plain("for ${1:item} in ${2:items}:"), "for item in items:"
        )
        self.assertEqual(_snippet_to_plain("f(${1})"), "f()")
        self.assertEqual(_snippet_to_plain("x = $1 + $2"), "x =  + ")
        self.assertEqual(_snippet_to_plain("${1|one,two|}"), "one")
        self.assertEqual(_snippet_to_plain("a \\$ b"), "a $ b")
        data = _completion_result([{
            "label": "loop",
            "insertText": "${1:item} = 0",
            "insertTextFormat": 2,
        }])
        self.assertEqual(data["items"][0]["insertText"], "item = 0")
        self.assertTrue(data["items"][0]["snippet"])

    def test_item_defaults_edit_range_applied(self) -> None:
        data = _completion_result({
            "itemDefaults": {
                "editRange": {
                    "start": {"line": 0, "character": 1},
                    "end": {"line": 0, "character": 3},
                }
            },
            "items": [{"label": "abc"}],
        })
        self.assertEqual(
            data["items"][0]["range"],
            {"line": 0, "char": 1, "endLine": 0, "endChar": 3},
        )

    def test_dedupe_keeps_first(self) -> None:
        data = _completion_result([
            {"label": "a", "kind": 3, "detail": "first"},
            {"label": "a", "kind": 3, "detail": "second"},
            {"label": "a", "kind": 3, "insertText": "b"},
        ])
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["items"][0]["detail"], "first")

    def test_truncates_count_at_limit(self) -> None:
        items = [{"label": f"sym{i}", "kind": 3} for i in range(205)]
        data = _completion_result(items)
        self.assertEqual(data["total"], 205)
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["items"]), 200)
        self.assertEqual(_completion_result(items, limit=10)["items"][-1]["label"], "sym9")

    def test_clamps_label_detail_and_documentation(self) -> None:
        data = _completion_result([{
            "label": "l" * 400,
            "detail": "d" * 300,
            "documentation": "x" * 3000,
        }])
        item = data["items"][0]
        self.assertEqual(len(item["label"]), 300)
        self.assertEqual(len(item["detail"]), 200)
        self.assertEqual(len(item["documentation"]), 2000)

    def test_invalid_items_and_kind_are_tolerated(self) -> None:
        data = _completion_result([
            {"label": "   "},
            {"kind": 3},
            {"label": "odd", "kind": 99},
        ])
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["kind"], 0)


class ReadingAssistNormalizationTests(unittest.TestCase):
    """纯函数：各语言服务器回包形态的差异都在归一化层抹平。"""

    def test_hover_accepts_string_markup_and_marked_string(self) -> None:
        contents, total, truncated = _hover_contents(
            {
                "contents": [
                    "纯字符串",
                    {"kind": "plaintext", "value": "明文"},
                    {"language": "python", "value": "x = 1"},
                ]
            }
        )
        self.assertEqual(
            contents,
            [
                {"kind": "markdown", "text": "纯字符串"},
                {"kind": "plaintext", "text": "明文"},
                {"kind": "code", "text": "x = 1"},
            ],
        )
        self.assertEqual((total, truncated), (3, False))

    def test_hover_truncates_part_text(self) -> None:
        contents, total, truncated = _hover_contents({"contents": "x" * 5000})
        self.assertEqual(len(contents), 1)
        self.assertEqual(len(contents[0]["text"]), 4000)
        self.assertEqual(total, 1)
        self.assertTrue(truncated)

    def test_hover_empty_and_invalid(self) -> None:
        self.assertEqual(_hover_contents(None), ([], 0, False))
        self.assertEqual(_hover_contents({"contents": []}), ([], 0, False))

    def test_signature_clamps_out_of_range(self) -> None:
        data = _signature_result(
            {
                "signatures": [{"label": "f(a)", "parameters": [{"label": "a"}]}],
                "activeSignature": 9,
                "activeParameter": 9,
            }
        )
        self.assertEqual((data["activeSignature"], data["activeParameter"]), (0, 0))

    def test_signature_truncates_count_and_documentation(self) -> None:
        signatures = [
            {"label": f"f{i}(a)", "documentation": "d" * 3000,
             "parameters": [{"label": "a"}]}
            for i in range(7)
        ]
        data = _signature_result({"signatures": signatures})
        self.assertEqual(data["total"], 7)
        self.assertEqual(len(data["signatures"]), 5)
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["signatures"][0]["documentation"]), 2000)

    def test_highlight_kind_mapping_and_limit(self) -> None:
        ranges, total, truncated = _highlight_ranges(
            [
                {"range": {"start": {"line": 1, "character": 2},
                           "end": {"line": 1, "character": 4}}, "kind": 1},
                {"range": {"start": {"line": 0, "character": 0},
                           "end": {"line": 0, "character": 1}}, "kind": 2},
                {"range": {"start": {"line": 2, "character": 0},
                           "end": {"line": 2, "character": 1}}, "kind": 9},
            ],
            2,
        )
        self.assertEqual([item["kind"] for item in ranges], ["write", "read"])
        self.assertEqual(total, 3)
        self.assertTrue(truncated)


class NoCapsNavigationTests(LspTestCase):
    """服务器不声明新能力时：不发请求、全仓符号走本地有界扫描。"""

    MODE = "nocaps"

    def setUp(self) -> None:
        super().setUp()
        self.manager_ = self.manager()
        set_manager(self.manager_)

    def _session(self, **overrides) -> Session:
        return Session(self.config(**overrides), client=FakeClient([]))

    def test_workspace_symbols_falls_back_to_local_scan(self) -> None:
        data = self._session().lsp_workspace_symbols("ren.py", "helper")
        self.assertTrue(data["available"])
        self.assertEqual(data["degraded"], "local-scan")
        self.assertIn("workspaceSymbolProvider", data["reason"])
        self.assertEqual([item["name"] for item in data["symbols"]], ["helper"])
        self.assertEqual(data["symbols"][0]["path"], "target.py")
        self.assertEqual(data["symbols"][0]["line"], 1)
        self.assertEqual(data["symbols"][0]["kindLabel"], "函数")
        self.assertEqual(self.records("workspaceSymbol"), [], "不支持时不该发请求")

    def test_jump_unsupported_reports_unavailable_without_request(self) -> None:
        cases = (
            ("lsp_implementation", "implementationProvider"),
            ("lsp_type_definition", "typeDefinitionProvider"),
        )
        for method, capability in cases:
            data = getattr(self._session(), method)("ren.py", 3, 2)
            self.assertFalse(data["available"])
            self.assertIn(capability, data["reason"])
        self.assertEqual(self.records("implementation"), [])
        self.assertEqual(self.records("typeDefinition"), [])

    def test_reading_assist_unsupported_reports_without_request(self) -> None:
        session = self._session()
        for method, capability in (
            ("lsp_hover", "hoverProvider"),
            ("lsp_signature", "signatureHelpProvider"),
            ("lsp_highlight", "documentHighlightProvider"),
        ):
            data = getattr(session, method)("ren.py", 2, 4)
            self.assertFalse(data["available"])
            self.assertIn(capability, data["reason"])
        self.assertEqual(self.records("hover"), [])
        self.assertEqual(self.records("signatureHelp"), [])
        self.assertEqual(self.records("documentHighlight"), [])

    def test_completion_unsupported_reports_without_request(self) -> None:
        data = self._session().lsp_completion("ren.py", 2, 4)
        self.assertFalse(data["available"])
        self.assertIn("completionProvider", data["reason"])
        self.assertEqual(data["items"], [])
        self.assertEqual(self.records("completion"), [])

    def test_remote_workspace_does_not_scan_locally(self) -> None:
        session = self._session()
        with mock.patch.object(session, "_is_remote_workspace", return_value=True):
            data = session.lsp_workspace_symbols("ren.py", "helper")
        self.assertFalse(data["available"])
        self.assertEqual(data["symbols"], [])
        self.assertNotEqual(data.get("degraded"), "local-scan")


class CodeActionTests(LspTestCase):
    """代码操作：只接受 `edit`，服务端 `command` 一律不执行（ADR-048）。"""

    def setUp(self) -> None:
        super().setUp()
        self.manager_ = self.manager()
        set_manager(self.manager_)

    def _session(self) -> Session:
        return Session(self.config(), client=FakeClient([]))

    def _action_id(self, session: Session, title: str) -> str:
        for item in session.lsp_actions("ren.py", 2, 3)["actions"]:
            if item["title"] == title:
                return item["id"]
        raise AssertionError(f"没有找到代码操作：{title}")

    def test_preview_then_apply_writes_edit_only(self) -> None:
        session = self._session()
        action_id = self._action_id(session, "修复：beta 改为 42")
        preview = session.lsp_action_preview("ren.py", 2, 3, action_id)
        self.assertTrue(preview["available"])
        self.assertEqual(preview["edits"], 1)
        self.assertEqual(preview["files"][0]["path"], "ren.py")
        self.assertIn("+beta = 42", preview["files"][0]["diff"])
        # 预览绝不落盘
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"),
            "alpha = 1\nbeta = 2\ngamma = alpha\n",
        )

        applied = session.lsp_action_apply(preview["token"])
        self.assertTrue(applied["changed"])
        self.assertEqual(applied["paths"], ["ren.py"])
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"),
            "alpha = 1\nbeta = 42\ngamma = alpha\n",
        )
        with self.assertRaises(ValueError):
            session.lsp_action_apply(preview["token"])

    def test_command_only_action_cannot_be_previewed(self) -> None:
        session = self._session()
        action_id = self._action_id(session, "整理导入")
        with self.assertRaises(ValueError) as ctx:
            session.lsp_action_preview("ren.py", 2, 3, action_id)
        self.assertIn("安全策略", str(ctx.exception))

    def test_mixed_action_ignores_command(self) -> None:
        """`edit + command`：只应用文本编辑，并在响应里写明忽略了命令。"""
        session = self._session()
        action_id = self._action_id(session, "修复并执行")
        preview = session.lsp_action_preview("ren.py", 2, 3, action_id)
        self.assertIn("已忽略服务端命令", preview["notice"])
        session.lsp_action_apply(preview["token"])
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"),
            "first = 1\nbeta = 2\ngamma = alpha\n",
        )

    def test_disabled_action_is_rejected(self) -> None:
        session = self._session()
        action_id = self._action_id(session, "提取函数")
        with self.assertRaises(ValueError) as ctx:
            session.lsp_action_preview("ren.py", 2, 3, action_id)
        self.assertIn("需要索引就绪", str(ctx.exception))

    def test_expired_action_id_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self._session().lsp_action_preview("ren.py", 2, 3, "deadbeef")
        self.assertIn("已失效", str(ctx.exception))

    def test_apply_rejects_stale_file(self) -> None:
        session = self._session()
        action_id = self._action_id(session, "修复：beta 改为 42")
        preview = session.lsp_action_preview("ren.py", 2, 3, action_id)
        (self.ws / "ren.py").write_text("someone else\n", encoding="utf-8", newline="")
        with self.assertRaises(StaleFileError) as ctx:
            session.lsp_action_apply(preview["token"])
        self.assertIn("已被改动", str(ctx.exception))
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"), "someone else\n"
        )

    def test_apply_rejected_while_running(self) -> None:
        session = self._session()
        action_id = self._action_id(session, "修复：beta 改为 42")
        preview = session.lsp_action_preview("ren.py", 2, 3, action_id)
        session._state = "running"
        try:
            with self.assertRaises(BusyError):
                session.lsp_action_apply(preview["token"])
        finally:
            session._state = "idle"
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"),
            "alpha = 1\nbeta = 2\ngamma = alpha\n",
        )

    def test_audit_keeps_digest_not_title(self) -> None:
        session = self._session()
        title = "修复：beta 改为 42"
        action_id = self._action_id(session, title)
        preview = session.lsp_action_preview("ren.py", 2, 3, action_id)
        session.lsp_action_apply(preview["token"])

        lines = [
            json.loads(line)
            for line in session.agent.audit.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        entries = [entry for entry in lines if entry["event"].startswith("lsp.action.")]
        self.assertEqual(
            {entry["event"] for entry in entries},
            {"lsp.action.preview", "lsp.action.apply"},
        )
        for entry in entries:
            self.assertNotIn("beta", json.dumps(entry, ensure_ascii=False))
        preview_entry = next(e for e in entries if e["event"] == "lsp.action.preview")
        self.assertEqual(preview_entry["action_chars"], len(title))
        self.assertTrue(preview_entry["action_digest"])
        apply_entry = next(e for e in entries if e["event"] == "lsp.action.apply")
        self.assertEqual(apply_entry["strategy"], "lsp-code-action")

    def test_unknown_token_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._session().lsp_action_apply("nonexistent")



class DiagnosticsToolTests(unittest.TestCase):
    """`lsp_diagnostics` 只在真的有语言服务器时进工具清单。"""

    def _names(self, registry) -> set[str]:
        return set(registry.names())

    def test_registered_only_when_available(self) -> None:
        with mock.patch("agent_core.lsp.servers.any_available", return_value=True):
            names = self._names(build_default_registry())
        self.assertIn("lsp_diagnostics", names)

    def test_absent_when_no_server(self) -> None:
        with mock.patch("agent_core.lsp.servers.any_available", return_value=False):
            names = self._names(build_default_registry())
        self.assertNotIn("lsp_diagnostics", names)

    def test_absent_when_mode_off(self) -> None:
        with mock.patch("agent_core.lsp.servers.any_available", return_value=True):
            names = self._names(build_default_registry(lsp=False))
        self.assertNotIn("lsp_diagnostics", names)

    def test_spec_is_safe_and_needs_path(self) -> None:
        from agent_core.sandbox import Risk
        from agent_core.tools.diagnostics import LSP_DIAGNOSTICS_SPEC

        self.assertEqual(LSP_DIAGNOSTICS_SPEC.risk, Risk.SAFE)
        self.assertEqual(LSP_DIAGNOSTICS_SPEC.parameters["required"], ["path"])


# --------------------------------------------------------------------------- E5 HTTP 路由
class LspHttpTests(LspTestCase):
    """`/api/lsp/*` 的路由与状态码（逻辑在会话层，这里只钉接线）。"""

    def setUp(self) -> None:
        super().setUp()
        self.manager_ = self.manager()
        set_manager(self.manager_)
        self.host = HostServer(
            self.config(), port=0, client=FakeClient([["list_dir", {}], "看完了。"])
        )
        self.host.start_background()
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _get(self, path: str):
        request = urllib.request.Request(self.base + path)
        request.add_header("X-Vibe-Token", self.token)
        return self._opener.open(request, timeout=15)

    def _post(self, path: str, body: dict):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
        )
        request.add_header("X-Vibe-Token", self.token)
        request.add_header("Content-Type", "application/json")
        return self._opener.open(request, timeout=15)

    def _code(self, method: str, path: str, body: dict | None = None) -> int:
        try:
            if method == "GET":
                with self._get(path) as response:
                    return response.status
            with self._post(path, body or {}) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_status_endpoint(self) -> None:
        with mock.patch("agent_core.lsp.servers.shutil.which", return_value="/usr/bin/fake"):
            with self._get("/api/lsp/status") as response:
                data = json.loads(response.read().decode("utf-8"))
        self.assertEqual(data["mode"], "on")
        self.assertTrue(data["available"])

    def test_diagnostics_endpoint(self) -> None:
        with self._get("/api/lsp/diagnostics?path=diag.py") as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertTrue(data["available"])
        self.assertEqual(data["counts"]["error"], 1)

    def test_missing_params_are_bad_request(self) -> None:
        self.assertEqual(self._code("GET", "/api/lsp/diagnostics"), 400)
        self.assertEqual(self._code("GET", "/api/lsp/definition"), 400)
        # line/char 缺省为 0（合法位置），但非整数是坏请求
        self.assertEqual(
            self._code("GET", "/api/lsp/definition?path=defs.py&line=x"), 400
        )
        self.assertEqual(self._code("POST", "/api/lsp/rename/apply"), 400)
        self.assertEqual(self._code("POST", "/api/lsp/rename/preview", {"path": "ren.py"}), 400)

    def test_rename_round_trip_over_http(self) -> None:
        with self._post(
            "/api/lsp/rename/preview",
            {"path": "ren.py", "line": 1, "char": 3, "newName": "delta"},
        ) as response:
            preview = json.loads(response.read().decode("utf-8"))
        self.assertTrue(preview["available"])
        token = preview["token"]

        with self._post("/api/lsp/rename/apply", {"token": token}) as response:
            applied = json.loads(response.read().decode("utf-8"))
        self.assertTrue(applied["changed"])
        self.assertEqual(applied["paths"], ["ren.py"])
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"),
            "delta = 1\nbeta = 2\ngamma = delta\n",
        )


    def test_completion_endpoint_and_trigger(self) -> None:
        with self._get(
            "/api/lsp/completion?path=ren.py&line=2&char=4&trigger=."
        ) as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertTrue(data["available"])
        self.assertEqual(data["items"][0]["label"], "concat")
        self.assertEqual(
            self.records("completion")[-1]["context"],
            {"triggerKind": 2, "triggerCharacter": "."},
        )

    def test_completion_bad_params_are_bad_request(self) -> None:
        self.assertEqual(self._code("GET", "/api/lsp/completion"), 400)
        self.assertEqual(
            self._code("GET", "/api/lsp/completion?path=ren.py&line=x"), 400
        )
        self.assertEqual(
            self._code("GET", "/api/lsp/completion?path=ren.py&char=x"), 400
        )

    def test_completion_long_trigger_is_ignored(self) -> None:
        with self._get(
            "/api/lsp/completion?path=ren.py&line=2&char=4&trigger=.."
        ) as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertTrue(data["available"])
        self.assertEqual(
            self.records("completion")[-1]["context"], {"triggerKind": 1}
        )

    def test_code_intel_missing_path_is_bad_request(self) -> None:
        for endpoint in ("references", "symbols", "calls", "impact", "actions"):
            self.assertEqual(self._code("GET", f"/api/lsp/{endpoint}"), 400)

    def test_code_intel_bad_numbers_are_bad_request(self) -> None:
        self.assertEqual(self._code("GET", "/api/lsp/references?path=ren.py&line=x"), 400)
        self.assertEqual(self._code("GET", "/api/lsp/calls?path=ren.py&depth=x"), 400)

    def test_code_intel_outside_path_is_forbidden(self) -> None:
        self.assertEqual(self._code("GET", "/api/lsp/symbols?path=../outside.py"), 403)

    def test_navigation_missing_path_is_bad_request(self) -> None:
        for endpoint in ("implementation", "type-definition", "workspace-symbols"):
            self.assertEqual(self._code("GET", f"/api/lsp/{endpoint}"), 400)

    def test_navigation_bad_numbers_are_bad_request(self) -> None:
        self.assertEqual(
            self._code("GET", "/api/lsp/implementation?path=ren.py&line=x"), 400
        )
        self.assertEqual(
            self._code("GET", "/api/lsp/type-definition?path=ren.py&char=x"), 400
        )

    def test_workspace_symbols_endpoint(self) -> None:
        with self._get("/api/lsp/workspace-symbols?path=ren.py&query=help") as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertTrue(data["available"])
        self.assertEqual([item["name"] for item in data["symbols"]], ["gamma", "helper"])

    def test_implementation_and_type_endpoints(self) -> None:
        with self._get("/api/lsp/implementation?path=ren.py&line=3&char=2") as response:
            implementation = json.loads(response.read().decode("utf-8"))
        self.assertTrue(implementation["available"])
        self.assertEqual(implementation["total"], 2)
        with self._get("/api/lsp/type-definition?path=ren.py&line=2&char=4") as response:
            type_definition = json.loads(response.read().decode("utf-8"))
        self.assertEqual(type_definition["locations"][0]["path"], "defs.py")

    def test_quick_open_endpoint(self) -> None:
        with self._get("/api/quick-open?query=target") as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertTrue(data["available"])
        self.assertEqual(data["files"][0]["path"], "target.py")

    def test_quick_open_empty_query_is_ok(self) -> None:
        with self._get("/api/quick-open") as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertTrue(data["available"])
        self.assertTrue(data["files"])

    def test_reading_assist_endpoints(self) -> None:
        with self._get("/api/lsp/hover?path=ren.py&line=2&char=4") as response:
            hover = json.loads(response.read().decode("utf-8"))
        self.assertTrue(hover["available"])
        self.assertEqual(hover["contents"][0]["kind"], "markdown")
        with self._get("/api/lsp/signature?path=ren.py&line=2&char=4") as response:
            signature = json.loads(response.read().decode("utf-8"))
        self.assertEqual(signature["activeParameter"], 1)
        with self._get("/api/lsp/highlight?path=ren.py&line=2&char=4") as response:
            highlight = json.loads(response.read().decode("utf-8"))
        self.assertEqual(highlight["ranges"][0]["line"], 2)

    def test_reading_assist_bad_requests(self) -> None:
        self.assertEqual(self._code("GET", "/api/lsp/hover"), 400)
        self.assertEqual(
            self._code("GET", "/api/lsp/signature?path=ren.py&line=x&char=1"), 400
        )
        self.assertEqual(self._code("GET", "/api/lsp/highlight"), 400)

    def test_references_endpoint(self) -> None:
        with self._get("/api/lsp/references?path=ren.py&line=2&char=4") as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertTrue(data["available"])
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["locations"][1]["path"], "ren.py")

    def test_calls_endpoint_honours_depth_and_direction(self) -> None:
        with self._get(
            "/api/lsp/calls?path=ren.py&line=3&char=9&direction=out&depth=1"
        ) as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertEqual({item["name"] for item in data["nodes"]}, {"gamma", "delta"})

    def test_actions_round_trip_over_http(self) -> None:
        with self._get("/api/lsp/actions?path=ren.py&line=2&char=3") as response:
            listing = json.loads(response.read().decode("utf-8"))
        action = next(
            item for item in listing["actions"] if item["title"] == "修复：beta 改为 42"
        )
        with self._post(
            "/api/lsp/actions/preview",
            {"path": "ren.py", "line": 2, "char": 3, "actionId": action["id"]},
        ) as response:
            preview = json.loads(response.read().decode("utf-8"))
        self.assertTrue(preview["available"])

        with self._post("/api/lsp/actions/apply", {"token": preview["token"]}) as response:
            applied = json.loads(response.read().decode("utf-8"))
        self.assertTrue(applied["changed"])
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"),
            "alpha = 1\nbeta = 42\ngamma = alpha\n",
        )

    def test_actions_preview_missing_id_is_bad_request(self) -> None:
        self.assertEqual(
            self._code("POST", "/api/lsp/actions/preview", {"path": "ren.py"}), 400
        )

    def test_actions_apply_busy_is_conflict(self) -> None:
        with self._get("/api/lsp/actions?path=ren.py&line=2&char=3") as response:
            listing = json.loads(response.read().decode("utf-8"))
        action = next(
            item for item in listing["actions"] if item["title"] == "修复：beta 改为 42"
        )
        with self._post(
            "/api/lsp/actions/preview",
            {"path": "ren.py", "line": 2, "char": 3, "actionId": action["id"]},
        ) as response:
            preview = json.loads(response.read().decode("utf-8"))

        self.host.session._state = "running"
        try:
            self.assertEqual(
                self._code("POST", "/api/lsp/actions/apply", {"token": preview["token"]}),
                409,
            )
        finally:
            self.host.session._state = "idle"
        self.assertEqual(
            (self.ws / "ren.py").read_text(encoding="utf-8"),
            "alpha = 1\nbeta = 2\ngamma = alpha\n",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)