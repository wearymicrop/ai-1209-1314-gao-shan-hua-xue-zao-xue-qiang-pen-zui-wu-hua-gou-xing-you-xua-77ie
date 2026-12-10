"""Contracts for freeze-clogging slope screening and marginal wet-bulb shielding."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from snowgun_opt.resort_store.contracts import FrozenZoneAlert


@dataclass(slots=True)
class IceGuardThresholds:
    """Generation-bound freeze risk limits and marginal wet-bulb preservation band."""

    policy_gen: str
    warn_freeze_mean: float = 0.40
    block_freeze_mean: float = 0.65
    dampen_scale: float = 0.30
    marginal_wb_low: float = -2.5
    marginal_wb_high: float = -0.5
    max_marginal_freeze: float = 0.22
    # Coordinated piste-level joint freeze defense (联防) policy knobs.
    joint_defense_enabled: bool = True
    joint_residual_avg_risk: float = 0.45
    joint_residual_max_risk: float = 0.55
    joint_yield_loss_rate: float = 0.15
    joint_risk_reduction: float = 0.45
    joint_risk_value_weight: float = 1.0
    joint_safety_preempts_cost: bool = True


@dataclass(slots=True)
class ZoneFreezeDecision:
    """Per-piste freeze-clog screening decision and effective gradient scale."""

    piste_zone: str
    policy_gen: str
    action: str  # PASS | DAMPENED | BLOCKED
    zone_scale: float
    avg_freeze_risk: float
    alert_tag: str
    shielded_guns: list[str] = field(default_factory=list)


@dataclass(slots=True)
class GuardedNozzleEntry:
    """Nozzle candidate after ice-guard dampening and marginal wet-bulb protection."""

    gun_tag: str
    piste_zone: str
    policy_gen: str
    raw_score_ticks: int
    effective_ticks: int
    effective_score: float
    scale_used: float
    tag_status: str  # PASS | DAMPENED | MARGINAL_SHIELDED | BLOCKED
    raw_wetbulb_c: float | None
    freeze_risk: float
    snow_yield_label: float = 0.0
    raw_rank: int = 0
    final_rank: int = 0


@dataclass(slots=True)
class JointDefenseDecision:
    """System verdict on whether a piste's remaining guns need coordinated freeze defense.

    The decision is fully deterministic from the guard entries and thresholds and carries
    both machine-readable trigger codes/metrics and operator-facing basis lines.
    """

    piste_zone: str
    policy_gen: str
    activate: bool
    action: str  # JOINT_DEFENSE | RELEASE_NORMAL | JOINT_DEFENSE_DISABLED
    trigger_codes: list[str] = field(default_factory=list)
    basis: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    rationale: str = ""
    fleet_gun_total: int = 0
    residual_gun_total: int = 0
    protected_gun_total: int = 0
    blocked_gun_total: int = 0
    fleet_avg_freeze_risk: float = 0.0
    fleet_max_freeze_risk: float = 0.0
    residual_avg_freeze_risk: float = 0.0
    residual_max_freeze_risk: float = 0.0
    elevated_gun_total: int = 0
    critical_wetbulb_gun_total: int = 0
    yield_base: float = 0.0
    estimated_yield_loss: float = 0.0
    risk_exposure_before: float = 0.0
    risk_exposure_after: float = 0.0
    benefit_units: float = 0.0
    cost_units: float = 0.0
    decision_score: float = 0.0

    @property
    def activated(self) -> bool:
        """Alias for callers that prefer the past-participle naming."""

        return self.activate

    @property
    def should_joint_defend(self) -> bool:
        return self.activate

    @property
    def should_activate(self) -> bool:
        return self.activate

    @property
    def reason(self) -> str:
        """Primary operator-facing rationale (alias of ``rationale``)."""

        return self.rationale

    @property
    def reasons(self) -> list[str]:
        """Evidence basis lines (alias of ``basis``)."""

        return self.basis


@dataclass(slots=True)
class GuardedConfigResult:
    """Complete ice-guard screening output with alerts ready for store archival."""

    policy_gen: str
    zone_decisions: dict[str, ZoneFreezeDecision]
    zone_scales: dict[str, float]
    ranked_configs: list[GuardedNozzleEntry]
    alerts: list[FrozenZoneAlert]
    marginal_shielded_total: int
    # Authoritative per-gun contribution scale keyed by (piste_zone, gun_tag).
    # This is the exact disposition used by the gradient accumulator so that the
    # displayed ranking and the learned weights never diverge.
    gun_scales: dict[tuple[str, str], float] = field(default_factory=dict)
    joint_decisions: dict[str, JointDefenseDecision] = field(default_factory=dict)
    joint_defense_total: int = 0

    @property
    def contribution_scales(self) -> dict[tuple[str, str], float]:
        """Alias for :attr:`gun_scales` emphasizing the update contribution."""

        return self.gun_scales

    @property
    def joint_defense(self) -> dict[str, JointDefenseDecision]:
        """Alias for :attr:`joint_decisions`."""

        return self.joint_decisions

    @property
    def joint_defense_decisions(self) -> dict[str, JointDefenseDecision]:
        """Alternative explicit name for the per-zone joint-defense verdicts."""

        return self.joint_decisions
