# Infrastructure

`production/release-contract.yaml` is the vendor-neutral deployment contract authorized by Phase 19.
It defines deployable processes, dependencies, health/readiness gates, and release safety requirements
without inventing an infrastructure provider or embedding values. Provisioning remains blocked until
an approved provider, accounts, network, domains, secret manager, backup destination, monitoring
destination, pilot organization, and launch approvers are supplied.

`vps/` is the production runtime: the Docker Compose stack and the nginx site for
`api.trylilosgrowth.com`. `docker/` holds the two images it builds and `hermes/` the
LILOs tool plugin. See `docs/PRODUCTION-DEPLOYMENT.md`.
