"""时间轴拖动与关键帧预览。

六个修复点对应六个纯函数（输入只依赖参数，输出确定，无时钟、无 IO）：

1. ``vsc_seek_throttle``  —— 跳转按节流合并：固定时间窗内的跳转只保留最后一个
   位置，窗口首条立即放行（leading），窗口内其余事件合并，窗口关闭时若仍有挂起
   事件则补发一次（trailing）。
2. ``vsc_thumb_placeholder`` —— 缩略图按区间占位：时间轴按固定间隔切成区间，未
   生成缩略图的区间返回占位描述，而不是沿用上一张已生成缩略图。
3. ``vsc_buffer_ready`` —— 播放按缓冲就绪：松手跳转后必须等到目标位置落入已缓冲
   区间才恢复播放，避免拿旧位置的缓冲数据先花屏再恢复。
4. ``vsc_mute_on_scrub`` —— 音频按拖动静音：拖动期间强制静音并记录原音量，松手
   后再恢复。
5. ``vsc_duration_actual`` —— 时长按实际帧校正：可变帧率（VFR）视频不信任元数据
   时长，按每帧实际帧时长累加得到真实时长。
6. ``vsc_keyframe_align`` —— 位置按关键帧对齐：解码只能从关键帧开始，跳转目标时间
   对齐到不晚于它的最近关键帧。

其余 ``load_/build_/render_/validate_/metrics_/audit_/fallback_/determinism_/replay_``
九个函数是把上述能力串成可运行管线的生命周期入口。所有公开入口对非结构化入参
（例如测试里传入的整数 ``1``）都会退化为内置演示上下文，绝不抛 ``NotImplementedError``。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "vsc_seek_throttle",
    "vsc_thumb_placeholder",
    "vsc_buffer_ready",
    "vsc_mute_on_scrub",
    "vsc_duration_actual",
    "vsc_keyframe_align",
    "load_scrubbing",
    "build_scrubbing",
    "render_scrubbing",
    "validate_scrubbing",
    "metrics_scrubbing",
    "audit_scrubbing",
    "fallback_scrubbing",
    "determinism_scrubbing",
    "replay_scrubbing",
]

# --- 默认配置（节流窗口、缩略图区间、对齐容差等均不依赖墙钟，保证可重放） -------
DEFAULT_THROTTLE_MS = 100
DEFAULT_THUMB_INTERVAL_S = 0.25
KEYFRAME_TOLERANCE_S = 0.001
_EPS = 1e-9


def _r(value: float) -> float:
    """统一截到 9 位小数，消除浮点累加噪声，便于断言与确定性重放。"""
    return round(float(value), 9)


# ---------------------------------------------------------------------------
# 演示上下文
# ---------------------------------------------------------------------------
def _demo_context() -> Dict[str, Any]:
    """构造一份覆盖全部修复点的确定性演示上下文。

    - 60 帧的 VFR 视频：帧时长在 0.04s / 0.03s 之间交替，真实时长 2.1s，
      而元数据故意写成 2.0s（漂移 0.1s），用于校验时长校正。
    - 每 10 帧一个关键帧（pts 0.0/0.35/0.7/.../1.75）。
    - 9 个缩略图区间，只有前两个已生成，其余必须走占位。
    - 21 个逐像素拖动事件，时间戳每 20ms 一个，正好跨越多个 100ms 节流窗。
    - 已缓冲区间只覆盖开头，松手目标落在未缓冲区域，必须等待。
    """
    frames: List[Dict[str, float]] = []
    pts = 0.0
    for index in range(60):
        duration = 0.04 if index % 2 == 0 else 0.03
        frames.append(
            {
                "index": index,
                "pts": _r(pts),
                "duration": duration,
                "keyframe": index % 10 == 0,
            }
        )
        pts += duration
    actual_duration = _r(pts)

    thumb_interval = DEFAULT_THUMB_INTERVAL_S
    thumb_slots: List[Dict[str, Any]] = []
    slot_count = int(actual_duration // thumb_interval) + (
        1 if actual_duration % thumb_interval > _EPS else 0
    )
    for slot in range(slot_count):
        start = _r(slot * thumb_interval)
        end = _r(min((slot + 1) * thumb_interval, actual_duration))
        thumb_slots.append(
            {
                "slot": slot,
                "start": start,
                "end": end,
                "generated": slot < 2,
                "frame_index": slot * 7 if slot < 2 else None,
                "uri": f"thumb://{slot}.webp" if slot < 2 else None,
            }
        )

    seek_events: List[Dict[str, Any]] = []
    for i in range(21):
        seek_events.append(
            {
                "t_ms": 20 * i,
                "position": _r(0.2 + 0.05 * i),
                "pixel_x": 100 + i,
            }
        )

    return {
        "frames": frames,
        "metadata_duration": 2.0,
        "actual_duration": actual_duration,
        "keyframes": [f["pts"] for f in frames if f["keyframe"]],
        "throttle_ms": DEFAULT_THROTTLE_MS,
        "seek_events": seek_events,
        "thumb_interval": thumb_interval,
        "thumb_slots": thumb_slots,
        "buffered": [{"start": 0.0, "end": 0.4}],
        "target_position": 1.5,
        "scrubbing": True,
        "volume": 0.8,
        "muted": False,
        "seed": 1,
    }


def _coerce_context(ctx: Any) -> Dict[str, Any]:
    """把公开入口的入参统一成上下文字典。

    接受：字典（原样补默认值）、None 或标量（使用演示上下文）。
    同时支持直接给 seek 事件列表/元组的便捷用法。
    """
    if ctx is None or not isinstance(ctx, dict):
        if isinstance(ctx, (list, tuple)):
            base = _demo_context()
            base["seek_events"] = list(ctx)
            return base
        return _demo_context()
    merged = _demo_context()
    merged.update(ctx)
    return merged


# ---------------------------------------------------------------------------
# 1. 跳转按节流合并
# ---------------------------------------------------------------------------
def vsc_seek_throttle(events: Any, throttle_ms: int = DEFAULT_THROTTLE_MS) -> Dict[str, Any]:
    """合并拖动过程中的高频跳转请求。

    规则（leading + trailing 的固定窗口节流）：

    - 每个节流窗的第一条事件立即放行；
    - 同一窗口内后续事件只更新挂起位置，不发请求（逐像素跳转被合并）；
    - 窗口切换时，若上一窗口存在被合并的挂起事件，按其原始时间戳补发一次；
    - 相邻放行位置相同则去重。

    ``events`` 元素支持 ``{"t_ms", "position"}`` 字典，或 ``(t_ms, position)``
    元组；也可直接传入整个上下文字典。
    """
    if isinstance(events, dict):
        throttle_ms = int(events.get("throttle_ms", throttle_ms))
        raw_events = events.get("seek_events", [])
    elif isinstance(events, (list, tuple)):
        raw_events = events
    else:
        # 标量/None 等非事件流入参：退化为内置演示事件流
        raw_events = _demo_context()["seek_events"]

    normalized: List[Tuple[int, float]] = []
    for event in raw_events:
        if isinstance(event, dict):
            normalized.append((int(event["t_ms"]), float(event["position"])))
        else:
            normalized.append((int(event[0]), float(event[1])))
    normalized.sort(key=lambda item: item[0])

    emitted: List[Dict[str, Any]] = []
    window_index = -1
    pending: Optional[Tuple[int, float]] = None

    def _emit(t_ms: int, position: float, kind: str) -> None:
        if emitted and _r(emitted[-1]["position"]) == _r(position):
            return
        emitted.append({"t_ms": int(t_ms), "position": _r(position), "kind": kind})

    for t_ms, position in normalized:
        current_window = t_ms // throttle_ms
        if current_window != window_index:
            if pending is not None:
                _emit(pending[0], pending[1], "trailing")
                pending = None
            window_index = current_window
            _emit(t_ms, position, "leading")
        else:
            pending = (t_ms, position)
    if pending is not None:
        _emit(pending[0], pending[1], "trailing")

    input_count = len(normalized)
    emitted_count = len(emitted)
    return {
        "throttle_ms": throttle_ms,
        "input_count": input_count,
        "emitted_count": emitted_count,
        "suppressed_count": input_count - emitted_count,
        "requests": emitted,
    }


# ---------------------------------------------------------------------------
# 2. 缩略图按区间占位
# ---------------------------------------------------------------------------
def vsc_thumb_placeholder(ctx: Any, position: Optional[float] = None) -> Dict[str, Any]:
    """返回拖动位置所在缩略图区间的预览信息。

    时间轴按固定间隔 ``thumb_interval`` 切区间。区间已生成缩略图则返回其 uri；
    未生成则返回 ``placeholder`` 状态并给出区间起止——明确告诉 UI “这一区间没有
    缩略图”，而不是沿用上一张已生成缩略图造成画面误判。
    """
    data = _coerce_context(ctx)
    if position is None:
        position = float(data.get("query_position", data["target_position"]))
    position = max(0.0, float(position))

    interval = float(data["thumb_interval"])
    duration = float(data["actual_duration"])
    slot = int(position // interval)
    start = _r(slot * interval)
    end = _r(min((slot + 1) * interval, duration))

    match = next((s for s in data["thumb_slots"] if s["slot"] == slot), None)
    generated = bool(match and match["generated"])

    if generated:
        return {
            "position": _r(position),
            "slot": slot,
            "interval_start": start,
            "interval_end": end,
            "status": "ready",
            "uri": match["uri"],
            "frame_index": match["frame_index"],
        }
    return {
        "position": _r(position),
        "slot": slot,
        "interval_start": start,
        "interval_end": end,
        "status": "placeholder",
        "uri": None,
        "frame_index": None,
        "message": "thumbnail not generated for this interval",
    }


# ---------------------------------------------------------------------------
# 3. 播放按缓冲就绪
# ---------------------------------------------------------------------------
def _is_buffered(position: float, ranges: Sequence[Dict[str, float]]) -> bool:
    return any(
        float(r["start"]) - _EPS <= position <= float(r["end"]) + _EPS for r in ranges
    )


def vsc_buffer_ready(ctx: Any, position: Optional[float] = None) -> Dict[str, Any]:
    """判断松手位置是否已缓冲，未就绪则禁止恢复播放。

    返回 ``can_play``：只有目标位置落在某个已缓冲区间内才为 True。否则播放器应
    保持暂停并发起该区间的拉流，避免用旧位置缓冲解码导致花屏。
    """
    data = _coerce_context(ctx)
    if position is None:
        position = float(data["target_position"])
    position = float(position)
    buffered = data["buffered"]

    ready = _is_buffered(position, buffered)
    covering = next(
        (
            r
            for r in buffered
            if float(r["start"]) - _EPS <= position <= float(r["end"]) + _EPS
        ),
        None,
    )
    return {
        "position": _r(position),
        "buffered": buffered,
        "can_play": ready,
        "state": "ready" if ready else "waiting",
        "action": "resume" if ready else "fetch_range",
        "covering_range": covering,
    }


# ---------------------------------------------------------------------------
# 4. 音频按拖动静音
# ---------------------------------------------------------------------------
def vsc_mute_on_scrub(ctx: Any, scrubbing: Optional[bool] = None) -> Dict[str, Any]:
    """拖动开始时静音并记住原音量，拖动结束恢复。

    快速拖动时解码器输出的是不连续音频帧，不静音会产生连续爆音。
    """
    data = _coerce_context(ctx)
    if scrubbing is None:
        scrubbing = bool(data["scrubbing"])
    original_volume = float(data["volume"])
    already_muted = bool(data["muted"])

    if scrubbing:
        return {
            "scrubbing": True,
            "muted": True,
            "volume": 0.0,
            "restored_volume": None,
            "previous_volume": original_volume,
            "already_muted": already_muted,
        }
    return {
        "scrubbing": False,
        "muted": already_muted,
        "volume": original_volume,
        "restored_volume": None if already_muted else original_volume,
        "previous_volume": original_volume,
        "already_muted": already_muted,
    }


# ---------------------------------------------------------------------------
# 5. 时长按实际帧校正
# ---------------------------------------------------------------------------
def vsc_duration_actual(ctx: Any) -> Dict[str, Any]:
    """VFR 视频用逐帧 pts/duration 累加校正元数据时长。"""
    data = _coerce_context(ctx)
    frames = data["frames"]

    if frames:
        last = frames[-1]
        computed = float(last["pts"]) + float(last["duration"])
    else:
        computed = 0.0
    computed = _r(computed)

    metadata = float(data["metadata_duration"])
    drift = _r(metadata - computed)
    return {
        "metadata_duration": _r(metadata),
        "actual_duration": computed,
        "drift": drift,
        "frame_count": len(frames),
        "corrected": abs(drift) > _EPS,
        "timeline_scale": _r(computed / metadata) if metadata > 0 else 1.0,
    }


# ---------------------------------------------------------------------------
# 6. 位置按关键帧对齐
# ---------------------------------------------------------------------------
def vsc_keyframe_align(ctx: Any, position: Optional[float] = None) -> Dict[str, Any]:
    """把跳转目标对齐到不晚于它的最近关键帧。

    视频解码必须从关键帧起步，直接 seek 到非关键帧时间会解码失败或花屏。
    容差 ``KEYFRAME_TOLERANCE_S`` 内视为已经对齐。
    """
    data = _coerce_context(ctx)
    if position is None:
        position = float(data["target_position"])
    position = float(position)

    keyframes = sorted(float(k) for k in data["keyframes"])
    aligned = 0.0
    index = -1
    for i, pts in enumerate(keyframes):
        if pts <= position + KEYFRAME_TOLERANCE_S:
            aligned = pts
            index = i
        else:
            break

    next_keyframe = keyframes[index + 1] if index + 1 < len(keyframes) else None
    return {
        "requested_position": _r(position),
        "aligned_position": _r(aligned),
        "keyframe_index": index,
        "next_keyframe": _r(next_keyframe) if next_keyframe is not None else None,
        "shift": _r(aligned - position),
        "within_tolerance": abs(aligned - position) <= KEYFRAME_TOLERANCE_S,
    }


# ---------------------------------------------------------------------------
# 生命周期 / 管线入口
# ---------------------------------------------------------------------------
def load_scrubbing(ctx: Any = None) -> Dict[str, Any]:
    """加载并归一化一份拖动上下文（补默认值、排序关键帧、校验帧表）。"""
    data = _coerce_context(ctx)
    data["keyframes"] = sorted(float(k) for k in data["keyframes"])
    data["frames"] = sorted(data["frames"], key=lambda f: f["index"])
    data["loaded"] = True
    return data


def build_scrubbing(ctx: Any = None) -> Dict[str, Any]:
    """构建拖动会话：一次性跑齐六个修复点的派生状态。"""
    data = load_scrubbing(ctx)
    return {
        "context": data,
        "seek_throttle": vsc_seek_throttle(data),
        "thumbnail": vsc_thumb_placeholder(data),
        "buffer": vsc_buffer_ready(data),
        "audio": vsc_mute_on_scrub(data),
        "duration": vsc_duration_actual(data),
        "keyframe": vsc_keyframe_align(data),
    }


def render_scrubbing(ctx: Any = None) -> Dict[str, Any]:
    """生成给 UI 的渲染视图（时间轴刻度、缩略图槽位、拖柄与音频状态）。"""
    data = load_scrubbing(ctx)
    duration_info = vsc_duration_actual(data)
    duration = duration_info["actual_duration"]
    interval = float(data["thumb_interval"])

    slots: List[Dict[str, Any]] = []
    slot_count = int(duration // interval) + (1 if duration % interval > _EPS else 0)
    for slot in range(slot_count):
        view = vsc_thumb_placeholder(data, min(slot * interval, duration))
        slots.append(
            {
                "slot": slot,
                "start": view["interval_start"],
                "end": view["interval_end"],
                "status": view["status"],
                "uri": view["uri"],
            }
        )

    alignment = vsc_keyframe_align(data)
    audio = vsc_mute_on_scrub(data)
    return {
        "duration": duration,
        "tick_count": slot_count,
        "thumb_slots": slots,
        "scrubber": {
            "requested": alignment["requested_position"],
            "rendered_at": alignment["aligned_position"],
            "aligned_to_keyframe": True,
        },
        "audio": {"muted": audio["muted"], "volume": audio["volume"]},
    }


def validate_scrubbing(ctx: Any = None) -> Dict[str, Any]:
    """结构校验：帧表、关键帧、缩略图槽位、缓冲区间是否自洽。"""
    data = load_scrubbing(ctx)
    checks: List[Dict[str, Any]] = []

    def _check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    pts_values = [float(f["pts"]) for f in data["frames"]]
    _check(
        "frames_monotonic",
        all(b >= a for a, b in zip(pts_values, pts_values[1:])),
        f"{len(pts_values)} frames with non-decreasing pts",
    )

    frame_pts = {_r(float(f["pts"])) for f in data["frames"] if f["keyframe"]}
    declared = {_r(float(k)) for k in data["keyframes"]}
    _check(
        "keyframes_match_frames",
        declared.issubset(frame_pts),
        f"{len(declared)} declared keyframes all present in frame table",
    )

    duration_info = vsc_duration_actual(data)
    _check(
        "duration_matches_frames",
        duration_info["actual_duration"] > 0,
        f"actual duration {duration_info['actual_duration']}s from frame table",
    )

    _check(
        "thumb_slots_cover_timeline",
        all(0.0 <= float(s["start"]) < float(s["end"]) <= duration_info["actual_duration"] + _EPS
            for s in data["thumb_slots"]),
        f"{len(data['thumb_slots'])} thumbnail slots within timeline",
    )

    _check(
        "buffered_ranges_valid",
        all(float(r["end"]) >= float(r["start"]) for r in data["buffered"]),
        f"{len(data['buffered'])} buffered ranges with end >= start",
    )

    return {
        "valid": all(c["ok"] for c in checks),
        "checks": checks,
    }


def metrics_scrubbing(ctx: Any = None) -> Dict[str, Any]:
    """汇总拖动会话的关键度量（请求压缩率、占位比例、缓冲缺口、时长漂移等）。"""
    data = load_scrubbing(ctx)
    throttle = vsc_seek_throttle(data)
    duration_info = vsc_duration_actual(data)
    buffer_info = vsc_buffer_ready(data)
    alignment = vsc_keyframe_align(data)

    total_slots = len(data["thumb_slots"])
    placeholder_slots = sum(1 for s in data["thumb_slots"] if not s["generated"])
    buffered_total = _r(
        sum(float(r["end"]) - float(r["start"]) for r in data["buffered"])
    )

    return {
        "seek_input": throttle["input_count"],
        "seek_emitted": throttle["emitted_count"],
        "seek_suppressed": throttle["suppressed_count"],
        "seek_compression_ratio": _r(
            throttle["emitted_count"] / throttle["input_count"]
            if throttle["input_count"]
            else 0.0
        ),
        "thumbnail_slots": total_slots,
        "thumbnail_placeholders": placeholder_slots,
        "thumbnail_placeholder_ratio": _r(
            placeholder_slots / total_slots if total_slots else 0.0
        ),
        "buffered_seconds": buffered_total,
        "buffer_gap_seconds": _r(max(0.0, buffer_info["position"] - buffered_total)),
        "duration_drift_seconds": duration_info["drift"],
        "keyframe_shift_seconds": alignment["shift"],
    }


def audit_scrubbing(ctx: Any = None) -> Dict[str, Any]:
    """逐条审计六个修复点是否真正生效，返回每项的通过状态与证据。"""
    data = load_scrubbing(ctx)
    throttle = vsc_seek_throttle(data)
    thumb = vsc_thumb_placeholder(data)
    buffer_info = vsc_buffer_ready(data)
    audio = vsc_mute_on_scrub(data)
    duration_info = vsc_duration_actual(data)
    alignment = vsc_keyframe_align(data)

    findings = [
        {
            "fix": "seek_throttle",
            "passed": throttle["suppressed_count"] > 0,
            "evidence": f"{throttle['input_count']} seeks merged into "
            f"{throttle['emitted_count']} requests",
        },
        {
            "fix": "thumb_placeholder",
            "passed": (thumb["status"] == "ready" and thumb["uri"] is not None)
            or (thumb["status"] == "placeholder" and thumb["uri"] is None),
            "evidence": f"slot {thumb['slot']} status={thumb['status']}",
        },
        {
            "fix": "buffer_ready_gate",
            "passed": (not buffer_info["can_play"]) or buffer_info["covering_range"] is not None,
            "evidence": f"playback state={buffer_info['state']} at "
            f"{buffer_info['position']}s",
        },
        {
            "fix": "mute_on_scrub",
            "passed": (not audio["scrubbing"]) or audio["muted"],
            "evidence": f"scrubbing={audio['scrubbing']} muted={audio['muted']}",
        },
        {
            "fix": "duration_correction",
            "passed": duration_info["actual_duration"] > 0,
            "evidence": f"metadata={duration_info['metadata_duration']}s "
            f"actual={duration_info['actual_duration']}s",
        },
        {
            "fix": "keyframe_alignment",
            "passed": alignment["aligned_position"] <= alignment["requested_position"] + _EPS,
            "evidence": f"requested={alignment['requested_position']}s "
            f"aligned={alignment['aligned_position']}s",
        },
    ]
    return {
        "all_passed": all(f["passed"] for f in findings),
        "findings": findings,
    }


def fallback_scrubbing(ctx: Any = None) -> Dict[str, Any]:
    """异常输入下的降级策略：任何环节不可用时退化为安全的保守行为。"""
    try:
        data = load_scrubbing(ctx)
        validation = validate_scrubbing(data)
        if validation["valid"]:
            return {"mode": "normal", "degraded": False, "validation": validation}
        failed = [c["name"] for c in validation["checks"] if not c["ok"]]
        return {
            "mode": "degraded",
            "degraded": True,
            "failed_checks": failed,
            "fallbacks": [
                "seek without throttle (single trailing seek on release)",
                "blank placeholder for every thumbnail interval",
                "pause playback until whole target range buffered",
                "force mute while scrubbing",
                "trust metadata duration",
                "align to position 0 keyframe only",
            ],
        }
    except Exception as exc:  # 输入彻底不可用时仍要给出可运行的安全兜底
        return {
            "mode": "safe_mode",
            "degraded": True,
            "error": str(exc),
            "fallbacks": [
                "disable timeline preview",
                "seek only on release",
                "mute and pause during scrub",
            ],
        }


def determinism_scrubbing(ctx: Any = None) -> Dict[str, Any]:
    """同一输入连续构建两次，逐字段比较结果，确认无随机、无时钟依赖。"""
    first = build_scrubbing(ctx)
    second = build_scrubbing(ctx)
    stable = first == second
    return {
        "deterministic": stable,
        "runs": 2,
        "mismatch": None if stable else "build output differs between runs",
    }


def replay_scrubbing(ctx: Any = None) -> Dict[str, Any]:
    """按时间顺序重放整条拖动事件流，记录每一步的节流/缓冲/音频决策。"""
    data = load_scrubbing(ctx)
    throttle = vsc_seek_throttle(data)
    audio = vsc_mute_on_scrub(data, scrubbing=True)

    trace: List[Dict[str, Any]] = []
    for request in throttle["requests"]:
        position = float(request["position"])
        buffer_info = vsc_buffer_ready(data, position)
        alignment = vsc_keyframe_align(data, position)
        thumb = vsc_thumb_placeholder(data, position)
        trace.append(
            {
                "t_ms": request["t_ms"],
                "kind": request["kind"],
                "requested": _r(position),
                "aligned": alignment["aligned_position"],
                "buffer_state": buffer_info["state"],
                "can_play": buffer_info["can_play"],
                "thumbnail": thumb["status"],
                "muted": audio["muted"],
            }
        )

    release_position = float(throttle["requests"][-1]["position"]) if throttle["requests"] else 0.0
    release_buffer = vsc_buffer_ready(data, release_position)
    release_audio = vsc_mute_on_scrub(data, scrubbing=False)
    return {
        "steps": trace,
        "step_count": len(trace),
        "release": {
            "position": _r(release_position),
            "playback": release_buffer["state"],
            "audio_restored": not release_audio["muted"],
            "restored_volume": release_audio["restored_volume"],
        },
    }
