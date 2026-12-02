"""Application-side AgentCore Harness adapters and role definitions.

The package owns role-scoped invocation and output normalization. Workflow
coordination, Gateway tool dispatch, evidence persistence, and AWS resource
provisioning remain in their respective packages.
"""

# Keep the public surface small: callers normally need the client, context,
# result types, and the static role registry rather than implementation details.
from .harness import (
    AgentCoreHarnessClient,
    HarnessEvent,
    HarnessInvocationError,
    HarnessInvocationResult,
    InvocationContext,
)
from .roles import AGENT_ROLES, AgentRole

__all__ = [
    "AGENT_ROLES",
    "AgentCoreHarnessClient",
    "AgentRole",
    "HarnessEvent",
    "HarnessInvocationError",
    "HarnessInvocationResult",
    "InvocationContext",
]
