"""Database, queue, order, and customer-impact specialist.

This convenience wrapper delegates all invocation and output handling to the
shared `AgentSession` implementation.
"""

from .session import AgentSession


class DataImpactAgent(AgentSession):
    """Bind a session to the `data-agent` role."""

    def __init__(self, client) -> None:
        super().__init__(client, "data-agent")
