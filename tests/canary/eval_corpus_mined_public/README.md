# Mined public-repo fixtures (v1)

34 labeled bugs mined from fix commits of this repository and five public repositories
(pallets/flask, psf/requests, expressjs/express, gin-gonic/gin, laravel/framework).
Each fixture is the diff of the commit that `git blame` names as the origin of the bug.

How they were labeled: `tests/canary/mine_fixtures.py` found candidates, two blind AI
passes labeled 120 of them, a maintainer decided every disagreement that involved a
real bug, and checked a random 24 of the agreed labels (24 of 24 confirmed). Evidence is
`ai-labeled-human-confirmed`, which is weaker than the hand-built `eval_corpus/`.

Limits: 34 bugs cannot detect a gap under about 20 points. Use it for smoke checks and
large effects. Both AI passes used one model, so a shared blind spot is possible in the
labels the maintainer did not sample. `ai_category` in each label is the AI's own category.
The scored `category` uses the repo taxonomy and is never `other`, because the matcher treats
an equal category as the same topic and `other` would match almost any finding. Two fixtures
(flask-17, gin-04) are bugs in test files, from before the miner skipped test files.
Licenses (read from each project's LICENSE file): flask is BSD-style, requests is Apache-2.0,
express, gin and laravel/framework are MIT. The diffs are short excerpts kept for testing. Run with `AI_EVAL_CORPUS_DIR=tests/canary/eval_corpus_mined_public`.
