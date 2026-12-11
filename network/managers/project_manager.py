from __future__ import annotations

from requests.exceptions import HTTPError

from ..config import save_config


class ProjectManager:
    def __init__(self, client, config: dict):
        self.client = client
        self.config = config

    def get_or_create(self) -> dict:
        name = self.config["project_name"]
        projects = self.client.get_json("/projects")
        if not isinstance(projects, list):
            raise RuntimeError("GNS3 returned an invalid project list.")
        matches = [project for project in projects if project.get("name") == name]
        if len(matches) > 1:
            ids = ", ".join(project.get("project_id", "?") for project in matches)
            raise RuntimeError(f"Multiple projects named {name!r} already exist: {ids}")

        project = matches[0] if matches else None
        configured_id = self.config.get("project_id")
        if project is None and configured_id:
            try:
                configured_project = self.client.get_json(f"/projects/{configured_id}")
            except HTTPError as error:
                # A stale saved ID should not block safe name-based discovery/creation.
                if not isinstance(error, HTTPError) or error.response is None or error.response.status_code != 404:
                    raise
            else:
                if configured_project and configured_project.get("name") == name:
                    project = configured_project

        if project is None:
            project = self.client.post_json("/projects", json={"name": name})
            if not isinstance(project, dict) or not project.get("project_id"):
                raise RuntimeError(f"GNS3 did not return an ID when creating project {name!r}.")
            print(f"Created GNS3 project {name} ({project['project_id']}).")
        else:
            print(f"Reusing GNS3 project {name} ({project.get('project_id')}).")

        project_id = project.get("project_id")
        if not project_id:
            raise RuntimeError(f"Project {name!r} has no project ID.")
        self.config["project_id"] = project_id
        save_config(self.config)
        return project

    def open(self, project_id: str) -> dict:
        project = self.client.get_json(f"/projects/{project_id}")
        status = str(project.get("status", "")).lower()
        if status not in {"opened", "open"}:
            self.client.post(f"/projects/{project_id}/open")
            project = self.client.get_json(f"/projects/{project_id}")
            status = str(project.get("status", "")).lower()
        if status and status not in {"opened", "open"}:
            raise RuntimeError(f"Could not open project {project.get('name')!r}; status is {status!r}.")
        return project
