# Contributing

## Changelog

Each pull request that changes the behaviour, the deployment or a dependency
must add an entry under `## [Unreleased]` in `CHANGELOG.md`. Use the gitmoji
format of the commit titles. Put the migrations and the new settings under
`### Deployment`.

## Releases

```bash
make release        # asks for patch/minor/major and the version
```

From a clean `main` equal to `origin/main`, `bin/release.py` creates
`release/X.Y.Z`. The version must be greater than the highest tag. It moves the
`[Unreleased]` entries under `## [X.Y.Z] - <date>`. It sets the version in
`src/backend/pyproject.toml`, `src/backend/uv.lock`,
`src/frontend/package.json` and `src/frontend/package-lock.json`. Then it
commits and pushes the branch.

After the merge of the release PR, tag `main` with the changelog section as
the message. The tag publishes the backend and frontend images. The chain
stops at the first failure, and the `test` stops it when local `main` has
commits that `origin/main` does not have:

```bash
git switch main && git pull --ff-only origin main \
  && test "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" \
  && bin/release.py --notes X.Y.Z > /tmp/notes \
  && git tag -s vX.Y.Z -F /tmp/notes \
  && git push origin vX.Y.Z
```
