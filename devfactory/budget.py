"""Track observable worker calls against the pair's pre-registered limits."""

import json
import threading
import time

from .journal import COUNTERS, usage_listener


class BudgetStop(Exception):
    pass


class Ledger:
    def __init__(self, path, limits, mode):
        self.path, self.limits, self.mode = path, limits, mode
        self.lock = threading.Lock()
        self.calls = 0
        self.tokens = dict.fromkeys(COUNTERS, 0)
        self.stopped = None

    def event(self, data):
        with self.path.open("a") as stream:
            stream.write(json.dumps(data) + "\n")

    def check(self):
        if self.stopped:
            raise BudgetStop(self.stopped)
        counts = {"calls": self.calls, **self.tokens}
        for key, value in counts.items():
            if key in self.limits and value >= self.limits[key]:
                self.stopped = f"budget reached for {key}"
                raise BudgetStop(self.stopped)

    def wrap(self, worker):
        ledger = self
        class Metered:
            def run(self, role, request, cwd):
                with ledger.lock:
                    ledger.check()
                    ledger.calls += 1
                    identity = ledger.calls
                    ledger.event({"event": "begin", "call": identity, "time": time.time(), "role": role})
                observations = []
                token = usage_listener.set(observations.append)
                try:
                    return worker.run(role, request, cwd)
                finally:
                    usage_listener.reset(token)
                    with ledger.lock:
                        if ledger.mode == "synthetic":
                            observations = [dict.fromkeys(COUNTERS, 0)]
                        subtotals = {}
                        for observation in observations:
                            for key, count in observation.items():
                                subtotals[key] = subtotals.get(key, 0) + count
                                ledger.tokens[key] += count
                        usage = {key: count for key, count in subtotals.items()
                                 if all(key in item for item in observations)}
                        ledger.event({"event": "end", "call": identity, "time": time.time(),
                                      "usage": usage, "reported_subtotals": subtotals})
                        if set(usage) != set(COUNTERS):
                            ledger.stopped = "missing model usage"
                        else:
                            for key, value in ledger.tokens.items():
                                if value >= ledger.limits[key]:
                                    ledger.stopped = f"budget reached for {key}"
                        if ledger.stopped:
                            raise BudgetStop(ledger.stopped)
        return Metered()
