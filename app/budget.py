"""一次任务共享同一个单调时钟。模型和工具不得耗尽保存、发布及写回失败状态的时间。"""
from time import monotonic

HARD_LIMIT = 1200
SOFT_LIMIT = HARD_LIMIT - 30
PUBLISH_RESERVE = 90


class BudgetExceeded(Exception):
    """耗尽时间时保留断点，由当前版本的重试继续。"""


class Budget:
    def __init__(self):
        self.deadline = monotonic() + SOFT_LIMIT
        self.reserve = PUBLISH_RESERVE

    def start_publish(self):
        self.reserve = 0

    def timeout(self, limit):
        # 预留由任务阶段决定，鉴权、翻页和重试无需分别声明所属阶段。
        left = self.deadline - monotonic() - self.reserve
        if left < 1:
            raise BudgetExceeded
        return min(limit, left)
