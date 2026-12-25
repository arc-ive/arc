## Summary

<!-- What changes, and why. Link the issue if there is one. -->

## Checks

- [ ] Backend tests pass (`docker compose --profile test run --rm arc-test`)
- [ ] Frontend: `npm run lint && npm test && npm run build` pass (if `frontend/` changed)
- [ ] Documentation and `CHANGELOG.md` updated for user-visible changes

## Tenant safety

<!-- Does this touch tenant data, permissions, approvals, credentials or what a model can see? If so, which test proves
     that one tenant cannot reach another? Write "None" otherwise. -->
