from memory_hub.common import utcnow


def test_utcnow_keeps_moving_forward_within_one_process():
    stamps = [utcnow() for _ in range(20)]
    assert stamps == sorted(stamps)
    assert len(set(stamps)) == len(stamps)
    assert all(stamp.endswith("Z") and "." in stamp for stamp in stamps)
