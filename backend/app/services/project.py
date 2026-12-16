"""Explicit UTF-8 project copies. Never clone or open a client-supplied host path."""
from pathlib import Path, PurePosixPath
import re

from pydantic import BaseModel, Field, model_validator

from app.core.config import get_settings
from app.core.logging import redact
from app.core.security import WorkspaceGuard, protected_name


class SourceFile(BaseModel):
    path: str = Field(min_length=1, max_length=180)
    content: str = Field(max_length=100_000)

    @model_validator(mode="after")
    def validate_source(self):
        parts = self.path.split("/")
        if (len(parts) > 12 or any(not part or part.startswith(".") or part.endswith((" ", "."))
                                  or protected_name(part) or part.casefold() in {"node_modules", "__pycache__"}
                                  or re.fullmatch(r"(?i)(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:LPT|COM)[0-9¹²³])",
                                                  part.split(".", 1)[0].rstrip()) for part in parts)
                or re.search(r'[\\:*?"<>|\x00-\x1f]', self.path)
                or PurePosixPath(self.path).suffix.lower() not in {
                    ".py", ".md", ".txt", ".ts", ".tsx", ".js", ".jsx", ".html", ".css", ".toml",
                    ".json", ".yml", ".yaml", ".rs", ".go", ".java", ".cpp", ".h", ".sql"}
                or "\0" in self.content or len(self.content.encode()) > 100_000
                or redact(self.content) != self.content or "PRIVATE KEY-----" in self.content):
            raise ValueError("项目文件类型、路径、大小或内容不符合安全要求")
        return self


def check_files(files):
    names = {f.path.casefold() for f in files}
    if (len(names) != len(files) or sum(len(f.content.encode()) for f in files) > 1_000_000
            or any(str(p) in names for name in names for p in PurePosixPath(name).parents)):
        raise ValueError("项目文件路径冲突或总量超过 1 MB")
    return files


def import_sources(task_id, files):
    guard = WorkspaceGuard(get_settings().WORKSPACE_BASE)
    root = guard.task_root(task_id)
    for source in files:
        path = guard.resolve(root, source.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf8", newline="") as stream:
            stream.write(source.content)


def manifest(task_id):
    import os
    guard = WorkspaceGuard(get_settings().WORKSPACE_BASE)
    root = guard.task_root(task_id)
    names = []
    for folder, dirs, files in os.walk(root):
        parent = Path(folder)
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in {"__pycache__", "node_modules"}
                   and not (parent/d).is_symlink() and not (parent/d).is_junction()]
        for file in sorted(files):
            if not file.startswith(".") and not (parent/file).is_symlink():
                names.append((parent/file).relative_to(root).as_posix())
                if len(names) >= 100:
                    return names
    return names
