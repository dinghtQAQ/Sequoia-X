"""收益研究协议与实验登记的公开接口。"""

from .experiments import EvaluationEvidence
from .flag_entry_diagnostics import compare_flag_rank_day, compare_flag_rankings
from .protocol import ResearchProtocol
from .registry import ResearchRegistry

__all__ = [
    "EvaluationEvidence",
    "ResearchProtocol",
    "ResearchRegistry",
    "compare_flag_rank_day",
    "compare_flag_rankings",
]
