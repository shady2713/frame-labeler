import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_MIN_FREE_DISK_GB = 10.0
BYTES_PER_GB = 10**9


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_allowed_hosts(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip().lower() for item in raw.split(",") if item.strip())


def validate_data_dir(path: Path) -> None:
    """Reject filesystem root or user home directory as DATA_DIR before writing any files."""
    resolved_root = Path(path).expanduser().resolve()
    home_resolved = Path.home().resolve()
    if resolved_root == Path(resolved_root.anchor) or resolved_root == home_resolved:
        raise ValueError(
            f"DATA_DIR cannot be filesystem root or user home directory: {resolved_root}"
        )


@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = 8765
    data_dir: Path = field(default_factory=lambda: Path.home() / "frame-labeler-data")
    allowed_hosts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not 1 <= self.port <= 65535:
            raise ValueError("PORT must be between 1 and 65535")
        object.__setattr__(self, "data_dir", Path(self.data_dir).expanduser().resolve())
        object.__setattr__(
            self,
            "allowed_hosts",
            tuple(item.strip().lower() for item in self.allowed_hosts if item and item.strip()),
        )

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            host=os.environ.get("HOST") or "127.0.0.1",
            port=int(os.environ.get("PORT") or "8765"),
            data_dir=Path(os.environ.get("DATA_DIR") or Path.home() / "frame-labeler-data"),
            allowed_hosts=_parse_allowed_hosts(os.environ.get("ALLOWED_HOSTS")),
        )

    @property
    def database_path(self) -> Path:
        return self.data_dir / "db.sqlite"

    @property
    def frames_dir(self) -> Path:
        return self.data_dir / "frames"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def playground_tmp_dir(self) -> Path:
        return self.data_dir / "playground_tmp"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    def prepare_directories(self) -> None:
        validate_data_dir(self.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        for path in (
            self.frames_dir,
            self.tmp_dir,
            self.playground_tmp_dir,
            self.exports_dir,
            self.data_dir / "logs",
        ):
            if path.is_symlink():
                raise ValueError(f"Application directory cannot be a symbolic link: {path}")
            path.mkdir(exist_ok=True)
