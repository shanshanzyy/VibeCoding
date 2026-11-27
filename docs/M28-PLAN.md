# M28 里程碑：LSP 符号补全 —— 候选列表 / 过滤 / 插入

| 项 | 内容 |
|---|---|
| 版本 | v1.1（2026-11-17，已交付；§5 已回填） |
| 前置 | M0–M27 已交付。开工基线：`packages/agent-core` **1944 passed / 3 skipped**；`apps/server` **459 passed / 25 skipped**；`apps/desktop` **16 passed** |
| 定位 | M26 补「停在原地读」，M27 补「就地改」；M28 补编辑器最后一块核心能力：**符号级补全**。FIM ghost 只续写模型生成的下文，不能列出当前作用域可用的符号；本轮把语言服务器的 `textDocument/completion` 接进编辑面 |
| 上游文档 | `docs/M26-PLAN.md`（能力协商 / 位置口径 / 诚实降级）、`docs/M25-PLAN.md`（LSP 查询骨架）、`docs/M27-PLAN.md`（`applyEdit` / 键位优先级）、`docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-014 只连本机 / ADR-048 代码智能只读 / ADR-054 能力缺失如实降级 / ADR-055 阅读辅助只读） |
| 编号说明 | ADR 已到 **ADR-056** → 本里程碑新增 **ADR-057（符号补全只读、能力协商、插入受控）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① **一条只读 GET**：`/api/lsp/completion`；② **零新增依赖 / config / 环境变量 / 门控 / 审计事件**；③ 未声明 `completionProvider` **不发请求**；④ **只插入文本**：`additionalTextEdits` 一律不执行；⑤ snippet 一律**摘要化为纯文本**后插入；⑥ 候选最多 200 条，超出 `truncated:true` |

---

## Context（为什么做）

编辑面现在有两种提示：FIM ghost（模型续写下一段）和参数提示（M26）。但用户敲 `con` 时最想要的是**当前作用域里有哪些符号叫 con** —— 函数、变量、类、模块成员。这需要语言服务器，而不是续写模型。

本轮只解决「列出 + 过滤 + 插入」这一条最短闭环：不碰语义高亮、不碰代码折叠、不碰自动导入，也不让补全产生任何写盘副作用。

---

## 0. 调研结论：已有能力与真实缺口

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 查询骨架 | `lsp/manager.py` `_query` / `_query_inner`（起停、同步、崩溃重启一次、broken 标记） | 补全查询走同一条路径，不新造生命周期 |
| 能力协商 | `lsp/client.py` `capabilities` + `supports(name)`（M25） | 先查 `completionProvider`，未声明直接返回不可用、**不发请求** |
| 位置归一化 | `host/session.py` `_lsp_read` / `_lsp_read_base`（行 1 基、列 0 基 UTF-16） | 新增门面沿用同一校验与两种响应形态 |
| 只读纪律 | `docs/M19-PLAN.md` / ADR-048 | 补全不落盘、不进事件流、不写审计 |
| 光标像素定位 | `host/ui/app.js` `caretMirror`（D5） | 候选列表贴在光标下方；量不出来退化成固定角落浮条 |
| 统一落文本 | `host/ui/app.js` `applyEdit`（M27） | 接受候选时走同一入口，尽量保留原生撤销栈 |
| 键位归一 | `host/ui/app.js` `chordOf` / `matchCommand` / `KEYMAP` | 新增 `Ctrl+Space`；只加一处空格归一 |
| 编辑面键盘分发 | `onEditKeydown(event, entry)`（M27） | 弹层可见时优先处理 `↑ ↓ Enter Tab Esc`，否则落回既有分支 |
| FIM 补全 | `scheduleCompletion` / `requestCompletion` / `cancelGhost` | 弹层出现时收起 ghost；弹层关闭后 FIM 行为不变 |
| 假 LSP 服务器 | `tests/test_lsp.py`（`MODE=nocaps` 已存在） | 扩 `textDocument/completion` 分支；`nocaps` 复用为「未声明能力不发请求」断言 |
| 上限解析 | `lsp/manager.py` `_limit` | 本轮候选条数用模块常量，**不新增配置** |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | 没有任何 `textDocument/completion` 实现 | [manager.py](file:///e:/VibeCoding/packages/agent-core/agent_core/lsp/manager.py#L333-L370) 的阅读辅助段只有 hover / signature / highlights；`grep completion` 在 `agent_core/lsp/` 零命中 |
| 2 | 客户端 `initialize` 未声明补全能力 | [client.py](file:///e:/VibeCoding/packages/agent-core/agent_core/lsp/client.py#L137-L183) 的 `capabilities.textDocument` 无 `completion` / `completionItem` |
| 3 | 协议表没有补全端点 | [protocol.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/protocol.py#L119-L129) 的 LSP 端点表无 `/api/lsp/completion` |
| 4 | 宿主没有补全门面 | [session.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/session.py#L5804-L5853) 只有 `_lsp_read` 支撑的三个阅读辅助门面 |
| 5 | 编辑面只有 FIM ghost，没有候选列表 | [app.js](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L4671-L4681) 的编辑面三件事是补全 / 改写 / 保存；`requestCompletion` 命中 `/api/complete`（模型续写），不是符号列表 |
| 6 | 没有手动触发补全的键位 | [KEYMAP](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L12030-L12072) 无 `Ctrl+Space`；`chordOf` 也未归一空格键 |
| 7 | M19 / M26 两次把符号补全列为「明确不做」 | `docs/M19-PLAN.md` / `docs/M26-PLAN.md` 的「明确不做」均含「符号补全 / `textDocument/completion`」 |

### 0.3 既有范式（**不新造轮子**）

- **只读**：补全查询不落盘、不写审计、不进事件流（ADR-006 / ADR-048）。
- **能力协商**：`supports()` 对布尔与对象两种声明都成立；未声明 → `available:false + reason`，**不发请求**。
- **位置统一**：入口 `line` 1 基 + `char` 0 基 UTF-16；内部转 LSP 时 `line-1`。
- **有界**：候选 200 条、`label` 300 字符、`detail` 200 字符、`documentation` 2000 字符，超出如实 `truncated`。
- **诚实降级**：无 LSP / 服务器不声明能力 / 空结果 → 弹层不出现，**不弹 toast、不出空壳**，FIM 行为完全不变。
- **用户动作才写盘**：接受候选只改 textarea；保存仍由用户 `Ctrl+S` 走乐观锁。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约定档：端点、字段、上限、触发条件、键位优先级、降级矩阵 | 低 | 待执行 |
| **B** | LSP 层：`initialize` 声明补全能力；`completion()` + 归一化（snippet / textEdit / itemDefaults / 去重 / 截断） | 中 | 待执行 |
| **C** | 宿主与协议：`lsp_completion` 门面 + 一条 GET 路由 + `protocol.py` 表 | 中 | 待执行 |
| **D** | UI：候选弹层 + 输入触发 + 键位（↑↓ / Enter / Tab / Esc / Ctrl+Space）+ 接受插入 | 高 | 待执行 |
| **E** | 测试：假服务器分支 + manager / 归一化 / HTTP 用例 + 前端纯函数断言 + 反向验证 | 中 | 待执行 |
| **F** | 收口：三包回归 + ADR-057 + 根 README + agent-core README + `docs/M28-PLAN.md` §5 | 低 | 待执行 |

### 1.1 端点与字段（定档）

`GET /api/lsp/completion?path=&line=&char=&trigger=`

| 字段 | 类型 | 说明 |
|---|---|---|
| `available` | bool | `false` 时下面只有 `path` 与 `reason`，其余为空 |
| `path` / `language` / `server` | string | 与 M25 / M26 同口径 |
| `isIncomplete` | bool | 服务器要求「输入变化后重新请求」时为 `true`；前端仍按本地过滤处理 |
| `total` / `truncated` | int / bool | 去重后的总条数与是否被 200 条上限截断 |
| `items[]` | array | `{label, kind, detail, documentation, insertText, sortText, filterText, deprecated, snippet, range?}` |
| `items[].kind` | int | LSP `CompletionItemKind` 1–25 原样透传，前端映射为单字母徽标 |
| `items[].insertText` | string | 已选定的待插入文本；**snippet 已摘要化为纯文本** |
| `items[].snippet` | bool | 该条原本是 snippet（仅用于界面标注 / 测试，不展开占位符） |
| `items[].range` | object? | `{line, char, endLine, endChar}`（line 1 基）；来自 `textEdit.range` 或 `itemDefaults.editRange`，缺省时前端按词前缀替换 |
| `trigger` | string? | 用户刚敲下的单个触发字符（如 `.` `:`）；缺省按 `Invoked` 请求 |

### 1.2 触发条件（定档）

| 场景 | 行为 |
|---|---|
| 输入 `[A-Za-z0-9_$]` | 180ms 防抖后请求（补全词内继续输入） |
| 输入 `.` `:` `>` | 立即请求（成员补全常见触发符） |
| 输入其它字符 / 退格 / 删除 / 粘贴 | 收起弹层、作废在途请求，不请求 |
| 输入法组合中（`isComposing`） | 一律不请求、不弹层 |
| 有选区 | 不请求 |
| `Ctrl+Space` | 立即请求（手动触发，不受最后输入字符限制） |
| 只读视图 / 远端文件 / 非文件页签 | 不请求、不弹层 |

### 1.3 键位优先级（定档）

| 键位 | 弹层可见时 | 弹层不可见时 |
|---|---|---|
| `ArrowDown` / `ArrowUp` | 移动高亮项（不移动光标） | 浏览器默认 |
| `Enter` | 接受当前项 | M27 自动缩进（不变） |
| `Tab` | 接受当前项 | 有选区缩进 / 无选区 FIM（不变） |
| `Esc` | 关闭弹层（`preventDefault` + `stopPropagation`） | 按既有 Esc 链（悬停 → 签名 → 重命名 → …） |
| `Ctrl+Space` | 重新请求并重置高亮 | 首次请求 |

### 1.4 明确不做（本轮）

- **`completionItem/resolve` 二次请求** —— 只用首轮返回的 `documentation` / `detail`，不追加往返
- **`additionalTextEdits`（自动导入等附加编辑）** —— 一律不执行；只插入 `insertText`
- **snippet 占位符编辑（tab stop）** —— snippet 摘要化为纯文本，不做占位符跳转
- **语义高亮（`semanticTokens`）/ 内联提示（`inlayHint`）/ 代码折叠 / CodeLens** —— 仍不在范围
- **客户端重排 / 模糊评分** —— 保留服务器顺序，只按 `filterText` 做前缀过滤
- **远端语言服务器 / 远端文件补全** —— 本机 only（ADR-014）
- **新增 config / 环境变量 / 门控 / 审计事件 / 写路由 / 依赖**
- **前端单元测试框架** —— 无 `package.json`，继续用 `node --check` + 抽取纯函数断言 + 浏览器冒烟

---

## 2. 任务分解

> 通用约束：`Config` 是 frozen dataclass，本轮不改字段；新查询必须走 `manager._query`；
> 结果只走端点响应，不进事件与审计；`lsp_mode=off` 时行为与改造前一致；
> 远端分支不加进宿主门面（界面动作前拦截，与 M19 / M25 / M26 同口径）。

### A 契约（定档）

| 子任务 | 内容 |
|---|---|
| A1 | 定档 §1.1 端点与字段；不可用 / 空结果 / 超限三种形态统一 |
| A2 | 定档 §1.2 触发条件与 180ms 防抖；`isComposing`、选区、远端、只读一律不出 |
| A3 | 定档 §1.3 键位优先级，明确 `Tab` / `Enter` / `Esc` 在弹层可见时先被补全消费 |
| A4 | 定档「只插入文本」：`additionalTextEdits` 不执行、snippet 摘要化、不落盘、不写审计 |

**验收**：口径写入本文件；运行时代码未改；`grep -rn "lsp/completion"` 在 C 阶段前零命中。

---

### B LSP 层（能力声明 + 查询 + 归一化）

| 子任务 | 内容 |
|---|---|
| B1 | `lsp/client.py` `initialize` 的 `capabilities.textDocument` 补 `completion`：`completionItem` 声明 `snippetSupport: false`（减少 snippet 返回）、`documentationFormat: ["markdown","plaintext"]`、`insertReplaceSupport: true`、`deprecatedSupport: true`、`resolveSupport.properties: ["documentation","detail"]`；`completionItemKind.valueSet` 1–25；`contextSupport: true` |
| B2 | `lsp/manager.py` 新增 `completion(config, abs_path, rel, line, char, trigger="")`：`_query` → `_completion`；未声明 `completionProvider` 返回 `_unavailable("语言服务器未声明 completionProvider")` |
| B3 | `_completion(client, uri, position, trigger)`：构造 `context`（有 `trigger` → `{triggerKind: 2, triggerCharacter: trigger}`，否则 `{triggerKind: 1}`），请求 `textDocument/completion`，超时沿用 `_request_timeout`，结果交给 `_completion_result` |
| B4 | 模块级纯函数 `_completion_result(raw, limit=200)`：兼容数组与 `CompletionList`（取 `isIncomplete`）；展开 `itemDefaults`（`insertTextFormat` / `editRange`）；逐项归一化；按 `(label, kind, insertText)` 去重；返回 `{items, total, truncated, isIncomplete}` |
| B5 | 模块级纯函数 `_completion_item(raw, defaults)`：`insertText` 取 `textEdit.newText` → `insertText` → `label`；`range` 取 `textEdit.range` → `itemDefaults.editRange`；`insertTextFormat == 2` 时 `_snippet_to_plain()` 并把 `snippet` 置 `true`；`documentation` 兼容 string / MarkupContent；`kind` 钳到 1–25（非法置 0）；`label` / `detail` / `documentation` 按上限截断 |
| B6 | 模块级纯函数 `_snippet_to_plain(text)`：`${n:label}` → `label`；`${n}` / `$n` / `$0` → 空串；反斜杠转义（`\$` `\}` `\\`）还原为字面字符；不做 tab stop |
| B7 | 空结果：`available:true` + `items:[]` + `total:0`，不报错；`limit` 截断时 `total` 仍是去重后总数 |

**验收**：假服务器两种 MODE 下 `available` / `reason` 正确；`nocaps` 时日志无 `completion`；归一化函数对数组 / CompletionList / snippet / textEdit / itemDefaults / 重复项 / 超限 / 非法 kind 八类输入都有断言。

---

### C 宿主与协议（门面 + 路由）

| 子任务 | 内容 |
|---|---|
| C1 | `host/session.py` 新增 `lsp_completion(path, line, char, trigger="")`：复用 `_lsp_read` 的 `check_read` + `is_file` 校验；`_lsp_read_base(rel, result, "符号补全", items=[], isIncomplete=False)`；成功时填 `items`（逐项只保留白名单字段） |
| C2 | `host/server.py`：在 `/api/lsp/highlight` 分支之后注册 `GET /api/lsp/completion`；缺 `path` → 400，`line` / `char` 非整数 → 400，`SandboxViolation` → 403，`ValueError` → 400；`trigger` 只接受 1 个字符，超长 / 空白按空串处理 |
| C3 | `host/protocol.py`：LSP 端点表补一行，写明字段、上限与「未声明能力不发请求」 |
| C4 | 既有十一条 LSP 端点行为逐字段不变（纯追加） |

**验收**：`lsp_mode=off` 时回 `available:false` 且**不 spawn**；缺参数 400；`trigger=.` 能到达假服务器日志；该路由不出现在任何写白名单里。

---

### D UI（候选弹层 + 触发 + 键位）

| 子任务 | 内容 |
|---|---|
| D1 | `index.html`：新增全局浮层 `#completion-pop`（列表容器 + 截断脚注），初始 `hidden`；不放进任何页签 |
| D2 | `styles.css`：`.completion-pop` 复用 `palette` / `ghost` 的圆角与阴影变量；`.completion-item` 单行（徽标 + 标签 + 右侧 detail 省略号）；`.is-active` 高亮；`max-height: 240px` 可滚动；窄屏贴边不溢出 |
| D3 | `app.js` 纯函数：`completionAnchorOffset(text, offset)`（按 `[A-Za-z0-9_$]` 回退到词首）、`completionAcceptPlan(item, text, caret, entry)` → `{start, end, insertText}`、`completionFilter(items, prefix)`、`nextIndex(index, delta, length)` |
| D4 | `app.js` 请求链路：`scheduleSymbolCompletion(entry, trigger)`（180ms 防抖）→ `requestSymbolCompletion` → `GET /api/lsp/completion`；用独立的 `entry.lspSeq` 作废在途结果；`available:false` / 空数组 / 请求失败一律**静默收层** |
| D5 | `app.js` 渲染与定位：`renderCompletionPop(entry, data)`，最多 200 条；`caretMirror` 量出光标位置贴在其下方，量不出来退化成固定角落浮条；`truncated` 时底部显示「仅显示前 200 项」 |
| D6 | `app.js` 接受：`acceptSymbolCompletion(entry)` 调 `completionAcceptPlan` → `applyEdit(area, start, end, insertText)`；接受后收起弹层、`cancelGhost`、不触发保存；`input` 事件自然更新 dirty / gutter / 保存态 |
| D7 | `app.js` 键位：`onEditKeydown` 顶部加「弹层可见」分支（↑↓ / Enter / Tab / Esc），未命中时落回 M27 既有分支；`KEYMAP` 新增 `{chord:'Ctrl+Space', id:'lsp.completion', label:'触发符号补全', group:'语言', when: lineEditReady, run: ...}`；`chordOf` 把 `' '` 归一为 `'Space'` |
| D8 | `app.js` 生命周期：`blur` / 滚动 / `Ctrl+S` / `runLineEdit` / 切换页签 / 切工作区 / 退出编辑，全部收层并作废在途请求；弹层可见时 `cancelGhost` 并跳过 `scheduleCompletion`，关闭后 FIM 恢复 |
| D9 | 接受候选时若 `insertText` 为空则不改文本、只收层（防御服务器返回空项） |

**验收**：无 LSP 时输入不弹层、FIM 完全不变；有 LSP 时 `↑↓` 不改光标、`Enter` / `Tab` 接受、`Esc` 只收弹层不误拒审批；`Ctrl+Space` 在只读视图无副作用。

---

### E 测试

| 子任务 | 内容 |
|---|---|
| E1 | `tests/test_lsp.py` 假服务器：`MODE != "nocaps"` 时声明 `completionProvider: {triggerCharacters: [".", ":"]}`；新增 `textDocument/completion` 分支，返回 `CompletionList`（`isIncomplete:false`、`itemDefaults.insertTextFormat:1`），含 plain 项、`textEdit` 项、snippet 项（`${1:name}`）、`MarkupContent` 文档、`deprecated` 项，另加一条非法项（缺 label）验证跳过 |
| E2 | `tests/test_lsp.py` 新增 `CompletionTests`：形状、`trigger` 进入 context、空结果、`available:false` 的 `reason`、`nocaps` 不发请求（日志断言）、`itemDefaults` 生效 |
| E3 | `tests/test_lsp.py` 新增 `CompletionNormalizationTests`：数组与 CompletionList 两种形态、`textEdit` 优先于 `insertText`、snippet 五种占位符、`itemDefaults.editRange`、去重、205 条截断、`label` / `detail` / `documentation` 超限、非法 `kind` |
| E4 | `tests/test_lsp.py` `LspHttpTests` 补：缺 `path` 400、`line/char` 非整数 400、`lsp_mode=off` 时 `available:false`、成功形状（行 1 基）、`trigger` 超长被忽略 |
| E5 | 反向验证三条（先红后绿）：① 去掉 `completionProvider` gate → `nocaps` 用例必须红；② 去掉 `_snippet_to_plain` → snippet 用例必须红；③ 去掉 200 条截断 → 超限用例必须红 |
| E6 | 前端：从 `app.js` 抽取新增纯函数块 + `chordOf`，临时脚本断言（不进仓库）：`completionAnchorOffset` / `completionAcceptPlan` / `completionFilter` / `nextIndex` 与 `Ctrl+Space` 归一，共 ≥ 15 条；`node --check agent_core/host/ui/app.js` |

**验收**：三包全量回归绿；反向验证逐条记录「改坏 → 哪个用例红 → 还原」。

---

### F 收口

| 子任务 | 内容 |
|---|---|
| F1 | 本文件复制为 `docs/M28-PLAN.md` 并回填 §5 实测（含浏览器冒烟与本机是否有可用语言服务器） |
| F2 | `docs/ARCHITECTURE.md` 新增 **ADR-057**（位于 ADR-056 之后、`## 6. 分阶段演进路线` 之前）：符号补全只读、能力协商、插入受控（纯文本 / snippet 摘要化 / 不执行 `additionalTextEdits`） |
| F3 | 根 `README.md`：文档索引 ADR-001~056 → 057、M0–M27 → M0–M28；新增 M28 文档链接与「## M28 编辑器符号补全」段；当前进度表补 M28 行 |
| F4 | `packages/agent-core/README.md`：LSP 端点表十一个 → 十二个；编辑面「快捷键」补 `Ctrl+Space`，并写明**本轮唯一的写盘动作仍是用户 `Ctrl+S`** |

**验收**：文档与实现一致；`grep -rn "M28" README.md docs/` 命中预期条目；端点数与 `protocol.py` 一致。

---

## 3. 契约明细（**实现以本节为准**）

### 3.1 `GET /api/lsp/completion?path=&line=&char=&trigger=`

成功：

```json
{
  "available": true,
  "path": "src/app.py",
  "language": "python",
  "server": "pyright-langserver",
  "isIncomplete": false,
  "total": 2,
  "truncated": false,
  "items": [
    {
      "label": "concat",
      "kind": 3,
      "detail": "def concat(a: str, b: str) -> str",
      "documentation": "",
      "insertText": "concat",
      "sortText": "0001",
      "filterText": "concat",
      "deprecated": false,
      "snippet": false,
      "range": {"line": 3, "char": 4, "endLine": 3, "endChar": 7}
    },
    {
      "label": "concat_all",
      "kind": 3,
      "detail": "",
      "documentation": "拼接列表",
      "insertText": "concat_all",
      "sortText": "0002",
      "filterText": "concat_all",
      "deprecated": false,
      "snippet": true
    }
  ]
}
```

不可用 / 空：

```json
{"available": false, "path": "src/app.py", "reason": "语言服务器未声明 completionProvider", "items": [], "isIncomplete": false, "total": 0, "truncated": false}
```

```json
{"available": true, "path": "src/app.py", "language": "python", "server": "pyright-langserver", "isIncomplete": false, "items": [], "total": 0, "truncated": false}
```

### 3.2 归一化规则

- `textEdit.newText` 优先；`insertReplaceEdit` 同样取 `newText`，`range` 取 `insert` 区间。
- `insertTextFormat: 2` → `_snippet_to_plain`；转换后 `insertTextFormat` 恒为 1，另给 `snippet: true`。
- `documentation` 为 `MarkupContent` 时取 `.value`；为对象数组时按段拼接、段间一个换行。
- `kind` 非整数或不在 1–25 → `0`（前端显示未知徽标），不丢弃整项。
- 缺 `label` 或 `label` 去空白后为空 → 跳过该项。
- 去重键 `(label, kind, insertText)`，保留首次出现顺序。
- `limit` 默认 200；`total` 为去重后总数；`truncated = total > limit`。

### 3.3 插入规则（前端）

1. `item.range` 存在 → 用 `offsetOf(text, line, char)` / `offsetOf(text, line, endLine/endChar)` 转成绝对偏移；转换失败则回退规则 2。
2. 否则从光标向前匹配 `[A-Za-z0-9_$]*` 得到词首偏移。
3. `applyEdit(area, start, caret, item.insertText)`；光标落于插入文本末尾。
4. `insertText` 为空 → 只收层，不改文本。

### 3.4 弹层状态

- `entry.lsp = {seq, items, index, timer, anchor, range}`；切页签 / 退出编辑时整块清空。
- 弹层可见 = `#completion-pop.hidden === false`；所有键位分支只认这个条件。
- 同一时刻只显示一个提示：弹层可见 → ghost 必隐藏；ghost 可见 → 弹层不出现（请求回来时若 ghost 新出现则丢弃结果）。

---

## 4. 降级与边界矩阵

| 条件 | 行为 |
|---|---|
| `lsp_mode=off` | `available:false`；弹层不出现；FIM / 参数提示 / 悬停行为不变 |
| 未安装语言服务器 | 同上（探测失败即不可用），不弹 toast |
| 服务器未声明 `completionProvider` | 直接 `available:false + reason`，假服务器日志无 `completion` |
| 空结果 | `available:true` + 空数组；弹层不出现 |
| 超过 200 条 | 返回前 200 条 + `truncated:true`，弹层底部提示 |
| snippet 项 | 摘要化为纯文本插入；界面标 `snip` 徽标，不展开占位符 |
| `additionalTextEdits` | 忽略；只插入 `insertText` |
| 只读视图 / 非文件页签 | 不请求、不弹层；`Ctrl+Space` 无副作用 |
| 远端文件 | 不请求、不弹层（界面动作前拦截，宿主不加远端分支） |
| 输入法组合中 | 不请求；组合结束后下一次输入再判断 |
| 请求失败 / 超时 | 静默收层；不弹错、不清已有文本 |
| 超大文件 | 请求只带 `(line, char)`，不上送全文；无新增上限 |
| `execCommand` 不可用 | 接受候选退化为拼接 + 手动 `input`；功能可用、撤销不承诺（与 M27 同口径） |
| 服务端返回非法项 | 跳过该项；全部非法 → 按空结果处理 |

---

## 5. 实测（交付时回填）

### 5.1 回归与静态检查

| 项 | 命令 | 结果 |
|---|---|---|
| `packages/agent-core` 全量 | `python -m unittest discover -s tests -q` | **1960 tests OK（skipped=1）** |
| `apps/server` 全量 | `python -m unittest discover -s tests -q` | **459 tests OK（skipped=25）**（本轮零改动） |
| `apps/desktop` 全量 | `node --test tests/update-retain.test.js tests/update-pending.test.js tests/update-path.test.js` | **16 passed**（`package.json` 无 `test` 脚本，沿用显式文件） |
| 语法 | `node --check agent_core/host/ui/app.js` | 通过 |
| 前端纯函数断言 | 抽取新增纯函数块 + `chordOf` 的临时脚本 | **OK 20 assertions** |
| 反向验证 | 三条（gate / snippet / 截断） | 三条均先红后恢复绿：①去掉能力闸门 → `nocaps` 用例红；②去掉 snippet 摘要化 → snippet 用例红；③去掉 200 截断 → 截断用例红 |

### 5.2 浏览器冒烟

| 项 | 结果 |
|---|---|
| 输入标识符前缀 → 弹层出现 | **未用自动化复验**：浏览器工具注入文本不产生 `event.data`，字符分流由 20 条纯函数断言 + `Ctrl+Space` 端到端链路覆盖（见 §5.3） |
| `↓` / `↑` 移动高亮 | **通过**：`↓` 由索引 0（`confirm`）移到 1（`console`）；`↑` 从 0 环绕到 199（`DOMRectReadOnly`） |
| `Enter` 接受 | **通过**：正文 `...\ncon` → `...\nconsole`，光标落在插入末尾，弹层收起，标签转为 dirty |
| `Tab` 接受（弹层可见） | **通过**：接受后正文保持 `console`、弹层收起、光标不前移 |
| `Tab`（弹层关闭）仍是 FIM | **通过**：正文与光标不变、弹层保持隐藏（Tab 被既有语义消费，未被补全层截获） |
| `Esc` 只收弹层 | **通过**：弹层收起，仍在编辑模式，正文不变 |
| `Ctrl+Space` 手动触发 | **通过**：弹层展开，列表 200 项并显示截断脚注 |
| 只读视图无弹层、无副作用 | **通过**：只读态无 textarea，按 `Ctrl+Space` 弹层保持隐藏 |
| 200 条以上截断提示 | **通过**：`#completion-foot` 显示「仅显示前 200 项」 |
| `additionalTextEdits` 未被执行 | **通过**：`/api/lsp/completion` 条目字段白名单为 `label/detail/documentation/insertText/kind/snippet/sortText/filterText/deprecated`，不含 `additionalTextEdits`；接受动作只做一次 `applyEdit` 插入 |

### 5.3 未做项

1. **修复了一处既有路径缺陷（M28 前置阻塞）**：`openFile` 调 `openEditor` 时漏传 `path`，导致 `entry.path` 变成编辑器 id（`file:demo.ts`）。编辑器里所有 LSP 请求（诊断 / 悬停 / 签名 / 定义 / 补全）都因此带 `file:` 前缀，被宿主的路径校验拒绝。已在 `openFile` 显式传入相对路径，一处修复同时恢复上述全部入口；本修复不改变任何端点契约。
2. **自动打字触发未在浏览器里复现**：自动化工具注入文本时 `input` 事件的 `data` 为空，而字符分流依赖 `event.data`（真实键盘输入必然携带）。本轮以「20 条纯函数断言 + `Ctrl+Space` 端到端」覆盖该链路；如后续要补自动化，需用逐键 `press_key` 而非 `fill`/`insertText`。
3. **触发字符未逐个复验**：`.`/`:`/`>` 三个触发字符已实现并有 manager 层单测，但本轮浏览器只复验了「手动触发 + 候选导航/接受」这一条主链。
4. **`isIncomplete` 不自动重请求**：按 §6 取舍保持，只在下次输入时重新查询。

---

## 6. 风险与取舍

1. **`Tab` / `Enter` / `Esc` 三个键都有既有语义**：全部靠「弹层可见优先」短路；弹层不可见时逐字节保持 M27 与 FIM 行为。这是本轮唯一的高风险点，E 阶段必须有反向断言。
2. **`Ctrl+Space` 需要改 `chordOf`**：只加 `' ' → 'Space'` 一处归一，且全仓无既有 `Ctrl+Space` 绑定，影响面可枚举。
3. **snippet 摘要化不是完整实现**：用户拿到的是去掉占位符的纯文本；对 `for` 循环类 snippet 可用性下降，但不会插入 `${1:x}` 这种脏文本。取舍是「可预期」优先。
4. **`additionalTextEdits` 不执行**：自动导入类候选只会插入符号名，可能缺 import；这是刻意不做隐式改文件，界面不承诺自动导入。
5. **服务器文档质量参差**：`documentation` 只做有界截断，不做 markdown 富渲染；首版简化为纯文本展示，避免引入新的渲染面。
6. **`isIncomplete` 不驱动自动重请求**：只在下次输入时重新请求，避免「一边打字一边打满 LSP」；代价是部分服务器的大列表在本地过滤后可能缺项，界面用 `truncated` / `isIncomplete` 如实提示。
7. **无前端测试框架**：仍以抽取纯函数断言 + `node --check` + 浏览器冒烟为准，不偷加依赖。

---

交付状态：v1.0 待批准。
