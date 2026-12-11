"""Spell a scope's tool levels as OpenCode's session permission rules.

A scope names tools. An OpenCode permission rule names an action, and the
action that gates a tool is not always the tool's name. The table below was
measured on the pinned build with ``tests/opencode/probe_builtin_actions.py``:
each built-in tool was called under an ``ask`` rule and the action of the
request it raised was recorded, and each name was denied and the tools that
left the roster were recorded.

Two facts of that measurement shape this module. ``write`` and ``edit`` are
gated by one action, ``edit``, and a rule on ``write`` matches nothing: so a
level on either tool is written on ``edit`` and governs both. ``execute``
raises no request under any ``ask`` rule: it can be denied and cannot be
asked about.

The Code Mode tools are not in the roster. The model calls them inside
``execute``. A deny on ``execute`` removes ``execute`` alone, and OpenCode
then offers the Code Mode tools as direct tools. Each one has the name
that OpenCode gives it, ``opencode_worktree_create`` for
``opencode.worktree_create``, and a deny on that name removes that tool
alone. The exception is ``opencode_worktree_remove``: ``edit`` gates it, as
it gates ``write``. OpenCode's ``classify`` is ``opencode_classify`` in a
scope, because Belle has a ``classify`` of its own: ``scope_name`` gives the
scope name of each tool that OpenCode names, and ``classify`` gates it. The
Code Mode tools of ``NEVER_ASKED`` raise no request under their action, as
``execute`` does. ``automation_create`` asks only under the actions of what it
schedules: ``subagent``, ``shell``, the tools of a Code Mode action, and
``opencode_watch_mcp_event`` for an event trigger.
``opencode_list_mcp_resources`` raises one request that names every mounted
MCP server, so it asks while a server is mounted, as Belle's is.
``opencode_list_mcp_events`` asks for the server it names.
OpenCode offers ``todowrite`` only when its ``experimental.todo`` setting is
on.
"""

from collections.abc import Callable, Collection, Iterable, Mapping

from belle_agent.scopes import LEVEL_ALLOW, LEVEL_ASK, LEVEL_DENY

EFFECT_ALLOW = "allow"
EFFECT_ASK = "ask"
EFFECT_DENY = "deny"
_EFFECTS = {LEVEL_ASK: EFFECT_ASK, LEVEL_DENY: EFFECT_DENY}

#: Each built-in tool of the pinned build, and the permission action that gates it.
BUILTIN_ACTIONS: Mapping[str, str] = {
    "shell": "shell",
    "execute": "execute",
    "read": "read",
    "grep": "grep",
    "glob": "glob",
    "edit": "edit",
    "write": "edit",
    "webfetch": "webfetch",
    "websearch": "websearch",
    "subagent": "subagent",
    "skill": "skill",
    "question": "question",
    "todowrite": "todowrite",
    "opencode_session_rename": "opencode_session_rename",
    "opencode_session_move": "opencode_session_move",
    "opencode_session_interrupt": "opencode_session_interrupt",
    "opencode_worktree_create": "opencode_worktree_create",
    "opencode_worktree_list": "opencode_worktree_list",
    "opencode_worktree_remove": "edit",
    "opencode_models": "opencode_models",
    "opencode_list_mcp_resources": "opencode_list_mcp_resources",
    "opencode_read_mcp_resource": "opencode_read_mcp_resource",
    "opencode_list_mcp_events": "opencode_list_mcp_events",
    "automation_create": "automation_create",
    "automation_list": "automation_list",
    "automation_pause": "automation_pause",
    "automation_resume": "automation_resume",
    "automation_delete": "automation_delete",
    # Read from the source: OpenCode offers these Code Mode tools only while it lists an image or a video model.
    "generate_image": "generate_image",
    "generate_video": "generate_video",
    # OpenCode's `classify`, offered only while it lists a decision model. Belle serves a tool of that name, so a
    # scope names OpenCode's as `opencode_classify`, and `classify` names Belle's alone.
    "opencode_classify": "classify",
}
#: OpenCode's own name of each built-in tool that a scope names otherwise.
OPENCODE_NAMES: Mapping[str, str] = {"opencode_classify": "classify"}
#: The scope name of each tool that OpenCode names otherwise, by OpenCode's name.
SCOPE_NAMES: Mapping[str, str] = {opencode: scope for scope, opencode in OPENCODE_NAMES.items()}


def scope_name(name: str) -> str:
    """The name a scope gives the tool that OpenCode's events and hooks call ``name``."""
    return SCOPE_NAMES.get(name, name)


#: Actions that are no tool's name and that a scope may still name. ``external_directory`` gates every
#: path outside the server's working directory, for whichever tool reaches for it.
OTHER_ACTIONS: frozenset[str] = frozenset({"external_directory"})
#: Tools that run without a permission request whatever rule says ``ask``.
NEVER_ASKED: frozenset[str] = frozenset({
    "execute",
    "opencode_session_rename",
    "opencode_session_move",
    "opencode_session_interrupt",
    "opencode_worktree_create",
    "opencode_worktree_list",
    "opencode_models",
    "opencode_classify",
    "automation_create",
    "automation_list",
    "automation_pause",
    "automation_resume",
    "automation_delete",
})

#: Tools that every session denies, whatever its scope and ``deny_tools`` say. Each one makes OpenCode run a
#: prompt, a shell command or a Code Mode action later, when no Belle turn asked for it and no person can approve
#: it: ``automation_create`` schedules one, ``automation_resume`` starts a paused one again. The other automation
#: tools run nothing later.
OUT_OF_TURN: frozenset[str] = frozenset({"automation_create", "automation_resume"})

#: Tools that every session denies unless its scope sets ``allow`` for them. ``opencode_session_interrupt`` acts on
#: the sessions of other conversations on the server, so a conversation gets it only when its scope opts in.
DENIED_BY_DEFAULT: frozenset[str] = frozenset({"opencode_session_interrupt"})

#: What a scope may name of OpenCode's own, with the levels OpenCode applies to each.
TOOL_LEVELS: Mapping[str, frozenset[str]] = {
    name: frozenset({LEVEL_DENY} if name in NEVER_ASKED else {LEVEL_ASK, LEVEL_DENY})
    for name in (*BUILTIN_ACTIONS, *OTHER_ACTIONS)
}


def tool_levels(deny_tools: Collection[str]) -> Mapping[str, frozenset[str]]:
    """``TOOL_LEVELS``, with ``allow`` for each tool that the backend denies by default and a scope can lift.

    That is a ``deny_tools`` name or a ``DENIED_BY_DEFAULT`` tool. Nothing lifts the deny of an ``OUT_OF_TURN`` tool,
    and on any other tool ``allow`` lifts nothing.
    """
    liftable = (frozenset(deny_tools) | DENIED_BY_DEFAULT) - OUT_OF_TURN
    return {name: levels | {LEVEL_ALLOW} if name in liftable else levels for name, levels in TOOL_LEVELS.items()}


def _only(action: str, names: Collection[str] | None, effects: Mapping[str, str]) -> list[dict[str, str]]:
    """Deny every resource of ``action``, then give each of ``names`` the level of the action, or ``allow``."""
    if names is None:
        return []
    listed = effects.get(action, EFFECT_ALLOW)
    return [{"action": action, "resource": "*", "effect": EFFECT_DENY}] + [
        {"action": action, "resource": name, "effect": listed} for name in sorted(names)
    ]


def permission_rules(
    tools: Mapping[str, str],
    advertised: Callable[[str], str | None],
    skills_available: Collection[str] | None = None,
    skills_unavailable: Iterable[str] = (),
    subagents_available: Collection[str] | None = None,
) -> list[dict[str, str]]:
    """Write a scope's tool levels as a session ruleset, one rule per action.

    ``advertised`` gives the name OpenCode advertises one of Belle's own tools
    under, which is also its action, and nothing for any other name. A
    built-in tool is written on the action that gates it. A name that is
    neither is written as it stands: it may be a tool of a server the operator
    mounted, which OpenCode gates by its advertised name. A name of Belle's
    that Belle does not serve and that spells a built-in action of another
    name, as ``classify`` spells ``opencode_classify``'s, gets no rule: it
    names no tool of OpenCode's. A rule on an action
    OpenCode does not know matches nothing, and the host reports such a name
    at start.

    Two tools of one action take the stricter of their levels. A tool the
    scope does not name gets no rule, so an empty scope restricts only the
    ``DENIED_BY_DEFAULT`` and ``OUT_OF_TURN`` tools. Their denies come last
    and so hold over any rule. A ``DENIED_BY_DEFAULT`` tool keeps its deny
    unless ``tools`` sets ``allow`` for it: an ``ask`` on it holds nothing.

    The skill rules follow the tool levels: OpenCode applies the last rule that matches.
    A ``skills_available`` list, ``None`` for every skill, denies every skill
    on the ``skill`` action, then gives each listed skill the level of
    ``skill`` itself, or ``allow``. Then each name in ``skills_unavailable``
    gets a ``deny`` rule for that skill alone. So a skill is usable where
    ``capability_catalog.scope_allows`` allows it. A ``subagents_available`` list
    does the same on the ``subagent`` action, whose resource is the subagent's id.
    """
    effects: dict[str, str] = {}
    for name, level in tools.items():
        effect = _EFFECTS.get(level)
        if effect is None:
            continue
        action = advertised(name) or BUILTIN_ACTIONS.get(name, name)
        # The scope's name is Belle's tool, which Belle does not serve. Written as it stands, the rule would
        # govern OpenCode's tool of that name, which the scope names otherwise. The host says so at start.
        if name in SCOPE_NAMES and action == name:
            continue
        if effects.get(action) != EFFECT_DENY:
            effects[action] = effect
    rules = [{"action": action, "resource": "*", "effect": effect} for action, effect in effects.items()]
    skill = BUILTIN_ACTIONS["skill"]
    rules += _only(skill, skills_available, effects)
    rules += [{"action": skill, "resource": name, "effect": EFFECT_DENY} for name in sorted(skills_unavailable)]
    rules += _only("subagent", subagents_available, effects)
    defaults = [name for name in sorted(DENIED_BY_DEFAULT) if tools.get(name) not in (LEVEL_ALLOW, LEVEL_DENY)]
    return rules + [
        {"action": BUILTIN_ACTIONS.get(name, name), "resource": "*", "effect": EFFECT_DENY}
        for name in (*defaults, *sorted(OUT_OF_TURN))
    ]
