"""Limits for one investigation: total tool calls, real write actions and time."""
import time

WRITE_TOOLS = {"rollback_deploy", "restart_service"}


class BudgetExceeded(Exception):
    pass


class Budget:
    def __init__(self, max_tool_calls: int = 15, max_write_actions: int = 1, max_seconds: int = 300):
        self.max_tool_calls = max_tool_calls
        self.max_write_actions = max_write_actions
        self.max_seconds = max_seconds
        self.tool_calls = 0
        self.write_actions = 0
        self.started = time.monotonic()

    def charge(self, tool: str, args: dict | None = None):
        """Call before every tool call. Raises BudgetExceeded when a limit is hit."""
        args = args or {}
        if time.monotonic() - self.started > self.max_seconds:
            raise BudgetExceeded(f"time limit of {self.max_seconds}s reached")
        if self.tool_calls >= self.max_tool_calls:
            raise BudgetExceeded(f"limit of {self.max_tool_calls} tool calls reached")
        if tool in WRITE_TOOLS and args.get("confirm"):
            if self.write_actions >= self.max_write_actions:
                raise BudgetExceeded(f"limit of {self.max_write_actions} write action(s) reached")
            self.write_actions += 1
        self.tool_calls += 1

    def summary(self) -> dict:
        return {"tool_calls": self.tool_calls, "write_actions": self.write_actions,
                "seconds": round(time.monotonic() - self.started, 1)}