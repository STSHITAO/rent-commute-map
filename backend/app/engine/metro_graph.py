"""Versioned directed metro topology and equal-time predecessor reconstruction."""

from dataclasses import dataclass
from functools import cache
from heapq import heappop, heappush
from math import inf, isfinite

import numpy as np


@dataclass(frozen=True, slots=True)
class State:
    state_id: str
    station_id: str
    line_id: str
    direction_id: str
    service_pattern_id: str


@dataclass(frozen=True, slots=True)
class Edge:
    edge_id: str
    from_state_id: str
    to_state_id: str
    kind: str
    minutes: float
    evidence_id: str
    fare_scope_id: str | None = None
    walk_minutes: float = 0
    wait_minutes: float = 0

    def __post_init__(self):
        if not self.evidence_id or not isfinite(self.minutes) or self.minutes <= 0:
            raise ValueError("Graph edges require evidence and positive duration")
        if self.kind == "transfer":
            if min(self.walk_minutes, self.wait_minutes) < 0 or self.walk_minutes + self.wait_minutes != self.minutes:
                raise ValueError("Invalid transfer duration components")
        elif self.kind != "ride" or self.walk_minutes or self.wait_minutes:
            raise ValueError("Invalid ride edge")


def compute_predecessors(state_ids, edges):
    outgoing = {state_id: [] for state_id in state_ids}
    incoming_rides = {state_id: [] for state_id in state_ids}
    for edge in sorted(edges, key=lambda edge: edge.edge_id):
        outgoing[edge.from_state_id].append(edge)
        if edge.kind == "ride":
            incoming_rides[edge.to_state_id].append(edge)

    times, final_edges, prefix_edges = [], [], []
    for origin in state_ids:
        best = dict.fromkeys(state_ids, inf)
        best[origin] = 0.0
        preceding = {state_id: [] for state_id in state_ids}
        queue = [(0.0, origin)]
        while queue:
            elapsed, current = heappop(queue)
            if elapsed != best[current]:
                continue
            for edge in outgoing[current]:
                if current == origin and edge.kind != "ride":
                    continue
                target = edge.to_state_id
                proposed = elapsed + edge.minutes
                if proposed < best[target]:
                    best[target] = proposed
                    preceding[target] = [edge.edge_id]
                    heappush(queue, (proposed, target))
                elif proposed == best[target]:
                    preceding[target].append(edge.edge_id)

        row, terminals = [], []
        for destination in state_ids:
            if destination == origin:
                row.append(0.0)
                terminals.append(None)
                continue
            choices = [
                (best[edge.from_state_id] + edge.minutes, edge.edge_id)
                for edge in incoming_rides[destination] if isfinite(best[edge.from_state_id])
            ]
            shortest = min((duration for duration, _ in choices), default=inf)
            row.append(shortest if isfinite(shortest) else None)
            terminals.append([edge_id for duration, edge_id in choices if duration == shortest] or None)
        times.append(row)
        final_edges.append(terminals)
        prefix_edges.append([sorted(preceding[key]) or None for key in state_ids])
    return times, final_edges, prefix_edges


class MetroGraph:
    def __init__(self, data, station_ids):
        self.states = {row["state_id"]: State(**row) for row in data["states"]}
        self.edges = {row["edge_id"]: Edge(**row) for row in data["edges"]}
        axis = data["state_ids"]
        if (
            not axis or len(axis) != len(set(axis)) or set(axis) != self.states.keys()
            or len(self.states) != len(data["states"]) or len(self.edges) != len(data["edges"])
        ):
            raise ValueError("Invalid graph identities")
        self.indices = {state_id: index for index, state_id in enumerate(axis)}
        by_station = {station_id: [] for station_id in station_ids}
        for state in self.states.values():
            by_station[state.station_id].append(state.state_id)
        self.by_station = {key: sorted(values) for key, values in by_station.items()}
        if not all(self.by_station.values()):
            raise ValueError("A physical station has no service states")
        for edge in self.edges.values():
            source, target = self.states[edge.from_state_id], self.states[edge.to_state_id]
            if edge.kind == "ride" and source.service_pattern_id != target.service_pattern_id:
                raise ValueError("A ride must remain in the same service pattern")
        raw = data["time_matrix"]
        if any(
            value is not None and (type(value) not in (int, float) or not isfinite(value) or value < 0)
            for row in raw for value in row
        ):
            raise ValueError("Invalid metro state times")
        self.times = np.array(raw, dtype=float)
        shape = (len(axis), len(axis))
        if self.times.shape != shape or not (self.times.diagonal() == 0).all():
            raise ValueError("Invalid metro state matrix")
        self.times[np.isnan(self.times)] = np.inf
        self.times.flags.writeable = False
        self.final_edges = data["predecessor_edge"]
        self.prefix_edges = data.get("intermediate_predecessor_edge", self.final_edges)
        for terminal, matrix in ((True, self.final_edges), (False, self.prefix_edges)):
            if len(matrix) != len(axis) or any(len(row) != len(axis) for row in matrix):
                raise ValueError("Invalid metro predecessor matrix")
            for origin, row in enumerate(matrix):
                for target, ids in enumerate(row):
                    if terminal and (ids is not None) != (origin != target and isfinite(self.times[origin, target])):
                        raise ValueError("Terminal predecessors must match reachability")
                    if ids is not None and (not isinstance(ids, list) or not ids or any(
                        self.edges[key].to_state_id != axis[target]
                        or (terminal and self.edges[key].kind != "ride") for key in ids
                    )):
                        raise ValueError("Invalid predecessor edge")

    def station_minutes(self, station_ids):
        groups = [[self.indices[state] for state in self.by_station[key]] for key in station_ids]
        # Reduce the dense state matrix to the earliest arrival at each physical station.
        ordered = [index for group in groups for index in group]
        starts = np.cumsum([0, *(len(group) for group in groups[:-1])])
        condensed = np.minimum.reduceat(self.times[np.ix_(ordered, ordered)], starts, axis=0)
        result = np.minimum.reduceat(condensed, starts, axis=1)
        result.flags.writeable = False
        return result

    def paths(self, board, alight, best_minutes):
        """Retain a deterministic path for each distinct fare scope among fastest paths."""
        selected = {}
        for origin in self.by_station[board]:
            origin_idx = self.indices[origin]

            def extend(ids, prefix):
                choices = {}
                for edge_id in ids or ():
                    edge = self.edges[edge_id]
                    for scopes, path in prefix(edge.from_state_id).items():
                        if edge.kind == "ride":
                            scopes = scopes | {edge.fare_scope_id or "unresolved"}
                        candidate = (*path, edge_id)
                        if scopes not in choices or candidate < choices[scopes]:
                            choices[scopes] = candidate
                return choices

            @cache
            def prefix(destination):
                if destination == origin:
                    return {frozenset(): ()}
                return extend(self.prefix_edges[origin_idx][self.indices[destination]], prefix)

            for destination in self.by_station[alight]:
                target_idx = self.indices[destination]
                if self.times[origin_idx, target_idx] != best_minutes:
                    continue
                for scopes, path in extend(self.final_edges[origin_idx][target_idx], prefix).items():
                    if scopes not in selected or path < selected[scopes]:
                        selected[scopes] = path
            prefix.cache_clear()
        return [
            (next(iter(scopes)) if len(scopes) == 1 else "multi:" + "|".join(sorted(scopes)),
             tuple(self.edges[key] for key in path))
            for scopes, path in sorted(selected.items(), key=lambda item: item[1])
        ]
