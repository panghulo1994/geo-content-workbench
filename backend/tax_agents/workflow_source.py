"""正式工作流文件的唯一解析入口。"""

from __future__ import annotations

from pathlib import Path


WORKFLOW_FILENAME = "CONTENT_WORKFLOW.md"


def resolve_formal_workflow_path(
    backend_root: Path | str,
    *,
    configured_path: Path | str | None = None,
) -> Path:
    """解析正式工作流路径。

    优先级固定为：显式配置、项目内受版本控制副本。
    显式配置存在时不静默回退，避免配置错误后误用另一份工作流。
    缺少本仓规则时拒绝启动，不读取父目录中的其他系统规则。
    """

    root = Path(backend_root).expanduser().resolve()
    if configured_path is not None:
        configured = Path(configured_path).expanduser().resolve()
        if configured.is_file():
            return configured
        raise FileNotFoundError(f"显式配置的正式工作流不存在：{configured}")

    internal = (root.parent / "workflow" / WORKFLOW_FILENAME).resolve()
    if internal.is_file():
        return internal

    raise FileNotFoundError(
        "未找到本仓正式工作流；已检查：" + str(internal)
    )
