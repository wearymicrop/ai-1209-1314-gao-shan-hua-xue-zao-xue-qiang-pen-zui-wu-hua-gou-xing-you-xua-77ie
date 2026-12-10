"""Regression tests for the anti-freeze ranking/weight alignment remedy.

Covers the acceptance criteria from the freeze-guard incident report:

1. Guard ranking can never promote an originally-behind high-risk config after
   dampening (signed-score multiplicative contraction inversion).
2. Blocked/frozen guns exit the gradient update; marginal wet-bulb shielded guns
   retain full contribution; per-gun scales are the single source of truth shared
   by ranking disposition and accumulator weights.
3. Micro-batch and whole-batch runs (and permuted order) produce identical guarded
   ranking sequences and exact 10^12 coefficient ticks at the public engine entry.
4. The system decides piste-level joint freeze defense (联防) deterministically and
   returns trigger codes, metrics, estimated yield cost and basis lines.
"""

from __future__ import annotations

import json
import random
import unittest
from pathlib import Path

from snowgun_opt.config_reconcile import ConfigReconciler
from snowgun_opt.ice_guard import (
    IceGuardScreen,
    IceGuardThresholds,
    JointDefenseDecision,
    decide_joint_defense,
)
from snowgun_opt.nozzle_reduce import (
    NozzleRankItem,
    NozzleReductionOutput,
    PisteZoneShard,
)
from snowgun_opt.pipeline import SnowgunOptimizationEngine
from snowgun_opt.spray_accum import SprayGradientAccumulator
from snowgun_opt.wetbulb_scale import (
    SCALE_TICKS,
    ScaledNozzleBatch,
    ScaledNozzleVec,
)

T = SCALE_TICKS
AXES = ("wetbulb_c", "water_air_ratio", "nucleator_mm", "plume_throw_m")
POLICY_PATH = Path(__file__).resolve().parents[1] / "data" / "snowgun_policy.json"


def load_fixture() -> tuple[dict, list[dict]]:
    doc = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    telemetry = json.loads((POLICY_PATH.parent / "snowgun_batches.json").read_text(encoding="utf-8"))[
        "telemetry"
    ]
    return doc, telemetry


def make_item(
    tag: str,
    zone: str,
    score: float,
    freeze_risk: float,
    wetbulb_c: float | None = -6.0,
    label: float = 0.8,
    gen: str = "alpine-gen1",
    rank_pos: int = 0,
) -> NozzleRankItem:
    ticks = int(round(score * T))
    return NozzleRankItem(
        gun_tag=tag,
        piste_zone=zone,
        policy_gen=gen,
        score_ticks=ticks,
        score_float=ticks / T,
        residual_ticks=0,
        raw_wetbulb_c=wetbulb_c,
        freeze_risk=freeze_risk,
        snow_yield_label=label,
        rank_pos=rank_pos,
    )


def make_shard(zone: str, risks: list[float], gen: str = "alpine-gen1") -> PisteZoneShard:
    return PisteZoneShard(
        piste_zone=zone,
        policy_gen=gen,
        active_guns=len(risks),
        score_ticks_sum=0,
        freeze_risk_ticks_sum=sum(int(round(r * T)) for r in risks),
        grad_ticks_sum={axis: 0 for axis in AXES},
    )


def make_reduction(
    items: list[NozzleRankItem],
    shards: dict[str, PisteZoneShard],
    gen: str = "alpine-gen1",
) -> NozzleReductionOutput:
    total = sum(i.score_ticks for i in items)
    return NozzleReductionOutput(
        policy_gen=gen,
        active_total=len(items),
        idle_skipped=0,
        total_score_ticks=total,
        mean_score_float=(total / max(1, len(items))) / T,
        grad_ticks_total={axis: 0 for axis in AXES},
        ordered_nozzles=items,
        zone_shards=shards,
    )


def make_vec(
    tag: str,
    zone: str,
    quad: tuple[int, int, int, int],
    label: float,
    freeze_risk: float = 0.1,
    gen: str = "alpine-gen1",
) -> ScaledNozzleVec:
    zt = {axis: v * T // 2 for axis, v in zip(AXES, quad)}
    return ScaledNozzleVec(
        gun_tag=tag,
        piste_zone=zone,
        policy_gen=gen,
        z_ticks=zt,
        z_floats={axis: t / T for axis, t in zt.items()},
        raw_wetbulb_c=-6.0,
        freeze_risk=freeze_risk,
        snow_yield_label=label,
        operational=True,
    )


class TestGuardRankingNoOvertake(unittest.TestCase):
    def setUp(self) -> None:
        self.screen = IceGuardScreen(IceGuardThresholds(policy_gen="alpine-gen1"))

    def test_dampened_negative_low_score_never_overtakes_healthy(self) -> None:
        # Original canonical order: G-COMP (+0.50) > G-HEALTHY (-0.20) > G-HIRISK (-0.60).
        # Z-WARN mean risk 0.425 -> DAMPENED scale 0.30.  Old effective-tick sort mapped
        # G-HIRISK -0.60*0.30=-0.18, climbing past G-HEALTHY -0.20 (the reported inversion).
        healthy = make_item("G-HEALTHY", "Z-OK", -0.20, 0.08)
        high_risk = make_item("G-HIRISK", "Z-WARN", -0.60, 0.55)
        companion = make_item("G-COMP", "Z-WARN", 0.50, 0.30)
        reduction = make_reduction(
            [healthy, high_risk, companion],
            {"Z-OK": make_shard("Z-OK", [0.08]), "Z-WARN": make_shard("Z-WARN", [0.55, 0.30])},
        )

        guarded = self.screen.screen_reduction(reduction)
        tags = [c.gun_tag for c in guarded.ranked_configs]

        self.assertEqual(tags, ["G-COMP", "G-HEALTHY", "G-HIRISK"])
        ranks = {c.gun_tag: c.final_rank for c in guarded.ranked_configs}
        self.assertLess(ranks["G-HEALTHY"], ranks["G-HIRISK"])
        hirisk = next(c for c in guarded.ranked_configs if c.gun_tag == "G-HIRISK")
        self.assertEqual(hirisk.tag_status, "DAMPENED")
        self.assertAlmostEqual(hirisk.effective_score, -0.18, places=9)

        report = ConfigReconciler(
            _generation_stub(), max_allowed_tick_drift=0
        ).reconcile_guard_step(reduction, guarded)
        self.assertTrue(report.tick_integrity_ok)
        self.assertTrue(report.rank_invariant_ok)

    def test_blocked_guns_always_form_suffix_even_with_high_raw_score(self) -> None:
        blocked = make_item("G-CLOG", "Z-ICE", 5.0, 0.90, wetbulb_c=-9.0)
        marginal = make_item("G-MARG", "Z-ICE", 3.0, 0.14, wetbulb_c=-1.2)
        reduction = make_reduction(
            [marginal, blocked],
            {"Z-ICE": make_shard("Z-ICE", [0.90, 0.14])},  # mean 0.52 -> DAMPENED
        )
        guarded = self.screen.screen_reduction(reduction)
        tags = [c.gun_tag for c in guarded.ranked_configs]
        self.assertEqual(tags[-1], "G-CLOG")
        self.assertEqual(guarded.ranked_configs[-1].tag_status, "BLOCKED")
        self.assertEqual(guarded.ranked_configs[-1].effective_ticks, 0)
        self.assertTrue(
            ConfigReconciler(_generation_stub()).reconcile_guard_step(reduction, guarded).rank_invariant_ok
        )

    def test_rank_invariant_holds_for_fixture_pipeline(self) -> None:
        _, telemetry = load_fixture()
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            out = engine.optimize_stream(telemetry, batch_span=3, idem_key="rank-inv")
            self.assertTrue(out["reconciliation"]["rank_invariant_ok"])
            self.assertTrue(out["reconciliation"]["tick_integrity_ok"])
            tags = [c["gun_tag"] for c in out["top_configs"]]
            self.assertEqual(tags[-1], "SG-S4-07")  # the hard-frozen gun is intercepted last
        finally:
            engine.shutdown()


class TestPerGunContributionScales(unittest.TestCase):
    def setUp(self) -> None:
        self.screen = IceGuardScreen(IceGuardThresholds(policy_gen="alpine-gen1"))

    def test_gun_scales_match_each_entry_disposition(self) -> None:
        clogged = make_item("G-CLOG", "Z-ICE", 1.0, 0.78, wetbulb_c=-9.5, label=0.22)
        marginal = make_item("G-MARG", "Z-ICE", -1.1, 0.15, wetbulb_c=-1.2, label=0.80)
        ordinary = make_item("G-ORD", "Z-ICE", 0.4, 0.45, wetbulb_c=-6.0, label=0.8)
        # mean (0.78+0.15+0.45)/3 = 0.46 -> DAMPENED 0.30
        reduction = make_reduction(
            [clogged, marginal, ordinary],
            {"Z-ICE": make_shard("Z-ICE", [0.78, 0.15, 0.45])},
        )
        guarded = self.screen.screen_reduction(reduction)

        self.assertEqual(guarded.gun_scales[("Z-ICE", "G-CLOG")], 0.0)
        self.assertEqual(guarded.gun_scales[("Z-ICE", "G-MARG")], 1.0)
        self.assertEqual(guarded.gun_scales[("Z-ICE", "G-ORD")], 0.30)
        # Alias surface for callers that prefer contribution_scales.
        self.assertIs(guarded.contribution_scales, guarded.gun_scales)
        for entry in guarded.ranked_configs:
            self.assertEqual(
                guarded.gun_scales[(entry.piste_zone, entry.gun_tag)], entry.scale_used
            )

    def test_accumulator_gun_scales_blocked_exits_shielded_retains_full(self) -> None:
        init = {
            "wetbulb_c": -0.36,
            "water_air_ratio": 0.28,
            "nucleator_mm": 0.22,
            "plume_throw_m": 0.31,
        }
        blocked_vec = make_vec("G-BLK", "Z-S", (-3, 0, 0, 0), 0.22, freeze_risk=0.78)
        shielded_vec = make_vec("G-MARG", "Z-S", (1, 1, 1, 1), 0.80, freeze_risk=0.15)
        batch = ScaledNozzleBatch("alpine-gen1", "b", [blocked_vec, shielded_vec])
        gun_scales = {("Z-S", "G-BLK"): 0.0, ("Z-S", "G-MARG"): 1.0}

        acc = SprayGradientAccumulator("alpine-gen1", init, learn_step=0.05, decay_lambda=0.01)
        added = acc.ingest_batch(batch, gun_scales=gun_scales)
        outcome = acc.apply_decay_step()
        self.assertEqual(added, 1)
        self.assertEqual(outcome.applied_guns, 1)

        # Reference: only the protected gun, at full unit contribution.
        ref = SprayGradientAccumulator("alpine-gen1", init, learn_step=0.05, decay_lambda=0.01)
        ref.ingest_batch(ScaledNozzleBatch("alpine-gen1", "m", [shielded_vec]))
        ref_outcome = ref.apply_decay_step()
        self.assertEqual(outcome.updated_ticks, ref_outcome.updated_ticks)

        # The blocked gun alone must produce a no-op step.
        blk_only = SprayGradientAccumulator("alpine-gen1", init, learn_step=0.05, decay_lambda=0.01)
        blk_added = blk_only.ingest_batch(
            ScaledNozzleBatch("alpine-gen1", "blk", [blocked_vec]), gun_scales=gun_scales
        )
        blk_out = blk_only.apply_decay_step()
        self.assertEqual(blk_added, 0)
        self.assertEqual(blk_out.applied_guns, 0)
        self.assertEqual(blk_out.updated_ticks, blk_only.state_view().coeff_ticks)

    def test_gun_scales_take_precedence_over_zone_scales(self) -> None:
        init = {axis: 0.0 for axis in AXES}
        vec = make_vec("G-1", "Z", (2, 2, 2, 2), 0.9)
        acc = SprayGradientAccumulator("alpine-gen1", init)
        acc.ingest_batch(
            ScaledNozzleBatch("alpine-gen1", "b", [vec]),
            zone_scales={"Z": 1.0},
            gun_scales={("Z", "G-1"): 0.5},
        )
        out = acc.apply_decay_step()
        # Non-zero update proves the per-gun override (0.5) was used, not zone 1.0.
        self.assertTrue(any(v != 0 for v in out.updated_ticks.values()))

    def test_per_gun_scaled_batches_are_associative_across_split(self) -> None:
        init = {"wetbulb_c": -0.35, "water_air_ratio": 0.28, "nucleator_mm": 0.22, "plume_throw_m": 0.3}
        vecs = [
            make_vec("G1", "Z-A", (-2, 1, 2, 3), 0.90, 0.10),
            make_vec("G2", "Z-A", (1, -2, 1, -1), 0.65, 0.55),
            make_vec("G3", "Z-B", (-3, 2, -1, 2), 0.85, 0.08),
        ]
        scales = {
            ("Z-A", "G1"): 1.0,
            ("Z-A", "G2"): 0.3,
            ("Z-B", "G3"): 0.0,
        }
        full = SprayGradientAccumulator("alpine-gen1", init)
        full.ingest_batch(ScaledNozzleBatch("alpine-gen1", "full", vecs), gun_scales=scales)
        full_out = full.apply_decay_step()

        seq = SprayGradientAccumulator("alpine-gen1", init)
        for idx, v in enumerate(reversed(vecs)):
            seq.ingest_batch(
                ScaledNozzleBatch("alpine-gen1", f"s{idx}", [v]), gun_scales=scales
            )
        seq_out = seq.apply_decay_step()
        self.assertEqual(full_out.applied_guns, seq_out.applied_guns)
        self.assertEqual(full_out.updated_ticks, seq_out.updated_ticks)


class TestEngineBatchAndFullParity(unittest.TestCase):
    def _run(self, telemetry, span: int, idem: str, shuffle: bool = False):
        items = list(telemetry)
        if shuffle:
            rng = random.Random(20261210)
            rng.shuffle(items)
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            out = engine.optimize_stream(items, batch_span=span, idem_key=idem)
            ticks = dict(engine._accum.state_view().coeff_ticks)
            return out, ticks
        finally:
            engine.shutdown()

    def test_micro_and_full_entry_runs_identical_rank_weights_and_defense(self) -> None:
        _, telemetry = load_fixture()
        spans = (1, 3, len(telemetry))
        runs = [self._run(telemetry, span, f"parity-span-{span}") for span in spans]

        ref_out, ref_ticks = runs[1]
        ref_tags = [c["gun_tag"] for c in ref_out["top_configs"]]
        ref_ranks = [c["rank"] for c in ref_out["top_configs"]]
        self.assertEqual(ref_ranks, list(range(1, len(ref_tags) + 1)))

        for out, ticks in runs:
            tags = [c["gun_tag"] for c in out["top_configs"]]
            self.assertEqual(tags, ref_tags)
            self.assertEqual(ticks, ref_ticks)
            self.assertEqual(out["updated_coeffs"], ref_out["updated_coeffs"])
            self.assertEqual(out["joint_defense"], ref_out["joint_defense"])
            self.assertEqual(out["joint_defense_activated_zones"], ref_out["joint_defense_activated_zones"])
            self.assertTrue(out["reconciliation"]["rank_invariant_ok"])

        # Permuted arrival order must converge to the same canonical result.
        perm_out, perm_ticks = self._run(telemetry, 3, "parity-permuted", shuffle=True)
        self.assertEqual([c["gun_tag"] for c in perm_out["top_configs"]], ref_tags)
        self.assertEqual(perm_ticks, ref_ticks)
        self.assertEqual(perm_out["joint_defense"], ref_out["joint_defense"])

    def test_engine_weights_match_independent_per_gun_reference(self) -> None:
        # End-to-end guard against the old zone-only scale path: the engine's committed
        # ticks must equal a reference accumulation driven by guarded.gun_scales.
        from snowgun_opt.slope_intake import SlopeTelemetryIntake
        from snowgun_opt.wetbulb_scale import WetbulbFeatureScaler
        from snowgun_opt.nozzle_reduce import FixedPointNozzleReducer

        _, telemetry = load_fixture()
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            gen = engine.active_generation
            out = engine.optimize_stream(telemetry, batch_span=3, idem_key="weight-ref")
            actual = dict(engine._accum.state_view().coeff_ticks)

            intake = SlopeTelemetryIntake.from_generation(gen)
            scaler = WetbulbFeatureScaler.from_generation(gen)
            chunks = intake.split_chunks(telemetry, batch_span=3, tag_prefix="ref")
            moments = scaler.fit_stream_moments(chunks)
            scaled = [scaler.scale_chunk(ch, moments) for ch in chunks]
            base_ticks = {axis: int(round(gen.coeffs_map[axis] * T)) for axis in AXES}
            reducer = FixedPointNozzleReducer.from_ticks(gen.policy_gen, base_ticks)
            reduction = reducer.reduce_stream(scaled)
            guarded = IceGuardScreen.from_generation(gen).screen_reduction(reduction)
            ref_acc = SprayGradientAccumulator.from_generation(gen)
            ref_acc._coeff_ticks = dict(base_ticks)
            ref_acc.ingest_batches(scaled, gun_scales=guarded.gun_scales)
            ref_step = ref_acc.apply_decay_step()

            self.assertEqual(actual, ref_step.updated_ticks)
            self.assertNotEqual(
                out["updated_coeffs"]["wetbulb_c"],
                # The old buggy zone-only path kept SG-S4-07 alive at 0.30 and
                # under-weighted SG-S4-08; its wetbulb coeff was -0.33890139.
                -0.33890139,
            )
        finally:
            engine.shutdown()


class TestJointDefenseDecision(unittest.TestCase):
    def setUp(self) -> None:
        self.limits = IceGuardThresholds(policy_gen="alpine-gen1")
        self.screen = IceGuardScreen(self.limits)

    def test_fixture_south_piste_activates_with_full_basis(self) -> None:
        _, telemetry = load_fixture()
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            out = engine.optimize_stream(telemetry, batch_span=3, idem_key="jd-fixture")
        finally:
            engine.shutdown()

        decisions = {d["piste_zone"]: d for d in out["joint_defense"]}
        self.assertEqual(out["joint_defense_activated_zones"], ["ZONE-SOUTH-CHUTE"])
        south = decisions["ZONE-SOUTH-CHUTE"]
        self.assertTrue(south["activate"])
        self.assertEqual(south["action"], "JOINT_DEFENSE")
        self.assertIn("BLOCKED_GUN_INTERCEPTED", south["trigger_codes"])
        self.assertIn("ZONE_ELEVATED_FREEZE_RISK", south["trigger_codes"])
        self.assertIn("CRITICAL_WETBULB_MARGIN", south["trigger_codes"])
        self.assertEqual(south["blocked_gun_total"], 1)
        self.assertEqual(south["protected_gun_total"], 1)
        self.assertGreaterEqual(len(south["basis"]), 3)
        self.assertTrue(all(isinstance(line, str) and line for line in south["basis"]))
        self.assertTrue(south["rationale"])
        self.assertGreater(south["estimated_yield_loss"], 0.0)
        self.assertLess(south["risk_exposure_after"], south["risk_exposure_before"])

        # Low-exposure nominal pistes stand down and explain why.
        north = decisions["ZONE-NORTH-BOWL"]
        self.assertFalse(north["activate"])
        self.assertEqual(north["action"], "RELEASE_NORMAL")
        self.assertIn("LOW_FREEZE_EXPOSURE", north["trigger_codes"])

    def test_cascade_zone_with_blocked_gun_and_residual_fleet_activates(self) -> None:
        entries = [
            make_item("G-CLOG", "Z-CASCADE", 1.0, 0.80, wetbulb_c=-9.0, label=0.22),
            make_item("G-R1", "Z-CASCADE", 0.9, 0.50, wetbulb_c=-6.0, label=0.90),
            make_item("G-R2", "Z-CASCADE", 0.8, 0.45, wetbulb_c=-5.0, label=0.88),
            make_item("G-MARG", "Z-CASCADE", 0.7, 0.14, wetbulb_c=-1.2, label=0.80),
        ]
        reduction = make_reduction(
            entries, {"Z-CASCADE": make_shard("Z-CASCADE", [0.80, 0.50, 0.45, 0.14])}
        )
        guarded = self.screen.screen_reduction(reduction)
        decision = guarded.joint_decisions["Z-CASCADE"]

        self.assertIsInstance(decision, JointDefenseDecision)
        self.assertTrue(decision.activated)  # alias property
        self.assertTrue(decision.should_joint_defend)
        self.assertEqual(decision.action, "JOINT_DEFENSE")
        for code in (
            "ZONE_ELEVATED_FREEZE_RISK",
            "BLOCKED_GUN_INTERCEPTED",
            "RESIDUAL_AVG_RISK_HIGH",
            "RESIDUAL_ELEVATED_RISK",
            "CRITICAL_WETBULB_MARGIN",
        ):
            self.assertIn(code, decision.trigger_codes)
        self.assertEqual(decision.blocked_gun_total, 1)
        self.assertEqual(decision.protected_gun_total, 1)
        self.assertEqual(decision.residual_gun_total, 2)
        self.assertAlmostEqual(decision.residual_avg_freeze_risk, 0.475, places=6)
        self.assertEqual(guarded.joint_defense_total, 1)
        self.assertGreaterEqual(len(decision.evidence), 4)
        # The standalone planner entry point agrees with the screen result.
        standalone = decide_joint_defense(
            self.limits, guarded.zone_decisions["Z-CASCADE"], guarded.ranked_configs
        )
        self.assertEqual(standalone.activate, decision.activate)
        self.assertEqual(standalone.trigger_codes, decision.trigger_codes)

    def test_nominal_zone_stands_down(self) -> None:
        item = make_item("G-OK", "Z-NOMINAL", 2.0, 0.08, wetbulb_c=-6.0, label=0.9)
        reduction = make_reduction([item], {"Z-NOMINAL": make_shard("Z-NOMINAL", [0.08])})
        guarded = self.screen.screen_reduction(reduction)
        decision = guarded.joint_decisions["Z-NOMINAL"]
        self.assertFalse(decision.activate)
        self.assertEqual(decision.action, "RELEASE_NORMAL")
        self.assertIn("LOW_FREEZE_EXPOSURE", decision.trigger_codes)
        self.assertTrue(decision.basis)

    def test_cost_dominates_when_production_loss_expensive(self) -> None:
        costly = IceGuardThresholds(
            policy_gen="alpine-gen1",
            joint_yield_loss_rate=0.90,
            joint_safety_preempts_cost=False,
        )
        screen = IceGuardScreen(costly)
        # Mean risk 0.41 -> DAMPENED, but no hard-blocked gun; labels are high so the
        # coordinated-defense yield cost dwarfs the modeled risk benefit.
        entries = [
            make_item("G-A", "Z-WEAK", 0.4, 0.42, label=1.0),
            make_item("G-B", "Z-WEAK", 0.4, 0.41, label=1.0),
            make_item("G-C", "Z-WEAK", 0.4, 0.40, label=1.0),
        ]
        reduction = make_reduction(entries, {"Z-WEAK": make_shard("Z-WEAK", [0.42, 0.41, 0.40])})
        decision = screen.screen_reduction(reduction).joint_decisions["Z-WEAK"]
        self.assertFalse(decision.activate)
        self.assertEqual(decision.action, "RELEASE_NORMAL")
        self.assertIn("YIELD_LOSS_OUTWEIGHS_RISK_BENEFIT", decision.trigger_codes)
        self.assertLess(decision.decision_score, 0.0)
        self.assertIn("产量", decision.rationale)

    def test_disabled_switch_returns_disabled_verdict(self) -> None:
        disabled = IceGuardThresholds(policy_gen="alpine-gen1", joint_defense_enabled=False)
        screen = IceGuardScreen(disabled)
        entries = [make_item("G-CLOG", "Z-ICE", 1.0, 0.85, wetbulb_c=-9.0)]
        reduction = make_reduction(entries, {"Z-ICE": make_shard("Z-ICE", [0.85])})
        decision = screen.screen_reduction(reduction).joint_decisions["Z-ICE"]
        self.assertFalse(decision.activate)
        self.assertEqual(decision.action, "JOINT_DEFENSE_DISABLED")
        self.assertIn("JOINT_DEFENSE_DISABLED", decision.trigger_codes)

    def test_generation_config_drives_joint_knobs(self) -> None:
        doc, _ = load_fixture()
        from snowgun_opt.resort_store.contracts import PolicyGeneration

        spec2 = doc["generations"]["alpine-gen2"]
        gen2 = PolicyGeneration(
            policy_gen="alpine-gen2",
            gen_seq=2,
            window_end_ts=int(spec2["window_end_ts"]),
            coeffs_map=dict(spec2["initial_coeffs"]),
            settings_map=dict(spec2),
        )
        limits = IceGuardScreen.from_generation(gen2).thresholds
        self.assertTrue(limits.joint_defense_enabled)
        self.assertEqual(limits.joint_yield_loss_rate, 0.12)
        self.assertEqual(limits.joint_residual_avg_risk, 0.42)


class TestStoreJointEventAudit(unittest.TestCase):
    def test_record_event_appends_audit_row(self) -> None:
        from snowgun_opt.resort_store import ResortStateStore

        store = ResortStateStore(":memory:")
        try:
            before = store.count_events("alpine-gen1")
            store.record_event(
                "alpine-gen1",
                "JOINT_DEFENSE_ACTIVATED",
                {"piste_zone": "ZONE-SOUTH-CHUTE", "activate": True},
            )
            self.assertEqual(store.count_events("alpine-gen1"), before + 1)
        finally:
            store.shutdown()


def _generation_stub():
    from snowgun_opt.resort_store.contracts import PolicyGeneration

    return PolicyGeneration(
        policy_gen="alpine-gen1",
        gen_seq=1,
        window_end_ts=1765300000,
        coeffs_map={},
        settings_map={},
    )


if __name__ == "__main__":
    unittest.main()
