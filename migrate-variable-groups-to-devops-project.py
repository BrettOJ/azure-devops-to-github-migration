"""
python migrate_ado_variable_groups.py \
  --organization konjur \
  --source-project GenAI \
  --target-project GenAI-Migrate \
  --mode copy \
  --overwrite-target \
  --secret-values-file secret-values.json \
  --pat "YOUR_PAT"
  
use share mode when the source and target projects are in the same Azure DevOps organization,
use copy mode only when you truly need separate variable groups in the target project,
in copy mode, recreate non-secret values automatically,
in copy mode, rehydrate secret values from a separate JSON file if needed,
skip or manually rebuild Key Vault-linked groups. Azure DevOps requires the target project to have the appropriate service connection and Key Vault configuration for those groups.
"""

import argparse
import base64
import json
import os
import sys
from typing import Any, Dict, List, Optional

import requests


API_VERSION = "7.1"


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


def ado_request(method: str, url: str, headers: Dict[str, str], **kwargs) -> requests.Response:
    """
    Send an HTTP request to Azure DevOps and raise a readable error if it fails.
    """
    resp = requests.request(method, url, headers=headers, timeout=90, **kwargs)
    if not resp.ok:
        raise RuntimeError(f"{method} {url} failed: HTTP {resp.status_code}\n{resp.text[:4000]}")
    return resp


def ado_get_json(url: str, headers: Dict[str, str]) -> Any:
    """
    GET JSON from Azure DevOps.
    """
    return ado_request("GET", url, headers).json()


def get_project(organization: str, project_name_or_id: str, pat: str) -> Dict[str, Any]:
    """
    Resolve a project by name or ID.

    Azure DevOps supports:
    GET https://dev.azure.com/{organization}/_apis/projects/{projectId}?api-version=7.1
    """
    headers = build_ado_headers(pat)
    url = f"https://dev.azure.com/{organization}/_apis/projects/{project_name_or_id}?api-version={API_VERSION}"
    return ado_get_json(url, headers)


def list_variable_groups(organization: str, project: str, pat: str) -> List[Dict[str, Any]]:
    """
    List all variable groups in a project.

    Azure DevOps supports:
    GET https://dev.azure.com/{organization}/{project}/_apis/distributedtask/variablegroups?api-version=7.1
    """
    headers = build_ado_headers(pat)
    url = f"https://dev.azure.com/{organization}/{project}/_apis/distributedtask/variablegroups?api-version={API_VERSION}"
    data = ado_get_json(url, headers)
    return data.get("value", [])


def get_variable_group(organization: str, project: str, group_id: int, pat: str) -> Dict[str, Any]:
    """
    Get a single variable group by ID.
    """
    headers = build_ado_headers(pat)
    url = f"https://dev.azure.com/{organization}/{project}/_apis/distributedtask/variablegroups/{group_id}?api-version={API_VERSION}"
    return ado_get_json(url, headers)


def share_variable_group(
    organization: str,
    group_id: int,
    existing_refs: List[Dict[str, Any]],
    target_project: Dict[str, Any],
    pat: str,
) -> None:
    """
    Share an existing variable group with the target project.

    Azure DevOps supports:
    PATCH https://dev.azure.com/{organization}/_apis/distributedtask/variablegroups?variableGroupId={variableGroupId}&api-version=7.1
    Body: VariableGroupProjectReference[]
    """
    headers = build_ado_headers(pat)
    url = (
        f"https://dev.azure.com/{organization}/_apis/distributedtask/variablegroups"
        f"?variableGroupId={group_id}&api-version={API_VERSION}"
    )

    target_ref = {
        "name": None,
        "description": None,
        "projectReference": {
            "id": target_project["id"],
            "name": target_project["name"],
        },
    }

    # Preserve existing refs and add target if missing
    refs = existing_refs[:] if existing_refs else []

    target_exists = False
    for r in refs:
        proj = r.get("projectReference", {}) or {}
        if proj.get("id") == target_project["id"]:
            target_exists = True
            break

    if not target_exists:
        refs.append(target_ref)

    ado_request("PATCH", url, headers, json=refs)


def create_variable_group(
    organization: str,
    payload: Dict[str, Any],
    pat: str,
) -> Dict[str, Any]:
    """
    Create a variable group.

    Azure DevOps supports:
    POST https://dev.azure.com/{organization}/_apis/distributedtask/variablegroups?api-version=7.1
    """
    headers = build_ado_headers(pat)
    url = f"https://dev.azure.com/{organization}/_apis/distributedtask/variablegroups?api-version={API_VERSION}"
    return ado_request("POST", url, headers, json=payload).json()


def update_variable_group(
    organization: str,
    group_id: int,
    payload: Dict[str, Any],
    pat: str,
) -> Dict[str, Any]:
    """
    Update a variable group.

    Azure DevOps supports:
    PUT https://dev.azure.com/{organization}/_apis/distributedtask/variablegroups/{groupId}?api-version=7.1
    """
    headers = build_ado_headers(pat)
    url = f"https://dev.azure.com/{organization}/_apis/distributedtask/variablegroups/{group_id}?api-version={API_VERSION}"
    return ado_request("PUT", url, headers, json=payload).json()


def load_secret_values(secret_values_file: Optional[str]) -> Dict[str, Dict[str, str]]:
    """
    Load secret values from JSON.

    Expected format:
    {
      "Group Name": {
        "SECRET_ONE": "value1",
        "SECRET_TWO": "value2"
      }
    }
    """
    if not secret_values_file:
        return {}

    with open(secret_values_file, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        raise ValueError("Secret values file must contain a JSON object")

    return data


def get_secret_override(
    secret_map: Dict[str, Dict[str, str]],
    group_name: str,
    variable_name: str,
) -> Optional[str]:
    """
    Look up a secret value override for a specific group/variable.
    """
    group_entry = secret_map.get(group_name, {})
    if not isinstance(group_entry, dict):
        return None
    return group_entry.get(variable_name)


def build_copy_payload(
    source_group: Dict[str, Any],
    target_project: Dict[str, Any],
    secret_map: Dict[str, Dict[str, str]],
) -> Optional[Dict[str, Any]]:
    """
    Build a payload to create/update a copied variable group in the target project.

    Returns None if the group should be skipped.
    """
    group_name = source_group.get("name")
    group_type = source_group.get("type", "Vsts")
    provider_data = source_group.get("providerData")
    variables = source_group.get("variables", {}) or {}

    # Key Vault-linked groups are not good candidates for blind recreation.
    # They depend on service connection / vault linkage in the target project.
    if group_type != "Vsts" or provider_data:
        return None

    target_variables = {}

    for var_name, var_def in variables.items():
        is_secret = bool((var_def or {}).get("isSecret", False))
        is_read_only = bool((var_def or {}).get("isReadOnly", False))
        value = (var_def or {}).get("value")

        out_def: Dict[str, Any] = {
            "isSecret": is_secret,
            "isReadOnly": is_read_only,
        }

        if is_secret:
            override = get_secret_override(secret_map, group_name, var_name)
            if override is not None:
                out_def["value"] = override
            else:
                # Secret values usually aren't available for export.
                # Leave them without a value so the user sees the gap.
                # You can also choose to skip the variable entirely if preferred.
                out_def["value"] = None
        else:
            out_def["value"] = value

        target_variables[var_name] = out_def

    payload = {
        "name": source_group.get("name"),
        "description": source_group.get("description"),
        "type": "Vsts",
        "variableGroupProjectReferences": [
            {
                "name": source_group.get("name"),
                "description": source_group.get("description"),
                "projectReference": {
                    "id": target_project["id"],
                    "name": target_project["name"],
                },
            }
        ],
        "variables": target_variables,
    }

    return payload


def migrate_variable_groups(
    organization: str,
    source_project_name: str,
    target_project_name: str,
    pat: str,
    mode: str,
    overwrite_target: bool,
    secret_values_file: Optional[str],
) -> None:
    """
    Migrate or share variable groups from one project to another.
    """
    source_project = get_project(organization, source_project_name, pat)
    target_project = get_project(organization, target_project_name, pat)

    print(f"Source project: {source_project['name']} ({source_project['id']})")
    print(f"Target project: {target_project['name']} ({target_project['id']})")
    print(f"Mode: {mode}")

    source_groups = list_variable_groups(organization, source_project_name, pat)
    target_groups = list_variable_groups(organization, target_project_name, pat)
    target_groups_by_name = {g["name"]: g for g in target_groups}

    secret_map = load_secret_values(secret_values_file)

    print(f"Found {len(source_groups)} variable groups in source project.")

    for group in source_groups:
        group_id = group["id"]
        group_name = group["name"]
        group_type = group.get("type", "Vsts")
        provider_data = group.get("providerData")

        print(f"\n=== Processing variable group: {group_name} (id={group_id}) ===")

        if mode == "share":
            existing_refs = group.get("variableGroupProjectReferences") or []
            already_shared = False
            for r in existing_refs:
                proj = (r or {}).get("projectReference", {}) or {}
                if proj.get("id") == target_project["id"]:
                    already_shared = True
                    break

            if already_shared:
                print(f"Already shared with target project: {group_name}")
                continue

            share_variable_group(
                organization=organization,
                group_id=group_id,
                existing_refs=existing_refs,
                target_project=target_project,
                pat=pat,
            )
            print(f"Shared variable group with target project: {group_name}")
            continue

        # copy mode
        payload = build_copy_payload(group, target_project, secret_map)

        if payload is None:
            if group_type != "Vsts" or provider_data:
                print(
                    f"SKIP {group_name}: appears to be provider-backed or Key Vault-linked "
                    f"and should be recreated manually in the target project."
                )
            else:
                print(f"SKIP {group_name}: unsupported group format.")
            continue

        target_existing = target_groups_by_name.get(group_name)

        if target_existing:
            if not overwrite_target:
                print(f"Target group already exists, skipping: {group_name}")
                continue

            updated = update_variable_group(
                organization=organization,
                group_id=target_existing["id"],
                payload=payload,
                pat=pat,
            )
            print(f"Updated target variable group: {updated['name']} (id={updated['id']})")
        else:
            created = create_variable_group(
                organization=organization,
                payload=payload,
                pat=pat,
            )
            print(f"Created target variable group: {created['name']} (id={created['id']})")

        # Warn if any secret values were not supplied
        for var_name, var_def in payload["variables"].items():
            if var_def.get("isSecret") and var_def.get("value") is None:
                print(
                    f"WARNING: secret value not supplied for [{group_name}]/{var_name}. "
                    "The variable definition was copied, but you should verify or re-enter the secret."
                )

    print("\nDone.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Share or copy Azure DevOps variable groups from one project to another."
    )
    parser.add_argument("--organization", required=True, help="Azure DevOps organization")
    parser.add_argument("--source-project", required=True, help="Source project name")
    parser.add_argument("--target-project", required=True, help="Target project name")
    parser.add_argument("--pat", required=False, help="Azure DevOps PAT, or use ADO_PAT env var")
    parser.add_argument(
        "--mode",
        choices=["share", "copy"],
        default="share",
        help="share = share same variable groups into target project; copy = create separate groups in target",
    )
    parser.add_argument(
        "--overwrite-target",
        action="store_true",
        help="In copy mode, update matching target group names instead of skipping them",
    )
    parser.add_argument(
        "--secret-values-file",
        required=False,
        help="Optional JSON file of secret values used only in copy mode",
    )

    args = parser.parse_args()

    pat = args.pat or os.getenv("ADO_PAT")
    if not pat:
        raise RuntimeError("Azure DevOps PAT not supplied. Use --pat or set ADO_PAT.")

    try:
        migrate_variable_groups(
            organization=args.organization,
            source_project_name=args.source_project,
            target_project_name=args.target_project,
            pat=pat,
            mode=args.mode,
            overwrite_target=args.overwrite_target,
            secret_values_file=args.secret_values_file,
        )
    except Exception as e:
        print(f"\nERROR: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()