# Secrets

The rule: **the code reads secrets only from environment variables.** Where they come from is the platform's job: a gitignored `.env` file locally, GitHub secrets in CI, Key Vault in Azure. Moving between platforms therefore changes configuration, never code.

| Secret | Read by | Used for |
|---|---|---|
| `ANTHROPIC_API_KEY` | the Anthropic SDK (Scout code only checks whether credentials exist) | the assistant and the eval judge |
| `OPENAI_API_KEY` | the OpenAI SDK | embeddings |
| `SCOUT_DATABASE_URL` | `scout/settings.py` (contains the DB password) | pgvector |
| `POSTGRES_PASSWORD` | docker compose | the local database |

## What is in place

- **Local:** `.env` is gitignored. `.env.example` has placeholders only. On a laptop, `ant auth login` is better than a key file: a short-lived sign-in instead of a long-lived key.
- **Docker:** `.dockerignore` keeps `.env` and `data/` out of the build context, so neither can end up in an image layer. Keys reach the container at run time (`env_file` in compose). The container runs as a non-root user with a read-only root filesystem.
- **Logs:** spans hold metadata only. Prompts, tool results and the CV are never logged, and the database URL is printed with its password masked. A test logs at DEBUG level while the CV tool runs and fails if the CV text or a key appears in the output (`tests/test_observability.py`).
- **CI:** unit tests need no secrets, because the model and the embeddings are faked. Only the evals job gets the two API keys. It uses the `pull_request` event, where GitHub gives pull requests from forks no secrets, and the job also skips forks explicitly. The workflow token is read-only.
- **Never `pull_request_target`** for anything that runs PR code: it runs the PR's code with the repository's secrets.

Keys for CI should belong to a separate Anthropic workspace and OpenAI project with a monthly spend limit. Then a leaked key costs at most that limit and can be revoked without breaking anything else.

## Upgrade 1: no stored Anthropic key in CI (Workload Identity Federation)

GitHub Actions can prove which repository, branch and event a job runs for, by issuing a short-lived OIDC token. Anthropic's Workload Identity Federation exchanges that token for an API access token, so there's no long-lived key to leak or rotate.

1. In the Claude Console, an admin registers GitHub as a federation issuer (`https://token.actions.githubusercontent.com`) and creates a service account.
2. A federation rule maps matching tokens to that service account. Match the claims, not the subject string, because GitHub formats the subject in several ways:
   - `repository_id` and `repository_owner_id` (numeric, quoted as strings)
   - `event_name`: `pull_request` for the evals job
   - audience: `https://api.anthropic.com`
   - a short `token_lifetime_seconds`, such as 600
3. The workflow gets `permissions: id-token: write`, requests a token for that audience, writes it to a file and sets `ANTHROPIC_FEDERATION_RULE_ID`, `ANTHROPIC_ORGANIZATION_ID` and `ANTHROPIC_IDENTITY_TOKEN_FILE`. The SDK detects these and does the exchange itself. No code change.

Caveats: a GitHub token has a `jti` claim and is accepted once, so each new process needs a fresh one. Pull requests from forks don't get `id-token: write`, which is the behaviour we want. Not set up yet, because it needs an organization admin in the Console.

## Upgrade 2: Azure (Key Vault, managed identity, OIDC)

If Scout ran in Azure, for example in Container Apps:

- **Storage:** both API keys live in Azure Key Vault. Access is through Azure RBAC (`Key Vault Secrets User`), not access policies, and only for the app's identity.
- **Runtime:** the container app gets a user-assigned **managed identity**. Container Apps secrets reference the Key Vault secrets (`keyvaultref:<secret URI>,identityref:<identity ID>`) and expose them as the same environment variables. The app code is unchanged and holds no Azure credentials. Rotating a key in Key Vault is picked up without a new image.
- **Deployment from GitHub:** `azure/login` with **OIDC**. The workflow's identity is an Entra app registration or user-assigned identity with a *federated credential* for this repository, scoped to `refs/heads/main` or a protected `environment`. GitHub stores only the client, tenant and subscription IDs, which are not secret. If a workflow step needs a value from Key Vault, read it with `az keyvault secret show` and mask it immediately with `::add-mask::`.
- **Database:** Azure Database for PostgreSQL supports Entra authentication with the managed identity. That removes the password from `SCOUT_DATABASE_URL` entirely; the app would request a token as its password. That one is a small code change.

The same pattern exists elsewhere: AWS IAM roles with GitHub OIDC plus Secrets Manager, or Google Workload Identity Federation plus Secret Manager.
