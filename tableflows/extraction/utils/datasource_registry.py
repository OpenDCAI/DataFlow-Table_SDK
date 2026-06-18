"""
Helpers for normalizing datasource specs passed into the extraction workflow.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence


@dataclass
class ExtractionDataSourceSpec:
    id: int
    name: str
    type: str
    connection_config: Dict[str, Any] = field(default_factory=dict)
    description: str = ""
    tags: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _build_csv_spec(file_path: Path, datasource_id: int) -> ExtractionDataSourceSpec:
    resolved_path = file_path.resolve()
    return ExtractionDataSourceSpec(
        id=datasource_id,
        name=resolved_path.stem,
        type="csv",
        connection_config={
            "file_path": str(resolved_path),
            "has_header": True,
            "auto_detect": True,
        },
        description=f"CSV file: {resolved_path.name}",
    )


def normalize_datasource_specs(
    datasource_specs: Optional[Sequence[Dict[str, Any]]] = None,
    input_files: Optional[Iterable[Path | str]] = None,
) -> List[Dict[str, Any]]:
    """
    Normalize datasource declarations to the bridge payload format.
    """
    normalized: List[ExtractionDataSourceSpec] = []

    if datasource_specs:
        next_id = 1
        for spec in datasource_specs:
            datasource_id = int(spec.get("id", next_id))
            next_id = max(next_id, datasource_id + 1)
            normalized.append(
                ExtractionDataSourceSpec(
                    id=datasource_id,
                    name=str(spec.get("name") or f"datasource_{datasource_id}"),
                    type=str(spec.get("type") or "csv"),
                    connection_config=dict(spec.get("connection_config") or {}),
                    description=str(spec.get("description") or ""),
                    tags=list(spec.get("tags") or []),
                )
            )

    if input_files:
        start_id = max((spec.id for spec in normalized), default=0) + 1
        for index, file_path in enumerate(input_files, start=start_id):
            normalized.append(_build_csv_spec(Path(file_path), index))

    if not normalized:
        raise ValueError("At least one datasource spec or input file is required.")

    return [spec.to_dict() for spec in normalized]


def build_datasource_summary(datasource_specs: Sequence[Dict[str, Any]]) -> str:
    lines = []
    for spec in datasource_specs:
        connection_config = spec.get("connection_config", {}) or {}
        table_hint = connection_config.get("table_name") or Path(
            connection_config.get("file_path", spec.get("name", ""))
        ).stem
        lines.append(
            f"- id={spec.get('id')} name={spec.get('name')} type={spec.get('type')} table_hint={table_hint}"
        )
    return "\n".join(lines)


def resolve_primary_datasource_id(datasource_specs: Sequence[Dict[str, Any]]) -> int:
    if not datasource_specs:
        raise ValueError("No datasource specs available.")
    return int(datasource_specs[0]["id"])
