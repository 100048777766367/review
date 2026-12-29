"""Bodhi Review Engine v2.0 — Real Workflow-to-Disk Consistency & Hard-Lock Standards Auditor."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OWNER = os.environ.get("REPO_OWNER", "100048777766367")
TARGET_REPO = os.environ.get("TARGET_REPO", "retina").strip() or "retina"
LOCAL_TARGET_DIR = os.environ.get("LOCAL_TARGET_DIR", "").strip()
WORK_DIR = Path(os.environ.get("BODHI_WORK_DIR", "/tmp/bodhi_review"))


def acquire_target(target_repo: str) -> tuple[Path, str]:
    if LOCAL_TARGET_DIR and Path(LOCAL_TARGET_DIR).is_dir():
        return Path(LOCAL_TARGET_DIR), "local_dir"
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    dest = WORK_DIR / target_repo
    if not dest.exists():
        url = f"https://github.com/{OWNER}/{target_repo}.git"
        res = subprocess.run(["git", "clone", "--depth", "1", url, str(dest)], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"Unable to clone {url}: {res.stderr.strip()}")
    commit_res = subprocess.run(["git", "-C", str(dest), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
    return dest, (commit_res.stdout.strip() if commit_res.returncode == 0 else "unknown")


def audit_full_repo(repo_dir: Path) -> dict[str, Any]:
    critical_failures: list[str] = []
    warnings: list[str] = []
    checked_workflows: list[str] = []

    # 1. Trailing-space directory trap check (catches `.github ` or `workflows `)
    for root, dirnames, _ in os.walk(repo_dir):
        if ".git" in dirnames:
            dirnames.remove(".git")
        for d in dirnames:
            if d != d.strip():
                critical_failures.append(f"Directory has leading/trailing whitespace: '{d}' in {root}")

    # 2. Workflow-to-disk Python entrypoint cross-check
    wf_dir = repo_dir / ".github" / "workflows"
    if not wf_dir.is_dir():
        critical_failures.append("Missing .github/workflows/ directory.")
    else:
        for wf_path in sorted(wf_dir.glob("*.y*ml")):
            checked_workflows.append(wf_path.name)
            txt = wf_path.read_text(encoding="utf-8", errors="ignore")
            if "git clone --depth 1 https://github.com/${{ github.repository }}" in txt:
                warnings.append(f"{wf_path.name}: uses raw `git clone` instead of `actions/checkout@v7`.")
            if "pull --rebase" in txt:
                warnings.append(f"{wf_path.name}: uses `git pull --rebase` (risk of JSON merge conflicts; prefer fast-forward reset).")
            if "concurrency:" not in txt:
                warnings.append(f"{wf_path.name}: missing `concurrency:` group lock.")
            # Verify every referenced local python script exists on disk
            for m in re.finditer(r"python3?\s+(?:-B\s+)?([A-Za-z0-9_./\-]+\.py)\b", txt):
                script_rel = m.group(1)
                if script_rel.startswith(("/", "$")):
                    continue
                if not (repo_dir / script_rel).is_file():
                    critical_failures.append(f"{wf_path.name}: invokes missing script `{script_rel}` not found on disk!")

    # 3. Hard-lock contract.json check
    c_path = repo_dir / "contract.json"
    if c_path.is_file():
        try:
            c_data = json.loads(c_path.read_text(encoding="utf-8"))
            if c_data.get("genesis_root") != f"{OWNER}/contract":
                warnings.append(f"contract.json genesis_root is '{c_data.get('genesis_root')}' (expected '{OWNER}/contract').")
        except Exception as exc:
            critical_failures.append(f"contract.json invalid JSON: {exc}")
    else:
        warnings.append("Missing contract.json (legacy node or uncontracted).")

    # 4. Hard-lock Dockerfile check
    d_path = repo_dir / "Dockerfile"
    if d_path.is_file():
        d_txt = d_path.read_text(encoding="utf-8", errors="ignore")
        if "python:3.14" not in d_txt:
            warnings.append("Dockerfile does not pin Python 3.14.")
        if "PYTHONDONTWRITEBYTECODE" not in d_txt:
            warnings.append("Dockerfile missing PYTHONDONTWRITEBYTECODE=1.")
    else:
        warnings.append("Missing Dockerfile.")

    # 5. Hard-lock .gitignore check
    g_path = repo_dir / ".gitignore"
    if g_path.is_file():
        g_txt = g_path.read_text(encoding="utf-8", errors="ignore")
        if "__pycache__" not in g_txt or "*.pyc" not in g_txt:
            warnings.append(".gitignore missing __pycache__/ or *.pyc shield.")
    else:
        warnings.append("Missing .gitignore.")

    if critical_failures:
        verdict = "🔴 FAIL_CRITICAL_DRIFT"
    elif warnings:
        verdict = "🟡 WARN_STANDARD_DRIFT"
    else:
        verdict = "🟢 PASS_COMPLIANT"

    return {
        "verdict": verdict,
        "workflows_checked": checked_workflows,
        "critical_count": len(critical_failures),
        "warnings_count": len(warnings),
        "critical_failures": critical_failures,
        "warnings": warnings,
    }


def main() -> dict[str, Any]:
    scan_root, commit_sha = acquire_target(TARGET_REPO)
    report = audit_full_repo(scan_root)

    Path("synapses").mkdir(parents=True, exist_ok=True)
    state_file = Path("synapses/state.json")
    prev_epoch = 0
    if state_file.is_file():
        try:
            prev_epoch = int(json.loads(state_file.read_text(encoding="utf-8")).get("generation_epoch", 0))
        except Exception:
            pass
    epoch = prev_epoch + 1
    ts = int(time.time())
    utc_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    cid = hashlib.shake_256(f"review_v2_{epoch}_{TARGET_REPO}_{report['verdict']}".encode("utf-8")).hexdigest(64)

    report.update({"target_repo": TARGET_REPO, "commit_sha": commit_sha, "epoch": epoch, "updated_utc": utc_str, "quantum_cid": cid})
    Path("synapses/review_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    state_file.write_text(
        json.dumps({"generation_epoch": epoch, "last_timestamp": ts, "updated_utc": utc_str, "target_repo": TARGET_REPO, "verdict": report["verdict"], "quantum_cid": cid}, indent=4, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    Path("synapse_forward.json").write_text(
        json.dumps({"contract": "bodhi.review.v2", "identity": f"{OWNER}/review", "epoch": epoch, "timestamp": ts, "target_repo": TARGET_REPO, "verdict": report["verdict"], "critical_count": report["critical_count"], "cid": cid}, indent=4, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    crit_md = "\n".join(f"- 🔴 {c}" for c in report["critical_failures"]) or "- 🟢 Không có lỗi nghiêm trọng"
    warn_md = "\n".join(f"- 🟡 {w}" for w in report["warnings"]) or "- 🟢 Đạt 100% chuẩn khóa cứng"
    readme = f"""# 🧐 BODHI REVIEW v2.0 — TRẠM RÀ SOÁT LỆCH PHA WORKFLOW & CHUẨN KHÓA CỨNG

> **Hợp đồng:** `bodhi.review.v2` | **Kỷ nguyên:** `#{epoch}` | **Cập nhật:** `{utc_str}` | **Phán quyết:** **{report['verdict']}**
> **Repo kiểm định:** [`{OWNER}/{TARGET_REPO}`](https://github.com/{OWNER}/{TARGET_REPO}) (`@{commit_sha}`)

### Lỗi Nghiêm Trọng (`{report['critical_count']}`)
{crit_md}

### Cảnh Báo Chuẩn Hóa (`{report['warnings_count']}`)
{warn_md}
"""
    Path("README.md").write_text(readme, encoding="utf-8", newline="\n")
    print(f"🧐 [REVIEW v2.0] {TARGET_REPO}@{commit_sha}: {report['verdict']} ({report['critical_count']} critical, {report['warnings_count']} warnings).")
    return report


if __name__ == "__main__":
    main()
