"""Deterministic piste-level joint freeze-defense (联防) decision planner.

After the per-gun ice guard has intercepted hard-frozen guns and shielded critical
wet-bulb configurations, the remaining operating guns on the same piste are normally
released.  They can still ice up in a cascade, while activating coordinated defense
(conservative shared operating mode) sacrifices some snow production.

This module makes that trade-off explicit and reproducible: every verdict carries the
trigger codes, raw metrics, an estimated yield loss and a human-readable basis.  It is
pure stdlib and O(N) per zone so batch partitioning cannot change the verdict.
"""

from __future__ import annotations

from .contracts import (
    GuardedNozzleEntry,
    IceGuardThresholds,
    JointDefenseDecision,
    ZoneFreezeDecision,
)

JOINT_DEFENSE_ACTION = "JOINT_DEFENSE"
RELEASE_NORMAL_ACTION = "RELEASE_NORMAL"
DEFENSE_DISABLED_ACTION = "JOINT_DEFENSE_DISABLED"

# Stable machine-readable trigger codes (safe for tests and audit logs).
CODE_ZONE_BLOCKED = "ZONE_FREEZE_BLOCK"
CODE_ZONE_DAMPENED = "ZONE_ELEVATED_FREEZE_RISK"
CODE_BLOCKED_GUN = "BLOCKED_GUN_INTERCEPTED"
CODE_RESIDUAL_AVG = "RESIDUAL_AVG_RISK_HIGH"
CODE_RESIDUAL_MAX = "RESIDUAL_MAX_RISK_HIGH"
CODE_RESIDUAL_ELEVATED = "RESIDUAL_ELEVATED_RISK"
CODE_CRITICAL_WETBULB = "CRITICAL_WETBULB_MARGIN"
CODE_NO_OPERATING_FLEET = "NO_OPERATING_FLEET"
CODE_LOW_EXPOSURE = "LOW_FREEZE_EXPOSURE"
CODE_COST_DOMINATES = "YIELD_LOSS_OUTWEIGHS_RISK_BENEFIT"
CODE_DEFENSE_DISABLED = "JOINT_DEFENSE_DISABLED"


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _in_marginal_band(wetbulb_c: float | None, limits: IceGuardThresholds) -> bool:
    if wetbulb_c is None:
        return False
    return limits.marginal_wb_low <= wetbulb_c <= limits.marginal_wb_high


def decide_joint_defense(
    limits: IceGuardThresholds,
    zone: ZoneFreezeDecision,
    entries: list[GuardedNozzleEntry],
) -> JointDefenseDecision:
    """Decide whether one piste needs coordinated freeze defense for its fleet.

    The fleet is every gun still operating after the hard block (positive contribution
    scale): ordinary PASS/DAMPENED releases plus explicitly marginal-shielded guns.
    BLOCKED entries are the intercepted guns that exited both ranking selection and the
    gradient update.
    """

    zone_entries = [e for e in entries if e.piste_zone == zone.piste_zone]

    def _is_blocked(e: GuardedNozzleEntry) -> bool:
        return e.tag_status == "BLOCKED" or e.scale_used <= 0.0

    # Status-based split is O(N) and avoids dataclass equality scans.  The guard
    # guarantees BLOCKED <-> zero contribution scale and MARGINAL_SHIELDED <-> 1.0.
    blocked = [e for e in zone_entries if _is_blocked(e)]
    protected = [e for e in zone_entries if e.tag_status == "MARGINAL_SHIELDED" and not _is_blocked(e)]
    residual = [
        e
        for e in zone_entries
        if not _is_blocked(e) and e.tag_status != "MARGINAL_SHIELDED" and e.scale_used > 0.0
    ]
    fleet = residual + protected

    residual_risks = [e.freeze_risk for e in residual]
    fleet_risks = [e.freeze_risk for e in fleet]
    res_avg = _mean(residual_risks)
    res_max = max(residual_risks) if residual_risks else 0.0
    fleet_avg = _mean(fleet_risks)
    fleet_max = max(fleet_risks) if fleet_risks else 0.0
    elevated_n = sum(1 for r in residual_risks if r >= limits.warn_freeze_mean)
    critical_wb_n = sum(1 for e in fleet if _in_marginal_band(e.raw_wetbulb_c, limits))

    trigger_codes: list[str] = []
    evidence: list[dict[str, object]] = []
    basis: list[str] = []

    def add_evidence(code: str, message: str, **metrics: object) -> None:
        trigger_codes.append(code)
        basis.append(message)
        evidence.append({"code": code, "message": message, **metrics})

    if zone.action == "BLOCKED":
        add_evidence(
            CODE_ZONE_BLOCKED,
            f"雪道 {zone.piste_zone} 均值冻堵风险 {zone.avg_freeze_risk:.3f} "
            f">= 拦截阈值 {limits.block_freeze_mean:.2f}，雪道级冻堵拦截已触发。",
            avg_freeze_risk=round(zone.avg_freeze_risk, 6),
            threshold=limits.block_freeze_mean,
        )
    elif zone.action == "DAMPENED":
        add_evidence(
            CODE_ZONE_DAMPENED,
            f"雪道 {zone.piste_zone} 均值冻堵风险 {zone.avg_freeze_risk:.3f} "
            f"处于降权区间 [{limits.warn_freeze_mean:.2f}, {limits.block_freeze_mean:.2f})，"
            f"现行权重缩放 {zone.zone_scale:.2f}。",
            avg_freeze_risk=round(zone.avg_freeze_risk, 6),
            zone_scale=zone.zone_scale,
        )

    if blocked:
        tags = ", ".join(e.gun_tag for e in sorted(blocked, key=lambda e: e.gun_tag))
        add_evidence(
            CODE_BLOCKED_GUN,
            f"雪道 {zone.piste_zone} 已有 {len(blocked)} 支冻堵枪退出更新与优选排位"
            f"（{tags}），同雪道在运枪存在连锁冻堵风险。",
            blocked_guns=[e.gun_tag for e in sorted(blocked, key=lambda e: e.gun_tag)],
            blocked_total=len(blocked),
            max_blocked_risk=round(max((e.freeze_risk for e in blocked), default=0.0), 6),
        )

    if residual and res_avg >= limits.joint_residual_avg_risk:
        add_evidence(
            CODE_RESIDUAL_AVG,
            f"放行的 {len(residual)} 支普通枪平均冻堵风险 {res_avg:.3f} "
            f">= 联防均值阈值 {limits.joint_residual_avg_risk:.2f}。",
            residual_avg_risk=round(res_avg, 6),
            threshold=limits.joint_residual_avg_risk,
        )

    if residual and res_max >= limits.joint_residual_max_risk:
        hot = max(residual, key=lambda e: e.freeze_risk)
        add_evidence(
            CODE_RESIDUAL_MAX,
            f"放行枪 {hot.gun_tag} 单点冻堵风险 {hot.freeze_risk:.3f} "
            f">= 联防峰值阈值 {limits.joint_residual_max_risk:.2f}，接近硬拦截线。",
            max_gun=hot.gun_tag,
            residual_max_risk=round(res_max, 6),
            threshold=limits.joint_residual_max_risk,
        )

    if elevated_n > 0:
        add_evidence(
            CODE_RESIDUAL_ELEVATED,
            f"放行枪中有 {elevated_n}/{len(residual)} 支风险不低于预警线 "
            f"{limits.warn_freeze_mean:.2f}。",
            elevated_gun_total=elevated_n,
            warn_threshold=limits.warn_freeze_mean,
        )

    if critical_wb_n > 0:
        add_evidence(
            CODE_CRITICAL_WETBULB,
            f"在运枪中有 {critical_wb_n} 支处于临界湿球区间 "
            f"[{limits.marginal_wb_low:.1f}°C, {limits.marginal_wb_high:.1f}°C]，"
            f"暖边际工况结冰窗口高。",
            critical_wetbulb_gun_total=critical_wb_n,
            band_low=limits.marginal_wb_low,
            band_high=limits.marginal_wb_high,
        )

    # Transparent production-vs-safety trade-off estimates.
    yield_base = sum(max(0.0, e.snow_yield_label) for e in fleet)
    yield_loss = yield_base * limits.joint_yield_loss_rate
    exposure_before = fleet_avg
    exposure_after = fleet_avg * (1.0 - limits.joint_risk_reduction)
    benefit_units = len(fleet) * max(0.0, exposure_before - exposure_after)
    cost_units = yield_loss
    decision_score = limits.joint_risk_value_weight * benefit_units - cost_units

    base = JointDefenseDecision(
        piste_zone=zone.piste_zone,
        policy_gen=limits.policy_gen,
        activate=False,
        action=RELEASE_NORMAL_ACTION,
        trigger_codes=trigger_codes,
        basis=basis,
        evidence=evidence,
        fleet_gun_total=len(fleet),
        residual_gun_total=len(residual),
        protected_gun_total=len(protected),
        blocked_gun_total=len(blocked),
        fleet_avg_freeze_risk=round(fleet_avg, 12),
        fleet_max_freeze_risk=round(fleet_max, 12),
        residual_avg_freeze_risk=round(res_avg, 12),
        residual_max_freeze_risk=round(res_max, 12),
        elevated_gun_total=elevated_n,
        critical_wetbulb_gun_total=critical_wb_n,
        yield_base=round(yield_base, 12),
        estimated_yield_loss=round(yield_loss, 12),
        risk_exposure_before=round(exposure_before, 12),
        risk_exposure_after=round(exposure_after, 12),
        benefit_units=round(benefit_units, 12),
        cost_units=round(cost_units, 12),
        decision_score=round(decision_score, 12),
    )

    if not limits.joint_defense_enabled:
        base.action = DEFENSE_DISABLED_ACTION
        base.trigger_codes.append(CODE_DEFENSE_DISABLED)
        base.basis.append(
            f"雪道 {zone.piste_zone} 联防开关关闭，系统仅执行既有降权/拦截与临界保留，"
            f"不触发雪道级联防。"
        )
        base.evidence.append({"code": CODE_DEFENSE_DISABLED, "activate": False})
        base.rationale = base.basis[-1]
        return base

    if not fleet:
        base.trigger_codes.append(CODE_NO_OPERATING_FLEET)
        base.basis.append(
            f"雪道 {zone.piste_zone} 无仍在运行的枪（{len(blocked)} 支全部冻堵拦截），"
            f"没有可联防的在运编队，维持拦截处置。"
        )
        base.evidence.append({"code": CODE_NO_OPERATING_FLEET, "blocked_total": len(blocked)})
        base.action = RELEASE_NORMAL_ACTION
        base.rationale = base.basis[-1]
        return base

    safety_mandate = zone.action == "BLOCKED" or bool(blocked)
    exposure_triggered = any(
        code in trigger_codes
        for code in (
            CODE_RESIDUAL_AVG,
            CODE_RESIDUAL_MAX,
            CODE_RESIDUAL_ELEVATED,
            CODE_CRITICAL_WETBULB,
        )
    )

    if safety_mandate and limits.joint_safety_preempts_cost:
        base.activate = True
        base.action = JOINT_DEFENSE_ACTION
        base.rationale = (
            f"雪道 {zone.piste_zone} 已发生冻堵拦截或雪道级冻结告警，安全优先于产量："
            f"对 {len(fleet)} 支在运枪（含 {len(protected)} 支临界湿球保留枪）启动联防；"
            f"预计牺牲成雪目标分 {yield_loss:.3f}/{yield_base:.3f}"
            f"（{limits.joint_yield_loss_rate * 100:.0f}%），"
            f"冻堵暴露均值 {exposure_before:.3f}→{exposure_after:.3f}。"
        )
        base.basis.append(base.rationale)
        return base

    if exposure_triggered and decision_score > 0.0:
        base.activate = True
        base.action = JOINT_DEFENSE_ACTION
        base.rationale = (
            f"雪道 {zone.piste_zone} 剩余放行枪冻堵暴露收益 "
            f"{benefit_units:.3f} 高于联防产量代价 {cost_units:.3f}"
            f"（净分 {decision_score:+.3f}），决定启动联防；"
            f"预计产量损失 {yield_loss:.3f}，风险暴露 "
            f"{exposure_before:.3f}→{exposure_after:.3f}。"
        )
        base.basis.append(base.rationale)
        return base

    # Stand down: either exposure is nominal or the production cost dominates.
    if exposure_triggered:
        code = CODE_COST_DOMINATES
        msg = (
            f"雪道 {zone.piste_zone} 虽有冻结信号，但联防产量代价 {cost_units:.3f} "
            f"不低于风险规避收益 {benefit_units:.3f}（净分 {decision_score:+.3f}），"
            f"系统决定维持放行并保留单枪降权监控。"
        )
    else:
        code = CODE_LOW_EXPOSURE
        msg = (
            f"雪道 {zone.piste_zone} 在运枪冻堵暴露低（均值 {fleet_avg:.3f}、峰值 {fleet_max:.3f}），"
            f"未达联防触发条件，按既有 PASS/降权处置放行，避免无谓少产雪。"
        )
    base.trigger_codes.append(code)
    base.basis.append(msg)
    base.evidence.append(
        {
            "code": code,
            "message": msg,
            "decision_score": round(decision_score, 6),
            "benefit_units": round(benefit_units, 6),
            "cost_units": round(cost_units, 6),
        }
    )
    base.action = RELEASE_NORMAL_ACTION
    base.rationale = msg
    return base
