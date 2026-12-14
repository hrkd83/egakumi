# Deployment plan workflow examples

These `.yml.example` files are disabled setup templates. They do not run in GitHub Actions as distributed.

Configure an environment you own, an approved self-hosted runner, the listed GitHub environment secrets and Azure OIDC trust with permission to read the selected completed foundation deployment. Then copy the required template into `.github/workflows/` with a `.yml` extension and run it manually. `example-vnet` is a placeholder runner label. The runner uses the protected local inputs and keeps its plan in the protected workspace. The workflow summary reports only whether the plan was saved.

For a foundation with separate Foundry model deployment, provide its completed `foundry-deployment.json` through an approved protected handoff before running either template. Place it in the runner checkout at `.local/<environment>/state/foundry-deployment.json` for the environment selected by `CORE_PARAMS_PATH`, with owner-only access to the file and its parent directories. Keep the receipt in that protected workspace throughout the run. The templates use the selected ARM deployment for foundation outputs and the protected receipt for model inventory. An older foundation that records its complete model inventory in the ARM deployment can supply that inventory when the receipt is absent. [Foundry model deployment](../../docs/setup/11-deploy-foundry.md)

The Entra DBA group member reviews the plan and runs the application deployment from the approved SQL Private Endpoint path. [Gateway deployment](../../docs/setup/12-deploy-gateway.md) · [Portal deployment](../../docs/setup/13-deploy-portal.md)
