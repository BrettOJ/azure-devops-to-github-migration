"""
python migrate_ado_project_repos.py \
  --organization YourOrg \
  --source-project SourceProject \
  --target-project TargetProject \
  --pat "YOUR_AZDO_PAT" \
  --skip-existing

"""
import argparse
import base64
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Any

import requests


def build_ado_headers(pat: str) -> Dict[str, str]:
    """
    Build Azure DevOps REST API headers using a PAT.

    Azure DevOps PAT auth for REST calls uses Basic auth with:
    - blank username
    - PAT as password
    """
    token = base64.b64encode(f":{pat}".encode("utf-8")).decode("utf-8")
    return {
        "Authorization": f"Basic {token}",
        "Content-Type": "application/json",
    }


def build_git_basic_auth_header(pat: str) -> str:
    """
    Build a Basic auth header for Git over HTTPS using an Azure DevOps PAT.

    Azure DevOps PAT auth uses:
    - blank username
    - PAT as password
    """
    token = base64.b64encode(f":{pat}".encode("utf-8")).decode("utf-8")
    return f"AUTHORIZATION: Basic {token}"


def ado_get(url: str, headers: Dict[str, str]) -> Any:
    """
    Perform a GET request against Azure DevOps and return parsed JSON.
    """
    resp = requests.get(url, headers=headers, timeout=60)
    if not resp.ok:
        raise RuntimeError(f"GET failed: {url}\nHTTP {resp.status_code}\n{resp.text[:2000]}")
    return resp.json()


def ado_post(url: str, headers: Dict[str, str], payload: Dict[str, Any]) -> Any:
    """
    Perform a POST request against Azure DevOps and return parsed JSON.
    """
    resp = requests.post(url, headers=headers, json=payload, timeout=60)
    if not resp.ok:
        raise RuntimeError(f"POST failed: {url}\nHTTP {resp.status_code}\n{resp.text[:2000]}")
    return resp.json()


def run(cmd: List[str], cwd: Path = None, check: bool = True) -> None:
    """
    Run a shell command and stream output to the console.
    """
    print(f"\n> {' '.join(cmd)}")
    subprocess.run(cmd, cwd=cwd, check=check, text=True)


def ensure_tools() -> None:
    """
    Verify required local tools exist.
    """
    if shutil.which("git") is None:
        raise RuntimeError("git was not found in PATH")


def get_project(organization: str, project_name_or_id: str, pat: str) -> Dict[str, Any]:
    """
    Get an Azure DevOps project by name or ID.
    """
    headers = build_ado_headers(pat)
    url = f"https://dev.azure.com/{organization}/_apis/projects/{project_name_or_id}?api-version=7.1"
    return ado_get(url, headers)


def list_repositories(organization: str, project: str, pat: str) -> List[Dict[str, Any]]:
    """
    List all Git repositories in the given Azure DevOps project.
    """
    headers = build_ado_headers(pat)
    url = f"https://dev.azure.com/{organization}/{project}/_apis/git/repositories?api-version=7.1"
    data = ado_get(url, headers)
    return data.get("value", [])


def list_target_repositories_by_name(organization: str, project: str, pat: str) -> Dict[str, Dict[str, Any]]:
    """
    List repos in the target project and index them by name.
    """
    repos = list_repositories(organization, project, pat)
    return {repo["name"]: repo for repo in repos}


def create_repository(organization: str, target_project: str, repo_name: str, pat: str) -> Dict[str, Any]:
    """
    Create a Git repository in the target Azure DevOps project.
    """
    headers = build_ado_headers(pat)

    project = get_project(organization, target_project, pat)
    project_id = project["id"]
    project_name = project["name"]

    print(f"Resolved target project: {project_name} ({project_id})")

    url = f"https://dev.azure.com/{organization}/_apis/git/repositories?api-version=7.1"

    payload = {
        "name": repo_name,
        "project": {
            "id": project_id
        }
    }

    return ado_post(url, headers, payload)


def mirror_repo(source_remote_url: str, target_remote_url: str, pat: str, workdir: Path) -> None:
    """
    Mirror one repository from source project to target project.

    Authentication is passed via HTTP extra headers instead of embedding the PAT
    in the URL. This avoids malformed URLs and is safer.
    """
    repo_name = Path(source_remote_url.rstrip("/")).name
    if repo_name.endswith(".git"):
        repo_name = repo_name[:-4]

    bare_repo_path = workdir / f"{repo_name}.git"
    auth_header = build_git_basic_auth_header(pat)

    run([
        "git",
        "-c", f"http.extraheader={auth_header}",
        "clone",
        "--mirror",
        source_remote_url,
        str(bare_repo_path),
    ])

    run(["git", "remote", "set-url", "origin", target_remote_url], cwd=bare_repo_path)

    run([
        "git",
        "-c", f"http.extraheader={auth_header}",
        "push",
        "--mirror",
        "origin",
    ], cwd=bare_repo_path)


def migrate_repositories(
    organization: str,
    source_project: str,
    target_project: str,
    pat: str,
    skip_existing: bool = True,
) -> None:
    """
    Migrate all repositories from one Azure DevOps project to another.
    """
    source_project_info = get_project(organization, source_project, pat)
    target_project_info = get_project(organization, target_project, pat)

    print(f"Source project: {source_project_info['name']} ({source_project_info['id']})")
    print(f"Target project: {target_project_info['name']} ({target_project_info['id']})")

    source_repos = list_repositories(organization, source_project, pat)
    target_repos_by_name = list_target_repositories_by_name(organization, target_project, pat)

    print(f"Found {len(source_repos)} source repositories in project '{source_project}'")

    with tempfile.TemporaryDirectory(prefix="ado-project-migrate-") as tmp:
        workdir = Path(tmp)

        for repo in source_repos:
            repo_name = repo["name"]
            source_remote_url = repo["remoteUrl"]

            print(f"\n=== Processing repository: {repo_name} ===")

            if repo_name in target_repos_by_name:
                if skip_existing:
                    target_repo = target_repos_by_name[repo_name]
                    print(f"Target repo already exists, skipping create: {repo_name}")
                else:
                    raise RuntimeError(
                        f"Target repo already exists and --skip-existing was not enabled: {repo_name}"
                    )
            else:
                print(f"Creating target repo: {repo_name}")
                target_repo = create_repository(organization, target_project, repo_name, pat)
                target_repos_by_name[repo_name] = target_repo

            target_remote_url = target_repo["remoteUrl"]

            print(f"Mirroring Git history for: {repo_name}")
            mirror_repo(source_remote_url, target_remote_url, pat, workdir)

    print("\nAll repositories processed.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Clone all Azure DevOps repos from one project into another project and create the target repos."
    )
    parser.add_argument("--organization", required=True, help="Azure DevOps organization name")
    parser.add_argument("--source-project", required=True, help="Source Azure DevOps project name")
    parser.add_argument("--target-project", required=True, help="Target Azure DevOps project name")
    parser.add_argument("--pat", required=True, help="Azure DevOps PAT")
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="If set, do not fail when the target repo already exists",
    )

    args = parser.parse_args()

    try:
        ensure_tools()
        migrate_repositories(
            organization=args.organization,
            source_project=args.source_project,
            target_project=args.target_project,
            pat=args.pat,
            skip_existing=args.skip_existing,
        )
    except subprocess.CalledProcessError as e:
        print(f"\nCommand failed with exit code {e.returncode}")
        sys.exit(e.returncode)
    except Exception as e:
        print(f"\nERROR: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()