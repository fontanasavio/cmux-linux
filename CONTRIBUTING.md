# Workflow

`main` is the only long-lived branch and always holds a version that was tested and approved. Every change, feature or
fix, goes through a short-lived branch and a pull request.

```mermaid
flowchart LR
    A["1. branch from main"] --> B["2. implement and test"]
    B --> C["3. open a pull request"]
    C --> D{"4. owner tests it"}
    D -- "needs changes" --> B
    D -- "approved" --> E["5. merge into main"]
    E --> F["6. delete the branch"]
```

## 1. Branch from an up-to-date `main`

```bash
git switch main
git pull
git switch -c fix/short-description     # or feat/…, docs/…
```

One branch per subject.

## 2. Implement and test

```bash
python3 test_cmux_gtk.py
```

All tests pass before the pull request is opened. A change in behavior comes with a test.

## 3. Open the pull request

```bash
git push -u origin HEAD
gh pr create --base main
```

The description says what changed, how it was tested, what was **not** tested and how the owner can try it.

## 4. The owner tests it

With the branch checked out, install it, then close and reopen cmux:

```bash
./install.sh
```

To go back to the approved version: `git switch main && ./install.sh`.

Changes asked for go to the same branch; the pull request updates itself. Approval is the owner saying so, in the chat
or in a pull request comment: GitHub does not let an account approve its own pull request.

## 5. Merge, only after approval

```bash
gh pr merge --squash --delete-branch
```

Squashing keeps one commit per change on `main`.

## 6. Clean up

`--delete-branch` removes the branch here and on GitHub. Then:

```bash
git switch main
git pull
./install.sh
```

## Rules

- No direct commits or pushes to `main`.
- No merge without the owner's approval.
- No force push to `main`.
- Commits and pull requests carry no AI attribution lines (`Co-Authored-By`, session links, "Generated with").
