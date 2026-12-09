"""The ToolContext that tests of execute_tool pass when who is calling does not matter."""

from app.agent.context import ToolContext

CHAT_CTX = ToolContext(actor="chat", session_id=None, run_id=None, interactive=True)
