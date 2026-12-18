"""Plain data classes for the planner. Nothing here knows about Frappe, so the solver can be tested without a site."""
from dataclasses import dataclass, field


@dataclass
class Point:
	key: str  # location name, used to share one matrix row between stops at the same place
	lat: float
	lng: float


@dataclass
class Job:
	id: str
	pickup: Point
	delivery: Point
	weight: float = 0
	volume: float = 0
	pickup_window: tuple[int, int] | None = None  # minutes from plan start
	delivery_window: tuple[int, int] | None = None
	pickup_service: int = 0
	delivery_service: int = 0
	vehicle_type: str | None = None
	needs: frozenset = frozenset()  # what a vehicle must provide: "dg", "dgdriver", "temp:<class>", ...
	segregation: str | None = None  # dangerous-goods segregation group: different groups never share a vehicle
	temp_class: str | None = None  # different temperature classes never share a vehicle
	allowed_types: frozenset | None = None  # vehicle types the delivery point accepts (None = any)
	max_vehicle: dict = field(default_factory=dict)  # delivery point access limits: {"weight": x, "length": y, "height": z}
	pinned_vehicle: str | None = None  # the job is on a draft trip of this vehicle: only that vehicle may carry it
	group: str | None = None  # who owns the cargo (customer)
	sharing: str = "Any"  # Any / Same Group Only / Alone
	priority: int = 1  # 1 normal, 2 high, 3 critical: multiplies the penalty for leaving the job out


@dataclass
class Vehicle:
	id: str
	start: Point
	end: Point
	capacity_weight: float = 0  # 0 = unlimited
	capacity_volume: float = 0
	shift: tuple[int, int] = (0, 24 * 60)
	max_route_minutes: int = 0
	cost_per_km: float = 0
	vehicle_type: str | None = None
	open_end: bool = False  # True: the route ends at the last stop, with no empty drive back to the start
	provides: frozenset = frozenset()  # matches Job.needs
	specs: dict = field(default_factory=dict)  # {"weight": x, "length": y, "height": z} compared with Job.max_vehicle


@dataclass
class Problem:
	jobs: list[Job]
	vehicles: list[Vehicle]
	objective: str = "Minimise Distance"
	time_limit_seconds: int = 10
	unassigned_penalty: int = 1_000_000
	overdue_windows: int = 0
	warnings: list = field(default_factory=list)
	lifo: bool = False  # on one vehicle, the load picked up last is dropped first (no crossing pickup/drop intervals)


@dataclass
class RouteStop:
	vehicle: str
	sequence: int
	kind: str  # Start / Pickup / Delivery / End
	point: Point
	job: str | None
	arrival_min: float
	departure_min: float
	leg_km: float
	leg_min: float
	load_weight: float = 0
	traffic_delay_min: float = 0


@dataclass
class Solution:
	routes: dict[str, list[RouteStop]] = field(default_factory=dict)
	unassigned: list[tuple[str, str]] = field(default_factory=list)  # (job id, reason)
	total_km: float = 0
	total_min: float = 0
	total_cost: float = 0
	solver_seconds: float = 0
	provider: str = ""
	traffic_applied: bool = False
