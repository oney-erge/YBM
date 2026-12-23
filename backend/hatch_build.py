"""Puts into the package what YBM needs beside its code, such as the starter skills and the example config (agent_control/places.py finds them)."""

from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

SHIPPED = ("config/config.example.yaml", "skills/starter", "e2e/calibration_cases.json", "LICENSE")


class Shipped(BuildHookInterface):
    def initialize(self, version, build_data):
        if version == "editable":
            return  # a copy of the repository has them already
        repository = Path(self.root).parent
        if not (Path(self.root) / "src/agent_control/static/admin/index.html").is_file():
            raise RuntimeError("The console is not built. In frontend/: npm ci, then npm run build. Then: uv build --wheel")
        for name in SHIPPED:
            build_data["force_include"][str(repository / name)] = f"agent_control/shipped/{name}"
