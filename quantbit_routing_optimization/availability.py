"""Free time of a vehicle or driver, from the trips already booked. Pure functions, no Frappe, so they are easy to test."""
from datetime import timedelta


def free_gaps(busy, day_start, day_end, rest_minutes=0):
	"""Gaps inside [day_start, day_end] not covered by busy (start, end) pairs. Each booking is extended by rest_minutes after it ends,
	because a driver may not start again before resting. Returns [(start, end)] in time order."""
	rest = timedelta(minutes=rest_minutes or 0)
	spans = sorted((max(s, day_start - rest), e + rest) for s, e in busy if e + rest > day_start and s < day_end)
	gaps, cursor = [], day_start
	for s, e in spans:
		if s > cursor:
			gaps.append((cursor, min(s, day_end)))
		cursor = max(cursor, e)
	if cursor < day_end:
		gaps.append((cursor, day_end))
	return [(a, b) for a, b in gaps if b > a]


def intersect(a, b):
	"""Overlaps of two lists of (start, end) gaps."""
	out = []
	for s1, e1 in a:
		for s2, e2 in b:
			s, e = max(s1, s2), min(e1, e2)
			if e > s:
				out.append((s, e))
	return sorted(out)


def longest(gaps, at_least_minutes=1):
	"""The longest gap that is at least that many minutes, or None."""
	best = max(gaps, key=lambda g: g[1] - g[0], default=None)
	return best if best and (best[1] - best[0]).total_seconds() / 60 >= at_least_minutes else None
