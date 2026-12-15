import sys, types, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracer, config
config.TRACER_RECONNECT_SEC = 0
config.TRACER_FAIL_LIMIT = 3
tracer.time.sleep = lambda s: None
state = {"ok": False, "opens": 0, "readok": True}
class FakeReal:
    def __init__(self):
        state["opens"] += 1
        if not state["ok"]: raise IOError("init fail")
        self._stopped = False
        self._c = types.SimpleNamespace(close=lambda: None)
    def read_all(self):
        if not state["readok"]: raise IOError("no response")
        return {"mock": False}
    def stop_charging(self, *a): self._stopped = True; return True
    def resume_charging(self, *a): return True
    def close(self): pass
tracer.TracerModbus = FakeReal
tracer.os.path.exists = lambda p: True
t = tracer.create_tracer()
assert t.is_mock and state["opens"] == 2, state          # init retried twice
state["ok"] = True
assert t.read_all()["mock"] is False                     # reconnected on next read
state["readok"] = False; state["ok"] = False
for i in range(3):
    try: t.read_all(); raise SystemExit("should fail")
    except IOError: pass
assert t.is_mock                                          # dropped after 3 failures
state["ok"] = True; state["readok"] = True
assert t.read_all()["mock"] is False                      # back to live
print("tracer reconnect tests OK")
