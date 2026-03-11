"""
python convert-azdo-pipeline-to-github-actions.py --input azure-pipeline.yml --environment dev

python convert_azure_pipeline_to_github_actions.py --input C:\GitRepos\myrepo\azure-pipelines.yml --output C:\GitRepos\myrepo\.github\workflows\ci.yml --environment dev

"""

import argparse
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml


# ----------------------------
# Small YAML helpers
# ----------------------------

def load_yaml_file(path: Path) -> Dict[str, Any]:
    """
    Load a YAML file into a Python dictionary.
    """
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data or {}


def save_text_file(path: Path, content: str) -> None:
    """
    Save plain text content to a file, creating parent folders if needed.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def indent(text: str, spaces: int) -> str:
    """
    Indent each non-empty line by N spaces.
    """
    prefix = " " * spaces
    return "\n".join(prefix + line if line.strip() else line for line in text.splitlines())


# ----------------------------
# Azure DevOps -> GitHub syntax helpers
# ----------------------------

def normalize_workflow_name(name: str) -> str:
    """
    Convert a pipeline name into a safe workflow filename stem.
    """
    name = name.strip().lower()
    name = re.sub(r"[^a-z0-9._-]+", "-", name)
    name = re.sub(r"-+", "-", name)
    return name.strip("-") or "workflow"


def azure_var_to_github_expr(text: str) -> str:
    """
    Replace simple Azure DevOps variable references like:
      $(MyVar)
    with GitHub Actions expression syntax:
      ${{ vars.MYVAR }}

    This is a best-effort transform and assumes non-secret variables.
    Secret handling usually needs manual review.
    """
    if not isinstance(text, str):
        return text

    def repl(match):
        var_name = match.group(1)
        normalized = re.sub(r"[^A-Za-z0-9_]", "_", var_name).upper()
        return "${{ vars." + normalized + " }}"

    return re.sub(r"\$\(([^)]+)\)", repl, text)


def map_vm_image(vm_image: Optional[str]) -> str:
    """
    Map Azure hosted image names to GitHub Actions runner labels.
    """
    if not vm_image:
        return "ubuntu-latest"

    value = vm_image.strip().lower()

    mapping = {
        "ubuntu-latest": "ubuntu-latest",
        "ubuntu-22.04": "ubuntu-22.04",
        "ubuntu-20.04": "ubuntu-20.04",
        "windows-latest": "windows-latest",
        "windows-2022": "windows-2022",
        "windows-2019": "windows-2019",
        "macos-latest": "macos-latest",
        "macos-13": "macos-13",
        "macos-12": "macos-12",
    }

    return mapping.get(value, "ubuntu-latest")


def extract_branch_filters(trigger_block: Any) -> List[str]:
    """
    Extract included branches from Azure trigger/pr syntax.

    Supports a subset like:
      trigger:
        branches:
          include:
            - main

    Or:
      trigger:
        - main
    """
    if trigger_block is None:
        return []

    if isinstance(trigger_block, list):
        return [str(x) for x in trigger_block]

    if isinstance(trigger_block, str):
        return [trigger_block]

    if isinstance(trigger_block, dict):
        branches = trigger_block.get("branches")
        if isinstance(branches, dict):
            include = branches.get("include", [])
            if isinstance(include, list):
                return [str(x) for x in include]
        elif isinstance(branches, list):
            return [str(x) for x in branches]

    return []


def github_on_block(pipeline: Dict[str, Any]) -> str:
    """
    Convert Azure trigger/pr blocks into a GitHub 'on:' block.
    """
    trigger = pipeline.get("trigger")
    pr = pipeline.get("pr")

    push_branches = extract_branch_filters(trigger)
    pr_branches = extract_branch_filters(pr)

    lines = ["on:"]

    if trigger == "none":
        push_branches = []

    if pr == "none":
        pr_branches = []

    if push_branches:
        lines.append("  push:")
        lines.append("    branches:")
        for b in push_branches:
            lines.append(f"      - {b}")

    if pr_branches:
        lines.append("  pull_request:")
        lines.append("    branches:")
        for b in pr_branches:
            lines.append(f"      - {b}")

    if not push_branches and not pr_branches:
        lines.append("  workflow_dispatch:")

    return "\n".join(lines)


def github_env_block(variables: Any) -> List[str]:
    """
    Convert simple Azure DevOps variables into workflow env vars.

    Supports:
      variables:
        name: value

    and:
      variables:
        - name: MY_VAR
          value: abc

    Variable groups are not embedded here because they should already be
    migrated into GitHub environments / vars / secrets.
    """
    env_lines = []

    if not variables:
        return env_lines

    env_map = {}

    if isinstance(variables, dict):
        for k, v in variables.items():
            # skip group-like constructs if they appear in dict form
            if isinstance(v, dict):
                continue
            env_map[normalize_env_name(k)] = azure_var_to_github_expr(str(v))

    elif isinstance(variables, list):
        for item in variables:
            if isinstance(item, dict):
                if "group" in item:
                    # variable groups handled separately
                    continue
                if "name" in item and "value" in item:
                    env_map[normalize_env_name(item["name"])] = azure_var_to_github_expr(str(item["value"]))

    if env_map:
        env_lines.append("env:")
        for k, v in env_map.items():
            env_lines.append(f"  {k}: {quote_yaml_scalar(v)}")

    return env_lines


def normalize_env_name(name: str) -> str:
    """
    Normalize env/variable names to uppercase underscore format.
    """
    name = str(name).strip().upper()
    name = re.sub(r"[^A-Z0-9_]", "_", name)
    name = re.sub(r"_+", "_", name)
    return name


def quote_yaml_scalar(value: str) -> str:
    """
    Quote a scalar safely for inline YAML output.
    """
    value = str(value)
    value = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{value}"'


# ----------------------------
# Step conversion
# ----------------------------

def convert_checkout_step(step: Dict[str, Any]) -> List[str]:
    """
    Convert Azure checkout step to GitHub actions/checkout.
    """
    lines = [
        "- name: Checkout",
        "  uses: actions/checkout@v4",
    ]

    checkout_target = step.get("checkout")
    if checkout_target and checkout_target not in ("self", "none"):
        lines.append("  with:")
        lines.append(f'    repository: "{checkout_target}"')

    return lines


def convert_script_step(step: Dict[str, Any]) -> List[str]:
    """
    Convert Azure script/bash/pwsh step to a GitHub run step.
    """
    display_name = step.get("displayName") or step.get("name") or "Run script"

    script_value = (
        step.get("script")
        or step.get("bash")
        or step.get("pwsh")
    )

    shell = None
    if "bash" in step:
        shell = "bash"
    elif "pwsh" in step:
        shell = "pwsh"

    lines = [f"- name: {display_name}"]

    if shell:
        lines.append(f"  shell: {shell}")

    lines.append("  run: |")
    lines.append(indent(azure_var_to_github_expr(str(script_value)), 4))

    return lines


def convert_use_python_task(step: Dict[str, Any]) -> List[str]:
    """
    Convert Azure task UsePythonVersion@0 to actions/setup-python.
    """
    inputs = step.get("inputs", {}) or {}
    version_spec = inputs.get("versionSpec", "3.x")
    display_name = step.get("displayName") or "Setup Python"

    return [
        f"- name: {display_name}",
        "  uses: actions/setup-python@v5",
        "  with:",
        f'    python-version: "{version_spec}"',
    ]


def convert_publish_build_artifacts_task(step: Dict[str, Any]) -> List[str]:
    """
    Convert Azure PublishBuildArtifacts@1 to actions/upload-artifact.
    """
    inputs = step.get("inputs", {}) or {}
    display_name = step.get("displayName") or "Upload artifact"
    path_to_publish = inputs.get("PathtoPublish", ".")
    artifact_name = inputs.get("ArtifactName", "artifact")

    return [
        f"- name: {display_name}",
        "  uses: actions/upload-artifact@v4",
        "  with:",
        f'    name: "{artifact_name}"',
        f'    path: "{azure_var_to_github_expr(str(path_to_publish))}"',
    ]


def convert_task_step(step: Dict[str, Any]) -> List[str]:
    """
    Convert a subset of Azure DevOps tasks into GitHub equivalents.
    Unsupported tasks are emitted as TODO comments plus a placeholder step.
    """
    task = str(step.get("task", "")).strip()
    task_lower = task.lower()

    if task_lower.startswith("usepythonversion@"):
        return convert_use_python_task(step)

    if task_lower.startswith("publishbuildartifacts@"):
        return convert_publish_build_artifacts_task(step)

    display_name = step.get("displayName") or f"Unsupported Azure task: {task}"

    return [
        f"- name: {display_name}",
        "  run: |",
        f"    echo 'TODO: manually convert Azure DevOps task {task}'",
        "    exit 1",
    ]


def convert_single_step(step: Any) -> List[str]:
    """
    Convert one Azure step to GitHub Actions step lines.
    """
    if isinstance(step, str):
        return [
            "- name: Run script",
            "  run: |",
            indent(azure_var_to_github_expr(step), 4),
        ]

    if not isinstance(step, dict):
        return [
            "- name: Unsupported step",
            "  run: echo 'TODO: unsupported step structure'",
        ]

    if "checkout" in step:
        return convert_checkout_step(step)

    if "script" in step or "bash" in step or "pwsh" in step:
        return convert_script_step(step)

    if "task" in step:
        return convert_task_step(step)

    return [
        "- name: Unsupported Azure step",
        "  run: echo 'TODO: manually convert this step'",
    ]


# ----------------------------
# Job conversion
# ----------------------------

def detect_vm_image(pipeline: Dict[str, Any]) -> str:
    """
    Detect a vmImage from top-level pool or default to ubuntu-latest.
    """
    pool = pipeline.get("pool", {})
    if isinstance(pool, dict):
        return map_vm_image(pool.get("vmImage"))
    return "ubuntu-latest"


def convert_steps_to_job(job_name: str, steps: List[Any], runs_on: str, environment: Optional[str] = None) -> str:
    """
    Convert a simple Azure steps list into one GitHub Actions job.
    """
    lines = [
        "jobs:",
        f"  {job_name}:",
        f"    runs-on: {runs_on}",
    ]

    if environment:
        lines.append(f"    environment: {environment}")

    lines.append("    steps:")

    for step in steps:
        step_lines = convert_single_step(step)
        lines.extend(["      " + line if line else line for line in step_lines])

    return "\n".join(lines)


def convert_pipeline_dict_to_github_workflow(
    pipeline: Dict[str, Any],
    workflow_name: str,
    default_environment: Optional[str] = None
) -> str:
    """
    Convert a simple Azure DevOps YAML pipeline into a first-pass GitHub workflow.

    Supported:
    - trigger
    - pr
    - variables
    - top-level pool.vmImage
    - top-level steps

    Unsupported constructs such as stages, templates, deployment jobs, complex
    matrices, and many tasks will need manual follow-up.
    """
    lines = [f'name: "{workflow_name}"']
    lines.append(github_on_block(pipeline))

    env_lines = github_env_block(pipeline.get("variables"))
    if env_lines:
        lines.extend(env_lines)

    runs_on = detect_vm_image(pipeline)

    if "steps" in pipeline:
        lines.append(
            convert_steps_to_job(
                job_name="build",
                steps=pipeline["steps"],
                runs_on=runs_on,
                environment=default_environment,
            )
        )
    else:
        lines.append("jobs:")
        lines.append("  build:")
        lines.append(f"    runs-on: {runs_on}")
        if default_environment:
            lines.append(f"    environment: {default_environment}")
        lines.append("    steps:")
        lines.append("      - name: TODO")
        lines.append("        run: echo 'This pipeline uses jobs/stages/templates and needs manual conversion'")

    return "\n\n".join(lines) + "\n"


# ----------------------------
# CLI
# ----------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Convert an Azure DevOps YAML pipeline into a starter GitHub Actions workflow."
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to Azure DevOps pipeline YAML file",
    )
    parser.add_argument(
        "--output",
        required=False,
        help="Path to output GitHub Actions workflow YAML. Defaults to .github/workflows/<name>.yml beside input file.",
    )
    parser.add_argument(
        "--workflow-name",
        required=False,
        help="Optional workflow name. Defaults to Azure pipeline name or source filename.",
    )
    parser.add_argument(
        "--environment",
        required=False,
        help="Optional GitHub environment name to attach to the job.",
    )

    args = parser.parse_args()

    input_path = Path(args.input).resolve()
    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    pipeline = load_yaml_file(input_path)

    workflow_name = args.workflow_name
    if not workflow_name:
        workflow_name = pipeline.get("name") or input_path.stem

    workflow_text = convert_pipeline_dict_to_github_workflow(
        pipeline=pipeline,
        workflow_name=str(workflow_name),
        default_environment=args.environment,
    )

    if args.output:
        output_path = Path(args.output).resolve()
    else:
        stem = normalize_workflow_name(str(workflow_name))
        output_path = input_path.parent / ".github" / "workflows" / f"{stem}.yml"

    save_text_file(output_path, workflow_text)

    print(f"Generated workflow: {output_path}")


if __name__ == "__main__":
    main()