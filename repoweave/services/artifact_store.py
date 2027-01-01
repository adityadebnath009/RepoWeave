import re
from pathlib import Path

from repoweave.logging import get_logger, log_event

DEFAULT_ARTIFACT_ROOT = Path.home()/".repoweave"/"artifacts"
ALLOWED_ARTIFACTS = {"blueprint": "blueprint.md", 
                     "adaptation_plan": "adaptation_plan.md", 
                     "transposition": "transposition.md",
                     "slice":"slice.json"}
READABLE_MD_ARTIFACTS = ("blueprint", "adaptation_plan", "transposition")

_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

logger = get_logger("repoweave.services.artifact_store")

def _sanitize_conv_id(conversation_id: str) -> str:
    cleaned = conversation_id.strip()
    if not cleaned:
        raise ValueError("conversation_id must not be empty.")
    if cleaned in {".", ".."} or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Unsafe conversation_id: {conversation_id!r}")
    if not _SAFE_CONV_ID_RE.match(cleaned):
        raise ValueError(
            f"conversation_id contains disallowed characters: {conversation_id!r}"
        )
    return cleaned


def _resolve_filename(name: str) -> str:
    filename = ALLOWED_ARTIFACTS.get(name)
    if filename is None:
        valid = ", ".join(sorted(ALLOWED_ARTIFACTS))
        raise ValueError(f"Unknown artifact {name!r}. Valid artifacts: {valid}")
    return filename

class ArtifactStore:
    def __init__(self, base_dir:Path | str | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else DEFAULT_ARTIFACT_ROOT


    def get_artifact_path(self, conversation_id:str, name: str)->Path:
        path = Path(self.base_dir / _sanitize_conv_id(conversation_id) / _resolve_filename(name))
        return path

    def save_artifact(self, conversation_id: str, name: str, content: str) -> Path:
        path = self.get_artifact_path(conversation_id, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        log_event(
            logger,
            "artifact_saved",
            conversation_id=_sanitize_conv_id(conversation_id),
            artifact=name,
            path=str(path),
            size_bytes=len(content.encode("utf-8")),
        )
        return path

    def read_artifact(self, conversation_id: str, name: str) -> str | None:
        path = self.get_artifact_path(conversation_id, name)
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")

    def list_artifacts(self, conversation_id: str) -> dict[str, str]:
        found: dict[str, str] = {}
        for name in ALLOWED_ARTIFACTS:
            path = self.get_artifact_path(conversation_id, name)
            if path.is_file():
                found[name] = str(path)
        return found


