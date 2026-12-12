"""Local state and private output paths for this checkout."""
from pathlib import Path

from path_identity import named_path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOCAL_DIRECTORY = PROJECT_ROOT / ".local"
DEFAULT_WORKSPACE = LOCAL_DIRECTORY / "workspace"
DEFAULT_RUNTIME = LOCAL_DIRECTORY / "runtime"


def require_private_output(path, label, suffix, *, ignored_tail=()):
    from image_zip import require

    path, project = named_path(path), named_path(PROJECT_ROOT)
    if not path.is_relative_to(project):
        return
    parts = path.relative_to(project).parts
    require(parts[:1] == ('.local',)
            or (ignored_tail and parts[-len(ignored_tail):] == ignored_tail)
            or path.name.endswith(suffix),
            f'请将{label}保存到项目外，或在项目内使用 .local 目录或以 {suffix} 结尾的文件名')
