## What and why

<!-- One paragraph: the problem, the change, and why this approach. -->

## How it was validated

- [ ] `python -m pytest` (backend + ML evaluation tests)
- [ ] `python -m ruff check backend ml scripts`
- [ ] `npm run lint && npm test && npm run build` in `frontend/`
- [ ] Retrieval quality: `python -m ml.eval.run_benchmark ...` — paste the metrics delta if ranking changed
- [ ] Manual check in the running stack (describe)

## Data and privacy

- [ ] No image, prompt or vector leaves the machine unless a cloud role is explicitly enabled
- [ ] No secret, model weight or dataset added to Git
- [ ] `ml/model_registry.json` updated if a model was added or changed

## Notes for reviewers

<!-- Risky areas, follow-ups, screenshots. -->
