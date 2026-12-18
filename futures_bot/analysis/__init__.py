"""Technical analysis, structure, patterns, regimes and context."""
from .context import ContextBuilder
from .indicators import compute, snapshot, trend_score, momentum_score
from .patterns import Pattern, detect as detect_patterns
from .regime import Regime, detect as detect_regime
from .structure import Structure, analyze as analyze_structure

__all__ = [
    "ContextBuilder", "compute", "snapshot", "trend_score", "momentum_score",
    "Pattern", "detect_patterns", "Regime", "detect_regime",
    "Structure", "analyze_structure",
]
