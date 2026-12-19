"""v2 领域层:一等公民 dataclass + 状态机(纯 Python,无框架依赖)。"""
from agentteam.v2.domain.discipline import ROUTER_DISCIPLINE, WORKER_DISCIPLINE
from agentteam.v2.domain.events import EVENTS, TicketStatus, SessionStatus
from agentteam.v2.domain.mandate import Mandate, policy_version_for_pool
from agentteam.v2.domain.ticket import Ticket
from agentteam.v2.domain.worker import WorkerDef, normalize_model, worker_from_row

__all__ = [
    "ROUTER_DISCIPLINE",
    "WORKER_DISCIPLINE",
    "EVENTS",
    "TicketStatus",
    "SessionStatus",
    "Mandate",
    "policy_version_for_pool",
    "Ticket",
    "WorkerDef",
    "normalize_model",
    "worker_from_row",
]
