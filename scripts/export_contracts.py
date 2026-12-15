"""Export OpenAPI + machine-readable tool JSON Schemas for a domain (docs/contracts/<domain>/)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine.api import create_app  # noqa: E402
from engine.config import Settings  # noqa: E402
from engine.runtime import build_runtime  # noqa: E402

domain = sys.argv[1] if len(sys.argv) > 1 else "enterprisex"
rt = build_runtime(Settings.from_env(domain=domain, db_path=":memory:", prompt_env="ci"))
out = Path("docs/contracts") / domain
out.mkdir(parents=True, exist_ok=True)
(out / "openapi.json").write_text(json.dumps(create_app(runtime=rt).openapi(), indent=2, sort_keys=True))
(out / "tools.mcp.json").write_text(json.dumps({"tools": rt.tools.export_mcp_manifest()}, indent=2, sort_keys=True))
print("wrote", out)
