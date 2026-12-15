"""Pin the local rent inputs used by a recommendation and its follow-up reads."""

from collections import OrderedDict
from threading import Lock

from fastapi import HTTPException

from .auto_rents import priced_city


class PriceViews:
    def __init__(self, capacity=24):
        self.lock = Lock()
        self.snapshots = OrderedDict()
        self.capacity = capacity

    def __call__(self, city, mode, version=None):
        key = (city.cfg.city_id, city.rent_version, mode)
        if version is not None:
            with self.lock:
                hit = self.snapshots.get((*key, version))
                if hit:
                    self.snapshots.move_to_end((*key, version))
                    return hit
            if version == city.rent_version:
                return city
        current = priced_city(city, mode)
        if version and version != current.rent_version:
            raise HTTPException(409, "RENT_VERSION_EXPIRED")
        with self.lock:
            token = (*key, current.rent_version)
            self.snapshots[token] = current
            self.snapshots.move_to_end(token)
            while len(self.snapshots) > self.capacity:
                self.snapshots.popitem(last=False)
        return current
