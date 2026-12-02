# OpsFusion

OpsFusion is a synthetic cloud-incident investigation console built with
[Amazon Bedrock AgentCore](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/).
It demonstrates how role-scoped agents collect
evidence from an operational environment, compare observations, and produce a
reviewable analysis.

All scenarios, telemetry, deployments, orders, customers, and runbooks are
synthetic. The current implementation stops at **Analysis complete**. It does
not approve, remediate, recover, or otherwise change simulator state.

## The problem this demonstrates

OpsFusion models a fictional multi-tenant SaaS order-processing platform. An
incident investigator must correlate service health, application logs,
deployments, database pressure, queue depth, order processing, and customer
impact without receiving the simulator's hidden answer.

The primary scenario is `INC-2048`, an order-processing degradation for the
synthetic `acme-retail` tenant. The agent-facing observations include:

- API error rate rising from `0.3%` to `18.7%`.
- Database connections reaching the configured maximum of `500`.
- A queue depth of `42,800` messages and delayed order processing.
- A deployment of `orders-service-v2.7.0` that changed the connection-pool
  setting from `100` to `500`.
- Evidence that quantifies customer impact without exposing hidden scenario
  truth.

The investigation objective is deliberately open-ended:

> Investigate `INC-2048`, identify the likely root cause, and determine
> customer impact from the available evidence.

The model must connect observations into facts, relationships, and hypotheses,
then cite the evidence IDs that support them. The deterministic evaluator can
compare the finished analysis with hidden scenario truth after the run, but the
truth is not available through agent-facing tools.

## What the demonstration teaches

The project separates the agentic loop from the application workflow:

| Concept | What it means in OpsFusion | Implementation |
| --- | --- | --- |
| Agentic loop | The model chooses an authorized tool, reads its result, decides whether another turn is needed, and stops. AWS describes this managed orchestration layer in the [AgentCore Harness guide](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness.html). | AgentCore Harness through [`agents/harness.py`](agents/harness.py) |
| Workflow loop | The application starts stages, runs specialists in parallel, persists evidence, handles follow-ups, and completes the analysis. AWS describes the state-machine model in the [Step Functions state-machine guide](https://docs.aws.amazon.com/step-functions/latest/dg/concepts-statemachines.html). | [`workflow/durable.py`](workflow/durable.py) and [`workflow/local.py`](workflow/local.py) |
| Tool boundary | Agents receive scoped observations through typed, read-only operations exposed through [AgentCore Gateway](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-core-concepts.html). | [`gateway/tool_catalog.py`](gateway/tool_catalog.py) and [`gateway/lambda_handler.py`](gateway/lambda_handler.py) |
| Evidence boundary | Findings cite run-scoped records; raw model text is not treated as authoritative state. | [`evidence/`](evidence/) and [`agents/output.py`](agents/output.py) |
| Evaluation boundary | Independent checks inspect hidden truth and simulator state after analysis. | [`evaluation/`](evaluation/) |

The application owns the outer loop. Harness owns the inner model and tool
loop. [Step Functions](https://docs.aws.amazon.com/step-functions/latest/dg/concepts-statemachines.html)
supplies a durable stage boundary in the deployed path; it does not reimplement
model reasoning or tool selection.

## Concepts and engineering patterns

The AWS [Agentic AI patterns and workflows guide](https://docs.aws.amazon.com/prescriptive-guidance/latest/agentic-ai-patterns/introduction.html)
describes agent systems in terms of how they perceive, reason, act, learn, and
coordinate. OpsFusion uses the same vocabulary while keeping the active system
read-only and making the application boundaries explicit:

| Practice | Conceptual reference | How OpsFusion implements it |
| --- | --- | --- |
| Agentic loop | The [AgentCore Harness guide](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness.html) describes the repeated model, tool-selection, tool-result, context, and stopping loop. | AgentCore owns the inner loop; [`agents/harness.py`](agents/harness.py) supplies role configuration and normalizes the stream. |
| Multi-agent collaboration | AWS distinguishes adaptive [multi-agent collaboration](https://docs.aws.amazon.com/prescriptive-guidance/latest/agentic-ai-patterns/multi-agent-collaboration.html) from centrally coordinated [workflow agents](https://docs.aws.amazon.com/prescriptive-guidance/latest/agentic-ai-patterns/workflow-orchestration-agents.html). | OpsFusion uses a hybrid workflow pattern: an application coordinator runs three specialists in parallel, then an Orchestrator Harness session reconciles their evidence. |
| Tool use | The [Amazon Bedrock tool-use guide](https://docs.aws.amazon.com/bedrock/latest/userguide/tool-use.html) explains how a model requests a tool and how an application or managed service executes and returns the result. | AgentCore Gateway exposes the typed read-only catalog; `AgentSession` materializes the exact calls behind cited evidence. |
| Structured output | [Bedrock structured outputs](https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html) explain schema-constrained JSON for reliable downstream processing. | [`agents/output.py`](agents/output.py) validates the finding contract, rejects hidden fields, normalizes small shorthand forms, and allows one bounded repair turn. |
| Durable orchestration | [Step Functions state machines](https://docs.aws.amazon.com/step-functions/latest/dg/concepts-statemachines.html) model event-driven workflows with explicit states, tasks, parallel branches, and retries. | [`workflow/durable.py`](workflow/durable.py) persists checkpoints and follow-ups; the deployed state machine adds a replay-safe stage boundary. |
| Context and memory | [AgentCore Memory](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/memory-types.html) distinguishes short-term interaction context from longer-lived extracted records. | AgentCore Memory provides Harness context, while DynamoDB `EvidenceStore` remains the authoritative source for run findings and workflow state. |
| Traceability | [AgentCore observability](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/observability-telemetry.html) defines sessions, traces, and spans for inspecting agent execution. | Harness events, request IDs, trace IDs, tool calls, and workflow events are normalized and persisted without exposing private model reasoning. |
| Evaluation | [AgentCore Evaluations](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/evaluations.html) describes automated assessment of agent and tool performance. | OpsFusion uses a repository-owned deterministic evaluator that compares evidence quality and simulator state with hidden scenario truth after analysis. |
| Policy and least privilege | [AgentCore Policy](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy.html) describes deterministic Gateway-side authorization using Cedar policies. | Static role allow-lists, catalog checks, IAM, and the CloudFormation-managed Gateway policy restrict the active tool surface to 18 read-only actions. |

These references describe general AWS patterns. The implementation column is the
source of truth for what this repository actually runs. For example, the repo
does not use the Bedrock Agents supervisor API, and its evaluator is not the
managed AgentCore Evaluations service.

### Investigation flow

```mermaid
flowchart LR
    Operator["Operator objective"] --> API["apps/api/app.py"]
    API --> Durable["DurableInvestigationWorkflow"]
    Durable --> Coordinator["InvestigationCoordinator"]
    Coordinator --> Specialist["Telemetry, Change, and Data sessions"]
    Specialist --> Session["AgentSession"]
    Session --> Harness["AgentCore Harness"]
    Harness --> Gateway["AgentCore Gateway"]
    Gateway --> Catalog["ToolCatalog"]
    Catalog --> Simulator["Synthetic observations"]
    Session --> Evidence["EvidenceStore"]
    Durable --> Reconcile["Orchestrator reconciliation"]
    Reconcile --> Evidence
    Evidence --> Evaluate["Deterministic evaluation"]
```

The current lifecycle is:

1. Initialize a run and bind it to a tenant, actor, scenario, and objective.
2. Run the Telemetry, Change, and Data specialist sessions concurrently.
3. Materialize their read-only tool observations into the evidence workspace.
4. Ask the Orchestrator session to reconcile findings and identify material
   evidence gaps.
5. Run bounded, read-only follow-up investigations when necessary.
6. Save an `analysis_complete` checkpoint with `read_only_mode: true`.
7. Run independent evaluation checks without exposing hidden truth to agents.

## How to explore the console

The console is an invite-only operator surface for the synthetic environment.
The walkthrough follows the same order as an investigation.

### 1. Sign in and choose a scenario

Select an incident and review its symptoms and objective before starting.

![OpsFusion operator sign-in](images/operator-sign-in.png)

![Synthetic incident selection and scenario brief](images/scenario-selection.png)

### 2. See the investigation team

The overview shows the incident context and the four role-scoped sessions:
Telemetry, Change, Data, and the Orchestrator.

![Incident health and participating agents](images/incident-health-and-agents.png)

### 3. Inspect role configuration

Selecting an agent exposes its configured skills, allowed tool names, Harness
session metadata, and authority boundary. Role configuration comes from
[`agents/roles.py`](agents/roles.py); runtime authorization remains in the
Gateway and application boundaries.

![Agent skill, tools, and authority details](images/agent-skill-tools-authority.png)

### 4. Follow the agentic loop

The live trace makes the inner Harness loop observable through event metadata:
the objective, tool request, observation, evidence ID, and next turn. It does
not expose private model reasoning, and the simulator remains unchanged.

![Live read-only investigation trace](images/live-investigation-trace.png)

### 5. Connect tools to evidence

The tool-call view connects an agent question to the Gateway operation, status,
observation, and evidence record used by the final finding.

![Tool calls, observations, and evidence IDs](images/tool-call-observations.png)

### 6. Read the completed analysis

The activity view shows structured findings, hypotheses, follow-up questions,
and cited evidence after the workflow reaches its read-only completion state.

![Completed evidence-grounded analysis](images/analysis-complete-activity.png)

### 7. Review independent evaluation

The evaluator checks evidence citations, causal coverage, hidden-state
separation, and unchanged simulator state outside the agent reasoning loop.

![Read-only analysis evaluation](images/analysis-evaluation.png)

## Run locally

Prerequisites:

- Python 3.12 or later with the dependencies in `requirements.txt`.
- Node.js and npm if you want to build or test the web console.
- AWS credentials are only required for the deployed AgentCore path.

Run the Python contract suite from the repository root:

```bash
python3 -m pytest -q
```

Without `OPSFUSION_HARNESS_ARN`, the API uses the deterministic
`LocalStubClient`, which makes the local path repeatable without model calls or
AWS credentials. With a Harness ARN, the API constructs the managed
`AgentCoreHarnessClient` and uses the deployed Gateway when
`OPSFUSION_GATEWAY_ARN` is present.

## Deploy to AWS

See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for prerequisites, preflight
checks, the manifest-defined stack graph, targeted retries, Registry
governance, and Cognito bootstrap.

The normal entry point is the repository wrapper around the manifest-driven
Python orchestrator:

```bash
export AWS_PROFILE=your-aws-profile
export AWS_REGION=us-east-1

./deploy-all.sh \
  --environment dev \
  --release-id YYYYMMDD-opsfusion \
  --profile "$AWS_PROFILE" \
  --region "$AWS_REGION" \
  --resolve-s3
```

Use `--plan` for a non-mutating preflight. The deployment runs every stack
through the [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/what-is-sam-overview.html)
adapter. AWS SAM extends and transforms
[CloudFormation](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/Welcome.html),
while `04-agentcore` declares the Gateway, Harness, Memory, Policy Engine, and
read-only Policy through CloudFormation resources.
Do not commit credentials, generated deployment context, or environment-
specific CloudFormation outputs.

## AgentCore services and application boundaries

| Service or feature | How OpsFusion uses it |
| --- | --- |
| [AgentCore Harness](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness.html) | Runs model reasoning, tool selection, iteration, streaming, and stopping for each role. |
| [AgentCore Gateway](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-core-concepts.html) | Exposes the synthetic operational tools through an MCP boundary with IAM authorization. |
| Gateway target and [AWS Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html) | Routes tool requests to the read-only Lambda adapter and typed `ToolCatalog`. |
| [AgentCore Policy](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy.html) | Enforces the Gateway's 18 read-only actions in `ENFORCE` mode with a Gateway-scoped Cedar policy. |
| [AgentCore Memory](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/memory.html) | Provides summary-oriented Harness context; it is not an authority source for current operational truth. |
| [AWS Agent Registry](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/registry-get-started.html) | Catalogs capabilities and role records for discovery and governance; it is separate from runtime authorization. |
| [AWS Step Functions](https://docs.aws.amazon.com/step-functions/latest/dg/concepts-statemachines.html) | Provides durable workflow stage boundaries and retries; it does not own the inner Harness loop. |
| [Amazon DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Introduction.html) | Stores workflow checkpoints and run-scoped evidence in the deployed path. |
| [Amazon Cognito](https://docs.aws.amazon.com/cognito/latest/developerguide/what-is-amazon-cognito.html) | Authenticates console users and restricts invitations to the `opsfusion-admin` group. |
| Deterministic evaluator | Scores evidence grounding, causal coverage, hidden-state isolation, and unchanged simulator state. |
| [AgentCore Runtime](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-vs-runtime.html) | Not provisioned as a separate application runtime; the managed Harness service owns the agent execution boundary. |

The read-only boundary is enforced in several places. `agents/roles.py`
defines role prompts and intended tool sets. `gateway/tool_catalog.py` checks
the role and input scope. The Gateway policy restricts the cloud tool surface.
The application and workflow expose analysis and evidence operations without
simulator mutation, approval, remediation, recovery, or verification actions.

## Implementation map

Follow the code in the same order as a run:

| Concept | Start here |
| --- | --- |
| Synthetic scenarios and hidden truth | [`simulator/fixtures.py`](simulator/fixtures.py), [`simulator/engine.py`](simulator/engine.py) |
| Role prompts and least-privilege tool sets | [`agents/roles.py`](agents/roles.py) |
| Harness event and invocation adapter | [`agents/harness.py`](agents/harness.py) |
| Evidence materialization and output contract | [`agents/session.py`](agents/session.py), [`agents/output.py`](agents/output.py) |
| Deterministic local execution | [`agents/stub.py`](agents/stub.py) |
| Parallel specialist coordination | [`workflow/local.py`](workflow/local.py) |
| Durable stages, reconciliation, and follow-ups | [`workflow/durable.py`](workflow/durable.py), [`workflow/worker.py`](workflow/worker.py) |
| Tool authorization and dispatch | [`gateway/tool_catalog.py`](gateway/tool_catalog.py), [`gateway/lambda_handler.py`](gateway/lambda_handler.py) |
| Run-scoped evidence and provenance | [`evidence/store.py`](evidence/store.py) |
| Independent evaluation | [`evaluation/deterministic.py`](evaluation/deterministic.py) |
| AgentCore resources and read-only policy | [`infrastructure/cloudformation/stacks/04-agentcore.yaml`](infrastructure/cloudformation/stacks/04-agentcore.yaml) |
| SAM-only deployment workflow | [`cloudformation/orchestrate.py`](cloudformation/orchestrate.py), [`cloudformation/sam_deploy.py`](cloudformation/sam_deploy.py) |

## Further reading

- [`agents/README.md`](agents/README.md) — file-by-file guide to role sessions,
  Harness invocation, local stubs, output parsing, and evidence handling.
- [`TUTORIAL.md`](TUTORIAL.md) — detailed multi-agent architecture, Harness
  loop, Gateway tools, skills, memory, evidence, policy, and implementation
  walkthrough with Mermaid diagrams.
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — concise authority and
  runtime boundaries.
- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) — AWS deployment and access
  operations.
- [`docs/FIVE_MINUTE_WALKTHROUGH.md`](docs/FIVE_MINUTE_WALKTHROUGH.md) —
  operator demonstration script.
- [`CASE_STUDY.md`](CASE_STUDY.md) — business scenario and requirements.
- [`PLAN.md`](PLAN.md) — implementation plan and design context. Some sections
  describe historical or proposed remediation capabilities; the current
  deployed implementation remains analysis-only.

## AI assistance

This case study and its implementation were created with substantial
assistance from AI. AI generated much of the code and helped develop the
accompanying materials, while I directed the architecture, made the design
decisions, and reviewed the results. This project is intended as a tutorial.
