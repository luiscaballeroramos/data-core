# data-core

Shared storage operations; each application owns its data and validation.

- `GitHubGitStore`: private repositories and 20 MiB per file by default.
  Public repositories and files up to 100 MiB require explicit options.
- `LocalFileStore`: streamed local files. `put_new` needs filesystem hard-link
  support and never replaces an existing file. It does not encrypt data.
- `PasswordCipher`: Argon2id and authenticated, chunked encryption. Losing the
  password prevents recovery.

Install the required extras:

```powershell
python -m pip install -e ".[github,crypto]"
python -m unittest discover -s tests -v
```

Unit tests simulate GitHub. Synthetic publish, recovery and conflict-retry
checks passed on a temporary private branch; no production data was tested.
Supply credentials at runtime, never in code or Git.
