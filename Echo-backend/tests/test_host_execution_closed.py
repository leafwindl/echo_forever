import unittest
from unittest.mock import AsyncMock, patch

from features.agent.domain.tools import ToolExecutionContext, ToolRegistry
from features.agent.infrastructure.tools.computer_tools import register_computer_tools


class HostExecutionClosedTests(unittest.IsolatedAsyncioTestCase):
    async def test_unbridged_host_actions_fail_before_dispatch(self):
        registry = ToolRegistry()
        register_computer_tools(registry)
        context = ToolExecutionContext(user_id="u1", conversation_id="c1")
        with patch(
            "features.agent.infrastructure.tools.computer_tools.run_desktop_command",
            new=AsyncMock(),
        ) as remote:
            for name in (
                "computer_click",
                "computer_type",
                "computer_key",
                "computer_exec",
                "computer_launch",
            ):
                definition = registry.get(name)
                self.assertIsNotNone(definition)
                result = await definition.handler(context, None)
                self.assertEqual(result.status.value, "failed")
                self.assertEqual(result.error_code, "host_execution_requires_broker")
            remote.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
