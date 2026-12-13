"""Git 저장소 조회, 전용 worktree 관리, 안전 push, 재시험 및 시연 노트북 갱신."""

from __future__ import annotations

import fnmatch
import re
import subprocess
from pathlib import Path
from typing import Any

from .config import expand_path


def normalize_repo_path(path: str) -> str:
    """저장소 내 파일 경로를 POSIX 형식으로 정규화한다."""
    return path.replace("\\", "/").strip().removeprefix("./")


def is_busy_work_branch(
    branch: str,
    include_patterns: list[str] | None = None,
    exclude_patterns: list[str] | None = None,
) -> bool:
    """오현이 작업 중인 브랜치(예: ohyun-5type)인지 포함·제외 패턴으로 판별한다."""
    name = branch.strip().removeprefix("refs/heads/")
    if not name:
        return False
    includes = ["ohyun-*"] if include_patterns is None else list(include_patterns)
    excludes = ["ohyun-web", "ohyun-web-fix"] if exclude_patterns is None else list(exclude_patterns)
    if not any(fnmatch.fnmatchcase(name, pat) for pat in includes):
        return False
    if any(fnmatch.fnmatchcase(name, pat) for pat in excludes):
        return False
    return True


def parse_worktree_list(output: str) -> dict[str, Path]:
    """`git worktree list --porcelain` 출력에서 {브랜치명: worktree 경로} 사전을 만든다."""
    result: dict[str, Path] = {}
    current_path: Path | None = None
    current_branch: str | None = None

    def _flush() -> None:
        if current_path is not None and current_branch:
            result[current_branch] = current_path

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            current_path = None
            current_branch = None
            continue
        if line.startswith("worktree "):
            current_path = Path(line[len("worktree ") :].strip())
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            current_branch = ref.removeprefix("refs/heads/")

    _flush()
    return result


def parse_status_porcelain(output: str) -> list[str]:
    """`git status --porcelain` 출력에서 커밋 안 된 변경·신규 파일 경로 목록을 추출한다."""
    files: list[str] = []
    for line in output.splitlines():
        if not line.strip() or len(line) < 4:
            continue
        xy = line[:2]
        rest = line[3:].strip()
        if not rest:
            continue
        if ("R" in xy or "C" in xy) and " -> " in rest:
            old_path, new_path = rest.split(" -> ", 1)
            for candidate in (old_path, new_path):
                cleaned = normalize_repo_path(candidate.strip().strip('"'))
                if cleaned:
                    files.append(cleaned)
        else:
            cleaned = normalize_repo_path(rest.strip('"'))
            if cleaned:
                files.append(cleaned)
    return sorted(set(files))


def parse_pytest_summary(output: str) -> dict[str, int]:
    """pytest 출력 마지막 요약 줄에서 passed/failed/errors/skipped 건수를 뽑는다."""
    counts = {"passed": 0, "failed": 0, "skipped": 0, "errors": 0}
    patterns = {
        "passed": re.compile(r"(\d+)\s+passed\b"),
        "failed": re.compile(r"(\d+)\s+failed\b"),
        "skipped": re.compile(r"(\d+)\s+skipped\b"),
        "errors": re.compile(r"(\d+)\s+errors?\b"),
    }
    for line in reversed(output.splitlines()):
        if any(p.search(line) for p in patterns.values()):
            for key, pat in patterns.items():
                m = pat.search(line)
                if m:
                    counts[key] = int(m.group(1))
            break
    return counts


def truncate_diff_text(text: str, limit: int) -> tuple[str, int]:
    """diff 문자열을 limit자 이내로 자르고 넘으면 '…(생략, N자)'를 붙인다.

    반환값: (표시 문자열, 실제 사용한 원본 글자 수)
    """
    if not text:
        return "", 0
    if limit <= 0:
        return f"…(생략, {len(text)}자)", 0
    if len(text) <= limit:
        return text, len(text)
    omitted = len(text) - limit
    return f"{text[:limit]}…(생략, {omitted}자)", limit


class GitSafetyError(PermissionError):
    """main 브랜치 push 등 금지된 Git 동작을 차단할 때 발생한다."""


class GitOps:
    """Final3team 저장소와 전용 worktree(Final3team-auto)를 조작한다."""

    def __init__(self, config: dict[str, Any]) -> None:
        git_cfg = config["git"]
        self.repo_path = expand_path(git_cfg["repo_path"])
        self.worktree_path = expand_path(git_cfg["worktree_path"])
        self.ohyun_branch = str(git_cfg.get("ohyun_branch", "ohyun"))
        self.ohyun_web_branch = str(git_cfg.get("ohyun_web_branch", "ohyun-web"))
        raw_foreign_refs = git_cfg.get("foreign_merge_refs")
        if raw_foreign_refs is None:
            self.foreign_merge_refs = [
                f"origin/{self.ohyun_branch}",
                f"origin/{self.ohyun_web_branch}",
                "origin/main",
            ]
        else:
            self.foreign_merge_refs = [str(r).strip() for r in raw_foreign_refs if str(r).strip()]
        self.forbidden_push_branches = {
            str(b).strip() for b in git_cfg.get("forbidden_push_branches", ["main", "master"])
        }
        self.forbidden_push_branches.update({"main", "master", "refs/heads/main", "refs/heads/master"})
        self.laptop_update_command = list(
            config.get("deploy", {}).get("laptop_update_command", ["ssh", "laptop", "~/noldaga_demo.sh update"])
        )

    def _run_git(self, args: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        target_dir = cwd or self.repo_path
        return subprocess.run(
            ["git", "-c", "core.quotepath=off", "-C", str(target_dir), *args],
            capture_output=True,
            text=True,
            check=check,
        )

    def assert_push_allowed(self, remote_branch: str) -> None:
        """main 브랜치 push를 코드 차원에서 절대 금지한다."""
        cleaned = remote_branch.strip().removeprefix("refs/heads/")
        if cleaned in self.forbidden_push_branches or remote_branch.strip() in self.forbidden_push_branches:
            raise GitSafetyError(f"금지된 브랜치({remote_branch})에는 절대 push할 수 없습니다")

    def fetch_origin(self) -> None:
        self._run_git(["fetch", "origin", "--prune"])

    def get_branch_head(self, branch: str) -> str | None:
        res = self._run_git(["rev-parse", "--verify", branch], check=False)
        if res.returncode != 0:
            return None
        return res.stdout.strip()

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """ancestor 커밋이 descendant 브랜치/커밋의 조상인지 확인한다."""
        res = self._run_git(["merge-base", "--is-ancestor", ancestor, descendant], check=False)
        return res.returncode == 0

    def find_foreign_merge_ref(self, parents: list[str]) -> str | None:
        """병합 커밋(부모 2개 이상)의 두 번째 부모가 foreign_merge_refs 중 하나의 조상이면 첫 번째 ref를 반환한다."""
        if len(parents) < 2:
            return None
        second_parent = parents[1]
        for ref in self.foreign_merge_refs:
            if self.is_ancestor(second_parent, ref):
                return ref
        return None

    def is_ohyun_branch_merge(self, parents: list[str], subject: str = "") -> bool:
        """병합 커밋(부모 2개 이상)이 origin/ohyun 또는 origin/ohyun-web을 합친 것인지 판별한다."""
        if len(parents) < 2:
            return False
        ohyun_refs = [f"origin/{self.ohyun_branch}", f"origin/{self.ohyun_web_branch}"]
        for parent in parents[1:]:
            for ref in ohyun_refs:
                if self.is_ancestor(parent, ref):
                    return True
        subject_pattern = re.compile(
            rf"(?:origin/)?(?:{re.escape(self.ohyun_web_branch)}|{re.escape(self.ohyun_branch)})\b",
            re.IGNORECASE,
        )
        return bool(subject_pattern.search(subject))

    def _get_commit_files_and_foreign_ref(
        self,
        sha: str,
        parents: list[str],
    ) -> tuple[list[str], str | None]:
        """커밋 1건의 변경 파일 목록과 남의 작업 병합 ref(해당 시)를 구한다.

        - 남의 작업 병합(p2가 foreign_merge_refs 조상): `diff-tree --cc --name-only --no-commit-id -r`
        - 자기 작업 브랜치 병합(부모 2개 이상, 위 해당 안 함): `diff-tree --no-commit-id --name-only -m --first-parent -r`
        - 일반 커밋: `diff-tree --no-commit-id --name-only -r --root`
        """
        foreign_merge_ref: str | None = None
        if len(parents) >= 2:
            foreign_merge_ref = self.find_foreign_merge_ref(parents)
            if foreign_merge_ref is not None:
                diff_args = ["diff-tree", "--cc", "--name-only", "--no-commit-id", "-r", sha]
            else:
                diff_args = ["diff-tree", "--no-commit-id", "--name-only", "-m", "--first-parent", "-r", sha]
        else:
            diff_args = ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha]

        files_res = self._run_git(diff_args, check=False)
        changed_files = sorted(
            {normalize_repo_path(f) for f in files_res.stdout.splitlines() if f.strip()}
        )
        return changed_files, foreign_merge_ref

    def get_commits_between(self, branch: str, since_sha: str) -> list[dict[str, Any]]:
        """since_sha 이후 branch의 새 커밋 목록(오래된 순)과 변경 파일 목록을 반환한다.

        - --first-parent로 해당 팀원 브랜치의 이력만 따라간다.
        - 남의 작업(foreign_merge_refs)을 받아온 병합은 `--cc`로 직접 만든 차이만 집계한다.
        - 자기 작업 브랜치를 합친 병합은 첫 번째 부모 대비(`-m --first-parent`) 전체 파일로 집계한다.
        """
        fmt = "%H%x1f%aI%x1f%P%x1f%s"
        res = self._run_git(
            ["log", "--reverse", "--first-parent", f"--format={fmt}", f"{since_sha}..{branch}"],
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return []

        commits: list[dict[str, Any]] = []
        ohyun_refs = {f"origin/{self.ohyun_branch}", f"origin/{self.ohyun_web_branch}"}
        for line in res.stdout.strip().splitlines():
            parts = line.split("\x1f", 3)
            if len(parts) != 4:
                continue
            sha, timestamp, parents_str, subject = parts
            parents = [p.strip() for p in parents_str.split() if p.strip()]
            changed_files, foreign_merge_ref = self._get_commit_files_and_foreign_ref(sha, parents)
            merged_from_ohyun = bool(foreign_merge_ref and foreign_merge_ref in ohyun_refs)
            commits.append(
                {
                    "sha": sha,
                    "timestamp": timestamp,
                    "subject": subject,
                    "parents": parents,
                    "merged_from_ohyun": merged_from_ohyun,
                    "foreign_merge_ref": foreign_merge_ref,
                    "changed_files": changed_files,
                }
            )
        return commits

    def collect_daily_summary_commit_details(
        self,
        commit_shas: list[str],
        *,
        owned_paths: list[str] | tuple[str, ...] | None = None,
        owned_keywords: list[str] | tuple[str, ...] | None = None,
        max_diff_per_commit: int = 4000,
        max_total_diff: int = 24000,
    ) -> str:
        """하루 정리 지시문에 붙일 커밋별 stat과 주요 파일 diff를 수집한다.

        - 커밋별 `git show --stat --format=%h %an %s <sha>` 결과 포함
        - `backend/api/`·마이그레이션·`⭐오현 담당` 파일만 diff 수집
          (남의 작업 병합은 `--cc`, 자기 작업 브랜치 병합은 `-m --first-parent`)
        - diff는 커밋당 최대 max_diff_per_commit자, 전체 최대 max_total_diff자,
          넘으면 `…(생략, N자)`로 자름
        - 커밋을 찾을 수 없으면 `(내용 확인 불가)`로 두고 계속
        """
        from .team_log import is_daily_summary_diff_target

        blocks: list[str] = []
        total_diff_used = 0

        for raw_sha in commit_shas:
            sha = str(raw_sha).strip()
            if not sha:
                continue

            stat_res = self._run_git(["show", "--stat", "--format=%h %an %s", sha], check=False)
            if stat_res.returncode != 0:
                blocks.append(f"### {sha}\n(내용 확인 불가)")
                continue

            parents_res = self._run_git(["show", "-s", "--format=%P", sha], check=False)
            parents = [p.strip() for p in (parents_res.stdout or "").split() if p.strip()]
            changed_files, foreign_merge_ref = self._get_commit_files_and_foreign_ref(sha, parents)

            target_files = [
                f
                for f in changed_files
                if is_daily_summary_diff_target(
                    f,
                    owned_paths=owned_paths,
                    owned_keywords=owned_keywords,
                )
            ]

            shown_diff = ""
            if target_files:
                if foreign_merge_ref is not None:
                    diff_args = ["show", "--cc", "--format=", sha, "--", *target_files]
                elif len(parents) >= 2:
                    diff_args = ["show", "-m", "--first-parent", "--format=", sha, "--", *target_files]
                else:
                    diff_args = ["show", "--format=", sha, "--", *target_files]
                diff_res = self._run_git(diff_args, check=False)
                raw_diff = (diff_res.stdout or "").strip("\n") if diff_res.returncode == 0 else ""
                if raw_diff:
                    remaining = max(0, max_total_diff - total_diff_used)
                    effective_limit = min(max_diff_per_commit, remaining)
                    shown_diff, used_chars = truncate_diff_text(raw_diff, effective_limit)
                    total_diff_used += used_chars

            stat_text = (stat_res.stdout or "").strip()
            lines = [f"### {sha}"]
            if stat_text:
                lines.append("```text")
                lines.append(stat_text)
                lines.append("```")
            if shown_diff:
                lines.append("```diff")
                lines.append(shown_diff)
                lines.append("```")
            blocks.append("\n".join(lines))

        return "\n\n".join(blocks)

    def get_commit_backend_diff(self, sha: str, backend_prefix: str = "backend/", max_chars: int = 20000) -> str:
        res = self._run_git(["show", "--format=", sha, "--", backend_prefix], check=False)
        text = res.stdout or ""
        if len(text) > max_chars:
            return text[:max_chars] + "\n... (diff가 길어 일부 생략됨)"
        return text

    def get_diff_files_between(
        self,
        base_ref: str,
        target_ref: str,
        paths: list[str] | None = None,
    ) -> list[str]:
        """두 브랜치(base_ref, target_ref)의 현재 내용 차이가 있는 파일 목록을 반환한다."""
        args = ["diff", "--name-only", base_ref, target_ref]
        if paths:
            args.append("--")
            args.extend(paths)
        res = self._run_git(args, check=False)
        if res.returncode != 0:
            return []
        return sorted({normalize_repo_path(line) for line in res.stdout.splitlines() if line.strip()})

    def get_diff_text_between(
        self,
        base_ref: str,
        target_ref: str,
        paths: list[str] | None = None,
        max_chars: int = 20000,
    ) -> str:
        """두 브랜치의 현재 내용 차이(unified diff)를 반환한다."""
        args = ["diff", base_ref, target_ref]
        if paths:
            args.append("--")
            args.extend(paths)
        res = self._run_git(args, check=False)
        text = res.stdout or ""
        if len(text) > max_chars:
            return text[:max_chars] + "\n... (diff가 길어 일부 생략됨)"
        return text

    def get_file_content_at_ref(self, ref: str, path: str) -> str | None:
        """지정 브랜치·커밋에서 특정 파일의 전체 텍스트를 읽는다."""
        norm = normalize_repo_path(path)
        res = self._run_git(["show", f"{ref}:{norm}"], check=False)
        if res.returncode != 0:
            return None
        return res.stdout

    def prepare_worktree(self, auto_branch: str) -> Path:
        """전용 worktree(Final3team-auto)를 준비하고 origin/ohyun에서 새 auto 브랜치를 만든다."""
        base_ref = f"origin/{self.ohyun_branch}"
        if not self.worktree_path.exists():
            self._run_git(["worktree", "add", "-B", auto_branch, str(self.worktree_path), base_ref])
            return self.worktree_path

        # 기존 worktree를 깨끗하게 정리한 뒤 origin/ohyun 기준으로 새 브랜치를 만든다.
        self._run_git(["rebase", "--abort"], cwd=self.worktree_path, check=False)
        self._run_git(["merge", "--abort"], cwd=self.worktree_path, check=False)
        self._run_git(["reset", "--hard"], cwd=self.worktree_path, check=False)
        self._run_git(["clean", "-fd"], cwd=self.worktree_path, check=False)
        self._run_git(["checkout", "-B", auto_branch, base_ref], cwd=self.worktree_path)
        return self.worktree_path

    def prune_empty_auto_branches(self) -> list[str]:
        """origin/ohyun에 없는 커밋이 하나도 없는 로컬 auto/* 브랜치를 지운다.

        검토만 하고 고친 것이 없거나(커밋 0) 이미 ohyun에 반영된 자동 브랜치가 쌓이지 않게 한다.
        ohyun에 없는 커밋이 남은 브랜치(🟡 대기 중인 수정, "진행 N" 대상)는 그대로 둔다.
        전용 worktree가 지울 브랜치에 있으면 먼저 detached로 바꾼다(다음 실행 때 checkout -B로 새로 만든다).
        """
        base_ref = f"origin/{self.ohyun_branch}"
        listed = self._run_git(["for-each-ref", "--format=%(refname:short)", "refs/heads/auto/"], check=False)
        branches = [line.strip() for line in (listed.stdout or "").splitlines() if line.strip()]
        if not branches:
            return []
        worktree_branch = ""
        if self.worktree_path.exists():
            head = self._run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=self.worktree_path, check=False)
            worktree_branch = (head.stdout or "").strip()
        deleted: list[str] = []
        for branch in branches:
            count = self._run_git(["rev-list", "--count", branch, "--not", base_ref], check=False)
            if count.returncode != 0 or (count.stdout or "").strip() != "0":
                continue
            if branch == worktree_branch:
                detach = self._run_git(["checkout", "--detach"], cwd=self.worktree_path, check=False)
                if detach.returncode != 0:
                    continue
                worktree_branch = ""
            removed = self._run_git(["branch", "-D", branch], check=False)
            if removed.returncode == 0:
                deleted.append(branch)
        return deleted

    def rebase_auto_branch_onto_ohyun(self, auto_branch: str) -> tuple[bool, Path | None, str]:
        """준비된 auto 브랜치를 전용 worktree에서 최신 origin/ohyun 위로 다시 올린다(rebase)."""
        verify = self._run_git(["rev-parse", "--verify", f"refs/heads/{auto_branch}"], check=False)
        if verify.returncode != 0:
            return False, None, f"자동 브랜치({auto_branch})를 찾을 수 없습니다"

        base_ref = f"origin/{self.ohyun_branch}"
        if not self.worktree_path.exists():
            self._run_git(["worktree", "add", str(self.worktree_path), auto_branch])
        else:
            self._run_git(["rebase", "--abort"], cwd=self.worktree_path, check=False)
            self._run_git(["merge", "--abort"], cwd=self.worktree_path, check=False)
            self._run_git(["reset", "--hard"], cwd=self.worktree_path, check=False)
            self._run_git(["clean", "-fd"], cwd=self.worktree_path, check=False)
            co = self._run_git(["checkout", auto_branch], cwd=self.worktree_path, check=False)
            if co.returncode != 0:
                return False, None, f"자동 브랜치({auto_branch}) 체크아웃 실패: {co.stderr.strip()}"

        rb = self._run_git(["rebase", base_ref], cwd=self.worktree_path, check=False)
        if rb.returncode != 0:
            self._run_git(["rebase", "--abort"], cwd=self.worktree_path, check=False)
            detail = (rb.stderr or rb.stdout).strip().splitlines()[:2]
            suffix = f" ({' / '.join(detail)})" if detail else ""
            return False, None, f"최신 {base_ref} 위로 다시 올리는 중 충돌이 발생했습니다{suffix}"

        head_sha = self.get_head_commit(self.worktree_path)
        return True, self.worktree_path, head_sha

    def run_backend_tests(
        self,
        worktree_path: Path,
        test_command: str,
        timeout_seconds: int = 600,
    ) -> tuple[bool, dict[str, int], str]:
        """전용 worktree에서 오프라인 백엔드 시험 명령을 실행하고 결과를 파싱한다."""
        try:
            proc = subprocess.run(
                ["bash", "-lc", test_command],
                cwd=str(worktree_path),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, {"passed": 0, "failed": 0, "skipped": 0, "errors": 0}, "백엔드 시험 실행 시간 초과"
        except OSError as exc:
            return False, {"passed": 0, "failed": 0, "skipped": 0, "errors": 0}, f"백엔드 시험 실행 오류: {exc}"

        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        counts = parse_pytest_summary(combined)
        ok = proc.returncode == 0 and counts["failed"] == 0 and counts["errors"] == 0 and counts["passed"] > 0
        tail = "\n".join(combined.splitlines()[-8:])
        return ok, counts, tail

    def get_changed_files_from_ohyun(self, worktree_path: Path, auto_branch: str) -> list[str]:
        base_ref = f"origin/{self.ohyun_branch}"
        res = self._run_git(["diff", "--name-only", f"{base_ref}...{auto_branch}"], cwd=worktree_path, check=False)
        return [normalize_repo_path(line) for line in res.stdout.splitlines() if line.strip()]

    def list_worktrees(self) -> dict[str, Path]:
        """저장소에 연결된 worktree 목록을 {브랜치명: worktree 경로} 형태로 반환한다."""
        res = self._run_git(["worktree", "list", "--porcelain"], check=False)
        if res.returncode != 0:
            return {}
        return parse_worktree_list(res.stdout)

    def list_local_branches(self) -> list[str]:
        """저장소의 로컬 브랜치 이름 목록을 반환한다."""
        res = self._run_git(["branch", "--format=%(refname:short)"], check=False)
        if res.returncode != 0:
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    def get_diff_files_from_ohyun(self, branch: str) -> list[str]:
        """origin/ohyun 대비 지정 로컬 브랜치에서 변경된 파일 목록을 반환한다."""
        base_ref = f"origin/{self.ohyun_branch}"
        res = self._run_git(["diff", "--name-only", f"{base_ref}...{branch}"], check=False)
        if res.returncode != 0:
            return []
        return [normalize_repo_path(line) for line in res.stdout.splitlines() if line.strip()]

    def get_uncommitted_files(self, worktree_path: Path) -> list[str]:
        """지정 worktree에서 커밋되지 않은 변경·신규 파일 목록을 반환한다."""
        res = self._run_git(
            ["-c", "core.quotepath=false", "status", "--porcelain", "-uall"],
            cwd=worktree_path,
            check=False,
        )
        if res.returncode != 0:
            return []
        return parse_status_porcelain(res.stdout)

    def collect_busy_files(
        self,
        include_patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
    ) -> set[str]:
        """오현이 작업 중인 브랜치·worktree에서 수정 중인 파일 집합을 모은다.

        - 포함·제외 패턴(기본: ohyun-* 포함, ohyun-web·ohyun-web-fix 제외)에 맞는
          로컬 브랜치 각각에 대해 origin/ohyun과의 차이 파일을 수집한다.
        - 해당 브랜치가 체크아웃된 worktree가 있으면 커밋 안 된 변경 파일도 합친다.
        """
        branch_to_wt = self.list_worktrees()
        local_branches = self.list_local_branches()
        candidate_branches = sorted(set(local_branches) | set(branch_to_wt.keys()))

        busy: set[str] = set()
        for branch in candidate_branches:
            if not is_busy_work_branch(
                branch,
                include_patterns=include_patterns,
                exclude_patterns=exclude_patterns,
            ):
                continue
            busy.update(self.get_diff_files_from_ohyun(branch))
            if branch in branch_to_wt:
                busy.update(self.get_uncommitted_files(branch_to_wt[branch]))
        return busy

    def get_head_commit(self, worktree_path: Path) -> str:
        res = self._run_git(["rev-parse", "HEAD"], cwd=worktree_path)
        return res.stdout.strip()

    def check_can_merge_ohyun(self, worktree_path: Path, auto_branch: str) -> bool:
        """origin/ohyun에 fast-forward 가능하거나 충돌 없이 병합 가능한지 검사한다."""
        base_ref = f"origin/{self.ohyun_branch}"
        # 1) fast-forward 가능 여부 (origin/ohyun이 auto_branch의 조상인가)
        ff_check = self._run_git(
            ["merge-base", "--is-ancestor", base_ref, auto_branch],
            cwd=worktree_path,
            check=False,
        )
        if ff_check.returncode == 0:
            return True

        # 2) 작업 트리 변경 없이 충돌 여부 확인 (git merge-tree --write-tree)
        mt = self._run_git(
            ["merge-tree", "--write-tree", base_ref, auto_branch],
            cwd=worktree_path,
            check=False,
        )
        return mt.returncode == 0

    def push_branch(self, worktree_path: Path, local_branch: str, remote_branch: str) -> None:
        """허용된 브랜치에만 push한다. main/master는 절대 차단한다."""
        self.assert_push_allowed(remote_branch)
        self._run_git(["push", "origin", f"{local_branch}:{remote_branch}"], cwd=worktree_path)

    def merge_and_push_ohyun_web(
        self,
        worktree_path: Path,
        auto_branch: str,
        tag: str,
    ) -> tuple[bool, str]:
        """별도 임시 브랜치로 origin/ohyun-web에 auto_branch를 병합 후 push한다.

        충돌이 나면 안전하게 중단·정리하고 (False, 사유)를 반환한다.
        """
        self.assert_push_allowed(self.ohyun_web_branch)
        temp_branch = f"temp/merge-ohyun-web-{tag}"
        base_web = f"origin/{self.ohyun_web_branch}"
        try:
            self._run_git(["checkout", "-B", temp_branch, base_web], cwd=worktree_path)
            merge_res = self._run_git(
                ["merge", "--no-edit", auto_branch],
                cwd=worktree_path,
                check=False,
            )
            if merge_res.returncode != 0:
                self._run_git(["merge", "--abort"], cwd=worktree_path, check=False)
                return False, "origin/ohyun-web 병합 중 충돌이 발생해 자동 반영을 멈췄습니다"

            self.push_branch(worktree_path, temp_branch, self.ohyun_web_branch)
            merged_sha = self.get_head_commit(worktree_path)
            return True, merged_sha
        finally:
            self._run_git(["checkout", auto_branch], cwd=worktree_path, check=False)
            self._run_git(["branch", "-D", temp_branch], cwd=worktree_path, check=False)

    def update_demo_laptop(self) -> tuple[bool, str]:
        """시연 노트북을 최신화한다. 갱신 명령이 비어 있으면(자동 갱신 끔) 아무것도 하지 않는다."""
        if not self.laptop_update_command:
            return True, "노트북 자동 갱신 꺼짐(nol_laptop_deploy.sh로 직접 배포)"
        res = subprocess.run(
            self.laptop_update_command,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        output = (res.stdout + "\n" + res.stderr).strip()
        return res.returncode == 0, output[:300]
