from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def ensure_runtime_path() -> str:
    """Ensure bundled sidecar dirs and standard macOS/Unix tool directories are on PATH."""
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]

    # Prepend frozen/sidecar executable's own directory & bin/ subdir so bundled tools (e.g. deno, ffmpeg)
    # are discovered first by yt-dlp and subprocesses.
    exe_dir = Path(sys.executable).resolve().parent
    bundle_candidates: list[Path] = [exe_dir, exe_dir / "bin"]
    if getattr(sys, "frozen", False):
        bundle_candidates.extend(
            [exe_dir.parent / "Resources", exe_dir.parent / "Resources" / "bin"]
        )
    prepend = [str(d) for d in bundle_candidates if d.is_dir()]

    if sys.platform == "darwin":
        extras = [
            "/opt/homebrew/bin",
            "/usr/local/bin",
            str(Path.home() / ".deno" / "bin"),
            str(Path.home() / ".local" / "bin"),
        ]
    elif os.name != "nt":
        extras = [
            str(Path.home() / ".deno" / "bin"),
            str(Path.home() / ".local" / "bin"),
        ]
    else:
        extras = [str(Path.home() / ".deno" / "bin")]

    ordered: list[str] = []
    for candidate in prepend + parts + extras:
        if candidate and candidate not in ordered:
            ordered.append(candidate)
    updated = os.pathsep.join(ordered)
    os.environ["PATH"] = updated
    return updated


def get_data_dir() -> Path:
    """Resolve writable OmniDown data directory (supports frozen Sidecar & Docker)."""
    env_dir = os.environ.get("OMNIDOWN_DATA_DIR", "").strip()
    if env_dir:
        p = Path(env_dir).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    if getattr(sys, "frozen", False):
        home_dir = Path.home() / ".omnidown"
        home_dir.mkdir(parents=True, exist_ok=True)
        return home_dir

    repo_data = Path(__file__).resolve().parent.parent / "data"
    repo_data.mkdir(parents=True, exist_ok=True)
    return repo_data


def get_hot_plugins_dir() -> Path:
    d = get_data_dir() / "plugins"
    d.mkdir(parents=True, exist_ok=True)
    return d


def prepend_hot_plugin_path() -> Path:
    """Prepend hot-updated plugins directory (e.g. updated yt_dlp) to sys.path."""
    plugins_dir = get_hot_plugins_dir()
    p_str = str(plugins_dir)
    if (plugins_dir / "yt_dlp").is_dir():
        if p_str in sys.path:
            sys.path.remove(p_str)
        sys.path.insert(0, p_str)
    elif p_str not in sys.path:
        sys.path.append(p_str)
    return plugins_dir


def _candidate_bundle_dirs() -> list[Path]:
    dirs: list[Path] = []
    exe_dir = Path(sys.executable).resolve().parent
    dirs.append(exe_dir)
    dirs.append(exe_dir / "bin")
    # macOS .app/Contents/Resources
    dirs.append(exe_dir.parent / "Resources")
    dirs.append(exe_dir.parent / "Resources" / "bin")
    backend_dir = Path(__file__).resolve().parent.parent
    dirs.append(backend_dir / "bin")
    return dirs


def _find_bundled_tool(name: str) -> str | None:
    is_win = os.name == "nt"
    exe_names = [f"{name}.exe", name] if is_win else [name]
    for d in _candidate_bundle_dirs():
        for en in exe_names:
            cand = d / en
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    return None


def resolve_ffmpeg() -> str | None:
    """Locate ffmpeg: env override -> bundled app binary -> system PATH -> imageio-ffmpeg static wheel."""
    env_bin = os.environ.get("OMNIDOWN_FFMPEG_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    bundled = _find_bundled_tool("ffmpeg")
    if bundled:
        return bundled

    sys_bin = shutil.which("ffmpeg")
    if sys_bin:
        return sys_bin

    try:
        import imageio_ffmpeg  # type: ignore[import-untyped]

        wheel_exe = imageio_ffmpeg.get_ffmpeg_exe()
        if wheel_exe and Path(wheel_exe).is_file():
            return str(wheel_exe)
    except Exception:
        pass
    return None


def resolve_ffprobe() -> str | None:
    """Locate ffprobe: env override -> bundled app binary -> system PATH."""
    env_bin = os.environ.get("OMNIDOWN_FFPROBE_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    bundled = _find_bundled_tool("ffprobe")
    if bundled:
        return bundled

    return shutil.which("ffprobe")


def resolve_aria2c() -> str | None:
    """Locate aria2c multi-connection accelerator."""
    env_bin = os.environ.get("OMNIDOWN_ARIA2C_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    bundled = _find_bundled_tool("aria2c")
    if bundled:
        return bundled

    return shutil.which("aria2c")


def resolve_deno() -> str | None:
    """Locate Deno JS runtime: env override -> bundled sidecar dirs -> standard Unix dirs -> PATH."""
    env_bin = os.environ.get("OMNIDOWN_DENO_BIN", "").strip()
    if env_bin and Path(env_bin).is_file() and os.access(env_bin, os.X_OK):
        return env_bin

    bundled = _find_bundled_tool("deno")
    if bundled:
        return bundled

    is_win = os.name == "nt"
    exe_names = ["deno.exe", "deno"] if is_win else ["deno"]
    std_dirs: list[Path] = []
    if not is_win:
        std_dirs.extend([Path("/opt/homebrew/bin"), Path("/usr/local/bin")])
    std_dirs.append(Path.home() / ".deno" / "bin")
    for d in std_dirs:
        for en in exe_names:
            cand = d / en
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)

    return shutil.which("deno")
