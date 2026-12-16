r"""
Copy the backend from this (development) project into the live repo folder, without dev-only files.

Put this file in the development project folder, NEXT TO the backend folder (not inside it):
    D:\\S_Projects\\Backend_Pr\\project_management\\sync_to_live.py

Run from that folder (any Python 3.8+, no packages needed):
    python sync_to_live.py              preview: lists what would be added / updated / removed, changes nothing
    python sync_to_live.py --apply      does it
    python sync_to_live.py --apply --live "C:\\MAIN\\My-Office-HRMs"     another live folder for this run

What it does
  - copies new and changed files from  <this folder>\\backend  to  <live>\\backend  (content compared, not dates)
  - removes files from <live>\\backend that no longer exist here (old code you deleted), so the live copy is exact
  - only touches <live>\\backend: the live repo's frontend, .gitignore, README, .git are never touched
  - never copies, and never deletes in the live folder: .env, secrets, venv, media, caches, logs, *.sql, *.zip
  - skips dev-only files: app docs (admin.txt, employee.txt ...), scripts\\ (tests), changes\\, TODO.txt,
    payroll_check.py, Docker files (INCLUDE_DOCKER), backend\data raw pincode files (INCLUDE_PINCODE_FILES)
  - migrations ARE copied (live needs them)
After --apply: open the live folder, run `git status`, check, commit and push.

How to run it, from the project folder:
    cd D:\S_Projects\Backend_Pr\project_management
    python sync_to_live.py
    python sync_to_live.py --apply
"""
import argparse
import hashlib
import shutil
import sys
from pathlib import Path

# ---------------------------------------------------------------- settings you may change
LIVE_REPO = r"C:\MAIN\My-Office-HRMs"      # the folder connected to the live GitHub repo
INCLUDE_DOCKER = False                      # True = also copy Dockerfile, .dockerignore, compose.yml
INCLUDE_PINCODE_FILES = False               # True = also copy backend\data (33 MB raw pincode files; live gets
                                            # the location master by SQL, so they are not needed)

# Folders never copied and never removed on the live side (anywhere inside backend)
SKIP_DIRS = {"__pycache__", "venv", ".venv", "env", "media", "secrets", "documents", "staticfiles", "outputs",
             ".pytest_cache", ".mypy_cache", ".ruff_cache", ".idea", ".vscode", "node_modules"}
# Folders skipped only at the top of backend (dev tools)
SKIP_TOP_DIRS = {"scripts", "changes"}
# File names never copied and never removed on the live side
SKIP_NAMES = {".env", "TODO.txt", "payroll_check.py", "firebase-service-account.json", "db.sqlite3",
              "admin.txt", "employee.txt", "ui_guide.txt", "super-admin.txt", "usecase.txt", "org_access.txt",
              "sql_backup.txt", "notify_admin.txt", "notify_employee.txt", "report.csv", "pincode_import_report.csv"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".log", ".sql", ".zip", ".sqlite3"}
SKIP_PREFIXES = ("celerybeat-schedule", ".env.")
DOCKER_FILES = {"Dockerfile", ".dockerignore", "compose.yml", "docker-compose.yml"}
KEEP_ON_LIVE = {".env"} | {n for n in SKIP_NAMES}      # never deleted on the live side


def skipped(rel):
    """rel: path inside backend (Path). True = not part of the live code."""
    parts = rel.parts
    if any(p in SKIP_DIRS for p in parts[:-1]) or (len(parts) > 1 and parts[0] in SKIP_TOP_DIRS):
        return True
    name = parts[-1]
    if name in SKIP_NAMES or name.startswith(SKIP_PREFIXES) or Path(name).suffix.lower() in SKIP_SUFFIXES:
        return True
    if not INCLUDE_DOCKER and len(parts) == 1 and name in DOCKER_FILES:
        return True
    if not INCLUDE_PINCODE_FILES and len(parts) > 1 and parts[0] == "data":
        return True
    return False


def files(root):
    out = {}
    for p in root.rglob("*"):
        if p.is_file():
            rel = p.relative_to(root)
            if not skipped(rel):
                out[rel] = p
    return out


def digest(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser(description="Copy backend to the live repo folder (preview unless --apply).")
    ap.add_argument("--apply", action="store_true", help="make the changes (default: preview only)")
    ap.add_argument("--live", default=LIVE_REPO, help="live repo folder (default: LIVE_REPO in this file)")
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    src = here / "backend"
    live = Path(args.live)
    dst = live / "backend"
    if not (src / "manage.py").exists():
        sys.exit(f"Not found: {src / 'manage.py'}. Put this file next to the backend folder.")
    if not live.exists():
        sys.exit(f"Live folder not found: {live}. Set LIVE_REPO in this file or pass --live.")
    if live.resolve() == here.resolve() or dst.resolve() == src.resolve():
        sys.exit("The live folder is this project itself. Point LIVE_REPO at the other folder.")
    if not (live / ".git").exists():
        print(f"Warning: {live} has no .git folder (is it the live repo?).")

    have = files(src)
    there = files(dst) if dst.exists() else {}
    added = sorted(r for r in have if r not in there)
    changed = sorted(r for r in have if r in there and digest(have[r]) != digest(there[r]))
    removed = sorted(r for r in there if r not in have and r.name not in KEEP_ON_LIVE)

    for label, rows in (("ADD", added), ("UPDATE", changed), ("REMOVE", removed)):
        for r in rows:
            print(f"{label:7} backend\\{r}")
    print(f"\n{len(added)} to add, {len(changed)} to update, {len(removed)} to remove "
          f"({len(have)} files in the live code).")
    if not (added or changed or removed):
        print("The live folder is already up to date.")
        return
    if not args.apply:
        print("Preview only: nothing changed. Run again with --apply to do it.")
        return

    for r in added + changed:
        target = dst / r
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(have[r], target)
    for r in removed:
        (dst / r).unlink()
    # drop folders left empty by removals (never the skipped ones)
    for d in sorted((p for p in dst.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        rel = d.relative_to(dst)
        if not any(part in SKIP_DIRS for part in rel.parts) and not any(d.iterdir()):
            d.rmdir()
    print(f"Done. Next: cd \"{live}\"  then  git status  (check), git add . , git commit, git push.")


if __name__ == "__main__":
    main()
