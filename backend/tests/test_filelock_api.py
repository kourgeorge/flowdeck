"""filelock moved from 3.x to 4.x (T-190, for pip-audit advisories).

huggingface-hub, torch and transformers take their download/cache locks
through ``filelock.FileLock``; a 4.x API change would only show up as a
hang or crash the first time a model is fetched. This checks the parts
they use still behave.
"""

from filelock import FileLock, Timeout


def test_filelock_acquires_and_releases(tmp_path):
    lock_path = tmp_path / "model.lock"
    lock = FileLock(str(lock_path))

    with lock:
        assert lock.is_locked

    assert not lock.is_locked


def test_filelock_second_holder_times_out(tmp_path):
    lock_path = str(tmp_path / "model.lock")
    first = FileLock(lock_path)
    second = FileLock(lock_path, timeout=0)

    with first:
        try:
            second.acquire()
        except Timeout:
            pass
        else:
            second.release()
            raise AssertionError("second FileLock got a lock that was already held")

    # Once released, the other holder can take it.
    with second:
        assert second.is_locked
