"""治理面任务下发（D2）：客户端轮询领取 → 只读池执行 → 回报状态。"""

from .poller import TaskDispatcher

__all__ = ["TaskDispatcher"]
