"""Agent / Skill / 扩展的本地分发（M35-C）。

默认关闭；宿主只在 `VIBE_DISTRIBUTION=1` 时暴露端点与界面入口。所有能力
完全离线可用，只依赖标准库。
"""

from .bundle import build_package, package_summary, read_package
from .errors import DistributionError
from .service import DistributionService

__all__ = [
    "DistributionError",
    "DistributionService",
    "build_package",
    "package_summary",
    "read_package",
]
