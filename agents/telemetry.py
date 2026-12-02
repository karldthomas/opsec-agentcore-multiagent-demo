"""Telemetry specialist backed by the role-scoped Harness session.

The class is a convenience constructor. The shared `AgentSession` implements
the invocation behavior; this module only fixes the role key.
"""

from .session import AgentSession


class TelemetryAgent(AgentSession):
    """Bind a session to the `telemetry-agent` role."""

    def __init__(self, client) -> None:
        super().__init__(client, "telemetry-agent")
