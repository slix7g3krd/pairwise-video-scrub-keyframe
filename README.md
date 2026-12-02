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
