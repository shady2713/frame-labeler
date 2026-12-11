import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_MIN_FREE_DISK_GB = 10.0
BYTES_PER_GB = 10**9


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = 8765
    data_dir: Path = field(default_factory=lambda: Path.home() / "frame-labeler-data")

    def __post_init__(self) -> None:
        if not 1 <= self.port <= 65535:
            raise ValueError("PORT must be between 1 and 65535")
        object.__setattr__(self, "data_dir", Path(self.data_dir).expanduser().resolve())

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            host=os.environ.get("HOST") or "127.0.0.1",
            port=int(os.environ.get("PORT") or "8765"),
            data_dir=Path(os.environ.get("DATA_DIR") or Path.home() / "frame-labeler-data"),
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
