# Docker Agent backend (experimental)

Belle can run model turns on a `docker-agent serve api` server that loads
Belle's agent YAML. Belle owns conversation admission, scopes, delivery,
platform tools and second-brain retrieval. Docker Agent runs the model and
stores its sessions. Docker Agent reaches Belle's tools over MCP. The relay
hooks of the agent YAML reach Belle's hook endpoint.

## Start

For a trial, [`compose.yaml`](../../containers/docker-agent/compose.yaml) starts both
containers with one command, `podman compose up -d` or `docker compose up -d`.
Build the images from a clone for a local trial. See
[One command](../../containers/docker-agent/README.md#one-command).

Use the [two-container guide](../../containers/docker-agent/README.md) for a
quick Slack deployment. The same two containers run Belle on Mattermost, with
the `belle.env` of the [Mattermost guide](../platforms/mattermost.md#quick-start-with-containers), and on Matrix, with the `belle.env` and the
two volumes of the [Matrix guide](../platforms/matrix.md#quick-start-with-containers). On Matrix, a
question of Belle's is a poll. A [question of the model](#questions-from-the-model) is a poll there too when it has options. The image in `containers/docker-agent/` pins a Docker
Agent release and holds the agent YAML and Belle's skills. For a server of your
own, load `src/belle_agent/integrations/docker_agent/agent/belle.yaml`, and
start Belle with a configuration that selects `backend: docker_agent`:

```sh
export DOCKER_AGENT_AUTH_TOKEN=replace-me
export BELLE_RELAY_TOKEN=replace-me
python -m belle_agent.launcher --config belle.yaml
```

The [loopback example](../../examples/config/belle-docker-agent-loopback.yaml)
runs with no messaging service and no platform credential.

## Settings

The keys under `backends.docker_agent`:

| Key | Role |
| --- | --- |
| `url` | The http address of the server, with no credentials. |
| `namespace` | Optional. Separates the sessions of deployments that share one server. |
| `tools` | `bind` and `port` of Belle's tool server. The default is loopback on a free port. Set `url` to the address the server uses to reach `/mcp`. A wildcard bind (`0.0.0.0` or `::`) requires `url`. The HTTP `Host` header must match its host and port. The agent YAML reads that address from `BELLE_TOOLS_URL` in the server's environment. |
| `relay` | `bind` and `port` of Belle's hook endpoint. The agent YAML reads its address from `BELLE_RELAY_URL` in the server's environment. |
| `max_request_bytes` | Optional. The largest request the server takes, as its `--max-request-size` sets it. The default is 33554432, the default of Docker Agent 1.171.0. Docker Agent 1.165.0 takes 1048576. A server that Belle's image does not start keeps its own default: set this key to match it. The example reads `DOCKER_AGENT_MAX_REQUEST_BYTES`, which the image also reads, so one value sets both. |

Belle reads two secrets from its environment and from nowhere else. `DOCKER_AGENT_AUTH_TOKEN` is the
server's bearer token. `BELLE_RELAY_TOKEN` is the token of the agent YAML's relay hooks. Set both to the same
values in the server's environment. Belle refuses to start when either is missing, or when the configuration holds either.

## Sessions and stops

Each conversation is one session on the server, titled from `namespace` and the conversation. Belle keeps
each conversation's session, and the request ids that ran, in two files in its state directory:
`docker_agent_sessions.json` and `docker_agent_requests.json`. A request id that ran in a conversation
starts nothing there after a restart. The same request id in another conversation is another request. Without the sessions file, Belle finds the sessions again by their titles. The server reads every
message of every session for that list, so Belle asks for it only then.

The server can lose a session that the file names, for example when its database is reset or replaced.
When the server refuses a turn's first calls, Belle asks the server for the session. If the session is gone,
Belle runs the turn in a new session and logs a warning. The model then has none of the earlier messages
of the conversation. A continuation of a lost session still fails, because it asks for that session only.

Under `delivery.mid_turn: steer`, Belle sends a message that joins a running turn to the session's
steer queue. The server gives it to the model before the next model call of that turn. The agent YAML relays
`user_steering_messages_submit`, so the turn's system text stays in the model calls after it. An agent YAML
whose entry agent or experts do not relay that hook does not steer: the message waits for a turn of its own.
A message that arrives after the last model call of the turn stays in the session's steer queue. When the
turn ends, Belle reads the depth of that queue. The last messages it steered, as many as the depth, then run
as the next turn of the conversation, with a reply of their own. Belle does not send them again in that turn:
the server gives them to the model from its queue.

A stop closes the turn's stream, which stops the turn in the server. So does the end of the Belle process,
also when a signal kills it. This is a limit of Docker Agent: the server runs a turn in the context of the
HTTP request that streams it, and ends the turn when that request closes. See `RunSession` in
`pkg/server/server.go` and `pkg/server/session_manager.go` of Docker Agent 1.171.0. So the next Belle process
delivers no answer for a turn that ran when Belle stopped. It posts a notice that the answer is lost, and
marks the message as failed. See [A running turn](../platforms/README.md#a-running-turn). A turn whose stream
breaks, for example when the server restarts, fails once with a reply that says so. The next turn of the
conversation runs in the same session.

A failed turn's Belle log names the code of Docker Agent's error, such as `hook_blocked`, as `error_type`, and
the turn's Docker Agent session as `backend_session`, once the turn has a session. It omits the error message,
because that text can contain model output or credentials. Find the cause in that session in Docker Agent.

The server keeps the message of a turn that ends before its answer. Some providers join that message to the
next one, and the model then reads the two as one request. So `docker_agent_sessions.json` also names each
conversation whose last turn did not succeed, from before that turn runs, so a turn cut short by the end of
the Belle process counts too. Before the next turn of such a conversation, Belle reads the session. When it
ends on a person's message, Belle adds an answer to it in the session that says the turn was interrupted.
A sessions file without that record, rebuilt from titles or written by an older Belle, names every
conversation, so each session is read once.

## Files

The files of a message go to the model in the turn request, with their content. Text files always reach the
model. An image or a PDF reaches a model that declares `capabilities` with `image: true` or `pdf: true` in the
agent YAML's `models`. This also applies to the images and PDFs that Belle's tools return. A model with no
`capabilities` reads text only. Belle does not send a file of another type, and tells the model its name.
Belle refuses a request larger than `max_request_bytes` and submits no prompt. The error names the request
size and limit. Reduce the message or files, or increase both `backends.docker_agent.max_request_bytes` and
the server's `--max-request-size`. The model provider can have a lower limit of its own. It then refuses the
request after Belle submits it, and the turn fails with the provider's error. Docker Agent replaces a text
result of a tool that is larger than 50 KiB or 2000 lines with its end and a notice. The model can then ask
for less, for example with a smaller `max_chars` of `brain_read`.

## Tool parameters

Belle lists a tool parameter as required only when the tool needs it. For a model of an OpenAI type, Docker
Agent changes each tool schema before it sends it: every parameter becomes required, and each optional
parameter also accepts `null`. No setting turns this off. Docker Agent drops a `null` argument before it
calls Belle, so `null` means "omitted". A model that writes the text `"null"` in an optional parameter gets a
refusal from Belle, because that text is not a valid value.

## Scopes

The [feature matrix](../feature-matrix.md#harnesses) compares the harnesses.
A scope applies on this backend as follows:

- `permissions.tools`: each tool at `deny` or `ask` becomes a session permission of that kind. Belle also
  checks every tool call, Docker Agent's own tools included, through the agent YAML's `tool_guard` hook. A
  call of a tool at `ask` waits for a person. Belle asks in the conversation of the turn, and the `clicks`
  rule says who can answer. An approval runs the call. A refusal tells the model that a person refused the
  call, and the turn continues. When nobody answers, as when a question of a run expires, Belle refuses the
  call and tells the model that nobody answered. The call waits on the open stream of the turn, for as long as the turn can
  run. If the stream breaks while the call waits, the turn fails and the call does not run.
- Tools of another platform: on a host with several platforms, the scope of a turn sets each tool that
  only another platform serves to `deny`. The model still sees these tools listed, because a session
  permission does not change the tool list of the model request. The list comes from the toolsets of
  the agent YAML. The `tool_guard` hook refuses a call to such a tool before it reaches Belle's tool
  server, so the model reads the hook's reason in place of the code `tool_of_another_platform`:
  `<tool> is a tool of <platform>, and this conversation's turn runs on <platform>`.
- `agent.skills.available`, `agent.skills.unavailable` and `agent.subagents`: a skill or a subagent
  that the scope does not let a turn use is refused when the model asks for it. The model still sees it listed. Belle decides the tool calls of a
  subagent under the scope of the turn that gave it its task.
- `agent.model_name` and `/belle models`: the name of a model in the agent YAML's `models`. Every turn names
  its model, so a model chosen for one turn does not stay for the next.
- `agent.expert`: an agent of the YAML that the entry agent `root` routes to. The YAML lists it in
  `routing.allowed_agents` of `root`, and relays `before_agent_run` from `root`.

## Questions from the model

The shipped agent YAML has Docker Agent's `user_prompt` toolset. When the model calls `user_prompt`, Belle
asks the question in the conversation of the turn, and the `clicks` rule says who can answer. Belle sends
the answer to the turn's session, by the id of the question. A question of a subagent is asked in the
same way. The model reads the answer as the tool result: `{"action": "accept", "content": {...}}`, or
`{"action": "decline"}`. Docker Agent writes each question to the session's event log, and also tries to
send it on the turn's stream. Belle reads both, and asks each question once. The log holds no other
event of the turn, so the stream stays the source of the turn. When the connection to the log drops,
Belle reads on from the last event it had.

A Belle question has one answer: free text or one option. Belle reads the `schema` argument of
`user_prompt` as Docker Agent's own form does:

| Schema | Belle asks | Content of the answer |
| --- | --- | --- |
| None, or an object with no property | Free text | `{"response": text}` |
| `type: string` | Free text | `{"<title or value>": text}` |
| `type: string` with `enum` of strings | One of the values | `{"<title or value>": value}` |
| `type: boolean` | `true` or `false` | `{"<title or value>": true or false}` |
| An object with one property of the types above | As for that property | `{"<property>": ...}` |

The `title` of `user_prompt` and the `description` of the answer are part of the question text. A
`default` has no effect, because a person always gives an answer. An object schema can also have
`required`, which names only its property, and `additionalProperties: false`. Belle refuses any other
schema in the `tool_guard` hook, before the question is asked. The model reads the part of the schema
that Belle refuses, and what Belle accepts. Belle refuses these schemas because a platform cannot check
them: numbers, arrays and multiple choices, more than one property, `oneOf`, `anyOf` and `allOf`, and
any other keyword, such as `pattern`, `format`, `minLength` or `maximum`. An elicitation of another MCP
toolset that Belle cannot ask, such as one of `url` mode, is declined. The model reads only `decline`,
and Belle writes the reason in its log.

An answer that the question cannot take, such as a value that is not an option, does not reach Docker
Agent, and the question stays open. The same is true of an answer that Docker Agent does not take. The
person reads that Belle could not deliver the answer.

A question exists only while its turn runs. Docker Agent has no time limit for a question. If the turn
stops or its stream breaks, Docker Agent cancels the call, and a later answer runs nothing. When Docker
Agent closes a question without Belle's answer, for example because it cancelled the call, Belle no
longer lists it. An answer to it runs nothing, and the platform shows that the question no longer waits.
In a scheduled run that refuses questions, the `tool_guard` hook refuses `user_prompt`, and the
model reads why. When a question of a run expires, Belle declines it. Where the platform cannot show the
question, the turn fails with the reason, because Docker Agent gives the model no reason with a declined
question.

## Agents and models

The agent YAML declares the models, the experts and the subagents. To declare more, copy
`src/belle_agent/integrations/docker_agent/agent/belle.yaml`, add them, and mount the directory that holds the
copy, as `belle.yaml`, on `/etc/docker-agent` in the server's container. Each added agent needs the same hooks
as `root`. Belle refuses to start when the entry agent, an expert or a subagent does not relay the hooks it
needs. A subagent gets no system text of the turn: Docker Agent sends its prompt hook for the person's
message only.

Docker Agent 1.171.0 sends each tool event with no session, a subagent's events too. Belle uses the name of
the agent that calls the tool to find the subagent's events, because a delegation cannot return to an agent
of its chain. Belle shows a subagent's tool calls under the `transfer_task` call that started the subagent.
When two runs of one subagent are active at the same time, Belle cannot find the run that made a call, so
it does not show that call. When a subagent's call needs an approval, Belle asks in the conversation of the
turn and sends the answer to the turn's session.

Docker Agent takes the answer to a held tool call with no id of the call. It holds one call at a time for
a person, but a subagent and a parallel call of the turn's own agent can each hold one. When a second
call is held while one waits, Belle stops the turn, because an answer could run the wrong call. A held
call that ends with no answer, as when Docker Agent cancels it, no longer waits.

Docker Agent compacts a session only when it knows the context window of the model. It finds the window in
the models.dev catalogue. For a model that the catalogue does not list, such as a model on your own
`API_BASE`, set `context_window` on the model, in tokens. Without it, the compaction fails with a warning.
To end a provider stream that stays silent, set `stream_idle_timeout` on the model, for example `5m`. The
shipped YAML holds both keys as comments. Docker Agent expands `${env.*}` in `model` and `base_url` only,
so write the values in your copy of the YAML.

Every hook of the agent YAML runs the same relay command under `sh`, which posts the hook's event to
`BELLE_RELAY_URL` with curl. When the relay fails, the command exits 2 with curl's reason, and Docker Agent
blocks the hook with it: `The relay to Belle failed: curl: (7) Failed to connect to belle port 18200 …`.
A blocked prompt hook ends the turn before the model is asked, and the reply says that reason. Where
Belle's hook endpoint refused a hook while the turn ran, the reply names that refusal on a second line,
because curl gives only the HTTP status. A blocked `tool_guard` refuses the call, and the model reads the
same reason. An agent YAML of your own copies the relay command unchanged.

## Harness health

Background samples use authenticated `GET /api/ping`. Before start, health is
`disconnected` with MCP `unknown` (`not_started`). Once started, MCP is
`unknown` (`mcp_status_unavailable`); Docker Agent has no read-only status for
the active `belle` toolset. The sample does not probe Belle's MCP listener.

## Trust domains

Belle can schedule turns on Docker Agent. Each detached session keeps its Docker Agent session until the detached session expires. Then Belle deletes the server session and its entry in `docker_agent_sessions.json`. A detached session can be continued until it expires.

Docker Agent cannot recover a turn after a Belle restart, so a running run ends as `interrupted` (see [Sessions and stops](#sessions-and-stops)). The expiry of a detached session never deletes an attached session. See [Scheduled jobs](../scheduling.md).

The shipped agent has no shell or file tool. A toolset that adds one can read
the server's environment, which holds the provider key and the relay token,
and every session on the server. Run one server per trust domain, or deny
those tools in a scope. `--session-workingdir-root` confines the working
directories of sessions. It is not a security boundary.
