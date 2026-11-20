"""Default locations for this checkout's environment-independent state."""
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOCAL_DIRECTORY = PROJECT_ROOT / ".local"
DEFAULT_WORKSPACE = LOCAL_DIRECTORY / "workspace"
DEFAULT_RUNTIME = LOCAL_DIRECTORY / "runtime"
