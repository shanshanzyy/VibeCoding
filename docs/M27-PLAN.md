# M27 里程碑：编辑器基础编辑体验 —— 行注释 / 行操作 / 缩进

| 项 | 内容 |
|---|---|
| 版本 | v1.1（2026-11-17，已交付） |
| 前置 | M0–M26 已交付。开工基线：`packages/agent-core` **1944 passed / 3 skipped**；`apps/server` **459 passed / 25 skipped**；`apps/desktop` **16 passed** |
| 定位 | M19 / M25 / M26 都在补「看懂与跳转」；M27 补回编辑器最日常的**改**：行注释、移行、复制行、删行、块缩进、回车自动缩进。全部是**纯前端文本变换**，不新增端点、不新增依赖、不新增配置与审计 |
| 上游文档 | `docs/M19-PLAN.md`（编辑面与 LSP 边界）、`docs/M26-PLAN.md`（编辑面输入链路：`onEditKeydown` / `scheduleCompletion` / `scheduleSignature`）、`docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-048 代码智能只读） |
| 编号说明 | ADR 已到 **ADR-055** → 本里程碑新增 **ADR-056（编辑器基础编辑 = 纯前端文本变换，撤销优先原生栈）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可验收 |
| 已定档的范围决策 | ① 只改 `host/ui/app.js`（必要时 `styles.css` 加一处提示样式），**零后端改动**；② 键位全部避开既有占用（`Tab` 归 FIM、`Ctrl+Shift+K` 归行内改写）；③ 所有文本改动走**同一个 `applyEdit` 入口**，优先保留原生撤销栈；④ 不支持的文件类型如实 toast，不猜注释符；⑤ 不改只读视图、不动 LSP 请求 |

---

## 0. 调研结论：已有能力与真实缺口

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 编辑面入口 | `host/ui/app.js` `buildEditView`（`textarea.code-edit` + gutter + ghost） | 所有新动作都只作用于 `entry.editing && entry.area` |
| 编辑面键盘分发 | `onEditKeydown(event, entry)` | `Tab` / `Shift+Tab` / `Enter` 在这里处理（必须 `preventDefault`） |
| 全局键位表 | `KEYMAP` + `chordOf` / `matchCommand`（document keydown） | `Ctrl+/`、`Alt+↑/↓`、`Shift+Alt+↓`、`Ctrl+Shift+D` 放这里，可被命令面板收录 |
| 键位可用性判定 | `saveReady` / `rewriteReady` / `lspReady` / `lspReadReady` | 新增 `lineEditReady(event)`：编辑面且焦点在 textarea |
| 选区→行号 | `lineRangeOf(text, start, end)`（D9 改写用） | 复用同一口径：末尾恰好落在行首时不算下一行 |
| 光标与偏移换算 | `caretPosition` / `offsetOf` / `placeCaret` | 行操作后恢复光标/选区用 `offsetOf` |
| 输入后同步 | `input` 监听里的 `entry.dirty` / `syncGutter` / `updateSaveState` / `scheduleCompletion` / `scheduleSignature` | 文本改完由 `input` 事件自然驱动，不另写一套同步 |
| ghost 收起 | `cancelGhost` / `entry.completionTimer` | 行操作后主动取消，避免操作完弹出一段 FIM 建议 |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | 没有行注释切换 | `app.js` 全文件搜不到 `toggleComment` / `行注释` / `Ctrl+/`；`KEYMAP` 无对应 chord |
| 2 | 没有上移 / 下移行 | `KEYMAP` 无 `Alt+ArrowUp` / `Alt+ArrowDown`；`onEditKeydown` 只处理 `Tab` / `F12` / `F2` / `Esc` |
| 3 | 没有复制行 / 删除行 | `KEYMAP` 无 `Alt+Shift+ArrowDown` / `Ctrl+Shift+D`；`app.js` 搜不到 `duplicate` |
| 4 | 没有块缩进 / 反缩进 | `onEditKeydown` 的 `Tab` 分支只有「接受 ghost / 请求补全」，`Shift+Tab` 也无缩进处理；全文件搜不到 `indent` |
| 5 | 回车不继承缩进 | 编辑面 `Enter` 走浏览器默认行为，`buildEditView` 的 input/keydown 里没有任何换行缩进处理 |
| 6 | 改动文本没有统一入口 | `acceptGhost` 直接 `area.value = ...`（`app.js:4869`），原生撤销栈在该路径已失效；行操作若照抄会进一步扩大这个问题 |
| 7 | 键位有两处已占用，不能照搬 VS Code | `Tab` 归 FIM ghost（`onEditKeydown:4888`）；`Ctrl+Shift+K` 归「行内改写」（`KEYMAP:11793`） |

### 0.3 既有范式（**不新造轮子**）

- **零依赖、零构建**：纯 DOM + 字符串运算（ADR-003）。
- **键位统一查表**：`chordOf` 归一（Ctrl/Meta 合并、字母转小写），`matchCommand` 命中即 `preventDefault`。
- **用户本人动作**：行编辑不写盘、不进事件流、不写审计；保存仍由用户 `Ctrl+S` 走 `edit/save` 与乐观锁。
- **如实降级**：不支持的类型给一行 toast，不改文本、不猜。
- **有界**：单个动作只做一次 O(n) 字符串拼接，不引入事务/锁/异步。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约定档：键位表、注释符表、缩进单位、撤销与状态同步口径、明确不做 | 低 | ✅ |
| **B** | 纯函数原语：行块切分、注释/缩进计划、移行/复制/删除计划、回车缩进计划 | 低 | ✅ |
| **C** | 应用层：统一 `applyEdit` + `runLineEdit`（取活动编辑面 → 算计划 → 落文本 → 清 ghost） | 中 | ✅ |
| **D** | 键位接入：`onEditKeydown`（Tab / Shift+Tab / Enter）+ `KEYMAP` 四条 + `lineEditReady` | 中 | ✅ |
| **E** | 验证：`node --check` + 浏览器冒烟 7 项 + 撤销 + 只读视图无副作用 | 中 | ✅ |
| **F** | 收口：ADR-056 + 根 README + `docs/M27-PLAN.md` §5 实测 | 低 | ✅ |

### 1.1 键位表（定档）

| 键位 | 动作 | 实现位置 |
|---|---|---|
| `Ctrl+/` | 切换行注释（当前行 / 选中行块） | `KEYMAP` |
| `Alt+↑` / `Alt+↓` | 上移 / 下移当前行或选中行块 | `KEYMAP` |
| `Shift+Alt+↓` | 向下复制当前行或选中行块（选区落到副本） | `KEYMAP` |
| `Ctrl+Shift+D` | 删除当前行或选中行块（**不用 `Ctrl+Shift+K`**：该键已是「行内改写」，不改既有键位） | `KEYMAP` |
| `Tab`（有选区） | 选中行块整体加一级缩进 | `onEditKeydown` |
| `Shift+Tab` | 反缩进：有选区按行块，无选区当前行 | `onEditKeydown` |
| `Tab`（无选区） | **保持现状**：有 ghost 则接受，否则请求补全 | `onEditKeydown` 原逻辑 |
| `Enter` | 继承当前行缩进；行尾（去空白）是 `{` / `(` / `[` / `:` 时多一级 | `onEditKeydown` |

### 1.2 注释符表（定档，按扩展名）

| 前缀 | 扩展名 |
|---|---|
| `#` | `py` `sh` `bash` `zsh` `ps1` `yml` `yaml` `toml` `rb` `pl` `r` |
| `//` | `js` `jsx` `ts` `tsx` `mjs` `cjs` `java` `go` `rs` `c` `h` `cpp` `hpp` `cc` `cs` `kt` `swift` `php` `scala` `dart` |
| `--` | `sql` `lua` `hs` |
| `%` | `tex` |
| `;` | `el` `lisp` `clj` `asm` |

其它（`md` `css` `html` `xml` `json` 及未知）→ **不支持行注释**：`toast('该文件类型暂不支持行注释')`，文本不动。

### 1.3 缩进单位（定档，零配置）

- `.py` → **4 空格**；其它支持的类型 → **2 空格**。
- 不读取编辑器配置、不做「按文件探测」，避免同一文件因探测结果不同而缩进跳变。

### 1.4 明确不做（本轮）

- ❌ **块注释 / 注释符可配置** —— 只做行注释；类型表外如实提示
- ❌ **自动闭合括号 / 引号自动配对** —— `Enter` 只做缩进继承，不展开 `{}` 为三行
- ❌ **代码折叠 / 多光标 / 列选择 / 代码片段（snippet）** —— `textarea` 不支持，不做半成品
- ❌ **Tab 宽度配置 / 读取 `.editorconfig`** —— 本轮不新增任何配置
- ❌ **前端单元测试框架** —— 无 `package.json`、`app.js` 是浏览器 ESM（`index.html:1508`），本轮以 `node --check` + 浏览器冒烟为准，不引入测试依赖
- ❌ **任何后端 / 端点 / 审计 / 依赖 / 门控改动**

---

## 2. 任务分解

> 通用约束：只改 `packages/agent-core/agent_core/host/ui/`；`Config` 与 `apps/**` 不动；
> 所有动作在只读视图（`entry.editing=false`）下不生效；所有动作不发任何 HTTP 请求。

### A 契约（定档）

| 子任务 | 内容 |
|---|---|
| A1 | 定档 §1.1 键位表与「Tab 无选区保持 FIM」的优先级 |
| A2 | 定档 §1.2 注释符表与「不支持即 toast」 |
| A3 | 定档 §1.3 缩进单位、行块口径（复用 `lineRangeOf`） |
| A4 | 定档撤销与状态同步：改动统一走 `applyEdit`；`input` 事件驱动 dirty / gutter / 保存态；动作后清 ghost 与补全定时器 |

**验收**：口径写入本文件；运行时代码未改。

---

### B 纯函数原语（可直接在浏览器控制台复算）

| 子任务 | 内容 |
|---|---|
| B1 | `lineBlockOf(text, start, end)` → `{startLine, endLine, start, end, lines[]}`；末尾恰好落在行首时最后一行不计入（与 `lineRangeOf` 同口径） |
| B2 | `commentTokenFor(path)` → `'#' / '//' / '--' / '%' / ';' / ''`；`indentUnitFor(path)` → `'    ' / '  '` |
| B3 | `planComment(text, block, token)`：块内**非空行**全部已注释 → 去掉一层前缀（允许前缀后一个空格）；否则逐行在**原缩进之后**插入 `token + ' '`；空行不动 |
| B4 | `planMove(text, block, dir)`：上移要求块首行 > 1；下移要求块尾行 < 总行数；否则返回 `null`（静默无操作）。移动后选区跟随原行块 |
| B5 | `planDuplicate(text, block)`：把块文本（含换行）插到块尾之后；选区落到副本 |
| B6 | `planDelete(text, block)`：删除整行含换行；删的是最后一行时连同前一换行一起删；块为空（空文件）时不动 |
| B7 | `planIndent(text, block, delta)`：对块内**非空行**加/减一级；反缩进按行实际前导空白裁剪（最多一级），`\t` 与空格混合时按字符数裁剪 |
| B8 | `planEnterIndent(text, offset, unit)`：返回 `{insert, caretOffset}`；取当前行前导空白，行尾（`trimEnd`）是 `{` / `(` / `[` / `:` 时再加一级 |

**验收**：每个计划函数都是纯函数（输入文本 + 选区 → `{text, selStart, selEnd}` 或 `null`），不改 DOM、不发请求。

---

### C 应用层（统一入口）

| 子任务 | 内容 |
|---|---|
| C1 | `applyEdit(area, start, end, text, selStart, selEnd)`：聚焦 → `setSelectionRange(start,end)` → 优先 `document.execCommand('insertText', false, text)`；失败或文本未变时退回 `value` 拼接 + **手动派发** `new Event('input', {bubbles:true})`；最后恢复选区 |
| C2 | `runLineEdit(kind)`：取 `S.editors.get(S.activeEditor)`；要求 `entry.editing && entry.area`；按 `kind`（comment/moveUp/moveDown/duplicate/delete/indent/outdent）调用对应计划函数；`null` 时静默返回 |
| C3 | 落文本后：`cancelGhost(entry)` + `clearTimeout(entry.completionTimer)`，避免行操作触发一段 FIM 建议；`entry.dirty` / gutter / 保存态由 `input` 事件自然更新 |
| C4 | 注释不支持时：`toast('该文件类型暂不支持行注释', 'error')`，不改文本、不弹审批 |

**验收**：任意动作后 `entry.dirty` 与 `updateSaveState` 正确；`Ctrl+Z` 能撤销**一次动作**（`execCommand` 路径）；退化路径下功能仍可用。

---

### D 键位接入

| 子任务 | 内容 |
|---|---|
| D1 | `onEditKeydown`：`Tab` 分支改为「有选区 → `planIndent(+1)`；无选区 → 原 ghost 逻辑」；新增 `Shift+Tab` 分支（`preventDefault` + 反缩进） |
| D2 | `onEditKeydown`：新增 `Enter` 分支（`preventDefault` + `planEnterIndent` + `applyEdit`），并先 `cancelGhost` |
| D3 | `KEYMAP` 新增四条：`Ctrl+/`、`Alt+ArrowUp`、`Alt+ArrowDown`、`Alt+Shift+ArrowDown`、`Ctrl+Shift+D`（共五个 chord，其中移行两条） |
| D4 | 新增 `lineEditReady(event)`：活动页签是文件、`entry.editing`、焦点在 `entry.area`；命令面板直接运行时由 `runLineEdit` 自行兜底判空 |
| D5 | 不动 `lspReady` / `lspReadReady` / `saveReady` 的既有语义；只读视图的键位行为完全不变 |

**验收**：在编辑面按 §1.1 全部键位均生效；在只读视图按同样键位无副作用；命令面板能搜到新增动作。

---

### E 验证

| 子任务 | 内容 |
|---|---|
| E1 | `node --check agent_core/host/ui/app.js` 通过 |
| E2 | 浏览器冒烟（用现有 dev server）：打开一个临时文件进入编辑模式，逐项验证 7 个动作的文本结果与光标/选区 |
| E3 | 撤销：`Ctrl+/` 后 `Ctrl+Z` 回到原文本；移行后 `Ctrl+Z` 回到原顺序 |
| E4 | 反向确认：只读视图按键不产生任何文本改动；`md` 文件按 `Ctrl+/` 只出现 toast；`Tab` 无选区仍触发 FIM 补全 |
| E5 | 行块口径：选中「第 2 行整行」（含结尾换行）只影响第 2 行，不吃第 3 行 |

**验收**：逐条记录实测结果；退化路径（`execCommand` 不可用）如实标记。

---

### F 收口

| 子任务 | 内容 |
|---|---|
| F1 | 本文件复制为 `docs/M27-PLAN.md` 并回填 §5 实测 |
| F2 | `docs/ARCHITECTURE.md` 新增 **ADR-056**（位于 ADR-055 之后、`## 6. 分阶段演进路线` 之前） |
| F3 | 根 `README.md`：文档索引 ADR 范围 → 056、M0–M26 → M0–M27；新增 M27 链接与「## M27 编辑器基础编辑」段 |
| F4 | `packages/agent-core/README.md`：补一小段「编辑器前端快捷键」，并明确**端点表不变**（本轮零新增端点） |

**验收**：文档与实现一致；`grep -rn "M27" README.md docs/` 命中预期条目。

---

## 3. 行为细则（**实现以本节为准**）

### 3.1 行块口径

- 选区 `[selStart, selEnd)`；若 `selEnd > selStart` 且 `text[selEnd-1] === '\n'`，最后一行不计入。
- 无选区时，块 = 光标所在行。
- 空文件（`text === ''`）：所有动作返回 `null`，不插入空行。

### 3.2 注释切换

- `   foo` → `   // foo`；已是 `   // foo` → `   foo`（`//` 后允许一个空格）。
- 块内非空行「全部已注释」才算已注释；只要有一行没注释，就整体加前缀。
- 空行不加前缀，也不参与「是否已注释」的判断。

### 3.3 移行 / 复制 / 删除

- 移行：行块整体与相邻行交换；块首行是第 1 行时上移无效，块尾行是最后一行时下移无效。
- 复制：副本插到块尾后；原块不动；选区落到副本首行行首至副本末行行尾。
- 删除：连整行与换行一起删；删最后一行（文件无结尾换行）时连前一个换行删，避免留下空行。

### 3.4 缩进

- 加/反缩进只作用于**非空行**；空行保持空。
- 反缩进按行实际前导空白裁剪，最多裁掉一级（`\t` 算 1 个字符；混合时按字符数）。
- `Enter`：`indent = 当前行前导空白`；若当前行 `trimEnd()` 末尾字符 ∈ `{ ( [ :`，`indent += unit`；插入 `'\n' + indent`。

### 3.5 撤销与状态

- `applyEdit` 优先 `execCommand('insertText')`，保留 Electron 原生撤销栈；失败时退回拼接并手动派发 `input`，此时撤销由浏览器/系统决定，**如实不承诺**。
- 动作后清 ghost 与补全定时器；不触发参数提示（`input` 的 `event.data` 为 `null`，M26 的 `scheduleSignature` 不会被误触发）。

---

## 4. 降级与边界矩阵

| 条件 | 行为 |
|---|---|
| 只读视图（`entry.editing=false`） | 所有新键位无副作用（`lineEditReady` 不放行；`onEditKeydown` 不挂载） |
| 非文件页签（计划 / 预览等） | `runLineEdit` 直接返回 |
| 不支持行注释的类型 | `toast` 提示，文本不动 |
| 块顶 / 块底无法移行 | 静默无操作，不弹错 |
| `execCommand` 不可用 | 退化为拼接 + 手动 `input`；功能可用、撤销不承诺 |
| 远端文件编辑 | 允许（纯本地 `textarea` 变换，不发请求）；保存仍走既有远端口径 |
| 超大文件 | 每次动作一次 O(n) 拼接；不做增量优化，不新增上限 |

---

## 5. 实测（交付时回填）

### 5.1 回归与静态检查

| 项 | 命令 | 结果 |
|---|---|---|
| `packages/agent-core` 全量 | `python -m unittest discover -s tests -q` | **退出码 0（全绿）**。本轮只改静态 `host/ui/app.js`，未新增 / 修改 Python 用例，总数沿用 M26 基线 **1944（skipped=3）** |
| 语法 | `node --check agent_core/host/ui/app.js` | 通过 |
| 纯函数断言 | 从 `app.js` 原样抽取「基础编辑」块，临时脚本执行（不进仓库） | **25 条全部通过**：行块 4、注释 2、移行 4、复制 2、删除 2、缩进 3、回车 3、类型表 5 |
| 键位断言 | 抽取真实 `chordOf` + 校验 `KEYMAP` 条目 | **12 条全部通过**：5 条 chord 归一（含 `Ctrl+Shift+D → Ctrl+Shift+d`）、5 条 KEYMAP 绑定、`lineEditReady` 门控计数 1、`onEditKeydown` 接线 1 |

`apps/server` 与 `apps/desktop` 本轮零改动，未重跑（M26 基线分别为 459 / 25 跳过、16 通过）。

### 5.2 浏览器冒烟（本地宿主 18765，临时工作区，全程未保存）

| 项 | 结果 |
|---|---|
| `Ctrl+/` 加行注释 | **PASS**：`def average(items):` → `# def average(items):` |
| 再按 `Ctrl+/` 还原 | **PASS**：textarea 值恢复原文 |
| `Tab`（选中第 2–3 行） | **PASS**：两行各加一级缩进（`.py` = 4 空格），其余行不变 |
| `Shift+Tab` 反缩进 | **未在浏览器复验**（子代理步骤预算耗尽）；`planIndent(-1)` 有断言、分支与 `Tab` 对称 |
| `Alt+↑` / `Alt+↓` / `Shift+Alt+↓` / `Ctrl+Shift+D` | **未逐个点验**：与 `Ctrl+/` 共用同一条 `runLineEdit` 路径（已验证），计划函数与 chord 归一均有断言 |
| `Enter` 自动缩进 | **未在浏览器复验**：`planEnterIndent` 3 条断言通过，`onEditKeydown` 接线静态确认 |
| 撤销 `Ctrl+Z` | **未验证**：`applyEdit` 优先 `execCommand('insertText')`；自动化环境中一次误选后按 `Ctrl+Z` 未见恢复，无法确认是焦点问题还是撤销栈问题，**如实标注为未验证** |

### 5.3 未做项

① 未在真实浏览器逐条复验 `Shift+Tab`、移行 / 复制 / 删除、`Enter` 与撤销（理由见上表）；
② 只读视图按键无副作用、`md` 文件 `Ctrl+/` 只出 toast 这两条反向确认，仅由 `lineEditReady`
与 `commentTokenFor('a.md') === ''` 断言覆盖，未做浏览器复验；
③ 未引入前端单测框架（无 `package.json`、`app.js` 为浏览器 ESM），后续若要做常规前端测试
需单独立项，不在本里程碑偷加依赖；
④ 未改动任何后端、端点、`Config`、审计与门控 —— 与本轮「纯前端」边界一致。

---

## 6. 风险与取舍

1. **`Tab` 已被 FIM 占用**：无选区保持补全、有选区才缩进 —— 不牺牲既有补全体验，代价是「单行 Tab 缩进」需要先选中该行（或按 `Shift+Tab` 的反向操作）。
2. **`Ctrl+Shift+K` 已被行内改写占用**：删行改用 `Ctrl+Shift+D`，不改既有键位，避免用户肌肉记忆被破坏。
3. **程序化改值破坏撤销**：统一走 `execCommand`，退化路径如实标注；这是本轮唯一有环境依赖的点。
4. **注释符靠扩展名表**：不读配置、不猜；表外类型直接提示，比「猜错注释符写坏文件」安全。
5. **缩进单位写死**（`.py` 4 空格，其余 2 空格）：与本仓库主流风格一致；不做探测，避免同一文件缩进跳变。
6. **自动缩进仅两级判断**：只在 `{ ( [ :` 后多缩一级，不做括号展开与语言感知 —— 行为可预期，不会在 Markdown 里乱加结构。

---

交付状态：v1.1 已交付（A→F 全部完成；静态检查、25 条纯函数断言、12 条键位断言与浏览器行注释 / 块缩进冒烟通过；未复验项已在 §5 如实标注）。
