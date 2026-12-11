"""Member B realistic load generator package for the Scalable Online-Exam Server."""

from loadgen.behaviors import (
    assign_groups,
    compute_backoff_s,
    deadline_spike_offsets,
    exponential_think_time,
    generate_answer,
    jittered_interval,
    poisson_arrivals,
    uniform_arrivals,
)
from loadgen.client import ClientConfig, ClientResult, ExamClient, RequestRecord

__all__ = [
    "ClientConfig",
    "ClientResult",
    "ExamClient",
    "RequestRecord",
    "assign_groups",
    "compute_backoff_s",
    "deadline_spike_offsets",
    "exponential_think_time",
    "generate_answer",
    "jittered_interval",
    "poisson_arrivals",
    "uniform_arrivals",
]
