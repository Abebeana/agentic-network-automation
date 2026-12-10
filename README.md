# Network Lab

A generic Python application for structured network intent → AI-assisted Ansible variables → Ansible SSH deployment to GNS3 → automated PASS/FAIL checks and Deployment-to-Reachability Time.

Device names, counts, interface layouts, links, addressing, VLANs, routing, ACLs and tests come from the requirements file. The campus network is one editable example. The engine also supports the one-router MVP and unrelated branch topologies.

## Project layout

- `app.py` is the Streamlit entry point, `main.py` is its convenience launcher, and `scripts/manage.py` provides the CLI.
- `nssa/` contains the automation engine and `ui/` contains the web interface.
- `ansible/` contains source playbooks, configuration and templates. Generated inventories, manifests, host variables and rendered configurations are ignored and can be recreated.
- `examples/` contains editable designs; `docs/` contains the [assignment brief](docs/NSSA443-Fall-2026-Project-601.pdf), requirements reference and demonstration guide; `tests/` contains automated checks and fixtures.
- `requirements.yaml` is the active workspace. `.runtime/` contains private runtime state and the local GNS3 installation, not source files.
- `output/` is reserved for reports and presentation assets.

Keep secrets only in the root `.env`. Use `.env.example` as the non-secret template; no nested `private/` configuration is used.

## Run

```bash
uv sync --locked
uv run streamlit run app.py
```

Open http://127.0.0.1:8501. Python 3.12+ is required. Network operations additionally need GNS3, installed licensed Cisco IOS appliance templates, local Docker and a reachable management network. The optional NAT management fabric uses the existing libvirt network; its CIDR must match your host's libvirt network.

This installation uses **GNS3 3.1.0a7** at http://127.0.0.1:3081, with its native MCP service and uBridge 1.3.2. Open GNS3 from the desktop launcher or run `gns3` to use the native 3.1 desktop app; the web interface remains available at the server URL. The app connects exclusively to `http://127.0.0.1:3081/v3`. GNS3 3.1 is an alpha release.

The GNS3 3.1 environment, projects, images, database and private server configuration live in `.runtime/gns3-3.1/`; keep that directory. User services `gns3.service` and `network-lab.service` start the server and app at login. Start GNS3 manually with `scripts/start_gns3.sh` only when its service is stopped. The web username is `admin`; its generated password is stored in the private `.runtime/gns3-3.1/config/gns3_server.conf` file. Installed dependency versions are recorded in `.runtime/gns3-3.1/installed-requirements.txt`.

The **in-app AI assistant** connects directly to GNS3's native MCP service in the app's own environment. Agent orchestration uses a **LangGraph `StateGraph`** with explicit model/guarded-tool nodes, conditional termination, and per-run SQLite checkpoints in `.runtime/langgraph-checkpoints.sqlite`. Provider calls use LangChain's `ChatDeepSeek` and `ChatOpenRouter` integrations with transient model retries; API keys remain runtime-only and are not checkpointed. Open **Requirements → AI assistant** for one conversation covering project discovery, environment inspection, network design, building, configuration, deployment and troubleshooting. It discovers the complete official MCP tool catalog dynamically (currently 78 tools), without a hard-coded subset. Nine additional tools connect it to the app's validated design, Ansible, endpoint-image, preparation, deployment, verification and run-diagnostics workflows. It uses the AI provider/model from Settings. **Settings → Connection → Test MCP** checks this connection independently of Codex.

Ask directly: “What GNS3 projects are available?”, “Open my school lab”, “Inspect the available templates”, or describe an outcome to build or troubleshoot. Project names/IDs can be passed to native tools; omitted project arguments default to the current workspace. Creating/opening a project through chat updates the sidebar's persisted selection and restores that project's saved requirements. The chat can discover and create projects even without an existing selection. Project transitions preserve saved requirements and never copy another project's node bindings into a new lab.

An operation lock covers each agent turn, including nested app workflows. The server API key stays local in `.runtime/gns3-credentials.json`; credential-bearing output is filtered before model calls and private audit records in `.runtime/agent-runs/`. Action history shows actual tool success, failure or uncertain outcomes. Completed changes are not automatically rolled back after a failure.

Agent turns run in a background worker independently of the chat dialog. Every page shows the current activity, elapsed time, and final status, with **Open chat** to return to the conversation. Closing the dialog, navigating, or reconnecting the browser does not cancel the worker. Private activity and conversation records under `.runtime/agent-tasks/` restore the transcript and result after reconnecting. An application restart stops in-memory workers; unfinished records are shown as interrupted, and actions are not automatically replayed. The app also surfaces the last known outcome of older runs from its audit records.

For failure questions, the assistant can read the active project's actual controller-side deployment/verification logs using `inspect_run`, including runs from earlier revisions of the same design. A recorded agent run ID exposes its underlying error and related deployment summary. Arbitrary files, private configuration backups and other projects' logs are excluded. The latest deployment summary is included in each turn's context. MCP keep-alive pings maintain the connection during long app workflows, and nested transport exceptions retain their actual causes. Identical failed requests are not replayed without an intervening successful action; repeated attempts end with the recorded deployment evidence instead of an opaque turn-limit failure.

Design-only requests return validated proposals with review/apply controls. Explicit build/deploy requests can continue through the necessary workflow steps in the same conversation. Native live changes do not automatically rewrite requirements; saved intent should be reconciled before a later Ansible deployment. Only GNS3 3.x server URLs ending in `/v3` are accepted; the REST adapter and native MCP both use this API.

## Use the app

1. Use the project menu at the top of the sidebar: **New**, **Open**, or **Import**. New projects can start blank, use the current design, or use an example. Import YAML/JSON into the active project or create a new one from the file. Opening a project restores its saved requirements; external device configurations are not inferred.
2. In **Requirements**, open **AI assistant** to describe the network and refine it in chat. Review the validated draft, then choose **Use requirements** to save it or **Generate Ansible** to save and continue directly to AI & Artifacts. The chat uses the provider/key/model in Settings. You can also edit Devices, Connections, Routing, Policies, and Checks manually; **Advanced** holds the full YAML/JSON editor and downloads.
3. In **Settings**, choose your AI provider, API key, and model.
4. Ask the assistant to **deploy and verify the current project**, or press **Deploy** on the Deploy page. Both paths automatically select compatible installed IOS appliances, reuse or generate validated configuration, build a missing endpoint image, prepare the topology and SSH access, deploy, and verify. No separate Generate, Apply templates, Build image, or Prepare clicks are required. A template-only change refreshes existing validated artifacts locally without another AI call.
5. **AI & Artifacts** remains available for separately generating, inspecting, and downloading configurations. Deploy prepares the lab automatically: declared Linux hosts currently represented by VPCS are converted to Docker endpoints while retaining their UUIDs, positions and cables. Missing custom endpoint images are fetched by their declared name. Existing IOS devices and unrelated nodes are retained; cable conflicts stop preparation with an error.
6. In **Verification**, select **Run checks** and filter results. **Run Logs** shows only the active project's records.

The sidebar project menu and assistant project open/create actions share the same persisted active workspace. Every page inherits that selection. Unrelated project switching is blocked while an operation is running. Save editor changes before switching.
Project requirements are stored locally in `.runtime/projects/<server-and-project-hash>/requirements.yaml`; the root `requirements.yaml` remains the active copy used by the CLI. Changed copies receive timestamped backups. Switching projects preserves the outgoing saved requirements. Uploading to an existing project requires explicit replacement and preserves the earlier requirements in a backup. Node IDs from another project are cleared on creation or rebinding. Unsaved editor changes must be saved before switching. Generated artifacts use the existing shared output directory and must match the active requirements fingerprint before deployment; regenerate after a switch when prompted. This is a single active workspace shared by browser sessions, with operations protected by the existing lab lock. The saved association is local to this app installation and is not embedded in a portable `.gns3` export; download requirements separately for transfer.

## Examples and requirements

- `examples/mvp.yaml`: one router, one switch, two hosts, two VLANs, inter-VLAN routing and a blocked TCP policy.
- `examples/final-eigrp.yaml`: five routers, two switches and four hosts, EIGRP, VLAN gateways, ACL policies and operational checks.
- `examples/branch-eigrp.yaml`: three routers, three switches and six endpoints with different names, addressing and policies.
- `examples/branch-ospf.yaml`: the same independent branch design using OSPF, explicit router IDs and areas.

All examples are editable. See [the requirements reference](docs/REQUIREMENTS.md) for the current data model and extension points. Only `schema_version: 2` requirements are accepted; older schemas are rejected rather than converted. Saving a requirements change invalidates earlier artifacts and filters earlier results out of the default view.

The brief inconsistently names OSPF and EIGRP. Both are implemented. The final example uses EIGRP because the final-product scope and grading rubric explicitly require it. The engine does not restrict the app to the final example's device counts or claim that an untested network works.

## Credentials

Create a local `.env` if desired:

```dotenv
DEEPSEEK_API_KEY=your-full-key
DEEPSEEK_MODEL=deepseek-chat
DEEPSEEK_BASE_URL=https://api.deepseek.com
NSSA_USERNAME=automation
NSSA_PASSWORD=your-lab-password
```

DeepSeek is selected automatically when `DEEPSEEK_API_KEY` is configured. `AI_PROVIDER` can set the default explicitly. The alternative OpenRouter provider accepts `OPENROUTER_API_KEY` or `OPEN_ROUTER_API_KEY`, with `OPENROUTER_MODEL` for its model. The Settings page can switch providers. Only data-plane configuration fields are sent to the selected provider; management addresses, credentials, GNS3 details and student metadata are excluded. AI output contains structured ACL rules. The trusted renderer generates ACL CLI locally, avoiding free-form command output. Without `NSSA_PASSWORD`, a private generated lab password is stored in `.runtime/lab-password`. Set per-device `management.username_env`, `password_env` and `secret_env` to reference other environment variables. Credentials are passed to Ansible through its environment and excluded from generated inventories/configurations and downloadable logs. Console bootstrap requires IOS-compatible account names/passwords.

## Checks and timing

Checks are predefined by the input rather than hard-coded to host names. Supported types are routing adjacency, route presence/protocol, VLAN membership/trunk forwarding, ICMP ping, TCP connection/banner and HTTP(S) response/status/body. EIGRP neighbors use peer interface addresses; OSPF checks require FULL state and compare peer router IDs.

Blocked probes require an earlier passing positive control, an independently healthy declared destination and an increased counter on the specified explicit ACL deny rule. An unavailable source, destination or command cannot pass merely by timing out. Probe errors are recorded per check so remaining checks still run.

The monotonic timer starts at Deploy and ends after at least two consecutive successful samples of every declared adjacency check plus the selected allowed ping. A connected-only MVP can have no adjacency checks; its metric is then ping-only. A convergence timeout leaves the timing value unset. Verification-only runs never create a new deployment timing measurement.

## Operational behavior and limits

The current adapters support IPv4 Cisco IOS/IOSv/IOSvL2 and Linux endpoints on the local GNS3 Docker compute. Interface support includes routed ports, 802.1Q subinterfaces, switch access/trunk ports, loopbacks and switch SVIs. Device roles are explicit; names carry no meaning. One EIGRP or OSPF process per device is supported; route redistribution is not inferred.

Operations share a local lock. Each run stores its requirements, Ansible inventory/playbook/template and generated state. Artifact integrity is checked before deployment. Managed-state reconciliation is scoped to the GNS3 server/project. Previously owned interfaces, VLANs, routing processes and ACLs are reconciled on redeployment, including interrupted runs. Management interfaces are reserved and are never part of data-plane cleanup. Before removing an already-managed device, keep its original binding and deploy it with no data interfaces/routing/ACLs to clean its owned configuration; then remove it. Rebinding a managed device is blocked to avoid applying another device's cleanup accidentally.

Deployment authenticates management SSH access to every declared IOS device before synchronizing those devices' current public host keys into the user's `known_hosts`. This handles recreated lab devices that reuse management addresses, with Ansible host-key checking enabled. Unrelated host entries and aliases are preserved, and changed files receive private backups in `.runtime/known-hosts-backups/`. Preparation also sets missing GNS3 v3 `netmiko_device_type` metadata for native IOS console diagnostics; this metadata is independent of Ansible's SSH deployment.

On retry, reconciliation inspects live interface names before deleting previously owned virtual interfaces. A failed deployment may have recorded ownership before creating every subinterface; an absent subinterface is therefore skipped during cleanup, while existing owned configuration is still reconciled.

Failed deployments keep their logs and private backups; automatic rollback is not implemented. The HTTPS endpoint uses a self-signed certificate for lab probes. Port 22 on Linux endpoints is a test listener, not SSH. Arbitrary vendors, remote Docker computes, IPv6 and independent AI assurance need additional adapters. The app does not claim optional AI verification or remediation bonuses.

## CLI

```bash
uv run python -m scripts.manage validate --requirements examples/branch-ospf.yaml
uv run python -m scripts.manage projects
uv run python -m scripts.manage templates
uv run python -m scripts.manage create-project --requirements my-network.yaml
uv run python -m scripts.manage build-hosts
uv run python -m scripts.manage prepare --requirements my-network.yaml
uv run python -m scripts.manage generate --requirements my-network.yaml --artifacts /tmp/my-artifacts
uv run python -m scripts.manage deploy --requirements my-network.yaml --artifacts /tmp/my-artifacts
uv run python -m scripts.manage verify --requirements my-network.yaml
uv run python -m pytest -q
```

`compile` generates offline development artifacts; `prepare --no-bootstrap` creates/starts declared topology without console configuration. `tests/network_tests.py` is the separate live verification entry point. Unit/UI checks do not establish operational correctness of an unconnected GNS3 network.

## Requirements assistant

The assistant supports clarification and follow-up edits, decodes a single JSON response (including Markdown wrappers or plain trailing prose), validates the generated topology, and allows up to three provider attempts with cumulative validation feedback. It supports the same IPv4 IOS/Linux, EIGRP/OSPF, VLAN, ACL, verification, and timing contract as the editor. Unsupported or unclear requests should receive a clarification rather than an invented deployed result. Multiple JSON documents, duplicate fields, incomplete objects, and extra structural delimiters are rejected and sent back for repair; formatting cleanup never bypasses network validation. If a draft is still invalid, the chat preserves concise error details and offers Try again without retyping. Private failure diagnostics under `.runtime/planner-errors/` contain validation errors and rejected model drafts, without prompts or local connection settings. The design workflow creates a proposal; the unified agent can apply it and execute live actions when the user requests building or deployment, as described above.

Project binding, existing management settings, credential references, and appliance/node bindings stay under local control. Only data-plane design, chat messages, reserved interface names, and a schema/example are sent to the provider. New IOS devices receive unique local management addresses and an unused management port (normally GigabitEthernet0/3 for IOSv routers and GigabitEthernet3/3 for IOSvL2 switches); when starting from an empty design, the draft proposes the existing example management fabric (192.168.122.0/24). Review assumptions and verify the management network and appliance interfaces before deployment. Chat history and pending proposals are isolated per server/project in the browser session. Applying a draft checks that the saved requirements have not changed; stale proposals cannot overwrite another active project.
