import sys
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement


def main():
    destination = Path(__file__).resolve().parents[1] / "licenses"
    destination.mkdir(exist_ok=True)
    pending = ["paramiko", "pywebview", "Pillow", "pythonnet", "PyInstaller", "matplotlib", "numpy"]
    seen = set()
    notices = ["Bundled third-party dependencies\n"]
    while pending:
        name = pending.pop()
        distribution = metadata.distribution(name)
        canonical = distribution.metadata["Name"].lower().replace("_", "-")
        if canonical in seen:
            continue
        seen.add(canonical)
        notices.append(f"{distribution.metadata['Name']} {distribution.version}")
        sections = []
        for entry in distribution.files or []:
            if entry.name.lower().startswith(("license", "copying", "notice", "authors")):
                source = Path(distribution.locate_file(entry))
                if source.is_file() and source.suffix.lower() not in (".py", ".pyc", ".dll", ".so"):
                    sections.append(str(entry) + "\n\n" + source.read_text(encoding="utf-8", errors="replace"))
        if sections:
            (destination / (canonical + ".txt")).write_text("\n\n".join(sections), encoding="utf-8")
        else:
            notices.append("  License metadata: " + str(distribution.metadata.get("License", "See package source")))
        for specification in distribution.requires or []:
            requirement = Requirement(specification)
            if not requirement.marker or requirement.marker.evaluate({"extra": ""}):
                pending.append(requirement.name)
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if python_license.is_file():
        (destination / "python.txt").write_bytes(python_license.read_bytes())
    root = destination.parent
    (destination / "lucide.txt").write_bytes((root / "assets" / "LUCIDE-LICENSE.txt").read_bytes())
    (destination / "wcap.txt").write_bytes((root / "native" / "vendor" / "wcap" / "LICENSE").read_bytes())
    for name in ("XTERM-LICENSE.txt", "XTERM-FIT-LICENSE.txt"):
        (destination / name).write_bytes((root / "web" / "vendor" / name).read_bytes())
    (destination / "DEPENDENCIES.txt").write_text("\n".join(notices) + "\n", encoding="utf-8")
    print(f"Collected {len(list(destination.glob('*.txt')))} license and notice files")


if __name__ == "__main__":
    main()
