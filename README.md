# pairwise-video-scrub-keyframe

## 领域

应用开发

## 主题

时间轴拖动与关键帧预览

## 说明

跳转按节流合并、缩略图按区间占位、位置按关键帧对齐。

## 目录

- `mobile/__init__.py`
- `mobile/scrubbing.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_scrubbing.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。

## 实现状态

15 个函数已全部实现，`python -m pytest -q` 全部通过。六个修复点与函数对应关系：

| 修复点 | 函数 | 行为 |
| --- | --- | --- |
| 跳转按节流合并 | `vsc_seek_throttle` | 固定 100ms 窗口 leading + trailing 节流，窗内逐像素事件只保留最后位置，相邻同位置去重 |
| 缩略图按区间占位 | `vsc_thumb_placeholder` | 时间轴按 0.25s 切区间，未生成区间返回 `placeholder`（uri 为 None），不沿用上一张 |
| 播放按缓冲就绪 | `vsc_buffer_ready` | 目标位置落入已缓冲区间才 `can_play`，否则保持暂停并 `fetch_range` |
| 音频按拖动静音 | `vsc_mute_on_scrub` | 拖动期强制静音并记住原音量，松手恢复 |
| 时长按实际帧校正 | `vsc_duration_actual` | VFR 视频逐帧 `pts + duration` 累加，给出与元数据的漂移和时间轴缩放比 |
| 位置按关键帧对齐 | `vsc_keyframe_align` | 对齐到不晚于目标时间的最近关键帧，容差 1ms |

其余 9 个函数为管线入口：`load_/build_/render_` 负责加载、组装与 UI 视图，
`validate_/metrics_/audit_` 负责校验、度量与修复点审计，
`fallback_/determinism_/replay_` 负责降级、确定性比对与事件流重放。
所有函数均为无时钟、无 IO 的纯函数，非字典入参退化为内置确定性演示上下文。
