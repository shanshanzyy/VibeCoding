# 军工离线办公 AI 套件 · 立项方案

> 版本：v0.4（2026-11-26）
> 定位：纯本地部署、共用一套 Agent 底座的办公 AI 产品线
> 交付物范围：本方案仅含产品规划与技术方案，不含代码
> v0.2 变更：功能收敛为两大核心——智能 PPT 生成（ppt-master）+ 智能会议纪要（Cicada 完整复刻），下线原军标排版/保密审查/制度问答/培训考试四项；底座明确复用 VibeCoding agent-core
> v0.3 变更：加回公文排版为第三功能——发现开源项目 Word-Formatter-Pro（MIT，公文排版 + Kylin/UOS 信创已验证 + 自带 Agent Skill），推翻"公文排版无开源先例"的旧结论；护城河重新定义为军标（GJB）特有规则与密级标识注入
> v0.4 变更：新增第四功能"文档转换"（PDF/图片→Word）——PaddleOCR PP-StructureV3 自带 save_to_word() 可直出 .docx，电子版 PDF 走 pdf2docx 版式直转；与公文排版形成"转换→规范化"流水线；PaddleOCR 与 FunASR 合并为同一 AI 推理 sidecar

---

## 1. 产品定位

**一句话**：面向军工及配套企业的离线办公 AI 套件——一套本地 Agent 底座，四大开箱即用的办公能力（智能 PPT 生成 + 智能会议纪要 + 公文排版 + 文档转换），全部数据不出内网。

**目标客户（按进入顺序）**
1. 军工配套企业、研究所民品部门（弱资质门槛，先打样）
2. 军队保障类单位、军工集团三产公司
3. 军工主承研单位（需保密资格，后期经集成商联合投标）

**核心卖点（护城河）**
- 物理隔离网络可用：模型、ASR、文档引擎全部本地运行，不依赖任何云服务
- PPT 原生深度：输出真实可编辑 PowerPoint（母版/原生形状/数据图表/备注/动画/旁白），非贴图、非模板壳——通用大模型做不到
- 会议纪要全链路：系统音频直采（不向会议注入机器人）→ 离线转写 → 实时双语字幕 → 同传 → 声纹分离 → 结构化纪要，数据不出本机
- 公文排版开箱即用：复用开源 Word-Formatter-Pro（国标公文四级标题/附件/图表标题自动识别），自研增量只做军标（GJB）特有规则与密级标识注入；信创系统（Kylin/UOS）已验证
- 文档转换离线可用：PaddleOCR PP-StructureV3 直出可编辑 Word（save_to_word），扫描 PDF/图片→Word→公文规范化一条龙；Apache-2.0，纯离线部署
- 复用自研智能体内核：Agent 编排、审批门、会话持久化、Electron 桌面壳均为 VibeCoding 已有能力

---

## 2. 总体架构：一个底座 + 四个技能

```
┌───────────────── 应用层（四大办公技能） ─────────────────┐
│ PPT 生成 │ 会议纪要 │ 公文排版 │ 文档转换(PDF/图→Word) │
├──────────── Agent 底座（复用 VibeCoding agent-core） ─────┤
│ 任务编排器 │ 会话与持久化 │ 审批门 │ 技能框架 │ Electron 桌面壳 + 内网 Web │
├──────────────────── 引擎层（共享引擎） ────────────────────┤
│ 文档引擎：SVG→PPTX 编译 / OOXML / 源材料转 MD / 模板提炼      │
│ 排版引擎：公文格式规则引擎（国标复用 + 军标规则自研）          │
│ 转换引擎：PDF/图片→Word（电子版直转 + OCR 版面重建）           │
│ 语音引擎：系统音频采集 → 离线 ASR → VAD/标点 → 声纹分离 → 口语规整 │
│ LLM 引擎：摘要/翻译/文体改写（统一接口，可插拔）              │
├──────────────────── 模型层（统一接口，可插拔） ──────────────┤
│ LLM：云端 API 先行（OpenAI 兼容）→ 军工交付版平替本地模型      │
│ ASR：FunASR Paraformer（离线中文）│ 声纹：WeSpeaker │ TTS：本地音色 │
│ OCR/版面：PaddleOCR PP-StructureV3（离线，save_to_word 直出）  │
├──────────────────── 基础设施层 ────────────────────────────┤
│ 音频采集：Win WASAPI loopback / Mac BlackHole / Linux Pulse │
│ 存储：SQLite │ 向量库（纪要检索）：Qdrant / Milvus-lite      │
└────────────────────────────────────────────────────────────┘
```

**Agent 化设计要点**
- 四大技能各注册为一组工具（如 `generate_pptx`、`start_meeting_capture`、`format_official_doc`、`convert_to_docx`），由统一编排器按用户意图调用，支持串联（例：会议纪要 → 一键生成汇报 PPT；会议纪要 → 整理成规范公文；扫描件 → 转 Word → 公文排版）。
- 敏感操作（导出、批量改文件、上传分享）走审批门，复用现有审批界面。
- 技能可增量扩展：后续保密审查、制度问答作为新技能挂载，底座不动。

---

## 2.5 开源组件选型（2026-11 调研结论）

| 模块 | 复用项目 | 许可 | 备注 |
|---|---|---|---|
| PPT 生成 | [ppt-master](https://github.com/hugohe3/ppt-master)（SVG→PPTX 流水线，原生可编辑） | MIT | 活跃维护，直接挂 agent-core 驱动；可定制军标/培训模板 |
| 公文排版 | [Word-Formatter-Pro](https://github.com/cwyalpha/Word-Formatter-Pro)（自带 doc-format Agent Skill + CLI） | MIT | 国标公文四级标题/附件/图表标题自动识别；Kylin/UOS 信创已验证；军标规则与密级标识自研叠加 |
| 文档转换 | [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR) PP-StructureV3（save_to_word 直出 docx）+ pdf2docx（电子版直转） | Apache-2.0 / MIT | 扫描 PDF/图片走 OCR 版面重建，电子版 PDF 走版式直转；与 FunASR 合并为同一 AI 推理 sidecar |
| PPT 直出备选 | [PptxGenJS](https://github.com/gitbrent/PptxGenJS) | MIT | 固定模板批量出课件/前端直出场景备选（Node 运行时） |
| 会议纪要·形态参考 | [Cicada](https://github.com/wquguru/cicada) | Apache-2.0 | **仅参考产品形态**（Swift 端不可移植）；按其功能自建 |
| 语音转写 | FunASR（modelscope，21k star） | MIT | 离线中文最强，含 VAD/标点/说话人分离，替换 Cicada 的云端 ASR |
| 声纹分离 | WeSpeaker（ResNet34-LM） | Apache-2.0 | Cicada 同款，本地运行区分说话人 |
| 音频采集 | WASAPI loopback / BlackHole / PulseAudio | 系统/开源 | 直采系统音频，不向会议注入机器人 |
| 敏感实体检测 | Microsoft Presidio | MIT | 框架复用，中文涉密实体识别器自建（后期保密审查技能） |
| RAG 检索 | BGE-M3 + Qdrant | 开源 | 纪要/资料检索（后期制度问答技能） |
| Agent 底座 | 复用 VibeCoding agent-core | 自有 | 工具调用/会话/审批门/Electron 壳已有 |

**调研要点**：PPT 原生深度与离线会议纪要全链路是差异化区；公文排版已有开源先例（Word-Formatter-Pro），护城河收窄为军标（GJB）特有规则 + 密级标识注入 + 与套件的串联编排；PDF/图片转 Word 有 PaddleOCR PP-StructureV3（save_to_word）+ pdf2docx 组合，直接复用；保密审查、制度问答无开源先例，留作后续扩展技能。

---

## 3. 功能清单

### 3.1 智能 PPT 生成（ppt-master）
- 输入：主题 / 源材料（PDF、DOCX、Markdown、网页、数据、品牌素材）/ 现有 .pptx
- 能力：
  - 逻辑先行——先定核心信息、叙事模式、大纲、层级、证据，再逐页设计
  - 原生深度——真实 PowerPoint 对象：母版/版式、原生形状与连接线、数据驱动图表与表格、文本/图片/填充/效果体系、备注、转场、动画、旁白音频
  - 多路由——生成 / 模板提炼（Brand/Style/Layout/Deck）/ 编辑现有 PPTX / 美化 / 图转 PPT / 录播视频化
- 实现要点：agent-core 编排驱动 ppt-master 流水线（Strategist→Image_Generator→Executor），复用统一 LLM 接口；军标/培训模板用 Create Template 路由定制；大上下文模型 + Quick 模式控成本

### 3.2 智能会议纪要（Cicada 完整复刻，全离线）
- 实时双语字幕：系统音频直采（其他参会者无感知）→ 离线 ASR → 秒级语言检测 → 译文；光标下自动透明、有人说话才出现
- 结构化纪要：边听边整理摘要、议题与要点、结论、待办、鱼骨图、人名术语表；点结论/待办跳回原文；全文搜索（连同音错词）
- 同传翻译：按住说话键开口，对方在会议软件里听到译文语音；可选音色克隆
- 声纹分离：WeSpeaker 本地声纹区分说话人并填名，可重命名/合并；跨会议记忆常用同事
- 会议记录：双语转写、纪要、原始录音全存本机；点行从该处回放并高亮滚动；导出 Markdown / Word / SRT；自动存为带 frontmatter 的 Markdown（喂给 Agent / Obsidian）
- 离线关键差异：Cicada 的 Windows/Linux/Intel Mac 走云端 ASR，本套件**全链路替换为 FunASR + 本地 LLM**，满足物理隔离

### 3.3 公文排版（Word-Formatter-Pro + 军标自研）
- 输入：混乱的 Word/WPS/纯文本/Markdown → 规范 `.docx`；支持批量文件/文件夹/直接粘贴文本
- 国标公文能力（复用 Word-Formatter-Pro）：
  - 智能识别：主/副标题、四级标题（"一、""（一）""1.""(1)"）、二级标题段内分离、图表标题定位、附件标识识别+自动分页
  - 安全处理：不动原文件（临时目录副本）、保留加粗/斜体/颜色、图片与域代码/书签保护
  - 格式兼容：.docx/.txt/.md 直接处理；.doc/.wps 走 WPS/Word COM（Win）或 LibreOffice（国产系统）
  - 信创已验证：Kylin V10 / UOS V20（含 ARM64 Docker 构建）
- 军标自研增量（护城河）：
  - GJB 特有规则（技术方案/研制总结/试验报告等文种的字体/行距/页边距/页码规范）
  - 密级标识自动注入（"秘密★N 年"）与完整性检查
  - 机关文风/军内文风润色（LLM + 文体 few-shot）
- 实现要点：Word-Formatter-Pro 作为 VibeCoding Skill（`doc-format`）直接挂 agent-core；军标规则作为增量 Skill 或配置层叠加；CLI 与 JSON 配置已就绪，Agent 调用无死角

### 3.4 文档转换（PDF/图片 → Word）
- 输入：PDF（电子版/扫描件）、图片（JPG/PNG 截图、拍照件）→ 输出：可编辑 `.docx`
- 双路径自动路由：
  - 电子版 PDF（含文字层）→ pdf2docx 直接解析 OOXML 重建，**版式级还原**（字体/位置/表格原样保留），不走 OCR
  - 扫描件/图片 → PaddleOCR PP-StructureV3：版面检测 + 表格识别（SLANet）+ 公式识别 → `save_to_word()` 直出 docx，**结构级还原**（标题层级/表格/段落顺序正确）
  - 复杂版式（多栏、密集表格、公式）可选 PaddleOCR-VL 端到端解析
- 能力：表格转 Word 原生表格、图片区域裁剪嵌入、阅读顺序还原、批量处理
- 实现要点：PaddleOCR 运行时做进 AI 推理 sidecar（与 FunASR 共用）；转换结果可一键送入 3.3 公文排版流水线（扫描件 → Word → 规范化一条龙）；Apache-2.0 商用无限制
- 边界说明：OCR 对扫描件做不到像素级还原，定位是"结构规范、可直接编辑"，配合排版技能达到交付质量

---

## 4. 交付形态

| 形态 | 说明 | 硬件参考 |
|---|---|---|
| 单机版 | Electron 桌面客户端，内置音频采集，个人使用 | RTX 4060/4070 级，16GB 显存，跑 8B~14B + FunASR |
| 内网服务器版 | 服务端推理 + 多人 Web 端，单位统一采购 | 单卡 4090/910B 级，跑 32B，10~50 并发 |

---

## 5. 开发顺序（里程碑）

| 阶段 | 内容 | 出口标准 |
|---|---|---|
| P0 底座接入 | agent-core 挂三技能骨架；活动栏加 PPT / 纪要 / 排版三按钮；统一 LLM 接口封装 | 三面板可点开、空流程跑通 |
| P1 PPT 技能 | 接入 ppt-master 流水线，源材料→原生 pptx | 一条"主题→可编辑 PPTX"链路跑通 |
| P1.5 公文排版 | 接入 Word-Formatter-Pro `doc-format` Skill；自研军标规则层与密级标识注入 | 国标公文排版跑通 + 一份军标样例验收 |
| P1.6 文档转换 | pdf2docx 电子版直转 + PP-StructureV3 扫描件转 Word + 排版流水线串联 | 扫描 PDF→Word→公文规范 一条链路跑通 |
| P2 纪要核心 | 系统音频采集 + FunASR 离线转写 + LLM 结构化纪要 + 导出 | 一场会议录音→双语转写+纪要+导出 |
| P3 纪要增强 | 实时字幕 + 双语翻译 + 声纹分离 + 同传 | 边听边出字幕与纪要、说话人区分 |
| P4 产品化 | 授权管理、审计日志、安装包、离线模型平替与效果回归 | 可交付试点单位 |

优先级依据：PPT 链路现成、演示效果强，先出可卖样；公文排版复用成本最低（现成 Skill + 信创已验证），P1.5 顺手拿下；文档转换紧随其后（与排版天然串联、sidecar 与纪要共用）；纪要核心（转写+摘要）是刚需钩子；实时字幕/同传/声纹是体验增强；离线模型平替在军工交付前完成。

---

## 6. 风险与应对

| 风险 | 应对 |
|---|---|
| 离线 ASR 实时性不足（本地模型延迟） | 分段流式 + GPU 推理；macOS 26 式"先粗后精"二次校对 |
| 同传音色克隆离线难 | P3 先用内置 TTS 音色，音色克隆后置；无 GPU 时降级 |
| 音频采集跨平台差异大 | Win WASAPI loopback / Mac BlackHole / Linux PulseAudio 分别实现，先打 Windows |
| ppt-master token 消耗高 | 大上下文模型 + Quick 模式；按页分批 |
| 云端 API 无法进入涉密内网 | 模型层第一天起统一接口封装；云端仅演示与民品验证，P4 前完成本地平替与回归 |
| 本地小模型纪要/翻译质量不如云端 | few-shot + 规则后处理；预留客户算力分级部署 |
| 公文排版字体版权 | 方正小标宋等字体需客户自行安装；工具不捆绑字体，文档中说明 |
| GJB 格式细节繁多 | 与 1~2 家研究所共建格式样本库，按文种逐个验收 |
| 扫描件 OCR 还原度不达预期 | 定位为"结构规范可编辑"而非像素还原；复杂版式上 PaddleOCR-VL；转后接排版清洗 |
| PaddleOCR/FunASR 运行时体积大 | 合并为单一 AI 推理 sidecar，按需下载；CPU 环境降级策略 |
| 军工采购周期长、需资质 | 先打民品/配套企业；与有资质集成商联合投标 |

---

## 7. 待决策项

1. 音频采集平台优先级：建议 Windows 先行（军工终端以 Win 为主）
2. 同传翻译是否 P3 必做，还是先交付"纪要+字幕"、同传留 P4
3. 公文排版深度：P1.5 只做国标复用，还是同步做军标规则层（建议先跑通国标复用、军标规则按文种逐个加）
4. 首个试点客户渠道：自有关系 / 集成商合作？
5. 底座是否直接沿用 VibeCoding 当前分支，还是抽独立办公内核
