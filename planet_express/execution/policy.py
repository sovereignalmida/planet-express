"""
planet_express/execution/policy.py — is an action allowed, automatic, or approval-gated?

Configurable forbidden and directly requestable risks, with structural autonomy limits:
R0 observations run automatically; mutations require human approval. Unknown actions,
unknown risk classes and refused targets fail closed.
"""

from dataclasses import dataclass

from planet_express.core import config
from planet_express.core.config_schema import AutonomyConfig
from planet_express.execution import actions, runbook as runbooks

RISK_LEVELS = ("R0", "R1", "R2", "R3", "R4")
OPERATOR_ORIGINS = frozenset({"telegram", "telegram-direct", "dashboard", "dashboard-direct"})
RUNBOOK_ORIGINS = frozenset({
    "telegram", "telegram-direct", "dashboard", "dashboard-direct", "incident", "chat",
    "planner", "zoidberg", "system", "install", "amy", "mission", "repair",
})
# 5.2 known repairs (docs/designs/v5.2-known-repairs.md): the third automatic exception, and the only shape origin `repair` may
# run. One container's Compose restart, then a read of that same container's NFS folders. Local only (not in REMOTE_ORIGINS),
# never a network-guarded service. Second review: any change here.
REPAIR_SHAPE = ("service.restart", "check.nfs_path")


def is_repair_shape(runbook: runbooks.Runbook) -> bool:
    steps = runbook.steps
    if tuple(step.type for step in steps) != REPAIR_SHAPE:
        return False
    restart, check = steps
    if runbooks.is_remote(restart) or runbooks.is_remote(check):
        return False
    # The check reads the container the restart restarted: same project, service and container, from one binding.
    same = ("project", "service", "container", "container_id", "compose_path")
    return (restart.params.get("service") == check.binding.get("service")
            and all(restart.binding.get(key) == check.binding.get(key) for key in same))
DIRECT_RUNBOOK_ORIGINS = frozenset({"telegram-direct", "dashboard-direct"})
# `mission` (v4) is deliberately absent from LIMIT_EXEMPT_ORIGINS and from the automatic exceptions inside
# `decide_runbook`: a mission's typed step obeys T24's attempt limits and is never unattended. Its mutating steps run only
# under the mission's own approval row (see `decide_runbook(mission_approved=...)`).
# Origins whose runs are not counted by T24's attempt limits. Operator origins, because a human
# asking for something is the gate the limits stand in for — and `rollback`, because an undo is the
# safety valve: you always roll back something that just happened, so a cooldown on the target
# would refuse exactly the runs that most need to work. A rollback's *risk* is still checked
# (CommandService.rollback), and its steps are the inverses of an approval that already existed.
LIMIT_EXEMPT_ORIGINS = OPERATOR_ORIGINS | frozenset({"rollback"})
# Multi-host level 3 (docs/designs/multi-host-level-3.md §4, §7): who may ask for a change on ANOTHER host. A person, or an
# incident card a person then approves. The planner, chat, Amy, install, missions and the unattended origins never reach
# another host, with ONE exception (3B §10, `_decide_remote`): zoidberg's `update.canary`, not guarded, on a host whose
# config says `updates: weekly` (off by default). Nothing else remote is ever automatic (decision 1).
REMOTE_ORIGINS = OPERATOR_ORIGINS | frozenset({"incident"})


def host_updates_weekly(alias: str | None) -> bool:
    """3B §10: the operator turned the weekly pass on for this host (`multi_host.hosts[].updates: weekly`, default off)."""
    if not alias:
        return False
    return any(entry.ssh == alias and getattr(entry, "updates", "off") == "weekly" for entry in config.MULTI_HOST.hosts)


def _remote_step_guarded(step) -> bool:
    params = step.params
    name = params.get("container") if "container" in params else params.get("stack", "")
    return actions.is_network_guarded(str(name or ""), str(params.get("service", "")))


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    needs_approval: bool
    risk: str | None
    reason: str


@dataclass(frozen=True)
class RunbookDecision:
    allowed: bool
    needs_approval: bool
    automatic: bool
    risk: str | None
    reason: str
    pairs: list[tuple[str, str]]


def decide(
    action: str, target_error: str | None = None, *, autonomy: AutonomyConfig | None = None,
) -> PolicyDecision:
    autonomy = config.AUTONOMY if autonomy is None else autonomy
    spec = actions.REGISTRY.get(action)
    if spec is None:
        return PolicyDecision(False, False, None, f"unknown action {action!r}")
    if spec.risk not in RISK_LEVELS:
        return PolicyDecision(False, False, spec.risk, f"unknown risk class {spec.risk!r} for {action}")
    if spec.risk in autonomy.forbidden_risks:
        return PolicyDecision(False, False, spec.risk, f"{action} is {spec.risk}: never allowed")
    if target_error is not None:
        return PolicyDecision(False, False, spec.risk, f"target refused: {target_error}")
    # D23: non-rollbackable mutations must never become automatic, even if the
    # automatic-risk rule below is expanded in a future edit.
    if spec.risk != "R0" and not spec.rollbackable:
        return PolicyDecision(True, True, spec.risk, f"{spec.risk}: needs approval")
    # D31: only R0 reads are automatic; rollbackable restarts still need approval.
    if spec.risk == "R0":
        return PolicyDecision(True, False, spec.risk, f"{spec.risk}: runs automatically")
    return PolicyDecision(True, True, spec.risk, f"{spec.risk}: needs approval")


# Risks a signed-in operator may originate without re-proving the passphrase (T47). Anything
# above this asks again: taking a stack down and writing a compose file are not things to do
# on the strength of a browser tab someone left open.
#
# Deliberately NOT configurable. The ceiling in AutonomyConfig says what a surface may reach
# at all; this says what it may reach without asking. Two knobs for one decision is how a
# gate ends up switched off by whoever found it inconvenient.
UNELEVATED_RISKS = frozenset({"R0", "R1"})


# Origins that can hold an elevated session, and so can be asked for one. A chat message
# cannot re-prove a passphrase, so requiring elevation of Telegram would not raise its bar --
# it would refuse the request forever. What governs Telegram is its ceiling, which is now its
# own (see AutonomyConfig.direct_request_risks_by_origin).
ELEVATABLE_ORIGINS = frozenset({"dashboard-direct"})


def requires_elevation(risk: str, origin: str = "dashboard-direct") -> bool:
    """Whether originating this risk from this origin needs an elevated session.

    The one place this is decided. The dashboard route, the command service and the config
    service all ask here rather than each keeping a list -- every time that rule has lived in
    two places in this feature, the second copy is the one that went stale.
    """
    return origin in ELEVATABLE_ORIGINS and risk not in UNELEVATED_RISKS


def allows_direct_request(risk: str, origin: str, *,
                          autonomy: AutonomyConfig | None = None) -> bool:
    """Whether `origin` may originate a request at this risk without an approval.

    `origin` is required and has no default. The ceiling used to be one number shared by every
    direct origin; now that a browser can prove an elevated session and a chat message cannot,
    a caller that does not say which surface is asking cannot be given a correct answer.
    """
    autonomy = config.AUTONOMY if autonomy is None else autonomy
    return risk in autonomy.direct_risks_for(origin)


def decide_runbook(
    runbook: runbooks.Runbook, origin: str, *, autonomy: AutonomyConfig | None = None,
    mission_approved: bool = False, guarded_touch_approved: bool = False,
) -> RunbookDecision:
    """Apply the existing risk policy to a fully validated multi-step runbook.

    `mission_approved` is only ever read for origin `mission`, and only the missions package may compute it
    (`missions.approvals.mission_step_approved`): True means a `mission_approvals` row exists for the mission's CURRENT grant
    hash. A mission's mutating typed step without it is refused outright (it never becomes an unrelated v3 approval card);
    with it, the mission approval is the approval (a step on a network-guarded service also needs `guarded_touch_approved`, the
    explicit protected-touch approval from `missions.approvals.guarded_touch_approved`), so the step is allowed without a second card. It is never automatic."""
    autonomy = config.AUTONOMY if autonomy is None else autonomy
    if origin not in RUNBOOK_ORIGINS:
        return RunbookDecision(False, False, False, None, f"unknown origin {origin!r}", [])
    unknown = [step.type for step in runbook.steps if step.type not in runbooks.STEP_TYPES]
    if unknown:
        return RunbookDecision(
            False, False, False, None, f"unknown step type {unknown[0]!r}", [],
        )
    step_risks = [runbooks.STEP_TYPES[step.type].risk for step in runbook.steps]
    pairs = runbooks.mutating_pairs(runbook)
    unknown_risks = [value for value in step_risks if value not in RISK_LEVELS]
    if unknown_risks:
        return RunbookDecision(
            False, False, False, unknown_risks[0],
            f"unknown risk class {unknown_risks[0]!r}", pairs,
        )
    computed_risk = runbooks.risk(runbook)
    if computed_risk in autonomy.forbidden_risks:
        return RunbookDecision(
            False, False, False, computed_risk,
            f"runbook is {computed_risk}: never allowed", pairs,
        )
    if runbooks.runbook_host(runbook) is not None:
        return _decide_remote(runbook, origin, computed_risk, pairs, autonomy)
    if origin == "mission":
        # A mutating step must name a stack, which a scope check can be made against. (`missions.typed_steps` enforces the same rule;
        # this copy is for any path that reaches the policy without it.) One with empty params
        # (stack.up_all, prune.safe, ...) has no target at all: it would slip past both the network guard and the grant's scope.
        untargeted = [step.type for step in runbook.steps
                      if runbooks.STEP_TYPES[step.type].risk != "R0" and not step.params.get("stack")]
        if untargeted:
            return RunbookDecision(False, False, False, computed_risk,
                                   f"{untargeted[0]} names no target a mission may touch", pairs)
        if not guarded_touch_approved and any(
                actions.is_network_guarded(str(step.params.get("stack", "")), str(step.params.get("service", "")))
                for step in runbook.steps):
            # The network guard applies to a mission as it does to the weekly pass: a guarded stack or service (DNS, ingress,
            # VPN) is reached only through an explicit protected-touch approval, never through the mission's ordinary approval.
            return RunbookDecision(False, False, False, computed_risk,
                                   "network-guarded services need an explicit protected-touch approval", pairs)
        if computed_risk != "R0" and not mission_approved:
            return RunbookDecision(
                False, False, False, computed_risk,
                "a mission's mutating step needs an approval for the mission's current grant hash", pairs,
            )
        if computed_risk == "R0":
            return RunbookDecision(True, False, False, computed_risk, "R0: a read from a mission", pairs)
        return RunbookDecision(
            True, False, False, computed_risk, f"{computed_risk}: covered by the mission's approval", pairs,
        )
    if origin in DIRECT_RUNBOOK_ORIGINS:
        if not allows_direct_request(computed_risk, origin, autonomy=autonomy):
            return RunbookDecision(
                False, False, False, computed_risk,
                f"{computed_risk}: not directly requestable", pairs,
            )
        return RunbookDecision(
            True, False, False, computed_risk, f"{computed_risk}: direct operator request", pairs,
        )
    if origin == "repair" and not is_repair_shape(runbook):
        return RunbookDecision(False, False, False, computed_risk,
                               "repair runs only a container restart followed by a read of its NFS folders", pairs)
    automatic = (
        origin == "repair"
    ) or (
        origin == "system" and all(step.type == "prune.safe" for step in runbook.steps)
    ) or (
        origin == "zoidberg" and all(step.type == "update.canary" for step in runbook.steps)
    )
    if automatic and any(actions.is_network_guarded(str(step.params.get("stack", "")), str(step.params.get("service", "")))
                         for step in runbook.steps):
        # The weekly pass and safe-prune never touch the network guard, whatever a runbook says; a guarded update
        # exists only as a person's approved plan.
        return RunbookDecision(False, False, False, computed_risk, "network-guarded services are never automatic", pairs)
    if automatic:
        return RunbookDecision(
            True, False, True, computed_risk, f"{computed_risk}: approved automatic exception", pairs,
        )
    if computed_risk == "R0":
        return RunbookDecision(
            True, False, True, computed_risk, "R0: runs automatically", pairs,
        )
    return RunbookDecision(
        True, True, False, computed_risk, f"{computed_risk}: needs approval", pairs,
    )


def _decide_remote(runbook, origin: str, computed_risk: str, pairs, autonomy) -> RunbookDecision:
    """A runbook on another host: the local tiers and direct-request rules (decision 1), with three differences. Only a
    person or an incident card may ask; a network-guarded target is refused, except AdGuard's update through a card, as
    locally (3B §2.4); and nothing is automatic except the one rule below.

    The one remote automatic rule (3B §10, second review): origin `zoidberg`, only `update.canary` steps, no guarded
    target, on a host whose config says `updates: weekly`."""
    host = runbooks.runbook_host(runbook)
    if origin == "zoidberg":
        if not all(step.type == "update.canary" for step in runbook.steps):
            return RunbookDecision(False, False, False, computed_risk, f"zoidberg may not act on another host ({host}) except to update",
                                   pairs)
        if any(_remote_step_guarded(step) for step in runbook.steps):
            return RunbookDecision(False, False, False, computed_risk, "network-guarded services are never automatic",
                                   pairs)
        if not host_updates_weekly(host):
            return RunbookDecision(False, False, False, computed_risk, f"the weekly pass is off for {host}", pairs)
        return RunbookDecision(True, False, True, computed_risk,
                               f"{computed_risk}: the weekly pass, turned on for {host}", pairs)
    if origin not in REMOTE_ORIGINS:
        return RunbookDecision(False, False, False, computed_risk, f"{origin} may not act on another host ({host})", pairs)
    for step in runbook.steps:
        if runbooks.STEP_TYPES[step.type].risk == "R0" or not _remote_step_guarded(step):
            continue
        guarded_update = (step.type == "update.canary" and origin not in DIRECT_RUNBOOK_ORIGINS
                          and actions.guarded_update_allowed(str(step.params.get("stack", "")),
                                                             str(step.params.get("service", ""))))
        if not guarded_update:
            return RunbookDecision(False, False, False, computed_risk,
                                   "network-guarded services on another host are not changed by PE", pairs)
    if origin in DIRECT_RUNBOOK_ORIGINS:
        if not allows_direct_request(computed_risk, origin, autonomy=autonomy):
            return RunbookDecision(False, False, False, computed_risk, f"{computed_risk}: not directly requestable", pairs)
        return RunbookDecision(True, False, False, computed_risk, f"{computed_risk}: direct operator request on {host}",
                               pairs)
    if computed_risk == "R0":
        return RunbookDecision(True, False, False, computed_risk, f"R0: a read on {host}, never automatic", pairs)
    return RunbookDecision(True, True, False, computed_risk, f"{computed_risk}: needs approval ({host})", pairs)


DAY_SECONDS = 86400


def limit_lookback_seconds(*, autonomy: AutonomyConfig | None = None) -> float:
    """How far back attempt history must be read to enforce BOTH limits. A cooldown longer than
    the 24h cap window would otherwise expire early (Codex review, T24)."""
    autonomy = config.AUTONOMY if autonomy is None else autonomy
    return max(DAY_SECONDS, autonomy.cooldown_seconds)


def limit_refusal(
    attempts: list[float], now: float, *, requested: int = 1,
    autonomy: AutonomyConfig | None = None,
) -> str | None:
    """Check cooldown first, then the rolling 24-hour attempt cap.

    `requested` is how many attempts on this pair the caller is about to make: a runbook that
    restarts one service four times asks for four, and the cap counts all four (Codex, T41) —
    otherwise the plan is approved and the engine, which reserves without a cap, runs them all.
    """
    autonomy = config.AUTONOMY if autonomy is None else autonomy
    if attempts and now - max(attempts) < autonomy.cooldown_seconds:
        minutes = int((now - max(attempts)) // 60)
        cooldown = autonomy.cooldown_seconds // 60
        return f"cooling down: last attempt {minutes}m ago, cooldown {cooldown}m"
    count = sum(attempt >= now - DAY_SECONDS for attempt in attempts)
    if count + requested > autonomy.max_attempts_per_day:
        extra = f" plus {requested} requested" if requested > 1 else ""
        return (f"attempt cap reached: {count} in 24h{extra} "
                f"(max {autonomy.max_attempts_per_day})")
    return None
