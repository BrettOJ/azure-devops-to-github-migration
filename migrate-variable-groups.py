"""
python migrate_variable_groups.py export \
  --organization YourAdoOrg \
  --project YourProject \
  --output ado-variable-groups.json

python migrate_variable_groups.py import \
  --manifest ado-variable-groups.json \
  --github-owner YourGitHubOrg \
  --github-repo YourRepo \
  --secret-values-file secret-values.json

python migrate_variable_groups.py import \
  --manifest ado-variable-groups.json \
  --github-owner YourGitHubOrg \
  --github-repo YourRepo \
  --prompt-missing-secrets
"""
import argparse
import base64
import getpass
import json
import os
import re
import sys
from typing import Dict, Any, Optional

import requests

try:
    # pip install pynacl
    from nacl import encoding, public
except ImportError:
    print("Missing dependency: pynacl")
    print("Install it with: pip install pynacl requests")
    sys.exit(1)


# ----------------------------
# Helpers
# ----------------------------

def ado_auth_header(pat: str) -> Dict[str, str]:
    """
    Build the Azure DevOps Basic auth header using a PAT.

    Azure DevOps PAT authentication for REST calls uses basic auth where the
    username is blank and the PAT is used as the password.
    """
    token = base64.b64encode(f":{pat}".encode("utf-8")).decode("utf-8")
    return {
        "Authorization": f"Basic {token}",
        "Content-Type": "application/json",
    }


def gh_auth_header(token: str) -> Dict[str, str]:
    """
    Build the GitHub REST API auth header.

    Uses a GitHub token for authenticated API requests.
    """
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
    }


def request_json(method: str, url: str, headers: Dict[str, str], **kwargs) -> requests.Response:
    """
    Send an HTTP request and raise a readable error on failure.

    Returns the raw response object so callers can inspect status codes where needed.
    """
    resp = requests.request(method, url, headers=headers, timeout=60, **kwargs)
    if not resp.ok:
        body = resp.text[:2000]
        raise RuntimeError(f"{method} {url} failed: {resp.status_code}\n{body}")
    return resp


def sanitize_environment_name(name: str) -> str:
    """
    Convert an Azure DevOps variable group name into a GitHub environment name.

    Keeps it readable while removing awkward characters.
    """
    name = name.strip()
    name = re.sub(r"[^\w\-. ]+", "-", name)
    name = re.sub(r"\s+", "-", name)
    return name[:255]


def normalize_variable_name(name: str) -> str:
    """
    Keep variable/secret names predictable.

    GitHub variable names are usually uppercase underscore style in practice,
    so we normalize to that format.
    """
    name = name.strip().upper()
    name = re.sub(r"[^A-Z0-9_]", "_", name)
    name = re.sub(r"_+", "_", name)
    return name


def encrypt_github_secret(public_key_b64: str, secret_value: str) -> str:
    """
    Encrypt a secret value using the GitHub environment/repo/org public key.

    GitHub Actions secrets must be encrypted client-side before calling the
    create/update secret API.
    """
    public_key_obj = public.PublicKey(public_key_b64.encode("utf-8"), encoding.Base64Encoder())
    sealed_box = public.SealedBox(public_key_obj)
    encrypted = sealed_box.encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


# ----------------------------
# Azure DevOps export
# ----------------------------

def export_variable_groups(organization: str, project: str, ado_pat: str) -> Dict[str, Any]:
    """
    Export all variable groups from an Azure DevOps project.

    The output manifest is designed for later import into GitHub.
    """
    base_url = f"https://dev.azure.com/{organization}/{project}/_apis/distributedtask/variablegroups?api-version=7.1-preview.2"
    headers = ado_auth_header(ado_pat)

    resp = request_json("GET", base_url, headers=headers)
    data = resp.json()

    manifest = {
        "organization": organization,
        "project": project,
        "variable_groups": [],
    }

    for group in data.get("value", []):
        group_name = group.get("name", "")
        group_description = group.get("description", "")
        variables = []

        raw_vars = group.get("variables", {}) or {}
        for var_name, var_def in raw_vars.items():
            is_secret = bool(var_def.get("isSecret", False))
            value = var_def.get("value", None)

            # Secret values may not be retrievable from Azure DevOps.
            variables.append({
                "name": var_name,
                "normalized_name": normalize_variable_name(var_name),
                "is_secret": is_secret,
                "value": value if not is_secret else None,
                "has_exported_value": (value is not None and not is_secret),
            })

        manifest["variable_groups"].append({
            "id": group.get("id"),
            "name": group_name,
            "environment_name": sanitize_environment_name(group_name),
            "description": group_description,
            "type": group.get("type"),
            "variables": variables,
        })

    return manifest


# ----------------------------
# GitHub environment operations
# ----------------------------

def ensure_github_environment(owner: str, repo: str, env_name: str, gh_token: str) -> None:
    """
    Create the GitHub environment if it does not already exist.

    GitHub supports environments via the deployment environments REST API.
    """
    headers = gh_auth_header(gh_token)
    url = f"https://api.github.com/repos/{owner}/{repo}/environments/{env_name}"

    # PUT is idempotent here for create/update
    request_json("PUT", url, headers=headers, json={})


def upsert_environment_variable(owner: str, repo: str, env_name: str, name: str, value: str, gh_token: str) -> None:
    """
    Create or update a GitHub environment variable.

    First try to create it. If it already exists, update it.
    """
    headers = gh_auth_header(gh_token)
    create_url = f"https://api.github.com/repos/{owner}/{repo}/environments/{env_name}/variables"
    update_url = f"https://api.github.com/repos/{owner}/{repo}/environments/{env_name}/variables/{name}"

    payload = {"name": name, "value": value}

    resp = requests.post(create_url, headers=headers, json=payload, timeout=60)
    if resp.status_code in (201, 204):
        return

    if resp.status_code in (409, 422):
        request_json("PATCH", update_url, headers=headers, json={"value": value})
        return

    body = resp.text[:2000]
    raise RuntimeError(f"Failed to create environment variable {name}: {resp.status_code}\n{body}")


def get_environment_public_key(owner: str, repo: str, env_name: str, gh_token: str) -> Dict[str, str]:
    """
    Get the GitHub public key for encrypting environment secrets.
    """
    headers = gh_auth_header(gh_token)
    url = f"https://api.github.com/repos/{owner}/{repo}/environments/{env_name}/secrets/public-key"
    resp = request_json("GET", url, headers=headers)
    return resp.json()


def upsert_environment_secret(
    owner: str,
    repo: str,
    env_name: str,
    secret_name: str,
    secret_value: str,
    gh_token: str
) -> None:
    """
    Create or update a GitHub environment secret.

    GitHub requires retrieving the environment public key first, then sending
    the encrypted value with the key_id.
    """
    headers = gh_auth_header(gh_token)
    key_info = get_environment_public_key(owner, repo, env_name, gh_token)
    encrypted_value = encrypt_github_secret(key_info["key"], secret_value)

    url = f"https://api.github.com/repos/{owner}/{repo}/environments/{env_name}/secrets/{secret_name}"
    payload = {
        "encrypted_value": encrypted_value,
        "key_id": key_info["key_id"],
    }

    request_json("PUT", url, headers=headers, json=payload)


# ----------------------------
# Secret value sourcing
# ----------------------------

def load_secret_values(secret_values_file: Optional[str]) -> Dict[str, Dict[str, str]]:
    """
    Load secret values from a JSON file.

    Expected format:
    {
      "Group Name A": {
        "SECRET_ONE": "value1",
        "SECRET_TWO": "value2"
      },
      "Group Name B": {
        "ANOTHER_SECRET": "value3"
      }
    }
    """
    if not secret_values_file:
        return {}

    with open(secret_values_file, "r", encoding="utf-8") as f:
        data = json.load(f)

    # Normalize secret names to match the imported form
    normalized = {}
    for group_name, secrets in data.items():
        normalized[group_name] = {}
        for secret_name, secret_value in secrets.items():
            normalized[group_name][normalize_variable_name(secret_name)] = secret_value

    return normalized


def resolve_secret_value(
    group_name: str,
    secret_name: str,
    secret_map: Dict[str, Dict[str, str]],
    prompt_missing: bool
) -> Optional[str]:
    """
    Resolve a secret value from:
    1. secret-values JSON file
    2. optional interactive prompt

    Returns None if no value is available.
    """
    if group_name in secret_map and secret_name in secret_map[group_name]:
        return secret_map[group_name][secret_name]

    if prompt_missing:
        return getpass.getpass(f"Enter value for secret [{group_name}]/{secret_name}: ")

    return None


# ----------------------------
# Import into GitHub
# ----------------------------

def import_manifest_to_github(
    manifest: Dict[str, Any],
    owner: str,
    repo: str,
    gh_token: str,
    secret_values_file: Optional[str] = None,
    prompt_missing_secrets: bool = False,
) -> None:
    """
    Import the Azure DevOps manifest into GitHub.

    Mapping rule:
    - Variable group -> GitHub environment
    - Non-secret variable -> GitHub environment variable
    - Secret variable -> GitHub environment secret
    """
    secret_map = load_secret_values(secret_values_file)

    for group in manifest.get("variable_groups", []):
        group_name = group["name"]
        env_name = group["environment_name"]

        print(f"\nProcessing variable group: {group_name} -> GitHub environment: {env_name}")
        ensure_github_environment(owner, repo, env_name, gh_token)

        for var in group.get("variables", []):
            name = var["normalized_name"]
            is_secret = var["is_secret"]

            if is_secret:
                secret_value = resolve_secret_value(
                    group_name=group_name,
                    secret_name=name,
                    secret_map=secret_map,
                    prompt_missing=prompt_missing_secrets
                )

                if not secret_value:
                    print(f"  SKIP secret {name}: no value supplied")
                    continue

                upsert_environment_secret(owner, repo, env_name, name, secret_value, gh_token)
                print(f"  Imported secret: {name}")
            else:
                value = var.get("value")
                if value is None:
                    print(f"  SKIP variable {name}: no exported value")
                    continue

                upsert_environment_variable(owner, repo, env_name, name, str(value), gh_token)
                print(f"  Imported variable: {name}")


# ----------------------------
# CLI
# ----------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Export Azure DevOps variable groups and import them into GitHub environments."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    export_parser = subparsers.add_parser("export", help="Export variable groups from Azure DevOps")
    export_parser.add_argument("--organization", required=True, help="Azure DevOps organization name")
    export_parser.add_argument("--project", required=True, help="Azure DevOps project name")
    export_parser.add_argument("--ado-pat", required=False, help="Azure DevOps PAT; can also use ADO_PAT env var")
    export_parser.add_argument("--output", required=True, help="Output manifest JSON file")

    import_parser = subparsers.add_parser("import", help="Import manifest into GitHub")
    import_parser.add_argument("--manifest", required=True, help="Manifest JSON file from export step")
    import_parser.add_argument("--github-owner", required=True, help="GitHub org/user name")
    import_parser.add_argument("--github-repo", required=True, help="GitHub repository name")
    import_parser.add_argument("--github-token", required=False, help="GitHub token; can also use GITHUB_TOKEN env var")
    import_parser.add_argument(
        "--secret-values-file",
        required=False,
        help="JSON file containing secret values to import"
    )
    import_parser.add_argument(
        "--prompt-missing-secrets",
        action="store_true",
        help="Prompt interactively for any secret values not found in the secret-values file"
    )

    args = parser.parse_args()

    if args.command == "export":
        ado_pat = args.ado_pat or os.getenv("ADO_PAT")
        if not ado_pat:
            raise RuntimeError("Azure DevOps PAT not supplied. Use --ado-pat or set ADO_PAT.")

        manifest = export_variable_groups(args.organization, args.project, ado_pat)

        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)

        print(f"Export complete: {args.output}")

    elif args.command == "import":
        gh_token = args.github_token or os.getenv("GITHUB_TOKEN")
        if not gh_token:
            raise RuntimeError("GitHub token not supplied. Use --github-token or set GITHUB_TOKEN.")

        with open(args.manifest, "r", encoding="utf-8") as f:
            manifest = json.load(f)

        import_manifest_to_github(
            manifest=manifest,
            owner=args.github_owner,
            repo=args.github_repo,
            gh_token=gh_token,
            secret_values_file=args.secret_values_file,
            prompt_missing_secrets=args.prompt_missing_secrets,
        )

        print("Import complete.")


if __name__ == "__main__":
    main()