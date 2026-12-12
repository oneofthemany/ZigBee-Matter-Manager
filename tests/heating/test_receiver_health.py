"""Hive receiver health: back-off, power-cycle alert, read-back and silence
warnings (modules/receiver_health.py), the awaited receiver write
(device/commands.py), the atomic-write status check (handlers/hvac.py) and the
controller's back-off gate. Thresholds are the user's on form f-921fd4bc."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

from harness import Checker

import modules.receiver_health as rh

RX = "rr:00:00:00:00:00:00:01"


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def mins(self, m: float) -> None:
        self.t += m * 60


class Alerts:
    def __init__(self):
        self.raised = []
        self.resolved = []

    def raise_(self, severity, source, title, message, dedupe_key=None, data=None):
        self.raised.append((severity, dedupe_key, title))

    def resolve(self, key):
        self.resolved.append(key)
        return 1

    def keys(self):
        return [r[1] for r in self.raised]


def tracker():
    clock, alerts = Clock(), Alerts()
    return rh.ReceiverHealth(clock=clock, raise_alert=alerts.raise_, resolve_alert=alerts.resolve), clock, alerts


def check_backoff_and_hang(c: Checker) -> None:
    c.section("back-off and the power-cycle alert")
    h, clock, alerts = tracker()
    c.check("a receiver never seen failing may be written", h.retry_due(RX))
    h.record_write(RX, False, name="Living", error="no answer within 15 s")
    c.check("one failure marks it failing", h.is_failing(RX))
    clock.mins(4.9)
    c.check("first retry waits 5 min", not h.retry_due(RX))
    clock.mins(0.2)
    c.check("and is due after 5 min", h.retry_due(RX))
    c.check("no alert after one failure", alerts.raised == [], alerts.raised)

    h.record_write(RX, False)
    clock.mins(9.9)
    c.check("second retry waits 10 min", not h.retry_due(RX))
    clock.mins(0.2)
    h.record_write(RX, False)
    c.check("third failure raises 'needs a power cycle' once",
            alerts.keys() == [rh.hang_key(RX)], alerts.raised)
    c.check("the alert names the receiver", "Living" in alerts.raised[0][2], alerts.raised)
    c.check("it is an error-level alert", alerts.raised[0][0] == "error", alerts.raised)
    steps = []
    for _ in range(4):
        steps.append(round((h.next_retry_at(RX) - clock()) / 60))
        clock.mins(steps[-1])
        h.record_write(RX, False)
    c.check("later retries wait 20, 40, then 60, 60 min", steps == [20, 40, 60, 60], steps)
    c.check("repeated failures don't raise it again", len(alerts.raised) == 1, alerts.raised)

    h.record_write(RX, True)
    c.check("a successful write clears failing", not h.is_failing(RX))
    c.check("and resolves the alert", alerts.resolved == [rh.hang_key(RX)], alerts.resolved)
    c.check("and the next write is due at once", h.retry_due(RX))

    c.section("alert after 15 min of failing, whichever comes first")
    h, clock, alerts = tracker()
    h.record_write(RX, False)
    clock.mins(16)
    h.record_write(RX, False)
    c.check("two failures 16 min apart raise the alert", alerts.keys() == [rh.hang_key(RX)], alerts.raised)
    h, clock, alerts = tracker()
    h.record_write(RX, False)
    clock.mins(5)
    h.record_write(RX, False)
    c.check("two failures 5 min apart don't", alerts.raised == [], alerts.raised)


def check_readback(c: Checker) -> None:
    c.section("early warning from the read-back")
    h, clock, alerts = tracker()
    h.record_readback(RX, 0.2, True)
    h.record_readback(RX, 2.5, True)
    c.check("one slow read-back is not enough", alerts.raised == [], alerts.raised)
    h.record_readback(RX, 3.1, True)
    c.check("two slow read-backs in a row raise a warning",
            alerts.raised == [("warning", rh.slow_key(RX), alerts.raised[0][2])] if alerts.raised else False,
            alerts.raised)
    h.record_readback(RX, 4.0, True)
    c.check("a third doesn't raise it again", len(alerts.raised) == 1, alerts.raised)
    h.record_readback(RX, 0.3, True)
    c.check("a fast read-back resolves it", alerts.resolved == [rh.slow_key(RX)], alerts.resolved)

    h, clock, alerts = tracker()
    h.record_readback(RX, 0.4, False)
    h.record_readback(RX, 10.0, False)
    c.check("read-back timeouts count as slow", alerts.keys() == [rh.slow_key(RX)], alerts.raised)
    h, clock, alerts = tracker()
    h.record_readback(RX, 2.5, True)
    h.record_readback(RX, 0.5, True)
    h.record_readback(RX, 2.5, True)
    c.check("slow read-backs must be consecutive", alerts.raised == [], alerts.raised)


def check_silence(c: Checker) -> None:
    c.section("early warning from silence")
    h, clock, alerts = tracker()
    h.record_heard(RX, name="Bed and Bath")
    clock.mins(29)
    c.check("29 min without a report is fine", not h.check_silence(RX))
    clock.mins(2)
    c.check("31 min without a report is silent", h.check_silence(RX))
    c.check("and raises the warning", alerts.keys() == [rh.silent_key(RX)], alerts.raised)
    clock.mins(10)
    h.check_silence(RX)
    c.check("once", len(alerts.raised) == 1, alerts.raised)
    h.record_heard(RX)
    c.check("a report resolves it", alerts.resolved == [rh.silent_key(RX)], alerts.resolved)
    c.check("and the receiver is no longer silent", not h.check_silence(RX))

    h, clock, alerts = tracker()
    h.check_silence(RX)
    clock.mins(20)
    c.check("a receiver never heard counts from first sight", not h.check_silence(RX))
    clock.mins(11)
    c.check("and warns 30 min after it", h.check_silence(RX))


def check_awaited_write(c: Checker) -> None:
    c.section("receiver writes are awaited and truthful (device/commands.py)")
    try:
        from device.commands import DeviceCommandExecutorMixin
    except ImportError as e:
        print(f"    skip ({e.name} not installed)")
        return

    class Dev(DeviceCommandExecutorMixin):
        def __init__(self):
            self.ieee = RX
            self.service = NS(friendly_names={RX: "Living"})

    class Handler:
        is_receiver = True

        def __init__(self, result=True, delay=0.0, exc=None):
            self.result, self.delay, self.exc = result, delay, exc

        def process_command(self, command, value):
            async def run():
                await asyncio.sleep(self.delay)
                if self.exc:
                    raise self.exc
                return self.result
            return run()

    saved = rh._instance, rh.WRITE_TIMEOUT_SEC
    h, clock, alerts = tracker()
    rh._instance = h
    rh.WRITE_TIMEOUT_SEC = 0.05
    try:
        dev = Dev()
        ok = asyncio.run(dev._await_receiver_write(Handler(True), "temperature", 30.0))
        c.check("an accepted write returns True", ok is True, ok)
        ok = asyncio.run(dev._await_receiver_write(Handler(False), "temperature", 30.0))
        c.check("a rejected write returns False", ok is False, ok)
        c.check("and is recorded as a failure", h.is_failing(RX))
        ok = asyncio.run(dev._await_receiver_write(Handler(True, delay=0.5), "system_mode", "off"))
        c.check("a write with no answer times out as False", ok is False, ok)
        c.check("the timeout is the recorded error",
                "no answer" in (h._rx[RX].last_error or ""), h._rx[RX].last_error)
        ok = asyncio.run(dev._await_receiver_write(Handler(exc=RuntimeError("boom")), "temperature", 30.0))
        c.check("an exception is a failure, not a crash", ok is False, ok)
        c.check("write_fail_streak counts the failures", dev.write_fail_streak == 3, dev.write_fail_streak)
        asyncio.run(dev._await_receiver_write(Handler(True), "temperature", 30.0))
        c.check("success resets it", dev.write_fail_streak == 0 and not h.is_failing(RX))
    finally:
        rh._instance, rh.WRITE_TIMEOUT_SEC = saved


def check_atomic_status(c: Checker) -> None:
    c.section("atomic write reads the per-attribute status (handlers/hvac.py)")
    try:
        from zigpy.zcl.foundation import Status
        from handlers.hvac import ThermostatHandler
    except ImportError as e:
        print(f"    skip ({e.name} not installed)")
        return
    th = object.__new__(ThermostatHandler)
    th.device = NS(ieee=RX)
    ok = NS(status=Status.SUCCESS)
    c.check("a single SUCCESS record is accepted", th._atomic_write_accepted([[ok]]))
    c.check("so is the flat response shape", th._atomic_write_accepted([ok]))
    bad_sp = NS(attrid=0x0012, status=Status.INVALID_VALUE)
    c.check("a rejected setpoint fails the write", not th._atomic_write_accepted([[bad_sp]]))
    bad_mode = NS(attrid=0x001C, status=Status.READ_ONLY)
    c.check("a rejected system_mode fails the write", not th._atomic_write_accepted([[bad_mode]]))
    bad_hold = NS(attrid=0x0024, status=Status.UNSUPPORTED_ATTRIBUTE)
    c.check("a rejected hold duration alone still counts as accepted",
            th._atomic_write_accepted([[bad_hold]]))
    c.check("an unreadable response is not taken as a rejection",
            th._atomic_write_accepted("???"))


def check_controller_gate(c: Checker) -> None:
    c.section("controller backs off a failing receiver")
    import test_controller as tc

    saved = rh._instance
    h, clock, alerts = tracker()
    rh._instance = h
    try:
        ctrl, dev, s = tc.make(room_temp=15.0)
        dev[tc.RX]["model"] = "SLR1c"
        s.fail = True
        inner = s.__call__

        async def sender(ieee, command, value=None, endpoint_id=None):
            # Stand in for device/commands.py, which reports each receiver write.
            resp = await inner(ieee, command, value, endpoint_id)
            h.record_write(ieee, resp["success"])
            return resp
        ctrl._send_command = sender

        asyncio.run(ctrl._tick())
        first = len(s.to(tc.RX))
        c.check("the first heat call is sent", first == 1, s.to(tc.RX))
        for _ in range(4):
            clock.mins(1)
            asyncio.run(ctrl._tick())
        c.check("failed writes aren't retried every tick", len(s.to(tc.RX)) == first, s.to(tc.RX))
        c.check("and no off/heat stall bounce is sent",
                all(x[1] != "system_mode" or x[2] != "off" for x in s.to(tc.RX)), s.to(tc.RX))
        clock.mins(1.1)
        asyncio.run(ctrl._tick())
        c.check("the retry goes out once its 5 min back-off is up", len(s.to(tc.RX)) == first + 1, s.to(tc.RX))
        state = ctrl.get_state()["circuits"][0]
        c.check("the circuit state shows it isn't cached as sent",
                ctrl._last_command.get(tc.RX) is None, ctrl._last_command.get(tc.RX))
        s.fail = False
        clock.mins(10.1)
        asyncio.run(ctrl._tick())
        c.check("once the receiver answers, the heat call is cached as sent",
                (ctrl._last_command.get(tc.RX) or (None, None))[:2] == ("system_mode", "heat"),
                ctrl._last_command.get(tc.RX))
        c.check("and it is no longer failing", not h.is_failing(tc.RX))
    finally:
        rh._instance = saved


def run() -> Checker:
    c = Checker("receiver_health")
    check_backoff_and_hang(c)
    check_readback(c)
    check_silence(c)
    check_awaited_write(c)
    check_atomic_status(c)
    check_controller_gate(c)
    return c


if __name__ == "__main__":
    import sys
    sys.exit(1 if run().failures else 0)
