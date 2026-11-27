# M29 里程碑：编辑器内查找与替换 —— 匹配 / 跳转 / 单次与全部替换

| 项 | 内容 |
|---|---|
| 版本 | v1.0（2026-11-17，待批准） |
| 前置 | M0–M28 已交付。开工基线：`packages/agent-core` **1960 tests OK（skipped=1）**；`apps/server` **459 tests OK（skipped=25）**；`apps/desktop` **16 passed** |
| 定位 | M23 补的是「跨文件」搜索替换；编辑器内部至今只能靠浏览器自带查找 —— 不能替换、没有匹配计数、不能逐个跳。M29 把「当前文件内查找 / 替换」做进编辑面，**纯前端文本变换** |
| 上游文档 | `docs/M23-PLAN.md`（搜索只读、替换按字面量、预览后才写）、`docs/M27-PLAN.md`（`applyEdit` 统一落文本）、`docs/M28-PLAN.md`（键位「浮层可见优先」、弹层互斥）、`docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-056 纯前端文本变换 / ADR-057 统一落文本入口） |
| 编号说明 | ADR 已到 **ADR-057** → 本里程碑新增 **ADR-058（内查找替换纯前端、只改 textarea、单步撤销、替换按字面量）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① **零新增端点**：不新增任何 HTTP 路由、不请求服务端；② **零新增依赖 / config / 环境变量 / 门控 / 审计事件**；③ **仅编辑模式**可用（只读视图 / diff / 预览标签不提供）；④ 匹配与替换全是**可从 `app.js` 原样抽取的纯函数**；⑤ 替换词**按字面量**写入，不展开 `$1`；⑥ 全部替换 = **一次** `applyEdit`，原生撤销栈一步可回退 |

---

## Context（为什么做）

在编辑器里改代码时，最常见的动作是「这个变量在这一处附近还有哪几个」「把这一小段里的 `foo` 全改成 `bar`」。现在只有两条路：

1. 浏览器自带的 `Ctrl+F` —— 能找，但不能替换，也不告诉你「第几个 / 共几个」；
2. M23 的全局搜索 —— 它是跨文件的，会离开当前编辑上下文，还要走预览与落盘确认。

M29 补的是最短的那条闭环：**留在当前文件、就地找、就地换、保存仍由用户 `Ctrl+S` 显式触发**。不碰文件系统、不发请求、不写审计。

---

## 0. 调研结论：已有能力与真实缺口

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 编辑视图容器 | `buildEditView()` 建 `edit-wrap / gutter / edit-surface / textarea / ghost` | 查找栏挂进 `.edit-surface`，绝对定位在右上角，不参与行号与滚动的对齐计算 |
| 统一落文本 | `applyEdit(area, start, end, text, selStart, selEnd)`（M27） | 单次替换与全部替换都走它；`execCommand('insertText')` 尽量保留原生撤销栈 |
| 脏标记与保存态 | `entry.dirty` + `updateSaveState(entry)` | 替换后沿用既有逻辑，不新增保存通道 |
| 键位归一 | `chordOf` / `matchCommand` / `KEYMAP` | 新增动作只追加条目，不改既有 chord |
| 编辑面键盘分发 | `onEditKeydown(event, entry)`（M27 / M28） | 查找栏可见时先接住 `Esc`；`Ctrl+F` / `Ctrl+H` 在此 `preventDefault`，否则浏览器会抢 |
| 浮层互斥 | `hideCompletionPop` / `cancelGhost` / `hideSignature` / `hideHover` | 打开查找栏时统一收起；查找栏聚焦时编辑器 keydown 不触发 |
| 搜索栏样式 | `styles.css` 的 `.search-hint`、M23 搜索框既有外观 | 只补 `.find-bar` 一组样式，不重建视觉体系 |
| 抽取纯函数做断言 | M27 / M28 的临时 Node 脚本范式（无 `package.json`） | 匹配 / 替换纯函数用同一办法验证，不引入前端测试框架 |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | 键位表里没有编辑器内查找 | [app.js](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L12296-L12297) 只有 M23 的全局搜索 `Ctrl+Shift+f`，`Ctrl+F` / `Ctrl+H` 零命中 |
| 2 | 编辑面没有查找栏 | [buildEditView](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L4919-L4992) 只建 `gutter / textarea / ghost`，无查找或替换节点 |
| 3 | 没有匹配计算能力 | [onEditKeydown](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L5116-L5204) 只处理补全 / 缩进 / 跳定义 / 重命名 / Esc，没有任何匹配遍历 |
| 4 | 浏览器自带查找无法替换 | 编辑面是 `<textarea class="code-edit">`（[L4926-L4930](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L4926-L4930)）；页面查找只定位，不提供替换、计数与逐项跳选 |
| 5 | M23 明确只做跨文件 | `docs/M23-PLAN.md` 的搜索入口在资源管理器，结果按文件分组；当前文件内的查找替换从未列入 |

### 0.3 既有范式（**不新造轮子**）

- **纯前端**：与 M27 / ADR-056 同口径 —— 只改 `textarea.value` 与选区，不发请求、不写盘。
- **用户动作才落盘**：替换只改内存文本，`Ctrl+S` 仍走既有乐观锁保存。
- **字面量替换**：与 M23 一致，不展开 `$1` / `$&`，避免「看起来像正则替换」的误伤。
- **浮层互斥**：同一时刻只显示一种提示；查找栏打开时 ghost / 符号补全 / hover / 参数提示一律收起。
- **诚实降级**：非编辑模式 / 空查询 / 无匹配 / 非法正则 → 栏内如实显示，不弹 toast、不假装成功。

---

## 1. 范围与契约（定档）

### 1.1 可用范围

| 场景 | 行为 |
|---|---|
| 文件编辑模式（`entry.editing && entry.area`） | 可用 |
| 只读代码视图 / Markdown 预览 / diff / 替换预览 / 远程预览标签 | 不提供查找栏；`Ctrl+F` 保持浏览器默认 |
| 远端文件编辑模式 | 可用（只改 textarea，不新增网络动作） |
| 未打开文件 / 欢迎页 | 不可用 |

### 1.2 匹配规则

| 项 | 定档 |
|---|---|
| 默认 | 字面量、大小写不敏感、非全词 |
| `Aa` | 区分大小写 |
| `.*` | 正则（`RegExp`，`g` 标志；非法正则 → 输入框红边 + 计数 `0/0`，不跳转、不弹 toast） |
| `ab` | 全词（把查询词转义后前后加 `\b`；正则模式下同样适用） |
| 重叠 | 不重复计数：匹配按 `start` 升序、互不重叠；正则零宽匹配 `advance 1` 跳过，避免死循环 |
| 上限 | 单次最多计算 **2000** 处；超出置 `truncated=true`，计数显示 `n/2000+`，全部替换仍只处理已计算部分 |
| 当前项 | 始终是一个 `{start, end}`；用 `setSelectionRange` 选中并滚到可见处 |
| 起始点 | 首次打开取编辑器当前光标；再次 `Enter` 从当前选中末尾继续（到尾部回绕到第一处） |

### 1.3 替换规则

| 项 | 定档 |
|---|---|
| 替换当前 | 用 `replacement` 覆盖当前匹配；`applyEdit(area, m.start, m.end, replacement)`；随后重新计算匹配并落到下一处 |
| 全部替换 | 按匹配列表一次性拼出新文本，`applyEdit(area, 0, len, newText, caret, caret)` —— **一步撤销**；最多 5000 处，超出提示「仅替换前 5000 处」 |
| 字面量 | 替换词原样写入；`$1` / `$&` / `\n` 都不展开（与 M23 同口径，写入「明确不做」） |
| 空替换词 | 允许（等价于删除匹配文本） |
| 脏标记 | 替换后 `entry.dirty = area.value !== entry.savedText`，`updateSaveState(entry)`，与手动输入一致 |

### 1.4 键位与焦点（定档）

| 键位 | 上下文 | 行为 |
|---|---|---|
| `Ctrl+F` | 编辑模式 | 打开查找栏；若 `textarea` 有单行选区且长度 ≤ 200，则用选区预填查询词；聚焦查询框并全选其内容 |
| `Ctrl+H` | 编辑模式 | 打开查找栏并展开替换行，聚焦查询框 |
| `Enter` | 查询框内 | 下一个；`Shift+Enter` 上一个 |
| `Enter` | 替换框内 | 替换当前并跳到下一个 |
| `F3` / `Shift+F3` | 查找栏可见 | 下一个 / 上一个（焦点不在查询框时也可用） |
| `Esc` | 查找栏内或编辑器焦点 | 关闭查找栏，焦点还给 `textarea`，选区区保留在当前匹配上 |
| 按钮 | 查找栏 | 「上一个」「下一个」「替换」「全部替换」「关闭」 |

> 优先级：查找栏可见时，`Esc` 先关查找栏，再走 M28 的补全弹层，再走既有 Esc 链（hover → signature → rename → …）。

### 1.5 明确不做（本轮）

- **全文高亮所有匹配** —— `textarea` 无装饰层；只选中当前匹配，不做半成品遮罩
- **跨文件 / 跨标签查找** —— 已有 M23；本轮不合并两套搜索
- **正则替换的捕获组展开（`$1` / `$&`）与转义序列（`\n`）** —— 替换词一律字面量
- **持久化查询历史 / 搜索面板 / 快捷键自定义** —— 不新增配置与落盘
- **只读视图与 diff 标签内的查找** —— 浏览器自带查找仍可用
- **多光标 / 全部选中（Select All Occurrences）** —— 不在范围
- **新增端点 / 依赖 / config / 环境变量 / 门控 / 审计事件 / 写盘路径**
- **前端单元测试框架** —— 继续用 `node --check` + 抽取纯函数断言 + 浏览器冒烟

---

## 2. 任务分解

> 通用约束：只改 `agent_core/host/ui/app.js` 与 `styles.css`；`Config` 不改字段；
> 不新增任何路由与请求；关闭/切回只读时查找栏必须一并清理，不留悬挂定时器与节点。

### A 契约（定档）

| 子任务 | 内容 |
|---|---|
| A1 | 定档 §1.1 可用范围与只读/远端边界 |
| A2 | 定档 §1.2 匹配语义（大小写 / 正则 / 全词 / 零宽 / 截断 / 起始点） |
| A3 | 定档 §1.3 替换语义（单次 / 全部 / 字面量 / 脏标记） |
| A4 | 定档 §1.4 键位与焦点、§1.5「明确不做」 |

**验收**：口径写入本文件；运行时代码未改；`grep -rn "find-bar" agent_core/host/ui` 在 D 阶段前零命中。

---

### B 纯函数层（匹配 / 替换 / 定位）

| 子任务 | 内容 |
|---|---|
| B1 | `escapeRegExp(text)`：转义正则元字符 |
| B2 | `findMatches(text, query, opts)` → `{matches, truncated, error}`：`opts={caseSensitive, regex, wholeWord}`；空查询返回空数组且 `error=''`；非法正则返回 `error`；结果按起点升序、互不重叠；超过 2000 截断 |
| B3 | `replaceMatches(text, matches, replacement)` → `{text, count}`：按列表倒序拼装，避免偏移漂移；`count` 为实际替换处数 |
| B4 | `nextMatchIndex(matches, from, direction)`：从 `from` 偏移向后/向前找，尾部/头部回绕；空数组返回 `-1` |
| B5 | `lineOfOffset(text, offset)`：1 基行号，用于把当前匹配滚到可见处（滚动量按 `getComputedStyle` 行高估算） |

**验收**：五个函数不依赖 DOM；对「字面量 / 大小写 / 正则 / 全词 / 非法正则 / 零宽 / 重叠 / 超限 / 空查询 / 回绕」十类输入都能用临时 Node 脚本断言。

---

### C 查找栏 UI（构建 / 交互 / 状态）

| 子任务 | 内容 |
|---|---|
| C1 | `buildEditView` 内新增 `findBar` 节点（`div.find-bar`，默认 `hidden`），初始化 `entry.find = {query, replacement, caseSensitive, regex, wholeWord, matches, index, truncated, error, showReplace}` |
| C2 | 结构与外观：查询框、计数 `n/total`、`Aa` / `.*` / `ab` 开关、「上一个」「下一个」、替换行（替换框 +「替换」「全部替换」）、关闭按钮；样式只补 `.find-bar*` 一组，挂 `.edit-surface` 右上角 |
| C3 | 打开 / 关闭：`openFindBar(entry, {replace:boolean})`、`closeFindBar(entry)`；打开时收起 ghost / 符号补全 / 参数提示 / 悬停，关闭时把焦点还给 `textarea` 并保留当前匹配选区 |
| C4 | 匹配刷新：查询词或开关变化后重算（120ms 防抖）；编辑器 `input` 事件在查找栏可见时也触发重算（不改变光标）；计数与 `truncated` / `error` 如实显示 |
| C5 | 跳转：`gotoMatch(entry, direction)` → `setSelectionRange` + 滚动到可见；`replaceCurrent(entry)`、`replaceAll(entry)` 走 `applyEdit` 后刷新匹配与计数 |
| C6 | 生命周期：`closeEditor` / `toggleEditMode` / 切换文件 / `entry.area` 重建时关闭查找栏并 `clearTimeout`，不留悬挂节点与定时器 |

**验收**：空查询不跳转；无匹配显示 `0/0`；非法正则红边且不抛异常；替换后 `dirty` 与保存按钮状态正确；关闭后编辑器键位与 M27 / M28 行为逐字节不变。

---

### D 键位与分发（接入既有入口）

| 子任务 | 内容 |
|---|---|
| D1 | `onEditKeydown` 顶部（M28 弹层分支之前或之后按优先级）：`Ctrl+F` / `Ctrl+H` → `preventDefault` + `openFindBar`；`Esc` 且查找栏可见 → 关闭并 `stopPropagation` |
| D2 | `KEYMAP` 追加：`Ctrl+F`（查找）、`Ctrl+H`（替换）、`F3` / `Shift+F3`（下一个 / 上一个，`when: findBarVisible`）、`Esc`（`ui.close-find`，排在补全弹层之前） |
| D3 | 命令面板同步可见（`PALETTE_ACTIONS` 或 `KEYMAP` 的 `group: '编辑'`），不改既有动作顺序 |
| D4 | `chordOf` 不改；确认 `Ctrl+F` 在 `textarea` 内被 `onEditKeydown` 吞掉，不触发浏览器查找；只读视图下仍回落到浏览器默认 |

**验收**：编辑模式按 `Ctrl+F` 不弹浏览器查找条；只读视图按 `Ctrl+F` 仍弹；`F3` 在查找栏关闭时无副作用；`Esc` 链顺序正确（查找栏 → 补全 → hover → signature → rename）。

---

### E 测试与反向验证

| 子任务 | 内容 |
|---|---|
| E1 | 纯函数断言：用临时 Node 脚本从 `app.js` 原样抽取 `escapeRegExp` / `findMatches` / `replaceMatches` / `nextMatchIndex` / `lineOfOffset`，覆盖 §2-B 验收的十类输入 |
| E2 | 反向验证：`node --check app.js` 通过；D 阶段前 `find-bar` 零命中；E 阶段后 `Ctrl+F` 在 `KEYMAP` 恰好一条、不重复注册 |
| E3 | 浏览器冒烟（真实浏览器、逐键 `press_key`）：打开文件 → 编辑 → `Ctrl+F` 输入 → 计数正确 → `Enter` 跳选 → `Ctrl+H` 替换当前 → 全部替换 → `Ctrl+S` 保存 → 磁盘内容与预期一致 |
| E4 | 回归：`packages/agent-core`、`apps/server`、`apps/desktop` 三包全量；若 `tests/` 中已有对 `app.js` 的静态断言，确认新增符号不影响既有断言 |

**验收**：E1–E3 全绿；E4 计数不低于开工基线（1960 / 459 / 16）。

---

### F 收口

| 子任务 | 内容 |
|---|---|
| F1 | 三包回归并记录实测计数 |
| F2 | `docs/ARCHITECTURE.md` 新增 **ADR-058**（纯前端 / 只改 textarea / 单步撤销 / 字面量替换 / 只选当前匹配），演进路线补 M25–M29 注记 |
| F3 | 本文件复制到 `docs/M29-PLAN.md`，回填 §5 实测 |
| F4 | 根 `README.md`：文档索引加一行、新增「M29 编辑器内查找替换」小节、ADR 范围更新为 `ADR-001~058`、路线更新为 `M0–M29` |
| F5 | `packages/agent-core/README.md`：能力清单补「编辑器内查找替换（零端点、纯前端）」一条 |
| F6 | 清理临时脚本与冒烟工作区 |

**验收**：文档与实测一致；`grep -rn "M29" README.md docs/` 命中预期条目；临时文件已删除。

---

## 3. 契约细节（响应与状态）

本轮没有新端点，状态全部留在 `entry.find`：

```js
entry.find = {
  query: '',            // 查询词
  replacement: '',      // 替换词
  caseSensitive: false,
  regex: false,
  wholeWord: false,
  showReplace: false,   // Ctrl+H 时为 true
  matches: [],          // [{start, end}]
  index: -1,            // 当前匹配下标
  truncated: false,     // 超过 2000 处
  error: '',            // 非法正则的人话说明
};
```

`findMatches` 的返回形状：

```js
{
  matches: [{ start: 0, end: 3 }],
  truncated: false,
  error: '',
}
```

`replaceMatches` 的返回形状：

```js
{ text: '...', count: 2 }
```

---

## 4. 降级矩阵

| 条件 | 表现 |
|---|---|
| 非编辑模式 | 不打开查找栏；`Ctrl+F` 保持浏览器默认 |
| 查询为空 | 栏可见，计数留空，不跳转 |
| 无匹配 | 计数 `0/0`，不选中、不滚动 |
| 非法正则 | 输入框红边，计数 `0/0`，`error` 以一行小字显示；不弹 toast、不抛异常 |
| 匹配超过 2000 | 只计算前 2000，计数显示 `n/2000+`；全部替换只处理这 2000 处并提示 |
| 全部替换超过 5000 | 只替换前 5000 处并提示，不静默截断 |
| 只读远端 / diff 标签 | 不提供入口，行为与未实现前一致 |
| 关闭文件 / 切回只读 | 查找栏连同定时器一起销毁，焦点回正文 |

---

## 5. 实测（交付时回填）

| 项 | 结果 |
|---|---|
| `packages/agent-core` | **1960 tests OK（skipped=1）** —— 与开工基线一致（本轮只改 `ui/app.js` / `ui/styles.css`，无 Python 变更） |
| `apps/server` | **459 tests OK（skipped=25）** —— 与开工基线一致 |
| `apps/desktop` | **16 passed** —— 与开工基线一致 |
| 纯函数断言 | **16 例全通过**：字面量 / 大小写 / 全词 / 正则 / 非法正则 / 零宽 / 重叠 / 截断 / 空查询 / 替换 / 回退 / 行号 / 转义 |
| 浏览器冒烟 | **通过**：`Ctrl+F` 打开并聚焦查询框；`foo` → `1/7` 且选中首处；`Enter` → `2/7`、`Shift+Enter` → `1/7`；`Ctrl+H` 展开替换行；「替换」把首处改为 `bar` → `1/6`；「全部替换」→ `0/0` 且全文替换；`Ctrl+S` 后磁盘内容与预期一致；`ab` 全词计数 `1/7 → 1/5`；非法正则红边 + `0/0`；`Esc` 关闭并回焦正文 |
| 反向验证 | `node --check app.js` 通过；`KEYMAP` 中 `Ctrl+f` / `Ctrl+h` / `F3` / `Shift+F3` 各恰好一条，`ui.close-find` 排在补全弹层之前；`find-bar` 只在编辑模式生效，只读视图仍回落浏览器默认 |

---

## 6. 风险与代价

| 风险 | 处理 |
|---|---|
| `textarea` 无高亮层，用户无法一眼看全所有匹配 | 计数 + 逐项跳选作为替代；明确写入「不做」，不引入遮罩层半成品 |
| `Ctrl+F` 与浏览器默认冲突 | 只在编辑面的 `keydown` 内 `preventDefault`；只读视图不接管 |
| 大文件每次输入都重算匹配 | 120ms 防抖 + 2000 条上限；只做线性扫描，不构造高开销数据结构 |
| 全部替换破坏原生撤销粒度 | 刻意用一次 `applyEdit` 整篇替换 —— 保证「一步撤销」，代价是中间态不可逐条撤销 |
| 正则替换用户预期捕获组 | 明确按字面量写入，并在栏内提示「替换词按字面量写入」 |
| 浮层叠放（查找栏 / 补全 / 参数提示 / hover） | 打开查找栏先统一收起；`Esc` 优先级显式排定并测试 |
