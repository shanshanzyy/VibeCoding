<#
Vibe 办公套件 · 离线交付打包脚本（P4）

产出目录结构：
  <OutDir>\
    app\agent-core\           核心底座源码（零依赖）
    app\office-sidecar\       AI 推理 sidecar（含 .venv：paddle/paddlex/pdf2docx/python-docx）
    app\Word-Formatter-Pro\   公文排版引擎
    app\ppt-master-main\      PPT 生成流水线（svg→pptx 脚本，subprocess 调用）
    runtime\python310\        Python 运行时（含 funasr/torch/pyaudiowpatch，服务端与语音 worker 用它）
    models\paddlex\           OCR/版面模型缓存（PP-StructureV3 全家桶，~3.1GB）
    models\modelscope\        语音模型缓存（Paraformer 离线+流式/VAD/标点/CAM++ 声纹，~2.3GB）
    start.bat                 一键启动（首次自动布模型缓存 + 门控全开）
    verify-package.ps1        打包完整性校验
    README-部署说明.md         交付文档

用法：
  powershell -ExecutionPolicy Bypass -File build-offline-package.ps1 [-OutDir <路径>] [-SkipModels] [-SkipRuntime]
#>
param(
  [string]$OutDir = "",
  [switch]$SkipModels,
  [switch]$SkipRuntime
)
$ErrorActionPreference = "Stop"

# 脚本位于 <仓库>\AI办公\ 下：用脚本自身位置推导仓库根，换盘/换机器无需改路径
$AiRoot       = $PSScriptRoot
$RepoRoot     = Split-Path -Parent $AiRoot
$AgentCore    = Join-Path $RepoRoot "packages\agent-core"
$Sidecar      = Join-Path $AiRoot "office-sidecar"
$Wfp          = Join-Path $AiRoot "Word-Formatter-Pro"
$PptMaster    = Join-Path $AiRoot "ppt-master-main"
if (-not $OutDir) { $OutDir = Join-Path $AiRoot "dist\vibe-office-suite" }
$PyHome       = "C:\Program Files\Python310"
$PaddlexCache = "C:\Users\Administrator\.paddlex\official_models"
$MsCache      = "C:\Users\Administrator\.cache\modelscope"

function Copy-Mirror {
  param([string]$Src, [string]$Dst, [string[]]$Xd = @())
  if (-not (Test-Path $Src)) { throw "源不存在：$Src" }
  $ra = @($Src, $Dst, "/E", "/NFL", "/NDL", "/NJH", "/NJS", "/NP", "/R:1", "/W:1")
  if ($Xd.Count) { $ra += @("/XD") + $Xd }
  robocopy @ra | Out-Null
  if ($LASTEXITCODE -ge 8) { throw "robocopy 失败（$Src -> $Dst）：code=$LASTEXITCODE" }
  $global:LASTEXITCODE = 0
  "  done: $Dst"
}

"=== Vibe 办公套件离线打包 -> $OutDir ==="
New-Item -ItemType Directory -Force -Path $OutDir, "$OutDir\app", "$OutDir\runtime", "$OutDir\models" | Out-Null

"[1/7] 核心底座源码"
Copy-Mirror $AgentCore "$OutDir\app\agent-core" @(
  (Join-Path $AgentCore ".git"), "__pycache__", ".pytest_cache", "node_modules", ".venv", "dist", "build", "*.egg-info", ".trae"
)

"[2/7] 公文排版引擎（Word-Formatter-Pro）"
Copy-Mirror $Wfp "$OutDir\app\Word-Formatter-Pro" @((Join-Path $Wfp ".git"), "__pycache__")

"[3/7] PPT 生成流水线（ppt-master）"
Copy-Mirror $PptMaster "$OutDir\app\ppt-master-main" @((Join-Path $PptMaster ".git"), "__pycache__")

"[4/7] AI 推理 sidecar（含 .venv，约 1.1GB）"
Copy-Mirror $Sidecar "$OutDir\app\office-sidecar" @("__pycache__")

"[5/7] Python 运行时（funasr/torch/pyaudiowpatch，约 4.2GB）"
if ($SkipRuntime) { "  skipped (-SkipRuntime)" } else { Copy-Mirror $PyHome "$OutDir\runtime\python310" @("__pycache__") }

"[6/7] 模型缓存（paddlex ~3.1GB + modelscope ~2.3GB）"
if ($SkipModels) { "  skipped (-SkipModels)" } else {
  Copy-Mirror $PaddlexCache "$OutDir\models\paddlex"
  Copy-Mirror $MsCache "$OutDir\models\modelscope"
}

"[7/7] 生成 start.bat / verify-package.ps1 / README"
$root = "%~dp0"
$startBat = @"
@echo off
chcp 65001 >nul
setlocal
set ROOT=$root

rem -- 首次运行：把模型缓存布到用户目录（PaddleX / ModelScope 走固定缓存路径） --
if not exist "%USERPROFILE%\.paddlex\official_models\PP-OCRv5_server_rec" (
  echo [setup] 部署 OCR 模型缓存（约 3.1GB，仅首次）...
  robocopy "%ROOT%models\paddlex" "%USERPROFILE%\.paddlex\official_models" /E /NFL /NDL /NJH /NJS >nul
)
if not exist "%USERPROFILE%\.cache\modelscope\hub\models\iic\speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-pytorch" (
  echo [setup] 部署语音模型缓存（约 2.3GB，仅首次）...
  robocopy "%ROOT%models\modelscope" "%USERPROFILE%\.cache\modelscope" /E /NFL /NDL /NJH /NJS >nul
)

rem -- venv 重定位：把 sidecar .venv 的基座指向包内 runtime（目录整体搬移后仍可用） --
set VCFG=%ROOT%app\office-sidecar\.venv\pyvenv.cfg
if exist "%ROOT%app\office-sidecar\.venv\Scripts\python.exe" (
  > "%VCFG%" echo home = %ROOT%runtime\python310
  >>"%VCFG%" echo include-system-site-packages = false
  >>"%VCFG%" echo version = 3.10.11
)

rem -- 运行环境与功能门控（涉密环境请按需收窄） --
set PYTHONPATH=%ROOT%app\agent-core
set VIBE_SIDECAR_DIR=%ROOT%app\office-sidecar
set VIBE_WFP_DIR=%ROOT%app\Word-Formatter-Pro\skills\doc-format\scripts
set PPT_MASTER_SKILL_DIR=%ROOT%app\ppt-master-main\skills\ppt-master
set VIBE_PPT=1
set VIBE_MEETING=1
set VIBE_DOCFORMAT=1
set VIBE_CONVERT=1
set VIBE_GJB=1
set VIBE_SECRET=1
set VIBE_QUIZ=1
set VIBE_PROOF=1
rem -- 在线搜索（免密钥 Bing HTML；涉密内网请把 VIBE_WEB 置 0） --
set VIBE_WEB=1
set VIBE_WEB_SEARCH=bing
if "%VIBE_WORKSPACE%"=="" set VIBE_WORKSPACE=%ROOT%workspace
if not exist "%VIBE_WORKSPACE%" mkdir "%VIBE_WORKSPACE%"

echo [start] 正在启动本地服务（浏览器将自动打开，含鉴权 token）...
"%ROOT%runtime\python310\python.exe" -m agent_core.host --workspace "%VIBE_WORKSPACE%" %*
pause
"@
[System.IO.File]::WriteAllText("$OutDir\start.bat", $startBat, [System.Text.Encoding]::GetEncoding("gb2312"))

$verifyPs = @'
# 打包完整性校验：关键文件 / 模型 / 依赖 import 三层检查
$ROOT = Split-Path -Parent $MyInvocation.MyCommand.Path
$fail = 0
function Check([string]$name, [bool]$cond) {
  if ($cond) { "PASS  $name" } else { "FAIL  $name"; $script:fail++ }
}
Check "agent-core 入口"   (Test-Path "$ROOT\app\agent-core\agent_core\host\server.py")
Check "meeting_worker"    (Test-Path "$ROOT\app\office-sidecar\meeting_worker.py")
Check "livecap_worker"    (Test-Path "$ROOT\app\office-sidecar\livecap_worker.py")
Check "convert_worker"    (Test-Path "$ROOT\app\office-sidecar\convert_worker.py")
Check "gjb_worker"        (Test-Path "$ROOT\app\office-sidecar\gjb_worker.py")
Check "wfp_cli"           (Test-Path "$ROOT\app\Word-Formatter-Pro\skills\doc-format\scripts\wfp_cli.py")
Check "ppt-master 脚本"    (Test-Path "$ROOT\app\ppt-master-main\skills\ppt-master\scripts\project_manager.py")
Check "runtime python"    (Test-Path "$ROOT\runtime\python310\python.exe")
Check "venv python"       (Test-Path "$ROOT\app\office-sidecar\.venv\Scripts\python.exe")
$msi = "$ROOT\models\modelscope\hub\models"
Check "Paraformer 离线模型" (Test-Path "$msi\iic\speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-pytorch")
Check "Paraformer 流式模型" (Test-Path "$msi\iic\speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-online")
Check "VAD 模型"           (Test-Path "$msi\iic\speech_fsmn_vad_zh-cn-16k-common-pytorch")
Check "标点模型"           (Test-Path "$msi\iic\punc_ct-transformer_zh-cn-common-vocab272727-pytorch")
Check "声纹分离模型"        (Test-Path "$msi\iic\speech_campplus_speaker-diarization_common")
Check "CAM++ 声纹子模型"    (Test-Path "$msi\damo\speech_campplus_sv_zh-cn_16k-common")
Check "PP-OCRv5 检测模型"   (Test-Path "$ROOT\models\paddlex\PP-OCRv5_server_det")
Check "PP-StructureV3 版面模型" (Test-Path "$ROOT\models\paddlex\PP-DocLayout_plus-L")
& "$ROOT\runtime\python310\python.exe" -c "import funasr, torch, soundfile, numpy, modelscope, sklearn, pyaudiowpatch" 2>$null
Check "runtime 依赖 import (funasr/torch/sklearn/pyaudiowpatch)" ($LASTEXITCODE -eq 0)
& "$ROOT\app\office-sidecar\.venv\Scripts\python.exe" -c "import paddle, paddlex, pdf2docx, docx" 2>$null
Check "venv 依赖 import (paddle/paddlex/pdf2docx/python-docx)" ($LASTEXITCODE -eq 0)
"----"
if ($fail) { "RESULT: $fail 项未通过" } else { "RESULT: 全部通过" }
exit ([int][bool]$fail)
'@
[System.IO.File]::WriteAllText("$OutDir\verify-package.ps1", $verifyPs, (New-Object System.Text.UTF8Encoding $true))

$readme = @'
# Vibe 办公套件 · 离线部署说明

纯本地部署的军工办公 AI 套件：智能 PPT 生成 / 智能会议纪要（转写+双语纪要+声纹分离+实时字幕）/
公文排版 / 文档转换（PDF·图片→Word）/ 军标排版 / 涉密审查 / AI 出题。全部数据不出本机。

## 系统要求
- Windows 10/10 64 位（x64），已装 Visual C++ 2015-2022 运行库
- 内存 ≥ 16GB（OCR 大版面文档峰值较高）；磁盘 ≥ 15GB
- CPU 可跑（默认 CPU 推理）；有 NVIDIA GPU 更快（可选，装 CUDA 版 paddle/torch）

## 快速开始
1. 把整个 `vibe-office-suite` 目录拷贝到目标机（U 盘/内网分发均可）
2. 双击 `start.bat`
   - 首次启动自动把模型缓存布到 `%USERPROFILE%\.paddlex` 与 `%USERPROFILE%\.cache\modelscope`（约 5.4GB，仅一次）
   - 浏览器自动打开本地服务地址（含鉴权 token），左侧活动栏进入各办公面板
3. 校验包完整性：`powershell -ExecutionPolicy Bypass -File verify-package.ps1`

## 模型与耗时参考（CPU）
| 功能 | 模型 | 参考耗时 |
|---|---|---|
| 离线转写 | Paraformer-large + VAD + 标点 | ≈ 音频时长 / 2 |
| 声纹分离 | CAM++ diarization + HDBSCAN | 64s 音频约 1-2 分钟 |
| 实时字幕 | Paraformer 流式（600ms 块） | 秒级出字 |
| 扫描件 OCR | PP-StructureV3 | ≈ 110s/页 |
| 电子 PDF 直转 | pdf2docx | 秒级 |

## 功能门控
start.bat 默认全开。涉密环境按需收窄：把对应 `set VIBE_XXX=1` 改为 `0` 或删除该行
（PPT / MEETING / DOCFORMAT / CONVERT / GJB / SECRET / QUIZ / PROOF / WEB），门控关闭时对应接口返回 400。
在线搜索（VIBE_WEB）默认走免密钥的 Bing 网页检索，需可访问外网；纯内网环境请置 0，
或改 `VIBE_WEB_SEARCH=searxng` + `VIBE_WEB_SEARCH_URL=<内网 SearXNG 地址>`。

## 常见问题
- **字体**：公文/军标排版依赖方正小标宋、仿宋_GB2312 等字体，本包不含字体文件，需目标机自行安装。
- **端口**：服务默认自动分配端口，地址见 start.bat 窗口输出（VIBE_URL / 界面地址行）。
- **模型缺失**：若提示找不到模型，确认 `%USERPROFILE%\.paddlex\official_models` 与
  `%USERPROFILE%\.cache\modelscope` 已由首次启动布好，或手动 robocopy `models\*` 过去。
- **实时字幕无声音**：系统音频模式走 WASAPI loopback（无需开启“立体声混音”）；
  若目标机禁用环回采集，切“麦克风”源。
- **杀软误报**：包内含 python.exe 与大量 pyd，建议将套件目录加入白名单。

## 目录结构
```
vibe-office-suite\
  app\agent-core\           核心底座（零依赖，纯标准库）
  app\office-sidecar\       AI 推理 sidecar（.venv 含 paddle/paddlex/pdf2docx/python-docx）
  app\Word-Formatter-Pro\   公文排版引擎
  app\ppt-master-main\      PPT 生成流水线（svg→pptx）
  runtime\python310\        Python 运行时（服务端 + 语音 worker）
  models\paddlex\           OCR 模型缓存
  models\modelscope\        语音模型缓存
  start.bat / verify-package.ps1 / README-部署说明.md
```
'@
[System.IO.File]::WriteAllText("$OutDir\README-部署说明.md", $readme, (New-Object System.Text.UTF8Encoding $false))

$total = (Get-ChildItem -Recurse $OutDir -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
"=== 打包完成：$OutDir（共 {0:N1} GB）===" -f ($total / 1GB)
"    下一步：powershell -ExecutionPolicy Bypass -File `"$OutDir\verify-package.ps1`""
