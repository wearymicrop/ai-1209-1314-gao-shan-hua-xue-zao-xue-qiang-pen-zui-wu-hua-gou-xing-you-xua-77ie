"""Freeze-clogged slope shard interception with marginal wet-bulb configuration shielding."""

from .contracts import (
    GuardedConfigResult,
    GuardedNozzleEntry,
    IceGuardThresholds,
    JointDefenseDecision,
    ZoneFreezeDecision,
)
from .joint_defense import decide_joint_defense
from .service import IceGuardScreen

__all__ = [
    "GuardedConfigResult",
    "GuardedNozzleEntry",
    "IceGuardScreen",
    "IceGuardThresholds",
    "JointDefenseDecision",
    "ZoneFreezeDecision",
    "decide_joint_defense",
]
