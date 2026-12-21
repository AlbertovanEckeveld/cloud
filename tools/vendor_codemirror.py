"""Vendor CodeMirror for the notes editor (ADR-0006), without a build step.

Installs exactly what tools/codemirror/package-lock.json pins (npm checks
each package's hash), refuses known vulnerabilities, and copies each
package's ES module to the notes module's static folder, its bare imports
("@codemirror/state") made relative ("./codemirror-state.js"): the browser
loads them as they are, and the CSP needs no import map (an inline script).

No package code runs here: npm installs with --ignore-scripts, and the
files are only read and copied. Run with `make vendor-codemirror`; review
the diff before committing it.
"""

import json
import re
import shutil
import subprocess  # nosec B404  # runs npm, with fixed arguments
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PINNED = ROOT / "tools" / "codemirror"
TARGET = ROOT / "src" / "cloud" / "modules" / "notes" / "static" / "vendor"

# An import or export with a module name that is neither relative nor a URL.
BARE_IMPORT = re.compile(
    r"""(\b(?:import|export)\b[^'";]*?\bfrom\s*|\bimport\s*)(["'])([^"'./][^"']*)\2"""
)
LICENSE_NAMES = ("LICENSE", "LICENSE.md", "LICENSE.txt")


def file_name(package: str) -> str:
    """@codemirror/state -> codemirror-state.js"""
    return package.removeprefix("@").replace("/", "-") + ".js"


def entry_of(package_dir: Path) -> Path:
    meta = json.loads((package_dir / "package.json").read_text())
    exports = meta.get("exports")
    if isinstance(exports, dict) and isinstance(exports.get("."), dict):
        entry = exports["."].get("import")
    else:
        entry = meta.get("module") or meta.get("main")
    if not isinstance(entry, str) or not entry.endswith(".js"):
        raise SystemExit(f"{meta['name']}: no ES module entry")
    return package_dir / entry


def relative_imports(source: str, package: str) -> str:
    def relative(match: re.Match[str]) -> str:
        prefix, quote, name = match.groups()
        return f"{prefix}{quote}./{file_name(name)}{quote}"

    result = BARE_IMPORT.sub(relative, source)
    if re.search(r"""\bimport\s*\(""", result):
        raise SystemExit(f"{package}: dynamic import; check it by hand")
    return result


def npm(*args: str, cwd: Path) -> None:
    # A fixed command, no shell; npm comes from PATH, as for any developer tool.
    subprocess.run(["npm", *args], cwd=cwd, check=True)  # noqa: S603, S607  # nosec B603 B607


def main() -> None:
    with tempfile.TemporaryDirectory() as work_dir:
        work = Path(work_dir)
        for name in ("package.json", "package-lock.json"):
            shutil.copy(PINNED / name, work / name)
        npm("ci", "--ignore-scripts", "--no-fund", "--no-audit", cwd=work)
        npm("audit", "--audit-level=low", cwd=work)

        lock = json.loads((PINNED / "package-lock.json").read_text())
        packages = {
            path.removeprefix("node_modules/"): info["version"]
            for path, info in lock["packages"].items()
            if path
        }
        if TARGET.exists():
            shutil.rmtree(TARGET)
        (TARGET / "licenses").mkdir(parents=True)
        lines = []
        for package, version in sorted(packages.items()):
            package_dir = work / "node_modules" / package
            source = entry_of(package_dir).read_text()
            (TARGET / file_name(package)).write_text(relative_imports(source, package))
            licenses = [n for n in LICENSE_NAMES if (package_dir / n).exists()]
            if not licenses:
                raise SystemExit(f"{package}: no license file")
            shutil.copy(
                package_dir / licenses[0],
                TARGET / "licenses" / file_name(package).replace(".js", ".txt"),
            )
            lines.append(f"{package} {version}")
        (TARGET / "VERSIONS.txt").write_text("\n".join(lines) + "\n")
        print(f"vendored {len(lines)} packages into {TARGET.relative_to(ROOT)}")


if __name__ == "__main__":
    sys.exit(main())
