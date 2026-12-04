import base64
import binascii
import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

from data_core.storage import DataStore, PublicationConflict, StorageError, validate_path


MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_GITHUB_FILE_BYTES = 100 * 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
GRAPHQL_URL = "https://api.github.com/graphql"
UPDATE_REFS = """
mutation UpdateDataRef($input: UpdateRefsInput!) {
  updateRefs(input: $input) { clientMutationId }
}
"""


@dataclass(frozen=True)
class GitHubResponse:
    status: int
    headers: dict[str, str]
    body: Any


class GitHubTransport(Protocol):
    def __call__(
        self, method: str, url: str, body: dict[str, Any] | None,
    ) -> GitHubResponse: ...


class GitHubHTTPError(StorageError):
    def __init__(self, status: int, retry_after: str | None = None, reset_at: str | None = None):
        self.status = status
        self.retry_after = retry_after
        self.reset_at = reset_at
        super().__init__(f"GitHub data request failed (HTTP {status}).")


class RequestsGitHubTransport:
    """GitHub API transport; obtains credentials per request and never stores them."""

    def __init__(
        self,
        token: Callable[[], str | None] | None = None,
        *,
        timeout: float = 30,
        max_blob_bytes: int = MAX_FILE_BYTES,
    ):
        if (
            (token is not None and not callable(token))
            or type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or not 0 < timeout <= 120
            or type(max_blob_bytes) is not int
            or not 0 < max_blob_bytes <= MAX_GITHUB_FILE_BYTES
        ):
            raise ValueError("A valid token provider, timeout and blob limit are required.")
        self._token = token
        self.timeout = timeout
        encoded_bytes = 4 * ((max_blob_bytes + 2) // 3)
        self._blob_response_limit = max(
            MAX_RESPONSE_BYTES, encoded_bytes + encoded_bytes // 16 + 1024 * 1024,
        )

    def __call__(self, method: str, url: str, body: dict[str, Any] | None) -> GitHubResponse:
        import requests

        if (
            not isinstance(url, str)
            or not (
                (url.startswith("https://api.github.com/repos/") and method in ("GET", "POST", "PATCH"))
                or (url == GRAPHQL_URL and method == "POST")
            )
        ):
            raise ValueError("Unsupported GitHub transport request.")
        token = self._token() if self._token is not None else None
        if token is not None and (
            not isinstance(token, str) or not token or any(char.isspace() for char in token)
        ):
            raise StorageError("GitHub credential provider returned an invalid token.")
        if method != "GET" and token is None:
            raise StorageError("A GitHub credential is required to publish.")
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "data-core",
        }
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        response_limit = (
            self._blob_response_limit
            if method == "GET" and re.search(r"/git/blobs/[a-f0-9]{40}\Z", url)
            else MAX_RESPONSE_BYTES
        )

        try:
            with requests.Session() as session:
                session.trust_env = False
                with session.request(
                    method,
                    url,
                    json=body,
                    timeout=self.timeout,
                    allow_redirects=False,
                    stream=True,
                    headers=headers,
                ) as response:
                    content = bytearray()
                    for chunk in response.iter_content(65536):
                        if len(content) + len(chunk) > response_limit:
                            raise StorageError("GitHub response exceeds the transport limit.")
                        content.extend(chunk)
                    headers = {key.lower(): value for key, value in response.headers.items()}
                    if response.status_code >= 300:
                        return GitHubResponse(response.status_code, headers, None)
                    try:
                        payload = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object)
                    except (UnicodeError, ValueError, json.JSONDecodeError):
                        raise StorageError("GitHub returned invalid JSON.") from None
                    return GitHubResponse(response.status_code, headers, payload)
        except requests.RequestException:
            raise StorageError("GitHub transport failed; publication outcome may be uncertain.") from None


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


def _commit_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{40}", value):
        raise ValueError("Expected a full SHA-1 object ID.")
    return value


def _blob_sha(data: bytes) -> str:
    digest = hashlib.sha1(f"blob {len(data)}\0".encode("ascii"))
    digest.update(data)
    return digest.hexdigest()


def _validate_branch(branch: object) -> None:
    if (
        not isinstance(branch, str)
        or not branch
        or branch == "@"
        or branch.startswith(("-", "/"))
        or branch.endswith(("/", "."))
        or ".." in branch
        or "@{" in branch
        or any(ord(char) <= 32 or ord(char) == 127 or char in "~^:?*[\\" for char in branch)
        or any(not part or part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))
    ):
        raise ValueError("Invalid GitHub branch identifier.")


class GitHubGitStore(DataStore):
    """Versioned storage on an existing GitHub repository branch."""

    def __init__(
        self,
        owner: str,
        repository: str,
        transport: GitHubTransport,
        *,
        branch: str = "main",
        allow_public: bool = False,
        allow_archived: bool = False,
        max_file_bytes: int = MAX_FILE_BYTES,
    ):
        for value in (owner, repository):
            if not isinstance(value, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", value,
            ):
                raise ValueError("Invalid GitHub repository identifier.")
        _validate_branch(branch)
        if (
            not callable(transport)
            or type(allow_public) is not bool
            or type(allow_archived) is not bool
            or type(max_file_bytes) is not int
            or not 0 < max_file_bytes <= MAX_GITHUB_FILE_BYTES
        ):
            raise ValueError("A valid transport, visibility and file limit are required.")
        self.owner = owner
        self.repository = repository
        self.branch = branch
        self.allow_public = allow_public
        self.allow_archived = allow_archived
        self.max_file_bytes = max_file_bytes
        self._transport = transport
        self._base = f"https://api.github.com/repos/{owner}/{repository}"
        self._encoded_branch = quote(branch, safe="")
        self._trees: dict[str, list[dict[str, Any]]] = {}
        self._roots: dict[str, str] = {}
        self._repository_id: str | None = None
        self._repository_checked = False

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self._transport(method, self._base + path, body)
        if not isinstance(response, GitHubResponse):
            raise StorageError("GitHub transport returned an invalid response.")
        if response.status not in (200, 201):
            headers = {key.lower(): value for key, value in response.headers.items()}
            raise GitHubHTTPError(
                response.status, headers.get("retry-after"), headers.get("x-ratelimit-reset"),
            )
        if not isinstance(response.body, dict):
            raise StorageError("GitHub returned an invalid object.")
        return response.body

    @staticmethod
    def _sha(response: dict[str, Any]) -> str:
        try:
            return _commit_id(response.get("sha"))
        except ValueError:
            raise StorageError("GitHub returned an invalid object identity.") from None

    def _check_repository(self, *, write: bool = False) -> None:
        self._repository_checked = False
        repository = self._request("GET", "")
        if (
            (repository.get("private") is not True and not (
                self.allow_public and repository.get("private") is False
            ))
            or (repository.get("archived") is not False and not (
                self.allow_archived and not write and repository.get("archived") is True
            ))
            or str(repository.get("full_name", "")).lower()
            != f"{self.owner}/{self.repository}".lower()
        ):
            raise StorageError("An existing, permitted data repository is required.")
        node_id = repository.get("node_id")
        self._repository_id = node_id if isinstance(node_id, str) and node_id else None
        self._repository_checked = True

    def _ensure_repository(self) -> None:
        if not self._repository_checked:
            self._check_repository()

    def head(self) -> str:
        self._check_repository()
        response = self._request("GET", f"/git/ref/heads/{self._encoded_branch}")
        if (
            response.get("ref") != f"refs/heads/{self.branch}"
            or not isinstance(response.get("object"), dict)
            or response["object"].get("type") != "commit"
        ):
            raise StorageError("GitHub returned an unexpected branch reference.")
        return self._sha(response["object"])

    def _root(self, revision: str) -> str:
        _commit_id(revision)
        if revision not in self._roots:
            response = self._request("GET", f"/git/commits/{revision}")
            if self._sha(response) != revision or not isinstance(response.get("tree"), dict):
                raise StorageError("GitHub returned an unexpected commit.")
            self._roots[revision] = self._sha(response["tree"])
        return self._roots[revision]

    def _tree(self, sha: str) -> list[dict[str, Any]]:
        if sha not in self._trees:
            response = self._request("GET", f"/git/trees/{sha}")
            if self._sha(response) != sha or response.get("truncated") is not False:
                raise StorageError("Incomplete GitHub tree; refusing partial data.")
            entries = response.get("tree")
            if not isinstance(entries, list):
                raise StorageError("GitHub returned an invalid tree.")
            seen = set()
            for entry in entries:
                if not isinstance(entry, dict):
                    raise StorageError("GitHub returned an invalid tree entry.")
                path = entry.get("path")
                if not isinstance(path, str):
                    raise StorageError("GitHub returned an invalid tree path.")
                try:
                    validate_path(path)
                except ValueError:
                    raise StorageError("GitHub returned an invalid tree path.") from None
                if "/" in path or path in seen:
                    raise StorageError("Invalid or duplicated immediate GitHub tree path.")
                seen.add(path)
                self._sha(entry)
                if (entry.get("type"), entry.get("mode")) not in (
                    ("tree", "040000"), ("blob", "100644"),
                ):
                    raise StorageError("Data repositories may contain only files and directories.")
            self._trees[sha] = entries
        return self._trees[sha]

    def _entry(self, revision: str, path: str) -> dict[str, Any] | None:
        validate_path(path)
        sha = self._root(revision)
        parts = path.split("/")
        for index, part in enumerate(parts):
            entry = next((entry for entry in self._tree(sha) if entry["path"] == part), None)
            if entry is None:
                return None
            if index == len(parts) - 1:
                return entry
            if entry["type"] != "tree":
                return None
            sha = entry["sha"]
        return None

    def list_paths(self, revision: str, prefix: str | None = None) -> list[str]:
        self._ensure_repository()
        sha = self._root(revision)
        root_path = ""
        if prefix is not None:
            entry = self._entry(revision, prefix)
            if entry is None:
                return []
            if entry["type"] == "blob":
                return [prefix]
            sha, root_path = entry["sha"], prefix + "/"
        result = []
        pending = [(sha, root_path, 0)]
        traversed = 0
        while pending:
            traversed += 1
            current, path, depth = pending.pop()
            if depth > 32 or traversed > 100_000:
                raise StorageError("GitHub data tree exceeds traversal limits.")
            for entry in self._tree(current):
                full_path = path + entry["path"]
                validate_path(full_path)
                if entry["type"] == "tree":
                    pending.append((entry["sha"], full_path + "/", depth + 1))
                else:
                    result.append(full_path)
                    if len(result) > 100_000:
                        raise StorageError("GitHub data tree exceeds file count limit.")
        return sorted(result)

    def read(self, revision: str, path: str) -> bytes:
        self._ensure_repository()
        entry = self._entry(revision, path)
        if entry is None or entry["type"] != "blob":
            raise StorageError("Requested data file does not exist at the pinned revision.")
        response = self._request("GET", f"/git/blobs/{entry['sha']}")
        if (
            self._sha(response) != entry["sha"]
            or response.get("encoding") != "base64"
            or not isinstance(response.get("content"), str)
            or type(response.get("size")) is not int
            or not 0 <= response["size"] <= self.max_file_bytes
        ):
            raise StorageError("Invalid GitHub data blob.")
        try:
            encoded = response["content"].translate(str.maketrans("", "", " \t\n\r\v\f"))
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise StorageError("Invalid GitHub blob encoding.") from None
        if len(data) != response["size"] or _blob_sha(data) != entry["sha"]:
            raise StorageError("GitHub blob checksum or size mismatch.")
        return data

    def publish(
        self,
        expected_revision: str | None,
        changes: Mapping[str, bytes | None],
        message: str,
    ) -> str:
        if expected_revision is None:
            raise ValueError("Initialize the private data branch before publishing.")
        _commit_id(expected_revision)
        if not isinstance(changes, Mapping):
            raise ValueError("Changes must be a mapping of paths to bytes or deletions.")
        if not isinstance(message, str) or not message.strip():
            raise ValueError("A commit message is required.")
        for path, data in changes.items():
            validate_path(path)
            if data is not None and (
                not isinstance(data, bytes) or len(data) > self.max_file_bytes
            ):
                raise ValueError("Published files must be bytes within the configured file limit.")
        changed_paths = set(changes)
        for path in changed_paths:
            parts = path.split("/")
            for index in range(1, len(parts)):
                parent = "/".join(parts[:index])
                if parent in changed_paths:
                    raise ValueError("A publication cannot contain both a file and its child path.")
        if self.allow_archived:
            self._check_repository(write=True)
        if self.head() != expected_revision:
            raise PublicationConflict("GitHub data branch changed before publication.")

        for path in changes:
            parts = path.split("/")
            for index in range(1, len(parts)):
                parent = "/".join(parts[:index])
                ancestor = self._entry(expected_revision, parent)
                if ancestor is not None and ancestor["type"] != "tree":
                    raise ValueError("Cannot create a child below an existing data file.")
            existing = self._entry(expected_revision, path)
            if existing is not None and existing["type"] != "blob":
                raise ValueError("Cannot replace a data directory with a file.")

        entries = []
        for path in sorted(changes):
            data = changes[path]
            old = self._entry(expected_revision, path)
            if data is None:
                if old is None:
                    continue
                sha = None
            else:
                sha = _blob_sha(data)
                if old is not None and old["sha"] == sha:
                    continue
                response = self._request("POST", "/git/blobs", {
                    "content": base64.b64encode(data).decode("ascii"),
                    "encoding": "base64",
                })
                if self._sha(response) != sha:
                    raise StorageError("Created GitHub blob disagrees with published content.")
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": sha})

        if not entries:
            if self.head() != expected_revision:
                raise PublicationConflict("GitHub data branch changed before no-op publication.")
            return expected_revision

        tree = self._sha(self._request("POST", "/git/trees", {
            "base_tree": self._root(expected_revision),
            "tree": entries,
        }))
        commit = self._sha(self._request("POST", "/git/commits", {
            "tree": tree,
            "parents": [expected_revision],
            "message": message,
        }))
        if self.head() != expected_revision:
            raise PublicationConflict("GitHub data branch changed before reference update.")
        if self._repository_id is None:
            raise StorageError("GitHub did not provide the repository identity.")
        ref_response = self._transport("POST", GRAPHQL_URL, {
            "query": UPDATE_REFS,
            "variables": {
                "input": {
                    "repositoryId": self._repository_id,
                    "clientMutationId": commit,
                    "refUpdates": [{
                        "name": f"refs/heads/{self.branch}",
                        "beforeOid": expected_revision,
                        "afterOid": commit,
                        "force": False,
                    }],
                },
            },
        })
        if not isinstance(ref_response, GitHubResponse):
            raise StorageError("GitHub transport returned an invalid response.")
        if ref_response.status not in (200, 201):
            headers = {key.lower(): value for key, value in ref_response.headers.items()}
            raise GitHubHTTPError(
                ref_response.status, headers.get("retry-after"), headers.get("x-ratelimit-reset"),
            )
        if not isinstance(ref_response.body, dict):
            raise StorageError("GitHub reference update outcome is uncertain; retry the same operation.")
        data = ref_response.body.get("data")
        result = data.get("updateRefs") if isinstance(data, dict) else None
        if ref_response.body.get("errors"):
            if self.head() != expected_revision:
                raise PublicationConflict("GitHub refused a concurrent branch update.")
            raise StorageError("GitHub rejected the atomic reference update.")
        if not isinstance(result, dict) or result.get("clientMutationId") != commit:
            raise StorageError("GitHub reference update outcome is uncertain; retry the same operation.")
        return commit
