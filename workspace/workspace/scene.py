"""Read a project's scene — the one way, for everything that needs it.

A scene is the list of files in launch.yaml's ``scene:`` (one path or a
list), relative to the project folder. Each file is rendered (``j2.py``:
imports resolved against its own folder, undefined names fail) and
parsed as yaml; the files merge IN ORDER, a later file's component
replacing an earlier one of the same name.

The workspace builds from this, and so do the tools that must see the
same scene without building it — the orchestrator (a project screen's
``api.scene``), the scene builder, ``recipes.solve``. One reader, so
none of them can drift from what the run builds.

Light on purpose: jinja2 and yaml only — the orchestrator imports it
without the robot stack.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Iterable, List, Union

import yaml

from workspace.j2 import render_text

PathLike = Union[str, Path]


def scene_paths(project_dir: PathLike, launch: dict) -> List[Path]:
    """launch.yaml's ``scene:`` as absolute paths, in order."""
    scene = (launch or {}).get("scene") or []
    if isinstance(scene, (str, Path)):
        scene = [scene]
    return [Path(project_dir) / str(p) for p in scene]


def scene_texts(paths: Iterable[PathLike]) -> List[str]:
    """The scene files ``paths`` rendered, in order — plain yaml. Raises on
    a file that cannot be read or rendered."""
    texts = []
    for path in map(Path, paths):
        text = path.read_text()
        if path.suffix == ".j2" or "{%" in text or "{{" in text:
            text = render_text(text, path.parent)
        texts.append(text)
    return texts


def merge_scene(texts: Iterable[str]) -> dict:
    """The rendered files parsed and merged, in order — later files override
    earlier ones component by component. Parsed by libyaml: a big scene is
    400 KB, seconds in the Python reader."""
    merged: dict = {}
    for text in texts:
        merged.update(yaml.load(text, Loader=yaml.CSafeLoader) or {})
    return merged


def load_scene(paths: Iterable[PathLike]) -> dict:
    """The scene from its files. Raises on a file that cannot be read,
    rendered or parsed (the run could not build either)."""
    return merge_scene(scene_texts(paths))


if __name__ == "__main__":
    # ``python -m workspace.scene``: scene_texts as JSON in, the scene as JSON
    # out — the page server's way, whose own process must not stop to parse.
    json.dump(merge_scene(json.load(sys.stdin)), sys.stdout)
