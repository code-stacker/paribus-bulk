from dataclasses import dataclass, field
from typing import List, Optional, Any
import time


@dataclass
class CsvHospital:
    row: int
    name: str
    address: str
    phone: Optional[str] = None


@dataclass
class HospitalResult:
    row: int
    name: str
    address: str
    phone: Optional[str] = None
    hospital_id: Optional[Any] = None
    status: str = "queued"
    attempts: int = 0
    error: Optional[str] = None


@dataclass
class Batch:
    batch_id: str
    items: List[HospitalResult]
    status: str = "queued"
    batch_activated: bool = False
    activation_attempts: int = 0
    error: Optional[str] = None
    created_monotonic: float = field(default_factory=time.monotonic)
    started_monotonic: Optional[float] = None
    finished_monotonic: Optional[float] = None