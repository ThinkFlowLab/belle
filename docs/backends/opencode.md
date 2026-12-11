# OpenCode backend (experimental)

Belle can run model turns on an OpenCode v2 server. Belle owns conversation
admission, scopes, delivery, platform tools, and second-brain retrieval.
OpenCode runs the model, stores its sessions, and provides its built-in tools.
The processes communicate over HTTP.

The adapter is pinned to OpenCode **2.5.1**. It checks the server version at
startup and refuses a different version. The experimental MCP mount and
session-instruction endpoints, plugin hooks, and permission names must be
checked before changing the pin.

## Start

For a trial, [`compose.yaml`](../../containers/opencode/compose.yaml) starts both
containers with one command, `podman compose up -d` or `docker compose up -d`.
Build the images from a clone for a local trial. See
[One command](../../containers/opencode/README.md#one-command).

Use the [two-container guide](../../containers/opencode/README.md) for a quick
Slack deployment. For an existing OpenCode server, start Belle with a config
that selects `backend: opencode` and turns on a platform section, such as
`slack` or `loopback`:

```sh
export OPENCODE_SERVER_PASSWORD=replace-me
python -m belle_agent.launcher --config belle.yaml
```

The server needs a configured model and a route back to Belle's tool server.
See the [configuration guide](../config.md) for `backends.opencode` keys and the
[loopback guide](../platforms/loopback.md) for testing without Slack credentials. Keep
provider credentials in OpenCode's environment. Keep its server password in
`OPENCODE_SERVER_PASSWORD`, outside Belle's YAML.

```yaml
platforms:
  slack:
    enforce_audience: true
backend: opencode
backends:
  opencode:
    url: ${OPENCODE_URL}
    tools:
      bind: 0.0.0.0
      port: 18300
      url: ${BELLE_TOOLS_URL}
    relay:
      bind: 0.0.0.0
      port: 18200
```

`url` names the OpenCode server. `tools.url` is the address OpenCode uses to
reach Belle's `/mcp` endpoint. The HTTP `Host` header must match its host and
port. Set `tools.url` when `tools.bind` is `0.0.0.0` or `::`. Omit it when both
processes share loopback. The relay endpoint is needed only when OpenCode loads Belle's plugin. Set
`BELLE_RELAY_URL` in that process to point at Belle's relay endpoint. A
`namespace` under `backends.opencode` separates derived session IDs when
deployments share an OpenCode server. `username` is the user name that goes with
the password, `opencode` by default. `ready_timeout_seconds` is how long Belle
waits for the server at start, 120 by default.

The optional Belle relay plugin lives in
`src/belle_agent/integrations/opencode/plugin/relay.ts`. Without it, Belle uses
OpenCode session instruction entries. Changes to instructions after the first
turn can enter stored user-role history. With the plugin, Belle supplies the
current turn's instructions through a system-message hook. Set the same
`BELLE_RELAY_TOKEN` in both processes when using the plugin. Keep the relay
endpoint reachable only by OpenCode. The plugin sends each file's length to the
relay endpoint, not its contents, so the plugin adds no limit on file size. The
endpoint refuses an event over 8 MiB with HTTP 413. When a hook fails a turn,
the turn's error names the endpoint's refusal, or says that the endpoint
refused nothing.

OpenCode refuses a file over 20 MiB. It scales down an image over its own
image limits, 5 MiB by default, and can send it to the model as JPEG.

## Tool access

OpenCode mounts Belle's tool server for the whole OpenCode server, not for one
conversation. Its built-in file and shell tools run as the OpenCode server
user. A process with those tools can reach other sessions, the provider key,
and the tool-server token stored by OpenCode. One OpenCode server must
therefore contain only conversations in the same trust domain when such tools
are allowed. For shared deployments, deny the built-in file, shell, web,
subagent, automation, media generation, and Code Mode tools with `deny_tools`:

```yaml
backends:
  opencode:
    deny_tools: [
      shell, execute, edit, read, grep, glob, webfetch, websearch, subagent, external_directory,
      opencode_session_rename, opencode_session_move, opencode_worktree_create, opencode_worktree_list,
      opencode_models, opencode_list_mcp_resources, opencode_read_mcp_resource, opencode_list_mcp_events,
      automation_list, automation_pause, automation_delete, generate_image, generate_video, opencode_classify,
    ]
```

`deny_tools` lists OpenCode tool or permission names. Belle refuses a name
that it does not know. The refusal names each such name and lists the names
that Belle accepts. By default Belle denies none of them, except
`opencode_session_interrupt`, and `automation_create` and `automation_resume`,
which it always denies. A scope's `permissions.tools` that sets a level for
one of the other tools replaces the deny for its conversations. Only `allow`
lifts the default deny of `opencode_session_interrupt`.

The Code Mode tools, such as `opencode_worktree_create`, are not in the
model's tool list. The model calls them inside `execute`. A deny on `execute`
does not deny them: OpenCode then offers them as direct tools. A deny on the
name of one Code Mode tool denies that tool alone, except for
`opencode_worktree_remove`. One permission,
`edit`, gates `edit`, `write` and `opencode_worktree_remove`, so a level on
any of these three tools applies to all three. OpenCode offers `todowrite`
only when its `experimental.todo` setting is on.

OpenCode never asks for approval of the tools below, so it applies only a
`deny` to them. Belle warns at start about an `ask` on one of them, because
that level enforces nothing. An `allow` lifts a deny that Belle sets by
default: the deny of a `deny_tools` name, and of
`opencode_session_interrupt`. Belle warns at start about an `allow` on any
other tool.

- `execute`
- `opencode_session_rename`
- `opencode_session_move`
- `opencode_session_interrupt`
- `opencode_worktree_create`
- `opencode_worktree_list`
- `opencode_models`
- `opencode_classify`
- `automation_create`
- `automation_list`
- `automation_pause`
- `automation_resume`
- `automation_delete`

`opencode_session_rename` and `opencode_session_move` accept any `sessionID`
and never ask for approval. So a model can rename or move the session of
another conversation. A deny on their names prevents a rename or a move.
Belle denies `opencode_session_interrupt` in every session by default, because
it acts on the sessions of other conversations. A scope that sets `opencode_session_interrupt: allow` lets its
conversations use the tool, even where `deny_tools` names it, unless another
matching scope sets `ask` or `deny` for it: the strictest level applies, and
an `ask` keeps the deny, because OpenCode never asks about this tool. A move to a directory outside the server's project asks for
`external_directory`.

The `automation_*` tools manage the automations of the OpenCode project.
`automation_create` schedules a prompt, a shell command or a Code Mode script
with no approval. `automation_resume` starts a paused automation again. An
automation runs later, outside the Belle turn that asked for it, and no person
can approve what it does then. So Belle denies these two tools in every
session, whatever the scope and `deny_tools` say. The other automation tools
run nothing later. Belle follows only the executions of its own turns. It does
not follow an automation that an operator schedules on a Belle session
through OpenCode. `generate_image` and `generate_video` exist only while
OpenCode lists a model of type `image` or `video`.

OpenCode's `classify` exists only while OpenCode lists a model of type
`decision`. Belle has a tool of the same name. So a scope and `deny_tools`
name OpenCode's tool `opencode_classify`, and Belle writes its level on
OpenCode's `classify` permission. Belle's tool checks and its progress also
name OpenCode's tool `opencode_classify`. In a scope, `classify` names
Belle's tool alone: where Belle does not serve it, the name sets no OpenCode
rule, and Belle names the setting at start.

OpenCode keeps the type of a model only in a `providers` block. The
`provider` block of Belle's [`opencode.jsonc`](../../containers/opencode/opencode.jsonc)
is OpenCode's older form, and OpenCode drops a model's `type` when it reads
that block. So a model of type `decision`, `image` or `video` must be
declared in a `providers` block, for example
`{"providers": {"configured": {"models": {"my-model": {"type": "decision"}}}}}`.

A tool that a scope denies is not in the model's tool list for that turn. On
a host with several platforms, each tool that only another platform serves is
denied, so the model sees only the tools of the turn's platform.

A tool result can hold media for the model. OpenCode gives the model only
PNG, JPEG, GIF, WebP and PDF media, and Belle passes only those types to a
model whose input includes them. Belle refuses media of any other type, and
the refusal names the types that it accepts.

The backend supports per-turn model, expert and tool selection, required
skills, available and unavailable skills and subagents, questions, approvals,
steered messages, and interruption. A
question that the platform cannot show, such as one with more options than
the platform shows, is cancelled with the reason, and the model reads it as
the result of its question tool. An approval that cannot be shown is
rejected with the reason. A
skill that `agent.skills.available` does not list, or that
`agent.skills.unavailable` names, is not in the model's skill list for that
turn, and OpenCode refuses a call that loads it. The [scope guide](../scopes.md) describes
the shared rules. A setting that the OpenCode backend cannot apply produces a
warning at startup. The [feature matrix](../feature-matrix.md#harnesses)
compares the harnesses.

## Experts and subagents

An expert is an OpenCode agent that can run a session: an agent of mode
`primary` or `all` that is not hidden. `/belle experts list` lists them, the
default agent first. `agent.expert` makes the session run on that agent for
the turn. A turn whose scope names no expert runs on OpenCode's default agent.
OpenCode keeps the agent of a session for its later turns, so Belle switches
the session back. Belle fails a turn whose expert OpenCode does not list
before it changes the session, and the failure names the experts that
OpenCode lists.

A subagent is an agent of mode `subagent` or `all` that is not hidden.
`/belle subagents list` lists them. `agent.subagents` becomes session
permissions on the `subagent` action: OpenCode refuses a call to a subagent
that the list does not name, and the model reads `Permission denied:
subagent`. The description of the `subagent` tool still lists every subagent.
A level on `subagent` in `permissions.tools` also applies to each listed
subagent. Belle refuses `/belle subagents use`. OpenCode keeps the `agents`
of a prompt with the message, but does not give them to the model, so a
prompt cannot make the model delegate.

## Messages during a turn

Under `delivery.mid_turn: steer`, Belle sends a message that joins a running
turn as a prompt with `delivery: steer`. OpenCode gives it to the model before
the next model call of the session's execution. A message that arrives after
the last model call starts the next execution, and the turn ends with that
execution. The model answers again with the steered message in view, so
the final holds only the answers written after OpenCode delivered the last
steered message.

A turn takes steered messages from when its prompt is sent until it knows how
it ends, or until a person stops it. The end of the turn waits for a message
that is being sent. Then the turn cancels each steered message whose
delivery it did not read, and reads back what OpenCode still holds. A message
that OpenCode confirms it no longer holds never ran, and runs with the others
like it as one turn, before any other message of the conversation. A message that
OpenCode delivered after the turn ended started an execution that no turn
reads, so Belle stops that execution. Belle does not run that message again,
nor one that OpenCode may still deliver, because its tools could run twice.
The log names each such message. A steered prompt whose answer is lost counts
as taken when OpenCode holds it. A turn that Belle recovered after a restart
takes no steered message, and neither does a turn while Belle stops.

## Questions

OpenCode puts a question to a person as a form. A form has one or more
fields, and the `question` tool makes one field for each question of its
call. Belle asks the fields one at a time, in their order. It skips a field
whose `when` condition does not hold for the answers given before it. It also
skips a hidden field, which takes its default. When a person answered the
last field, Belle sends all the answers to OpenCode in one reply. A form whose
fields are all hidden gets that reply at once. A boolean field offers `yes`
and `no`. An external field offers `done` after its URL, and an answer other
than `done` cancels the form. A number or integer field takes the text of the
answer. An answer with no value leaves its field unanswered.

A question on a platform takes one option. A multiselect field with
`maxItems: 1` is asked as one choice. When Belle reaches a field that lets a
person choose more than one option, such as a field of a `question` call with
`multiple: true`, it cancels the form, and the model reads why. An answer that does not fit its
field also cancels the form, for example `form field count takes a number;
the person answered 'lots'`. OpenCode can refuse the answers, for example for
a pattern. Belle then cancels the form with OpenCode's reason. A reply that
fails in another way keeps the form and its answers, and the last question
can be answered again. When a question of a run expires, when a newer
question pushes it out, or when the run refuses questions, Belle cancels the
form or rejects the permission, and the model reads that nobody answered.

Only the open turn that asked a question takes its answer. An answer or an
approval that arrives after that turn ended, or after its question closed,
sends nothing, also while a later turn runs in the same session, so OpenCode
does not go on with the call that waits for it. Belle does not report such an
answer as delivered. OpenCode can settle a question without Belle: another
client answers it, or the reject of one permission rejects each other pending
permission of the same message. Belle then takes the question as closed, also
when OpenCode answers that it no longer has it. An answer that OpenCode does
not take for another reason leaves the question open for another answer. The end of a turn waits for an answer that is being sent.
After a lost connection, Belle shows the open question of each form again.
After a restart, it asks each form again from its first field, because the
answers given before the restart are gone.

## Continued responses

OpenCode continues a response that reaches the output token limit:

- If the response called no tool, or only tools that the provider runs
  itself, OpenCode tells the model to go on without repeating itself. Belle
  joins the text of the next response to the cut text with no separator,
  because a cut can fall in the middle of a word. A streamed reply runs on
  with no paragraph break.
- If the response called a tool, OpenCode does not prompt the model. The next
  response answers the result or the failure of the call, and Belle reads the
  cut response as one that called tools. OpenCode may not run the calls of a
  cut response. With an OpenAI-compatible provider, it runs none of them.

After three responses in a row that end at the output limit, with or without
a tool call, OpenCode fails the execution. The turn fails with OpenCode's
message after the cut text.

OpenCode retries a response that stops after it starts to answer, for
example a stream that ends with no finish reason or with a finish reason that
OpenCode does not know. OpenCode fails the response and keeps its text. After
its retry wait, it sends the same request again. The model does not see the
failed text, so the retry writes the answer again from its start. Belle reads
the retry as the answer and drops the failed text. A streamed reply shows the
failed text, and then the retry in a new paragraph. This is also true when the
failed response continued a cut response.

A turn can fail after the model wrote text, for example when OpenCode makes
no more retries. The reply then holds that text, and a line that starts with
"The model's response stopped:" gives OpenCode's message. The text of a
response that called a tool is not in the reply. A turn that fails before the
model writes text shows OpenCode's message alone.

## Second brain

Belle ingests and recalls in its own process. Belle reads files, extracts
pages, and calls the summarizer and embedding endpoints directly.
The index is the same as on JiuwenSwarm: SQLite full text with BM25 ranking,
and a vector for each chunk when `second_brain.retrieval.use_embeddings` is on
and `second_brain.retrieval.embeddings` names an endpoint. Embeddings are off
by default. See the [configuration guide](../config.md#second-brain).

## Lost connections

Belle reads OpenCode's events on one long-lived connection. OpenCode 2.5.1
sends a heartbeat on it every 15 seconds. When nothing arrives for 45 seconds,
Belle closes the connection and opens a new one. A dropped network can stop
the connection without an error, so this limit is the only signal. After it
connects again, Belle reads each running turn from OpenCode. A turn that
continued on the server continues in Belle. A turn that ended meanwhile ends
with the result that OpenCode stored. A turn that OpenCode no longer runs
ends with a failure.

A failed turn's Belle log names the backend, a broad failure kind, and a
numeric HTTP status when OpenCode supplies one. It also names OpenCode's error
type, such as `provider.invalid-request` or `output-limit`, as `error_type`,
and the turn's OpenCode session as `backend_session`, once that session
exists. It omits the error message because that text can contain model output
or credentials. Find the cause in that session's messages in OpenCode.

OpenCode does not replay missed SSE events. After a gap, Belle stops forwarding
live `session.text.delta` for that turn (parent and routed child sessions alike)
so later deltas are not shown as if they continued earlier text. The final reply
is read whole from stored session messages. Live peek catch-up
(`peek_history`) can seed text OpenCode has already stored for the prompt and
for active child sessions; anything that existed only as deltas during the gap
is gone.

## Belle restarts

When Belle stops, it leaves each running turn to OpenCode, which continues it.
The next Belle process recovers the turn, and delivers its answer once. A
detached session run continues in the same way. Between the two processes,
no Belle serves the turn's tool calls or questions. A stop of one turn by a
person still interrupts it. The turn timeout counts from the turn's start,
and the next process stops a recovered turn that reaches it. The turn budget
does not apply to a recovered turn: Belle counts the steps and the cost in
the turn's events, and the recovery check of OpenCode reports only whether
the request runs or how it ended.

## Subagent child sessions

A `subagent` tool call runs in a child session. Its text and tool events arrive
on the same global event stream under the child's `sessionID`. Belle keeps one
SSE subscription: once `session.tool.progress` or a background
`session.tool.success` names the child, later child events are routed onto the
parent turn with `call_id` set to the parent subagent call so Activity peek can
attribute them to the child row. Belle does not open a second live subscribe
for the child.

## Harness health

Background samples call `GET /api/model/default`, then `GET /api/mcp` for the
Belle mount, then use the live event subscription flag. Before start, health
is `disconnected` with MCP `unknown` (`not_started`). Unreachable servers and
authentication failures report `disconnected` with MCP `unknown`
(`backend_unreachable`); the MCP probe does not run when the model probe
fails. A reachable server with no named default model, or without a live
subscription, reports `degraded`.

When the model and stream are otherwise ready, these MCP outcomes degrade
the sample with the named reason: `mcp_mount_missing`, `mcp_mount_failed`,
`mcp_mount_disconnected`, `mcp_mount_disabled`, or `mcp_mount_needs_auth`
(including OpenCode `needs_client_registration`). An unrecognised mount
status keeps overall `ready` and sets MCP to `unknown`
(`mcp_mount_not_connected`).

Probe timeout, HTTP error, or malformed `/api/mcp` leaves harness state
unchanged and sets MCP to `unknown` (`mcp_probe_timeout` or
`mcp_probe_failed`). The probe never registers or reconnects a mount.

## Checks

Belle can schedule turns on OpenCode. Each detached session keeps its OpenCode session until the detached session expires. Then Belle deletes the OpenCode session with its child sessions. A detached session can be continued until it expires. The expiry of a detached session never deletes an attached session. See [Scheduled jobs](../scheduling.md).

Run the ordinary Python tests from the repository root. The integration
checks under `tests/opencode/` run in the test image beside an OpenCode
container, and skip without it. The [test image guide](../../containers/test/README.md)
gives the commands.
