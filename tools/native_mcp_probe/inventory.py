"""Static inventory of actual route decorators; no application import or DB."""
import ast
import json
from pathlib import Path

ROUTERS = (
    "connectors", "connector_templates", "connectors_registry", "templates",
    "sources", "streams", "destinations", "routes", "mappings", "enrichments",
    "runtime", "validation", "governance", "audit", "auth", "platform_admin",
)
METHODS = frozenset({"get", "post", "put", "patch", "delete"})


def inventory(root: Path) -> dict[str, list[dict[str, str]]]:
    result = {}
    for name in ROUTERS:
        path = root / "app" / name / "router.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        entries = []
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                func = decorator.func
                if not isinstance(func, ast.Attribute) or func.attr not in METHODS:
                    continue
                if not decorator.args:
                    continue
                entries.append({
                    "method": func.attr.upper(),
                    "relative_path": ast.unparse(decorator.args[0]),
                    "handler": node.name,
                })
        result[name] = entries
    return result


if __name__ == "__main__":
    rows = inventory(Path(__file__).resolve().parents[2])
    print(json.dumps(rows, indent=2))
