import json
import os
import stat
import subprocess
import tempfile
import time
from urllib.parse import quote

import requests
from subjective_abstract_data_source_package import SubjectiveDataSource
from brainboost_data_source_logger_package.BBLogger import BBLogger


def _app_home():
    # The desktop app that runs this plugin exports its data folder:
    # Subjective Desktop sets SUBJECTIVE_HOME (~/.subjective_desktop) and
    # WorkTwins sets WORKTWINS_HOME (~/.worktwins).
    return (
        os.environ.get("SUBJECTIVE_HOME")
        or os.environ.get("WORKTWINS_HOME")
        or os.path.join(os.path.expanduser("~"), ".worktwins")
    )


def _mycode_config_path():
    return os.path.join(_app_home(), "mycode.json")


def _saved_github_connections():
    path = _mycode_config_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    connections = data.get("github_connections")
    if isinstance(connections, list):
        return [item for item in connections if isinstance(item, dict)]
    if data.get("kind") == "github":
        legacy = dict(data)
        legacy.setdefault("clone_all", True)
        return [legacy]
    return []


def _match_saved_connection(params):
    params = params or {}
    connections = _saved_github_connections()
    wanted_id = str(params.get("id") or params.get("connection_id") or "").strip()
    if wanted_id:
        for connection in connections:
            if str(connection.get("id") or "") == wanted_id:
                return connection
    username = str(params.get("username") or "").strip().lower()
    if username:
        for connection in connections:
            if str(connection.get("username") or "").strip().lower() == username:
                return connection
        return None
    if len(connections) == 1:
        return connections[0]
    return None


def _first_present(params, saved, key):
    if key in params and params.get(key) not in (None, ""):
        return params.get(key)
    if isinstance(saved, dict):
        return saved.get(key) or ""
    return ""


def _clone_plan(params, saved):
    params = params or {}
    saved = saved or {}
    username = str(_first_present(params, saved, "username") or "").strip()
    token = str(_first_present(params, saved, "token") or "").strip()
    ssh_key = str(_first_present(params, saved, "ssh_key") or "").strip()
    target = str(_first_present(params, saved, "target_directory") or "").strip()
    if "clone_all" in params:
        clone_all = bool(params.get("clone_all"))
    elif "clone_all" in saved:
        clone_all = bool(saved.get("clone_all"))
    else:
        clone_all = True
    if isinstance(params.get("repos"), list):
        selected = params.get("repos")
    elif isinstance(saved.get("repos"), list):
        selected = saved.get("repos")
    else:
        selected = []
    names = {str(name).strip() for name in selected if str(name).strip()}
    return username, token, ssh_key, target, clone_all, names


def _next_github_url(response):
    link = (response.links or {}).get("next", {}).get("url", "")
    if isinstance(link, str) and link.startswith("https://api.github.com/"):
        return link
    return None


def _list_repos(username, token):
    headers = {
        "User-Agent": "WorkTwins",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
        url = "https://api.github.com/user/repos?per_page=100&affiliation=owner&sort=full_name"
    else:
        url = f"https://api.github.com/users/{quote(username)}/repos?per_page=100&type=owner&sort=full_name"
    repos = []
    pages = 0
    while url and pages < 10:
        pages += 1
        response = requests.get(url, headers=headers, timeout=30)
        if response.status_code != 200:
            raise RuntimeError(f"GitHub repo list failed with status {response.status_code}")
        batch = response.json()
        if not isinstance(batch, list):
            break
        for repo in batch:
            if not isinstance(repo, dict):
                continue
            if not token:
                owner = ((repo.get("owner") or {}).get("login") or "")
                if owner and owner.lower() != username.lower():
                    continue
            repos.append(repo)
        url = _next_github_url(response)
    return repos


def _prepare_ssh(ssh_key):
    key_dir = os.path.join(_app_home(), "github-keys")
    os.makedirs(key_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(key_dir, 0o700)
    except OSError:
        pass
    handle = tempfile.NamedTemporaryFile(mode="w", prefix="key-", dir=key_dir, delete=False)
    try:
        handle.write(ssh_key if ssh_key.endswith("\n") else ssh_key + "\n")
        handle.flush()
    finally:
        handle.close()
    os.chmod(handle.name, stat.S_IRUSR | stat.S_IWUSR)
    known_hosts = os.path.join(key_dir, "known_hosts")

    def _quote(value):
        return "'" + str(value).replace("'", "'\\''") + "'"

    command = (
        f"ssh -i {_quote(handle.name)} -o IdentitiesOnly=yes -o BatchMode=yes "
        f"-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={_quote(known_hosts)}"
    )
    return handle.name, command


class SubjectiveGitHubDataSource(SubjectiveDataSource):
    def __init__(self, name=None, session=None, dependency_data_sources=[], subscribers=None, params=None):
        super().__init__(name=name, session=session, dependency_data_sources=dependency_data_sources,
                         subscribers=subscribers, params=params)

    def fetch(self):
        saved = _match_saved_connection(self.params)
        username, token, ssh_key, target_directory, clone_all, selected = _clone_plan(self.params, saved)
        BBLogger.log(f"Starting GitHub fetch for user '{username}' into '{target_directory}'.")
        if not username or not target_directory:
            BBLogger.log("GitHub fetch needs a username and a clone directory.", level="error")
            return

        if not os.path.exists(target_directory):
            try:
                os.makedirs(target_directory)
                BBLogger.log(f"Created directory {target_directory}")
            except OSError as e:
                BBLogger.log(f"Failed to create directory '{target_directory}': {e}", level="error")
                raise

        try:
            repos = _list_repos(username, token)
        except Exception as e:
            BBLogger.log(f"Failed to fetch repositories: {e}", level="error")
            return

        chosen = []
        for repo in repos:
            repo_name = str(repo.get("name") or "").strip()
            if not repo_name:
                continue
            if not clone_all and repo_name not in selected:
                continue
            chosen.append(repo)
        if not clone_all and not selected:
            BBLogger.log("No repositories selected for this GitHub connection.")

        super().set_total_items(len(chosen))
        BBLogger.log(f"Set total items to: {super().get_total_to_process()}")

        key_path = None
        ssh_command = None
        try:
            if ssh_key:
                key_path, ssh_command = _prepare_ssh(ssh_key)
            for repo in chosen:
                repo_name = repo.get("name")
                if ssh_command:
                    clone_url = repo.get("ssh_url") or f"git@github.com:{username}/{repo_name}.git"
                else:
                    clone_url = repo.get("clone_url")
                if not clone_url:
                    BBLogger.log(f"Repository {repo_name} has no clone URL. Skipping.")
                    super().increment_processed_items()
                    continue

                step_start = time.time()
                dest_path = os.path.join(target_directory, repo_name)
                if os.path.exists(dest_path) and os.listdir(dest_path):
                    BBLogger.log(f"Repository {repo_name} already exists. Skipping clone.")
                else:
                    env = os.environ.copy()
                    if ssh_command:
                        env["GIT_SSH_COMMAND"] = ssh_command
                    elif token:
                        env["GIT_CONFIG_COUNT"] = "1"
                        env["GIT_CONFIG_KEY_0"] = "http.extraheader"
                        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: bearer {token}"
                    try:
                        BBLogger.log(f"Cloning repository {repo_name}.")
                        subprocess.run(
                            ["git", "clone", clone_url, dest_path],
                            check=True,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            env=env,
                        )
                        BBLogger.log(f"Repository {repo_name} cloned successfully.")
                    except subprocess.CalledProcessError as e:
                        detail = e.stderr.decode(errors="replace") if e.stderr else str(e)
                        if token:
                            detail = detail.replace(token, "[token]")
                        BBLogger.log(f"Error cloning {repo_name}: {detail}", level="error")
                elapsed = time.time() - step_start
                super().set_total_processing_time(super().get_total_processing_time() + elapsed)
                super().increment_processed_items()
                if self.progress_callback:
                    est_time = self.estimated_remaining_time()
                    self.progress_callback(self.get_name(),
                                           super().get_total_to_process(),
                                           super().get_total_processed(),
                                           est_time)
                    BBLogger.log(f"Progress callback: {self.get_name()}, Total: {super().get_total_to_process()}, "
                                 f"Processed: {super().get_total_processed()}, Estimated remaining time: {est_time:.2f} seconds")
        finally:
            if key_path:
                try:
                    os.remove(key_path)
                except OSError:
                    pass
        super().set_fetch_completed(True)
        BBLogger.log("GitHub fetch process completed.")

    def get_icon(self):
        icon_path = os.path.join(os.path.dirname(__file__), 'icon.svg')
        try:
            if os.path.exists(icon_path):
                with open(icon_path, 'r', encoding='utf-8') as f:
                    return f.read()
        except Exception:
            pass
        return """<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 24 24\"><path fill=\"#000\" d=\"M12 .5a12 12 0 0 0-3.793 23.39c.6.112.82-.26.82-.58 0-.286-.01-1.044-.016-2.05-3.338.726-4.042-1.61-4.042-1.61-.546-1.386-1.334-1.756-1.334-1.756-1.09-.744.083-.729.083-.729 1.206.084 1.84 1.238 1.84 1.238 1.072 1.836 2.813 1.306 3.498.999.108-.776.42-1.307.763-1.607-2.665-.303-5.466-1.332-5.466-5.93 0-1.31.468-2.381 1.236-3.22-.124-.303-.536-1.523.117-3.176 0 0 1.008-.322 3.3 1.23a11.5 11.5 0 0 1 6.006 0c2.29-1.552 3.297-1.23 3.297-1.23.655 1.653.243 2.873.12 3.176.77.839 1.235 1.91 1.235 3.22 0 4.61-2.805 5.625-5.478 5.922.431.372.816 1.103.816 2.222 0 1.604-.014 2.896-.014 3.292 0 .322.217.698.827.579A12 12 0 0 0 12 .5Z\"/></svg>"""

    def get_connection_data(self):
        return {
            "connection_type": "GitHub",
            "fields": ["username", "token", "ssh_key", "target_directory", "repos", "clone_all"]
        }
