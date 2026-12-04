import base64
import hashlib
import importlib.util
import json
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import quote

from data_core import (
    GitHubGitStore,
    GitHubHTTPError,
    GitHubResponse,
    MAX_FILE_BYTES,
    PublicationConflict,
    RequestsGitHubTransport,
    StorageError,
)


class FakeGitHub:
    def __init__(self):
        self.blobs = {}
        self.trees = {}
        self.commits = {}
        self.calls = []
        self.private = True
        self.archived = False
        self.full_name = "demo/private-data"
        self.branch = "main"
        self.before_patch = None
        self.malformed = None
        self.head = self.commit(self.tree({}), [])

    @staticmethod
    def object_sha(value):
        raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha1(raw).hexdigest()

    def tree(self, files):
        root = {}
        for path, sha in files.items():
            parts = path.split("/")
            node = root
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = sha

        def build(node):
            entries = []
            for name, value in sorted(node.items()):
                if isinstance(value, dict):
                    entries.append({
                        "path": name,
                        "sha": build(value),
                        "mode": "040000",
                        "type": "tree",
                    })
                else:
                    entries.append({
                        "path": name,
                        "sha": value,
                        "mode": "100644",
                        "type": "blob",
                    })
            sha = self.object_sha(entries)
            self.trees[sha] = entries
            return sha

        return build(root)

    def files(self, sha, prefix=""):
        result = {}
        for entry in self.trees[sha]:
            if entry["type"] == "tree":
                result.update(self.files(entry["sha"], prefix + entry["path"] + "/"))
            else:
                result[prefix + entry["path"]] = entry["sha"]
        return result

    def commit(self, tree, parents):
        sha = self.object_sha({"tree": tree, "parents": parents, "index": len(self.commits)})
        self.commits[sha] = {"sha": sha, "tree": {"sha": tree}, "parents": parents}
        return sha

    def concurrent_write(self):
        data = b"concurrent"
        sha = blob_sha(data)
        self.blobs[sha] = data
        files = self.files(self.commits[self.head]["tree"]["sha"])
        files["other.txt"] = sha
        self.head = self.commit(self.tree(files), [self.head])

    def __call__(self, method, url, body):
        path = url.removeprefix("https://api.github.com/repos/demo/private-data")
        self.calls.append((method, path, body))
        status = 200
        if method == "GET" and path == "":
            result = {
                "private": self.private,
                "archived": self.archived,
                "full_name": self.full_name,
                "node_id": "synthetic-repository-id",
            }
        elif method == "GET" and path == f"/git/ref/heads/{quote(self.branch, safe='')}":
            result = {
                "ref": f"refs/heads/{self.branch}",
                "object": {"sha": self.head, "type": "commit"},
            }
        elif method == "GET" and path.startswith("/git/commits/"):
            result = self.commits[path.rsplit("/", 1)[1]]
        elif method == "GET" and path.startswith("/git/trees/"):
            sha = path.rsplit("/", 1)[1]
            result = {"sha": sha, "truncated": False, "tree": self.trees[sha]}
        elif method == "GET" and path.startswith("/git/blobs/"):
            sha = path.rsplit("/", 1)[1]
            data = self.blobs[sha]
            result = {
                "sha": sha,
                "encoding": "base64",
                "content": base64.b64encode(data).decode(),
                "size": len(data),
            }
        elif method == "POST" and path == "/git/blobs":
            data = base64.b64decode(body["content"], validate=True)
            sha = blob_sha(data)
            self.blobs[sha] = data
            status, result = 201, {"sha": sha}
        elif method == "POST" and path == "/git/trees":
            files = self.files(body["base_tree"])
            for entry in body["tree"]:
                if entry["sha"] is None:
                    files.pop(entry["path"], None)
                else:
                    files[entry["path"]] = entry["sha"]
            status, result = 201, {"sha": self.tree(files)}
        elif method == "POST" and path == "/git/commits":
            status, result = 201, {
                "sha": self.commit(body["tree"], body["parents"]),
            }
        elif method == "POST" and url == "https://api.github.com/graphql":
            update = body["variables"]["input"]
            ref = update["refUpdates"][0]
            if update["repositoryId"] != "synthetic-repository-id":
                raise AssertionError("Unexpected repository identity.")
            if ref["name"] != f"refs/heads/{self.branch}" or ref["force"] is not False:
                raise AssertionError("Unexpected reference update.")
            if self.before_patch:
                callback, self.before_patch = self.before_patch, None
                callback()
            if self.head != ref["beforeOid"]:
                result = {"data": {"updateRefs": None}, "errors": [{"type": "CONFLICT"}]}
            else:
                self.head = ref["afterOid"]
                result = {"data": {"updateRefs": {"clientMutationId": update["clientMutationId"]}}}
        elif method == "PATCH" and path == f"/git/refs/heads/{quote(self.branch, safe='')}":
            if self.before_patch:
                callback, self.before_patch = self.before_patch, None
                callback()
            if body["force"] is not False:
                raise AssertionError("Force updates are not allowed.")
            pending = [body["sha"]]
            ancestors = set()
            while pending:
                commit = pending.pop()
                if commit not in ancestors:
                    ancestors.add(commit)
                    pending.extend(self.commits[commit]["parents"])
            if self.head not in ancestors:
                return GitHubResponse(422, {}, None)
            self.head = body["sha"]
            result = {
                "ref": f"refs/heads/{self.branch}",
                "object": {"sha": self.head, "type": "commit"},
            }
        else:
            raise AssertionError((method, path))
        if self.malformed:
            result = self.malformed(method, path, result)
        return GitHubResponse(status, {}, result)


def blob_sha(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


class GitHubStoreTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeGitHub()
        self.store = GitHubGitStore("demo", "private-data", self.api)

    def test_publishes_multiple_files_atomically_and_reads_old_revisions(self):
        initial = self.store.head()
        first = self.store.publish(initial, {
            "one.csv": b"one",
            "folder/two.csv": b"two",
        }, "First")
        second = self.store.publish(first, {
            "one.csv": None,
            "folder/two.csv": b"updated",
        }, "Second")

        self.assertEqual(self.store.list_paths(initial), [])
        self.assertEqual(self.store.read(first, "folder/two.csv"), b"two")
        self.assertEqual(self.store.read(second, "folder/two.csv"), b"updated")
        self.assertEqual(self.store.list_paths(second), ["folder/two.csv"])
        commits = [body for method, path, body in self.api.calls if path == "/git/commits"]
        self.assertEqual(commits[-1]["parents"], [first])

    def test_prefix_is_directory_aware_and_missing_reads_fail(self):
        revision = self.store.publish(self.store.head(), {
            "folder/one.csv": b"one",
            "folder-other/two.csv": b"two",
        }, "Paths")

        self.assertEqual(self.store.list_paths(revision, "folder"), ["folder/one.csv"])
        self.assertEqual(self.store.list_paths(revision, "folder/one.csv"), ["folder/one.csv"])
        self.assertEqual(self.store.list_paths(revision, "missing"), [])
        with self.assertRaises(StorageError):
            self.store.read(revision, "missing")

    def test_requires_existing_private_repository_and_rejects_bad_destination(self):
        for owner, repository, branch in (
            ("../demo", "private-data", "main"),
            ("demo", "private-data", "bad/../branch"),
        ):
            with self.subTest(owner=owner, branch=branch), self.assertRaises(ValueError):
                GitHubGitStore(owner, repository, self.api, branch=branch)

        self.api.private = False
        with self.assertRaises(StorageError):
            self.store.head()
        with self.assertRaises(StorageError):
            self.store.list_paths(self.api.head)
        self.assertFalse(any(method == "POST" for method, _, _ in self.api.calls))

    def test_explicit_public_access_and_branch_with_slashes(self):
        self.api.private = False
        self.api.branch = "feature/release.1"
        store = GitHubGitStore(
            "demo", "private-data", self.api,
            branch=self.api.branch, allow_public=True,
        )
        first = store.publish(store.head(), {"data.csv": b"public"}, "Record")
        self.assertEqual(store.read(first, "data.csv"), b"public")
        self.assertTrue(any("feature%2Frelease.1" in path for _, path, _ in self.api.calls))

    def test_archived_repository_can_be_read_but_not_published_when_opted_in(self):
        self.api.private = False
        self.api.archived = True
        store = GitHubGitStore(
            "demo", "private-data", self.api, allow_public=True, allow_archived=True,
        )
        revision = store.head()
        self.assertEqual(store.list_paths(revision), [])
        with self.assertRaises(StorageError):
            store.publish(revision, {"data.csv": b"data"}, "Update")

    def test_auxiliary_dotfiles_do_not_prevent_reads_or_writes(self):
        files = {
            ".gitignore": b"*.pyc",
            ".github/workflows/record.yml": b"name: record",
            "tracks.csv": b"id,name\n",
        }
        entries = {}
        for path, data in files.items():
            sha = blob_sha(data)
            self.api.blobs[sha] = data
            entries[path] = sha
        self.api.head = self.api.commit(self.api.tree(entries), [self.api.head])
        revision = self.store.head()

        self.assertEqual(self.store.read(revision, "tracks.csv"), files["tracks.csv"])
        self.assertEqual(self.store.list_paths(revision), sorted(files))
        updated = self.store.publish(revision, {"tracks.csv": b"id,name\n1,a\n"}, "Update")
        self.assertEqual(self.store.read(updated, ".gitignore"), files[".gitignore"])

    def test_explicit_large_file_limit_keeps_default_limit(self):
        from data_core.github import MAX_GITHUB_FILE_BYTES

        data = b"x" * (MAX_FILE_BYTES + 1)
        store = GitHubGitStore(
            "demo", "private-data", self.api, max_file_bytes=MAX_GITHUB_FILE_BYTES,
        )
        revision = store.publish(store.head(), {"large.csv": data}, "Large")
        self.assertEqual(store.read(revision, "large.csv"), data)
        with self.assertRaises(StorageError):
            self.store.read(revision, "large.csv")

    def test_reads_and_publishes_file_at_spoty_100_mib_limit(self):
        from data_core.github import MAX_GITHUB_FILE_BYTES

        data = b"x" * MAX_GITHUB_FILE_BYTES
        store = GitHubGitStore(
            "demo", "private-data", self.api, max_file_bytes=MAX_GITHUB_FILE_BYTES,
        )
        revision = store.publish(store.head(), {"large.csv": data}, "Large")
        self.api.calls.clear()
        self.assertEqual(store.read(revision, "large.csv"), data)
        with self.assertRaises(ValueError):
            store.publish(revision, {"large.csv": data + b"x"}, "Too large")

    def test_rejects_advertised_file_above_spoty_limit(self):
        from data_core.github import MAX_GITHUB_FILE_BYTES

        revision = self.store.publish(self.store.head(), {"data.csv": b"data"}, "First")
        self.api.malformed = lambda method, path, result: (
            {**result, "size": MAX_GITHUB_FILE_BYTES + 1}
            if path.startswith("/git/blobs/")
            else result
        )
        store = GitHubGitStore(
            "demo", "private-data", self.api, max_file_bytes=MAX_GITHUB_FILE_BYTES,
        )
        with self.assertRaises(StorageError):
            store.read(revision, "data.csv")

    def test_rejects_stale_revision_and_does_not_overwrite_concurrent_commit(self):
        initial = self.store.head()
        self.api.concurrent_write()
        with self.assertRaises(PublicationConflict):
            self.store.publish(initial, {"one.csv": b"one"}, "Stale")

        current = self.store.head()
        self.api.before_patch = self.api.concurrent_write
        with self.assertRaises(PublicationConflict):
            self.store.publish(current, {"one.csv": b"one"}, "Race")
        self.assertEqual(self.store.list_paths(self.api.head), ["other.txt"])

    def test_ref_rewind_during_publication_is_a_conflict(self):
        initial = self.store.head()
        first = self.store.publish(initial, {"one.csv": b"one"}, "First")
        self.api.before_patch = lambda: setattr(self.api, "head", initial)

        with self.assertRaises(PublicationConflict):
            self.store.publish(first, {"two.csv": b"two"}, "Race")
        self.assertEqual(self.api.head, initial)

    def test_noop_and_deleting_missing_file_do_not_create_commits(self):
        first = self.store.publish(self.store.head(), {"one.csv": b"one"}, "First")
        count = len(self.api.commits)

        self.assertEqual(self.store.publish(first, {
            "one.csv": b"one",
            "absent.csv": None,
        }, "No-op"), first)
        self.assertEqual(len(self.api.commits), count)

    def test_rejects_invalid_blob_encoding_and_checksum(self):
        revision = self.store.publish(self.store.head(), {"one.csv": b"one"}, "First")
        self.api.malformed = lambda method, path, result: (
            {**result, "content": base64.b64encode(b"tampered").decode()}
            if path.startswith("/git/blobs/")
            else result
        )

        with self.assertRaises(StorageError):
            self.store.read(revision, "one.csv")

    def test_rejects_oversized_files_and_directory_replacement(self):
        with self.assertRaises(ValueError):
            self.store.publish(self.store.head(), {
                "large.bin": b"x" * (MAX_FILE_BYTES + 1),
            }, "Too large")

        revision = self.store.publish(self.store.head(), {"folder/file": b"x"}, "File")
        with self.assertRaises(ValueError):
            self.store.publish(revision, {"folder": b"not a directory"}, "Replace folder")

    def test_rejects_file_and_child_in_same_publication(self):
        before = len(self.api.calls)
        with self.assertRaises(ValueError):
            self.store.publish(self.store.head(), {
                "folder": b"file",
                "folder/child": b"child",
            }, "Invalid paths")
        writes = [
            call for call in self.api.calls[before:]
            if call[0] == "POST" or call[0] == "PATCH"
        ]
        self.assertEqual(writes, [])


@unittest.skipUnless(importlib.util.find_spec("requests"), "requests extra is not installed")
class GitHubTransportTests(unittest.TestCase):
    def test_anonymous_get_and_authenticated_writes(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200
        response.headers = {}
        response.iter_content.return_value = [b'{"private": false}']
        session = MagicMock()
        session.__enter__.return_value = session
        session.request.return_value = response
        transport = RequestsGitHubTransport()

        with patch("requests.Session", return_value=session):
            result = transport("GET", "https://api.github.com/repos/demo/private-data", None)
            with self.assertRaises(StorageError):
                transport("POST", "https://api.github.com/repos/demo/private-data/git/blobs", {})

        self.assertEqual(result.body, {"private": False})
        self.assertNotIn("Authorization", session.request.call_args.kwargs["headers"])
        self.assertEqual(session.request.call_count, 1)

    def test_token_is_sent_without_following_redirects(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 302
        response.headers = {"Location": "https://elsewhere.invalid"}
        response.iter_content.return_value = [b"private response"]
        session = MagicMock()
        session.__enter__.return_value = session
        session.request.return_value = response

        with patch("requests.Session", return_value=session):
            result = RequestsGitHubTransport(lambda: "synthetic-token")(
                "GET",
                "https://api.github.com/repos/demo/private-data",
                None,
            )

        kwargs = session.request.call_args.kwargs
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer synthetic-token")
        self.assertFalse(session.trust_env)
        self.assertEqual(result.status, 302)
        self.assertIsNone(result.body)

    def test_transport_errors_do_not_expose_credentials(self):
        import requests

        session = MagicMock()
        session.__enter__.return_value = session
        session.request.side_effect = requests.Timeout("synthetic-secret")
        with patch("requests.Session", return_value=session):
            with self.assertRaises(StorageError) as error:
                RequestsGitHubTransport(lambda: "synthetic-secret")(
                    "POST",
                    "https://api.github.com/repos/demo/private-data/git/blobs",
                    {},
                )
        self.assertNotIn("synthetic-secret", str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)

    def test_bad_token_and_invalid_destination_fail_before_request(self):
        with self.assertRaises(StorageError):
            RequestsGitHubTransport(lambda: "")(
                "GET", "https://api.github.com/repos/demo/private-data", None,
            )
        with self.assertRaises(ValueError):
            RequestsGitHubTransport(lambda: "token")(
                "GET", "https://elsewhere.invalid/repo", None,
            )
        with self.assertRaises(GitHubHTTPError):
            GitHubGitStore("demo", "private-data", lambda *_: GitHubResponse(403, {}, None)).head()

    def test_large_blob_response_does_not_raise_metadata_limit(self):
        from data_core.github import MAX_GITHUB_FILE_BYTES

        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 404
        response.headers = {}
        response.iter_content.side_effect = lambda _: iter([b"x" * (1024 * 1024)] * 33)
        session = MagicMock()
        session.__enter__.return_value = session
        session.request.return_value = response
        transport = RequestsGitHubTransport(max_blob_bytes=MAX_GITHUB_FILE_BYTES)

        with patch("requests.Session", return_value=session):
            result = transport(
                "GET",
                "https://api.github.com/repos/demo/private-data/git/blobs/" + "a" * 40,
                None,
            )
            with self.assertRaises(StorageError):
                transport("GET", "https://api.github.com/repos/demo/private-data", None)
        self.assertEqual(result.status, 404)


if __name__ == "__main__":
    unittest.main()
