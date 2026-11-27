"""agent-core 单元测试包。

运行方式（无需安装任何依赖）：
    cd packages/agent-core
    python -m unittest discover -s tests -t .
    # 或
    python -m pytest tests -q

环境隔离：进入测试包时剥离宿主进程继承来的全部 `VIBE_*` 环境变量。
开发机常把这些开关配在系统环境里（远程、预览、索引监听、治理面地址…），
它们会改变内核的默认能力面，让「默认关闭时逐字节不变」「工具清单不变」
这类断言在本地假红，而在 CI（干净环境）里却通过 —— 这正是最难排查的一类。
测试自己需要的开关，一律在用例内显式设置，不再依赖外部环境。
"""

import os

for _key in tuple(os.environ):
    if _key.startswith("VIBE_"):
        os.environ.pop(_key, None)
