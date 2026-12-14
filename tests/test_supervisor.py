from tb.supervisor import supervise


def run_with(codes, **kw):
    it = iter(codes)
    sleeps, logs = [], []
    t = [0.0]

    def run(_):
        return next(it)

    def sleep(s):
        sleeps.append(s)
        t[0] += s

    rc = supervise(["x"], run=run, sleep=sleep, clock=lambda: t[0], log=logs.append, **kw)
    return rc, sleeps, logs


def test_clean_exit_is_not_restarted():
    rc, sleeps, _ = run_with([0])
    assert rc == 0 and sleeps == []


def test_crash_restarts_with_growing_delay():
    rc, sleeps, _ = run_with([1, 1, 1, 0])
    assert rc == 0 and sleeps == [30, 60, 120]


def test_delay_is_capped():
    _, sleeps, _ = run_with([1] * 8 + [0])
    assert max(sleeps) == 300


def test_gives_up_when_limited():
    rc, _, logs = run_with([2, 2, 2], max_restarts=2)
    assert rc == 2 and "Giving up" in logs[-1]
