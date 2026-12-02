# Agent sessions and Harness integration

The `agents/` package is the application-side adapter for OpsFusion's
read-only incident analysis. It defines the four role contracts, creates a
role-scoped invocation context, calls either the managed AgentCore Harness or
the deterministic local stub, validates the returned JSON, and makes the
observations behind model citations available to the evidence workspace.

The package does not provision AWS resources, schedule durable workflow
stages, or implement the operational tools. Those responsibilities live in
the CloudFormation deployment, `workflow/`, and `gateway/` respectively.

## Where this package fits

```mermaid
flowchart LR
    API["apps/api/app.py"] --> WF["workflow/durable.py"]
    WF --> COORD["workflow/local.py<br/>InvestigationCoordinator"]
    COORD --> SESSION["agents/session.py<br/>AgentSession"]
    SESSION --> CLIENT{"Execution client"}
    CLIENT --> HARNESS["agents/harness.py<br/>AgentCoreHarnessClient"]
    HARNESS --> AWS["AgentCore Harness"]
    AWS --> GATEWAY["AgentCore Gateway"]
    GATEWAY --> TOOLS["gateway/tool_catalog.py"]
    TOOLS --> EVIDENCE["EvidenceStore"]
    CLIENT --> STUB["agents/stub.py<br/>LocalStubClient"]
    SESSION --> PARSER["agents/output.py<br/>parse_agent_output"]
    PARSER --> EVIDENCE
    ROLES["agents/roles.py<br/>AGENT_ROLES"] --> SESSION
    ROLES --> HARNESS
```

In the deployed application, `06-application` packages the repository root
and runs `apps.api.app`. The application constructs this package's sessions
and receives the Harness and Gateway ARNs as environment variables. The
`04-agentcore` CloudFormation stack provisions those AgentCore resources.

## Request lifecycle

1. `apps/api/app.py` chooses the execution client. A configured
   `OPSFUSION_HARNESS_ARN` selects `AgentCoreHarnessClient`; without it,
   `LocalStubClient` provides deterministic local behavior.
2. The application creates one generic `AgentSession` for each specialist
   (`telemetry-agent`, `change-agent`, and `data-agent`) and one for the
   `orchestrator`.
3. `workflow/local.py` runs the three specialist sessions concurrently. It
   persists their findings and hypotheses into `EvidenceStore`.
4. `AgentSession` resolves an approved Registry record when configured,
   creates an `InvocationContext`, builds a role-specific prompt, and invokes
   the selected client.
5. In cloud mode, the Harness owns model reasoning, tool selection, iteration,
   and stopping. Its Gateway calls reach the read-only operations in
   `gateway/tool_catalog.py`. In local mode, the stub calls that catalog
   directly and returns a predictable response without a model or AWS call.
6. `AgentCoreHarnessClient` converts the streaming response into typed
   `HarnessEvent` values and returns a `HarnessInvocationResult`.
7. `AgentSession` replays the exact read-only tool requests against the same
   authoritative catalog when an evidence store is available. This records
   typed tool responses behind the evidence IDs cited by the model; it is not
   a second reasoning loop.
8. `agents/output.py` parses and validates the bounded JSON contract. A single
   repair invocation is allowed when the model returns malformed output. The
   repair keeps the same role, run, tenant, and actor binding.
9. `workflow/durable.py` checkpoints the investigation, reconciles specialist
   findings with the orchestrator session, runs bounded evidence follow-ups,
   and ends in read-only analysis completion.

## File guide

| File | Responsibility | How it relates to the others |
| --- | --- | --- |
| `__init__.py` | Public package exports for the Harness client, context/result types, and role definitions. | Convenience import surface; it does not create sessions. |
| `roles.py` | Defines `AgentRole`, shared operating rules, skill guidance, and the `AGENT_ROLES` registry. | `session.py` and `harness.py` use it to validate roles, build prompts, and describe allowed tools. |
| `harness.py` | Wraps `InvokeHarness`, creates bound invocation IDs, normalizes stream events, and records bounded metadata. | The production client used by `session.py`; it does not schedule workflow or persist findings. |
| `session.py` | Provides the common role-scoped invocation boundary, evidence materialization, output parsing, and one bounded repair turn. | The main application-facing abstraction used by `workflow/local.py` and `workflow/durable.py`. |
| `output.py` | Parses model text into `ParsedAgentOutput` and enforces the finding, hypothesis, follow-up, and recommendation shape. | Consumed by `session.py` before output is persisted by `workflow/local.py`. |
| `stub.py` | Implements a deterministic `LocalStubClient` for tests and local demos. | Implements the same `invoke` shape expected by `AgentSession`, without replacing cloud Harness behavior. |
| `orchestrator.py` | Convenience facade that starts or reconciles a `DurableInvestigationWorkflow` through an orchestrator role session. | The durable workflow remains the owner of stage transitions and checkpoints. |
| `telemetry.py` | Convenience wrapper that binds `AgentSession` to `telemetry-agent`. | The current API generally constructs `AgentSession` directly, so this wrapper is optional. |
| `change_analysis.py` | Convenience wrapper that binds `AgentSession` to `change-agent`. | Same generic session boundary and role registry as the other specialists. |
| `data_impact.py` | Convenience wrapper that binds `AgentSession` to `data-agent`. | Same generic session boundary and role registry as the other specialists. |

## Role and authorization boundaries

`roles.py` is configuration and prompt guidance. Its tool lists help shape a
role's request, but they are not the AWS authorization boundary. The runtime
enforces access through the following layers:

- `gateway/tool_catalog.py` checks the role, validates scoped inputs, and
  dispatches only the registered read-only operations.
- AgentCore Gateway and its CloudFormation-managed policy restrict the cloud
  tool surface.
- `workflow/` owns evidence writes, checkpoints, retries, and the analysis
  completion boundary.
- The application exposes analysis and evidence routes; it does not expose
  simulator mutation, approval, remediation, or recovery actions.

The raw model response is deliberately not returned by
`HarnessInvocationResult.to_dict()`. The application exposes response size,
events, tool uses, errors, and traces, while `ParsedAgentOutput` exposes only
the bounded structured result.

## Local and cloud execution

The client selection is controlled by `ApplicationRuntime.client()` in
`apps/api/app.py`:

- Without `OPSFUSION_HARNESS_ARN`, the application uses `LocalStubClient`.
  This is useful for tests and the console demo because it does not require
  AWS credentials or model calls.
- With `OPSFUSION_HARNESS_ARN`, the application uses
  `AgentCoreHarnessClient`. `OPSFUSION_GATEWAY_ARN` attaches the deployed
  `opsfusion-simulator` Gateway to the Harness request, and
  `OPSFUSION_REGISTRY_ID` enables approved Registry resolution.

The deployed environment supplies these values from the CloudFormation
outputs and stack parameters. Run `04-agentcore` before `06-application` so
the Harness and Gateway identifiers exist before the API is configured.

## How to trace a change

For a role or prompt change, start with `roles.py`, then inspect
`session.py`, `harness.py`, and the relevant workflow tests. For a tool or
authorization change, inspect `gateway/tool_catalog.py`, the Gateway Lambda
adapter, the `04-agentcore` template, and the role tests. For a workflow or
checkpoint change, start in `workflow/local.py` and `workflow/durable.py`;
the files in this folder should remain focused on one role-scoped invocation.

Run the full contract suite from the repository root with:

```bash
python3 -m pytest -q
```

The tests use fake Harness clients and the local stub, so they do not require
an AWS deployment.
