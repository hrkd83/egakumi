# Deployment plan workflow examples

These `.yml.example` files are disabled setup templates. They do not run in GitHub Actions as distributed.

Configure an environment you own, an approved self-hosted runner, the listed GitHub environment secrets and Azure OIDC trust with permission to read the selected completed foundation deployment. Then copy the required template into `.github/workflows/` with a `.yml` extension and run it manually. `example-vnet` is a placeholder runner label. The runner uses the protected local inputs and keeps its plan in the protected workspace. The workflow summary reports only whether the plan was saved.

The Entra DBA group member reviews the plan and runs the application deployment from the approved SQL Private Endpoint path. [Gateway deployment](../../docs/setup/10-deploy-gateway.md) · [Portal deployment](../../docs/setup/11-deploy-portal.md)
