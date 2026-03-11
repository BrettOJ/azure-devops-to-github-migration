"""
python migrate-azdo-repo-to-gh.py\
  --source-url "https://dev.azure.com/konjur/GenAI/_git/tf-az-landing-zone-l3-k8s" \
  --github-repo "https://github.com/BrettOJ/tf-az-landing-zone-l3-k8s-migrate" \
  --visibility private \
  --description "Migrated from Azure DevOps
"""
import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def run(cmd, cwd=None, check=True, capture_output=False):
    """
    Run a shell command.

    Parameters:
    - cmd: list of command parts, e.g. ["git", "status"]
    - cwd: optional working directory to run the command in
    - check: if True, raise an exception when the command fails
    - capture_output: if True, capture stdout/stderr so it can be inspected

    Returns:
    - subprocess.CompletedProcess
    """
    print(f"\n> {' '.join(cmd)}")
    return subprocess.run(
        cmd,
        cwd=cwd,
        check=check,
        text=True,
        capture_output=capture_output,
    )


def command_exists(cmd_name: str) -> bool:
    """
    Check whether a command exists in the system PATH.

    Example:
    - command_exists("git") returns True if git is installed
    """
    return shutil.which(cmd_name) is not None


def ensure_tools():
    """
    Verify that required external tools are installed.

    This script depends on:
    - git : to clone and push repositories
    - gh  : GitHub CLI, used to create the destination GitHub repo

    Raises:
    - RuntimeError if one or more tools are missing
    """
    missing = [tool for tool in ["git", "gh"] if not command_exists(tool)]
    if missing:
        raise RuntimeError(
            f"Missing required tools: {', '.join(missing)}. "
            f"Install them and make sure they are on PATH."
        )


def ensure_gh_auth():
    """
    Verify that GitHub CLI is already authenticated.

    The script uses `gh repo create`, so the user must first run:
        gh auth login

    Raises:
    - RuntimeError if GitHub CLI is not logged in
    """
    result = run(["gh", "auth", "status"], check=False, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(
            "GitHub CLI is not authenticated. Run: gh auth login"
        )


def github_repo_exists(owner_repo: str) -> bool:
    """
    Check whether the target GitHub repository already exists.

    Parameters:
    - owner_repo: repository in OWNER/REPO format, e.g. "myorg/myrepo"

    Returns:
    - True if the repo exists
    - False if it does not exist
    """
    result = run(
        ["gh", "repo", "view", owner_repo],
        check=False,
        capture_output=True,
    )
    return result.returncode == 0


def create_github_repo(owner_repo: str, visibility: str, description: str | None):
    """
    Create the destination repository in GitHub.

    Parameters:
    - owner_repo: repository in OWNER/REPO format
    - visibility: "private" or "public"
    - description: optional GitHub repo description

    This creates an empty repo, ready to receive the mirrored push.
    """
    cmd = ["gh", "repo", "create", owner_repo, f"--{visibility}"]
    if description:
        cmd.extend(["--description", description])
    cmd.append("--confirm")
    run(cmd)


def mirror_clone(source_url: str, working_dir: Path) -> Path:
    """
    Perform a mirror clone of the source Azure DevOps repository.

    A mirror clone is a bare clone that includes:
    - all branches
    - all tags
    - all refs

    Parameters:
    - source_url: Azure DevOps Git clone URL
    - working_dir: local folder where the temporary clone will be created

    Returns:
    - Path to the newly created bare mirror repository
    """
    repo_name = Path(source_url.rstrip("/")).name
    if repo_name.endswith(".git"):
        repo_name = repo_name[:-4]

    bare_path = working_dir / f"{repo_name}.git"
    run(["git", "clone", "--mirror", source_url, str(bare_path)])
    return bare_path


def push_mirror(local_bare_repo: Path, owner_repo: str):
    """
    Push the mirrored local repository into GitHub.

    Steps:
    1. Change the 'origin' remote to point at the new GitHub repo
    2. Push all refs using --mirror

    Parameters:
    - local_bare_repo: path to the local bare mirrored repo
    - owner_repo: destination GitHub repo in OWNER/REPO format
    """
    target_url = f"https://github.com/{owner_repo}.git"
    run(["git", "remote", "set-url", "origin", target_url], cwd=local_bare_repo)
    run(["git", "push", "--mirror", "origin"], cwd=local_bare_repo)


def main():
    """
    Main entry point for the script.

    What this function does:
    1. Read command-line arguments
    2. Check required tools and GitHub authentication
    3. Create the GitHub repo if needed
    4. Create a temporary working folder
    5. Mirror-clone the Azure DevOps repo
    6. Push the mirrored repo to GitHub
    7. Clean up the temporary folder
    """
    parser = argparse.ArgumentParser(
        description="Mirror an Azure DevOps Git repo into GitHub."
    )
    parser.add_argument(
        "--source-url",
        required=True,
        help="Azure DevOps clone URL, e.g. https://dev.azure.com/org/project/_git/repo",
    )
    parser.add_argument(
        "--github-repo",
        required=True,
        help="Destination GitHub repo in OWNER/REPO form",
    )
    parser.add_argument(
        "--visibility",
        choices=["private", "public"],
        default="private",
        help="GitHub repo visibility (default: private)",
    )
    parser.add_argument(
        "--description",
        default=None,
        help="Optional GitHub repository description",
    )
    parser.add_argument(
        "--skip-create",
        action="store_true",
        help="Skip creating the GitHub repo if it already exists",
    )
    parser.add_argument(
        "--workdir",
        default=None,
        help="Optional working directory. Defaults to a temp directory.",
    )

    args = parser.parse_args()

    try:
        # Make sure git and gh are installed
        ensure_tools()

        # Make sure GitHub CLI is logged in
        ensure_gh_auth()

        # Check whether the destination GitHub repo already exists
        if github_repo_exists(args.github_repo):
            if not args.skip_create:
                raise RuntimeError(
                    f"GitHub repo {args.github_repo} already exists. "
                    f"Use --skip-create if you want to push into it."
                )
            else:
                print(f"GitHub repo {args.github_repo} already exists. Skipping creation.")
        else:
            print(f"Creating GitHub repo {args.github_repo} ...")
            create_github_repo(args.github_repo, args.visibility, args.description)

        # Decide where the temporary local mirror clone will live
        if args.workdir:
            working_dir = Path(args.workdir).resolve()
            working_dir.mkdir(parents=True, exist_ok=True)
            cleanup = False
        else:
            working_dir = Path(tempfile.mkdtemp(prefix="ado-gh-migrate-"))
            cleanup = True

        print(f"Using working directory: {working_dir}")

        # Clone the Azure DevOps repo as a bare mirror
        bare_repo = mirror_clone(args.source_url, working_dir)

        # Push the bare mirror into GitHub
        push_mirror(bare_repo, args.github_repo)

        print("\nMigration complete.")
        print(f"GitHub repo: https://github.com/{args.github_repo}")

    except subprocess.CalledProcessError as e:
        # This catches command failures from git/gh and prints the captured output
        print("\nCommand failed.")
        if e.stdout:
            print("STDOUT:")
            print(e.stdout)
        if e.stderr:
            print("STDERR:")
            print(e.stderr)
        sys.exit(e.returncode or 1)

    except Exception as e:
        # This catches all other Python/runtime errors
        print(f"\nERROR: {e}")
        sys.exit(1)

    finally:
        # Remove the temporary working directory if the script created one
        if "cleanup" in locals() and cleanup and "working_dir" in locals() and working_dir.exists():
            shutil.rmtree(working_dir, ignore_errors=True)


if __name__ == "__main__":
    main()