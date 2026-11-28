"""Backup/restore of bot data to a private HF Hub dataset repo.

All failures are swallowed and reported as strings so hosting never
depends on the backup path being healthy.
"""
import os
import shutil
import time

REPO = os.environ.get("HF_STATE_REPO", "lum-nursing/lum-bot-state")
TOKEN = os.environ.get("HF_TOKEN", "")
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def enabled():
    return bool(TOKEN)


def _ensure_repo():
    from huggingface_hub import HfApi
    HfApi(token=TOKEN).create_repo(REPO, repo_type="dataset", private=True,
                                   exist_ok=True)


def restore():
    """Pull the newest snapshot into DATA. Returns a status string."""
    if not enabled():
        return "disabled"
    try:
        from huggingface_hub import snapshot_download
        snap = snapshot_download(REPO, repo_type="dataset", token=TOKEN)
        n = 0
        for root, dirs, files in os.walk(snap):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                if f.startswith(".") or f.endswith(".lock"):
                    continue
                src = os.path.join(root, f)
                rel = os.path.relpath(src, snap)
                dst = os.path.join(DATA, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if (not os.path.exists(dst)
                        or os.path.getmtime(src) > os.path.getmtime(dst)):
                    shutil.copy2(src, dst)
                    n += 1
        return "restored %d files" % n
    except Exception as e:  # noqa: BLE001
        return "restore failed: %s" % e


def backup_state():
    """Push only the small mutable JSON (state + library meta).

    Cheap enough to run per quiz/flash event so a restart never costs
    a student more than a few seconds of progress.
    """
    if not enabled():
        return "disabled"
    try:
        from huggingface_hub import CommitOperationAdd, HfApi
        _ensure_repo()
        ops = []
        for rel in ("state.json", os.path.join("library", "library.json")):
            full = os.path.join(DATA, rel)
            if os.path.exists(full):
                ops.append(CommitOperationAdd(
                    path_in_repo=rel.replace(os.sep, "/"),
                    path_or_fileobj=full))
        if ops:
            HfApi(token=TOKEN).create_commit(
                REPO, repo_type="dataset", operations=ops,
                commit_message="state sync %d" % int(time.time()))
        return "state synced (%d files)" % len(ops)
    except Exception as e:  # noqa: BLE001
        return "state backup failed: %s" % e


def backup():
    """Push DATA (minus tmp) to the dataset repo. Returns a status string."""
    if not enabled():
        return "disabled"
    try:
        from huggingface_hub import CommitOperationAdd, HfApi
        _ensure_repo()
        ops = []
        for root, dirs, files in os.walk(DATA):
            dirs[:] = [d for d in dirs if d != "tmp" and not d.startswith(".")]
            for f in files:
                if f.endswith(".tmp"):
                    continue
                full = os.path.join(root, f)
                rel = os.path.relpath(full, DATA).replace(os.sep, "/")
                ops.append(CommitOperationAdd(path_in_repo=rel,
                                              path_or_fileobj=full))
        if ops:
            HfApi(token=TOKEN).create_commit(
                REPO, repo_type="dataset", operations=ops,
                commit_message="state backup %d" % int(time.time()))
        return "backed up %d files" % len(ops)
    except Exception as e:  # noqa: BLE001
        return "backup failed: %s" % e
