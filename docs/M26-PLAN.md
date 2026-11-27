# M26 里程碑：编辑器阅读辅助 —— 悬停文档 / 参数提示 / 同名高亮

| 项 | 内容 |
|---|---|
| 版本 | v1.1（2026-11-17，已交付） |
| 前置 | M0–M25 已交付。开工基线（M25 收尾实测）：`packages/agent-core` **1930 passed / 3 skipped**；`apps/server` **459 passed / 25 skipped**；`apps/desktop` **16 passed** |
| 定位 | M25 解决「找到并跳过去」；M26 解决「停在原地就能读懂」—— 三条 LSP **只读**查询，全部沿用 M25 已落地的能力协商、位置口径与降级纪律 |
| 上游文档 | `docs/M25-PLAN.md`（能力协商 / 位置归一化 / 降级口径）、`docs/M19-PLAN.md`（代码智能只读边界与「明确不做」）、`docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-014 只连本机 / ADR-048 代码智能只读 / ADR-054 能力缺失如实降级） |
| 编号说明 | ADR 已到 **ADR-054** → 本里程碑新增 **ADR-055（阅读辅助只读、能力协商、正文有界且不做任何执行）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① **三条只读 GET**：`/api/lsp/hover`、`/api/lsp/signature`、`/api/lsp/highlight`；② **零新增依赖**（纯 stdlib + 原生 DOM）；③ **零新增 config / 环境变量 / 门控**（上限用常量与既有 `lsp_references_max`）；④ **零新增审计事件**；⑤ **能力缺失不发请求**，如实 `available:false + reason`；⑥ **只渲染文本**，悬浮内容里的命令与链接一律不执行 |

---

## 0. 调研结论：已有能力与真实缺口

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 能力协商 | `lsp/client.py` `self.capabilities` + `supports(name)`（M25） | 三条新查询先查 `hoverProvider` / `signatureHelpProvider` / `documentHighlightProvider`，未声明直接不发请求 |
| 查询骨架 | `lsp/manager.py` `_query` / `_query_inner`（起停、同步、崩溃重启一次、broken 标记） | 三个新方法全部走 `_query`，不新造生命周期 |
| 位置口径 | `host/session.py` `_lsp_location_api`、`_diagnostic_api`（行 1 基、列 0 基 UTF-16） | 三个门面沿用同一转换，前端只认一种坐标 |
| 只读视图命中测试 | `host/ui/app.js` `positionAtPoint` / `rangeAtPoint`（M19） | 悬停与同名高亮直接用点击/悬停坐标反推 `(line, char)` |
| 光标像素定位 | `host/ui/app.js` `caretMirror`（D5） | 悬浮卡与签名卡贴在光标旁边；量不出来退化成固定角落浮条 |
| 行级 DOM 结构 | `host/ui/app.js` `highlightedRows` / `buildCodeView` | 同名高亮在「每行节点数组」上切分文本节点，不重建编辑器 |
| 诊断 gutter 范式 | `applyDiagMark` | 阅读辅助只加浮层与 `<mark>`，不动 gutter 语义 |
| 命令表 | `host/ui/app.js` `KEYMAP`（M25 已支持 Alt 组合） | 新增 `Alt+h` 一个键位；不给签名提示加键位（输入时自动触发） |
| 假 LSP 服务器 | `tests/test_lsp.py`（`MODE=nocaps` 已存在） | 扩三个方法分支；`nocaps` 直接复用为「未声明能力不发请求」的断言 |
| 上限解析 | `lsp/manager.py` `_limit`（配置值再夹紧） | 同名高亮复用 `lsp_references_max`；其余用模块常量，不新增配置 |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | 没有任何 `textDocument/hover` 实现 | `agent_core/lsp/manager.py` 的方法列表只有 definition / implementation / typeDefinition / references / symbols / callHierarchy / codeAction；`grep hover` 在 `lsp/` 零命中 |
| 2 | 没有 `textDocument/signatureHelp` | 同上，`grep signatureHelp` 零命中 |
| 3 | 没有 `textDocument/documentHighlight` | 同上，`grep documentHighlight` 零命中 |
| 4 | 客户端 `initialize` 未声明三项能力 | [client.py](file:///e:/VibeCoding/packages/agent-core/agent_core/lsp/client.py#L137-L180) 的 `capabilities.textDocument` 只有同步 / 定义 / 实现 / 类型 / 引用 / 重命名 / 大纲 / 调用关系 / 代码操作 |
| 5 | 补全只有模型 FIM，无任何「读文档」入口 | [app.js](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L4358-L4368) 的编辑面三件事只有补全 / 改写 / 保存 |
| 6 | 只读视图没有同名标记 | [app.js](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L2721-L2739) 的 `buildCodeView` 只做语法着色与行号 |
| 7 | M19 与 M25 两次把这三项列为「明确不做」 | `docs/M19-PLAN.md` / `docs/M25-PLAN.md` §「明确不做」均含「内联提示 / 语义高亮 / 符号补全」 |

### 0.3 既有范式（**不新造轮子**）

- **只读不写**：三条查询都不落盘、不进事件流、不写审计（ADR-006 / ADR-048）。
- **能力协商**：`supports()` 对布尔与对象两种声明都成立（对象按存在即真）；未声明 → `_unsupported` 形状，**不发请求**。
- **位置统一**：入口 `line` 1 基 + `char` 0 基 UTF-16；内部转 LSP 时 `line-1`。
- **诚实降级**：不可用返回 `available:false + reason` + 空数组，前端给一行说明，不弹 500。
- **有界**：正文、签名、高亮条数都有固定上限并带 `truncated`。
- **不执行内容**：悬停里的 markdown 只走项目自带 `markdown.js` 渲染，不直插 HTML、不响应链接与命令。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约定档：三条端点、字段、上限、降级矩阵；ADR-055 骨架 | 低 | ✅ |
| **B** | LSP 层：`initialize` 声明三项能力；`hover` / `signature_help` / `document_highlights` + 三个归一化函数 | 中 | ✅ |
| **C** | 宿主与协议：三个门面 + 三条 GET 路由 + `protocol.py` 表 | 中 | ✅ |
| **D** | UI：悬停卡（停留 400ms / `Alt+h`）、签名卡（输入 `(`、`,` 自动）、只读视图同名高亮 | 中 | ✅ |
| **E** | 测试：假服务器三个分支 + manager 用例 + HTTP 用例 + 归一化单测 + 反向验证 | 中 | ✅ |
| **F** | 收口：三包全量回归 + ADR-055 + 两份 README + `docs/M26-PLAN.md` §5 实测 | 中 | ✅ |

### 1.1 已定档的边界

1. **零新增依赖**：纯 stdlib + 原生 DOM；悬停 markdown 复用项目自己的 `markdown.js`。
2. **零新增 config / 环境变量 / 门控**：悬停正文 8000 字符、单段 4000 字符、最多 16 段；签名最多返回 5 条（`total` 如实计数）、每条最多 32 个参数、`label` ≤ 500 字符、`documentation` ≤ 2000 字符；同名高亮条数复用 `lsp_references_max`（默认 500）。
3. **零新增审计事件**：三条 GET 全部只读、不写审计，`apps/server/**` 不动。
4. **三条新 GET 路由，无写路由**：`/api/lsp/hover`、`/api/lsp/signature`、`/api/lsp/highlight`。
5. **能力缺失不发请求**：`hoverProvider` / `signatureHelpProvider` / `documentHighlightProvider` 任一未声明，直接 `{available:false, reason:"语言服务器未声明 <能力>"}` 且假服务器日志无对应方法。
6. **文本只读渲染**：悬停内容只作为文本 / markdown 展示；不注入 HTML、不执行命令、不打开链接（链接按普通文本处理）。
7. **只读视图才有同名高亮**：编辑面是 `textarea`，没有装饰层；编辑模式不提供同名高亮，菜单与快捷键也不出现（如实说明，不假装支持）。
8. **远端不进本轮**：远端文件仍由界面在动作前拦截（与 M19 / M25 同口径）；宿主门面不加远端分支。
9. **不做自动后台请求**：签名提示只在编辑面输入 `(` 或 `,` 后触发；悬停只在本机文件、只读视图停留 400ms 或用户按 `Alt+h` 时触发；同名高亮只在只读视图点击后触发。没有轮询、没有预热。
10. **超限不装死**：正文超 8000 字符返回截断标记；同名高亮超 `lsp_references_max` 返回 `truncated:true`；文件超 `MAX_HIGHLIGHT_CHARS` 时同名高亮直接如实不可用（不重建超大视图）。

### 明确不做（本轮）

- ❌ **符号补全 / 语义高亮（`textDocument/completion` / `semanticTokens` / `inlayHint`）** —— 仍不在范围
- ❌ **代码折叠（`foldingRange`）** —— 编辑器是 `textarea`，无法折叠；不做半成品
- ❌ **编辑模式同名高亮** —— `textarea` 无装饰层；只读视图已覆盖阅读场景
- ❌ **悬停里的命令 / 链接 / 跳转按钮** —— 只渲染文本
- ❌ **签名提示的键位与手动触发面板** —— 只做输入时自动提示
- ❌ **远端语言服务器 / 远端悬停** —— 本机 only（ADR-014）
- ❌ **新增审计事件 / 新门控 / 新 config / 新依赖 / 新写路由**

---

## 2. 任务分解

> 通用约束（全程适用）：核心链路**零强制依赖**；`Config` 是 frozen dataclass，本轮不改字段；
> 新查询必须走 `manager._query` 的既有降级路径；**结果只走端点响应，不进事件与审计**；
> 不启动语言服务器时（`lsp_mode=off`）行为与改造前一致。

### A 契约（定档 + ADR 骨架）

| 子任务 | 内容 |
|---|---|
| A1 | 定档「三条只读查询」与字段形状（见 §3），不可用 / 空结果 / 超限三种形态统一 |
| A2 | 定档「能力协商」：三个顶层能力名与「未声明不发请求」 |
| A3 | 定档「零新增审计 / 门控 / config」与「只渲染文本、不执行内容」 |
| A4 | ADR-055 要点：只读、能力协商、正文有界、只读视图才做装饰；正式条目 F 阶段补全 |

**验收**：口径写入本文件；运行时代码未改；`grep -rn "lsp/hover\|lsp/signature\|lsp/highlight"` 在 C 阶段前零命中。

---

### B LSP 层（能力声明 + 三种查询 + 三个归一化）

| 子任务 | 内容 |
|---|---|
| B1 | `lsp/client.py` `initialize` 的 `capabilities.textDocument` 补 `hover`（`contentFormat: ["markdown","plaintext"]`）、`signatureHelp`（`signatureInformation: {documentationFormat: ["markdown","plaintext"], parameterInformation: {labelOffsetSupport: false}}`）、`documentHighlight`（`dynamicRegistration: false`） |
| B2 | `lsp/manager.py` 新增 `hover(config, abs_path, rel, line, char)`：`_query` → 未声明 `hoverProvider` 返回 `_unavailable("语言服务器未声明 hoverProvider")`；否则 `textDocument/hover`，`_hover_contents(result)` 归一化 |
| B3 | `lsp/manager.py` 新增 `signature_help(...)`：同上，能力 `signatureHelpProvider`，方法 `textDocument/signatureHelp`，`_signature_result(result)` 归一化 |
| B4 | `lsp/manager.py` 新增 `document_highlights(...)`：同上，能力 `documentHighlightProvider`，方法 `textDocument/documentHighlight`，`_highlight_ranges(result, limit)` 归一化 |
| B5 | 归一化函数（模块级，可单测）：<br>`_hover_contents(raw)` —— `Hover.contents` 兼容 `string` / `MarkupContent` / `MarkedString` / 数组；输出 `[{kind, text}]`，按上限截断并给出 `total` / `truncated`；`raw.range` 可选返回（0 基边界原样）<br>`_signature_result(raw)` —— `signatures[]` 的 `label`、`documentation`（string 或 MarkupContent）、`parameters[]`（`label` 为 string 或 `[start,end]` 时按签名 `label` 切片）；`activeSignature` / `activeParameter` 越界钳到 0；上限截断<br>`_highlight_ranges(raw, limit)` —— `kind` 1/2/3 → `read`/`write`/`text`，`range` 转 `{line,char,endLine,endChar}`（0 基，门面再加 1） |
| B6 | 空结果：三条查询都返回 `available:true` + 空数组 + `total:0`，**不报错** |

**验收**：假服务器两种 MODE 下 `available` / `reason` 正确；`nocaps` 时日志无 `hover` / `signatureHelp` / `documentHighlight`；归一化函数对字符串、MarkupContent、数组、`[start,end]` 参数标签、越界 `activeParameter`、超限六类输入都有断言。

---

### C 宿主与协议（三个门面 + 三条路由）

| 子任务 | 内容 |
|---|---|
| C1 | `host/session.py` 新增 `lsp_hover(path, line, char)` / `lsp_signature(...)` / `lsp_highlight(...)`：与 `lsp_definition` 同款 `check_read` + `is_file` 校验；`available:false` 时返回 `{available:false, path, reason, ...空数组, total:0, truncated:false}`；成功时 `line` +1（高亮范围两端都 +1） |
| C2 | `host/server.py`：在 definition / implementation / type-definition 分支之后注册三条 GET；缺 `path` → 400，`line` / `char` 非整数 → 400，`SandboxViolation` → 403，`ValueError` → 400 |
| C3 | `host/protocol.py`：三条端点各一行，写明字段与「未声明能力不发请求」 |
| C4 | 既有三条导航端点与 `/api/quick-open` 行为逐字段不变（纯追加） |

**验收**：`GET /api/lsp/hover?path=&line=&char=` 在 `lsp_mode=off` 时返回 `available:false`；缺参数 400；`line=0` 走 `line-1=-1` 时按现有 LSP 行为如实返回（不特判、不崩溃）；三条路由不出现在 `_WRITE_PATHS` 一类写白名单里。

---

### D UI（悬停卡 + 签名卡 + 只读同名高亮）

| 子任务 | 内容 |
|---|---|
| D1 | `index.html`：新增全局浮层 `#hover-card`（标题行 + 正文容器）与 `#sig-card`（签名 + 参数列表），初始 `hidden`；不放进任何页签 |
| D2 | `styles.css`：`.hover-card` / `.sig-card` 复用既有浮层视觉（`palette` / `ghost` 的阴影与圆角变量）；`.hit-range` 用半透明背景标记；窄屏下浮层贴边不超出视口 |
| D3 | `app.js` `hoverAt(entry, pos, anchor)`：`GET /api/lsp/hover` → `available:false` 静默（悬停不弹错）→ 无内容也静默 → 有内容时按段渲染（`markdown` 段复用 `render()`，`plaintext` / `code` 段用文本节点），`truncated` 时末尾加一行「内容已截断」 |
| D4 | `app.js` 只读视图：`mousemove` 停留 400ms 才请求（移动即取消），`mouseleave` 收起；同一位置缓存一次结果，避免抖动；编辑面按 `Alt+h` 用 `caretPosition` 请求，浮层贴 `caretMirror` 的位置 |
| D5 | `app.js` 签名提示：`buildEditView` 的 `input` 里检测最后输入的字符是 `(` 或 `,` → 250ms 防抖 → `GET /api/lsp/signature`；有签名时在光标上方显示 `#sig-card`，高亮当前参数；`Esc` / `blur` / 继续输入其它字符 / 换行即收起；无签名静默 |
| D6 | `app.js` 同名高亮：只读视图点击 → 200ms 防抖 → `GET /api/lsp/highlight` → `buildCodeView(data, entry, ranges)` 增加可选参数，按行切分文本节点包 `<mark class="hit-range">`；只重建代码视图（保留 `scrollTop`），不清诊断、不换页签；再次点击其它位置或切换文件即清除；`truncated` 时在底部状态条提示「仅显示前 N 处」 |
| D7 | `app.js` `KEYMAP` 新增 `{ chord: 'Alt+h', id: 'lsp.hover', label: '查看悬停文档', group: '语言', when: lspReady, run: ... }`；命令面板自动收录；`Esc` 关闭顺序插在既有 Esc 链中（悬停卡 → 签名卡 → 其它），且 `stopPropagation()`，不误拒审批 |

**验收**：无 LSP 时悬停、签名、高亮都**不出错也不出空壳**；`Alt+h` 在只读与编辑两种视图都能用；点击高亮后滚动位置不跳；`Esc` 先收浮层，审批弹层行为不变。

---

### E 测试（假服务器 + 归一化 + 路由 + 反向验证）

| 子任务 | 内容 |
|---|---|
| E1 | `tests/test_lsp.py` 假服务器：`initialize` 在 `MODE != "nocaps"` 时声明三项能力；新增 `textDocument/hover`（返回 `MarkupContent` + `range`）、`textDocument/signatureHelp`（两条签名、参数标签混用 string 与 `[start,end]`、`activeParameter=1`）、`textDocument/documentHighlight`（read / write / text 三种 kind + 一条越界行）三个分支 |
| E2 | `tests/test_lsp.py` 新增 `HoverTests` / `SignatureTests` / `HighlightTests`：形状、空结果、超限 `truncated`、`available:false` 的 `reason`、`nocaps` 不发请求（日志断言） |
| E3 | `tests/test_lsp.py` 新增 `NormalizationTests`：`_hover_contents` 六类输入（字符串 / MarkupContent / MarkedString / 数组 / 空 / 超限）、`_signature_result`（`[start,end]` 切片、越界 `activeParameter`、文档超限）、`_highlight_ranges`（kind 映射、上限） |
| E4 | `tests/test_lsp.py` `LspHttpTests` 补：三条端点缺 path 400、`line/char` 非整数 400、`lsp_mode=off` 时 `available:false`、成功形状（行 1 基） |
| E5 | 反向验证三条（先红后绿）：① 把 `client.supports` 的 gate 去掉 → `nocaps` 用例必须红；② 把 `_hover_contents` 的截断去掉 → 超限用例必须红；③ 把 `_highlight_ranges` 的 line+1 去掉 → 行号用例必须红 |
| E6 | `node --check agent_core/host/ui/app.js` |

**验收**：三包全量回归绿；反向验证逐条记录「改坏 → 哪个用例红 → 还原」。

---

### F 收口

| 子任务 | 内容 |
|---|---|
| F1 | 本文件复制为 `docs/M26-PLAN.md` 并回填 §5 实测 |
| F2 | `docs/ARCHITECTURE.md` 新增 **ADR-055**（位于 ADR-054 之后、`## 6. 分阶段演进路线` 之前） |
| F3 | 根 `README.md`：文档索引 ADR 范围 → 055、M0–M25 → M0–M26；新增 M26 文档链接；新增「## M26 编辑器阅读辅助」段 |
| F4 | `packages/agent-core/README.md`：LSP 端点表从八个 → 十一个，补「导航补充」一段口径 |

**验收**：文档与代码一致；`grep -rn "M26" README.md docs/` 命中预期条目。

---

## 3. 契约明细（**实现以本节为准**）

### 3.1 `GET /api/lsp/hover?path=&line=&char=`

成功：

```json
{
  "available": true,
  "path": "src/app.py",
  "language": "python",
  "server": "pyright-langserver",
  "contents": [{"kind": "markdown", "text": "```python\ndef foo(x: int) -> str\n```"}],
  "total": 1,
  "truncated": false
}
```

不可用 / 空：

```json
{"available": false, "path": "src/app.py", "reason": "语言服务器未声明 hoverProvider",
 "contents": [], "total": 0, "truncated": false}
```

- `kind` ∈ `markdown` / `plaintext` / `code`（LSP `MarkupContent.kind` 原样，`MarkedString` 的 `language` 映射为 `code`）。
- 上限：单段 4000 字符、合计 8000 字符、最多 16 段；`total` 是截断前的段数。

### 3.2 `GET /api/lsp/signature?path=&line=&char=`

```json
{
  "available": true,
  "path": "src/app.py",
  "language": "python",
  "server": "pyright-langserver",
  "signatures": [
    {"label": "concat(a: str, b: str) -> str", "documentation": "拼接两个字符串",
     "parameters": [{"label": "a: str", "documentation": ""},
                    {"label": "b: str", "documentation": ""}]}
  ],
  "activeSignature": 0,
  "activeParameter": 1,
  "total": 1,
  "truncated": false
}
```

- `parameters[].label` 为 LSP `[start,end]` 时，按该签名的 `label` 切片成字符串。
- `activeSignature` / `activeParameter` 越界或缺失一律钳到 `0`。
- 上限：返回 5 条签名（`total` 如实计数）、每条 32 个参数、`label` ≤ 500 字符、`documentation` ≤ 2000 字符。

### 3.3 `GET /api/lsp/highlight?path=&line=&char=`

```json
{
  "available": true,
  "path": "src/app.py",
  "language": "python",
  "server": "pyright-langserver",
  "ranges": [
    {"line": 12, "char": 4, "endLine": 12, "endChar": 7, "kind": "write"},
    {"line": 18, "char": 8, "endLine": 18, "endChar": 11, "kind": "read"}
  ],
  "total": 2,
  "truncated": false
}
```

- `line` / `endLine` **1 基**，`char` / `endChar` **0 基 UTF-16**（与 `_lsp_location_api` 一致）。
- `kind` ∈ `read` / `write` / `text`；未知数值按 `text`。
- 上限复用 `lsp_references_max`（默认 500，夹紧 1..5000）。

---

## 4. 降级矩阵

| 条件 | 行为 |
|---|---|
| `lsp_mode=off` | `available:false`，`reason:"LSP 已被配置关闭（lsp_mode=off）"`，不发请求 |
| 该后缀没有可用语言服务器 | `available:false`，`reason` 沿用 `_query` 的解析结果 |
| 服务器未声明对应能力 | `available:false`，`reason:"语言服务器未声明 <能力>"`，**不发请求** |
| 语言服务器崩溃 | 沿用 `_query`：重启一次 → 仍失败则标记 broken 并如实不可用 |
| 查询无结果 | `available:true` + 空数组 + `total:0`（不是错误） |
| 正文 / 条数超限 | 截断 + `truncated:true`（悬停末尾提示；高亮底部提示） |
| 文件超过 `MAX_HIGHLIGHT_CHARS` | 同名高亮 `available:false`，`reason:"文件过大，不做同名标记"`；悬停与签名不受影响 |
| 远端工作区文件 | 界面在动作前拦截（与 M19 / M25 一致）；宿主门面不加远端分支 |
| 悬停 / 签名无命中 | 界面静默，不弹 toast、不留空壳 |

---

## 5. 实测（交付时回填）

### 5.1 三包全量回归

| 包 | 命令 | 结果 |
|---|---|---|
| `packages/agent-core` | `python -m unittest discover -s tests -q` | **Ran 1944 tests, OK (skipped=3)**（基线 1930 → **+14**） |
| `apps/server` | `python -m unittest discover -s tests -q` | **Ran 459 tests, OK (skipped=25)**（本轮未改 `apps/server`，与基线一致） |
| `apps/desktop` | `node --test "tests/*.test.js"` | **16 pass / 0 fail**（与基线一致） |

### 5.2 新增用例（`packages/agent-core/tests/test_lsp.py`）

- 本文件实测：**104 tests OK**（原 90 → **+14**）。
- 分布：`ReadingAssistTests` 5 例（悬停形状与位置、签名 `[start,end]` 切片、标记 1 基行号与 kind、上限截断、`lsp_mode=off` 不启动）；`ReadingAssistNormalizationTests` 6 例（三种正文形态、单段截断、空 / 非法输入、索引钳位、条数与文档截断、kind 映射与上限）；`NoCapsNavigationTests` +1 例（三项能力缺失都不发请求，假服务器事件日志为证）；`LspHttpTests` +2 例（三条端点正常形状、缺 `path` / 非整数 400）。

### 5.3 反向验证（先红后绿，均已还原）

| # | 改坏点 | 期望变红的用例 | 实测 |
|---|---|---|---|
| 1 | `manager._hover` 的 `if not client.supports("hoverProvider"):` → `if False:` | `NoCapsNavigationTests.test_reading_assist_unsupported_reports_without_request` | 红（`AssertionError: True is not false`），还原后绿 |
| 2 | `_hover_contents` 的 `if len(text) > cap:` → `if False:` | `test_hover_truncates_part_text` | 红（`5000 != 4000`），还原后绿 |
| 3 | `session.lsp_highlight` 的 `line` / `endLine` 去掉 `+ 1` | `test_highlight_one_based_lines_and_kinds` | 红，还原后绿 |

### 5.4 其它检查

- `node --check agent_core/host/ui/app.js`：通过。
- 未做项（如实记录）：① 未对真实语言服务器（pyright / gopls / clangd）做手工冒烟，只在假 LSP 服务器上验证协议形状与能力协商；② 编辑模式（`textarea`）的同名高亮如实不支持，只读视图才做；③ 远端工作区的悬停 / 签名 / 高亮未做（本机 only）；④ 未新增任何依赖、config、环境变量、门控或审计事件。

---

## 6. 风险与取舍

1. **`textarea` 没有装饰层**：同名高亮只在只读视图做，编辑模式如实不支持 —— 比做一个假高亮更可信。
2. **悬停请求频率**：只读视图用 400ms 停留 + 同位置缓存；编辑面只按 `Alt+h`。不会每个 `mousemove` 都打后端。
3. **`hover` 正文可能很大**：单段 4000 / 合计 8000 字符封顶，避免把巨型文档塞进浮层。
4. **签名卡挡视线**：贴在光标上方，超视口自动翻到下方；`Esc` / 继续输入即收起。
5. **高亮重建视图**：只重建只读代码视图并保留 `scrollTop`，不触碰诊断与页签状态；文件超过 20 万字符直接不做（既有语法着色也是这条线）。
6. **能力差异**：不同语言服务器对 `signatureHelp` 的参数标签形态不一（string / offset 对）；归一化层两种都认，越界参数钳到 0。

---

交付状态：v1.1 已交付（A→F 全部完成，三包回归绿，三条反向验证先红后绿）。
