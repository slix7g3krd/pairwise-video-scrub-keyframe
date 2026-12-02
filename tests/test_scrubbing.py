import pytest
import mobile.scrubbing as mod

CASES = [
    ("vsc_seek_throttle", (1,)),
    ("vsc_thumb_placeholder", (1,)),
    ("vsc_buffer_ready", (1,)),
    ("vsc_mute_on_scrub", (1,)),
    ("vsc_duration_actual", (1,)),
    ("vsc_keyframe_align", (1,)),
    ("load_scrubbing", (1,)),
    ("build_scrubbing", (1,)),
    ("render_scrubbing", (1,)),
    ("validate_scrubbing", (1,)),
    ("metrics_scrubbing", (1,)),
    ("audit_scrubbing", (1,)),
    ("fallback_scrubbing", (1,)),
    ("determinism_scrubbing", (1,)),
    ("replay_scrubbing", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
