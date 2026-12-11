# Deployment

Everything runs locally with `make up` and costs nothing. The AWS deployment is optional. It
**creates paid resources**, so nothing in this repository applies it automatically: CI only
runs `terraform fmt -check` and `terraform validate`.

## Tiers

| | Lean | Standard |
|---|---|---|
| Purpose | Demo of the real architecture at the lowest cost | What a small production setup would look like |
| Gateway tasks | 1 × Fargate (0.5 vCPU, 1 GiB) in a public subnet, inbound only from the ALB | 2 × Fargate (1 vCPU, 2 GiB) in private subnets, CPU autoscaling up to 6 |
| Egress | Task public IP (no NAT gateway) | One NAT gateway |
| Postgres | RDS `db.t4g.micro`, single-AZ, 1-day backups | RDS `db.t4g.small`, Multi-AZ, 7-day backups, Performance Insights |
| Redis | ElastiCache, 1 × `cache.t4g.micro` | ElastiCache, 2 × `cache.t4g.small`, automatic failover |
| Edge | ALB (HTTP, or HTTPS with your ACM certificate) | ALB + AWS WAF (managed rules + per-IP rate limit) |
| Observability | CloudWatch logs (7 days), 4 alarms | + Container Insights, logs kept 30 days |
| Deletion protection | Off, so `make destroy` works | On (RDS, ALB); final DB snapshot kept |
| Live providers | Off (hard-coded) | Off unless `enable_live_providers = true` |

The main cost drivers are the RDS instance(s), the ElastiCache node(s), the ALB, Fargate
task-hours and, in standard, the NAT gateway and WAF. **No cost figure is quoted here because
none was measured.** Price your region in the AWS Pricing Calculator before applying. The
bootstrap stack creates an AWS Budget (default $50/month) that e-mails you at 50% actual and
100% forecast spend.

Shortcuts taken on purpose (all listed in the README's Decisions):

- One NAT gateway, not one per AZ (standard). An AZ outage takes egress down with it.
- Migrations and seeding run in the container entrypoint. When two tasks start at once, both
  run `alembic upgrade head`; one can fail on the race, and ECS replaces that task, which then
  finds the schema current. A separate one-off migration task would be cleaner.
- Prometheus and Grafana are local only. In AWS, `/metrics` is protected by a bearer token
  (`GATEWAY_METRICS_TOKEN` in Secrets Manager) and the CloudWatch alarms cover the edge.
- Generated secrets (DB password, Redis token, JWT secret, bootstrap API keys) are also in the
  Terraform state. The state bucket is private, encrypted, versioned and TLS-only.

## Layout

```
infra/terraform/
  bootstrap/          state bucket, ECR repo, GitHub OIDC deploy role, budget (local state)
  modules/gateway/    VPC, security groups, ALB, ECS, RDS, ElastiCache, secrets, WAF, alarms
  lean/               module "gateway" with lean settings     (S3 backend)
  standard/           module "gateway" with standard settings (S3 backend)
```

## First deployment (owner, from a laptop)

You need AWS credentials with admin rights in the target account, Terraform ≥ 1.10, Docker
and the AWS CLI. Every `apply` below creates billable resources: read the plan first.

1. **Bootstrap** (once per account):

   ```bash
   cd infra/terraform/bootstrap
   terraform init
   terraform plan -var budget_email=<your e-mail>
   terraform apply -var budget_email=<your e-mail>
   terraform output            # state_bucket, ecr_repository_url, deploy_role_arn
   ```

   If the account already has the GitHub OIDC provider, add
   `-var create_github_oidc_provider=false`.

2. **Push a first image** (the service needs one to start):

   ```bash
   aws ecr get-login-password | docker login --username AWS --password-stdin <ecr host>
   docker build -t <ecr_repository_url>:v0 .
   docker push <ecr_repository_url>:v0
   ```

3. **Apply a tier** (lean shown; standard is the same in its own folder):

   ```bash
   cd infra/terraform/lean
   cp backend.hcl.example backend.hcl      # set the bucket from step 1 (gitignored)
   terraform init -backend-config=backend.hcl
   terraform plan  -var image_repository=<ecr_repository_url> -var image_tag=v0
   terraform apply -var image_repository=<ecr_repository_url> -var image_tag=v0
   terraform output
   ```

4. **Read your API keys.** They were generated into Secrets Manager; they are never printed
   by Terraform:

   ```bash
   aws secretsmanager get-secret-value --secret-id "$(terraform output -raw app_secret_name)" \
     --query SecretString --output text
   ```

   The `GATEWAY_BOOTSTRAP_KEYS` field holds one key per team. Check the deployment with
   `curl $(terraform output -raw url)/readyz`.

5. **Provider keys (only for live models).** Write them into the providers secret yourself.
   Never paste them into chat, an issue or a commit:

   ```bash
   aws secretsmanager put-secret-value --secret-id "$(terraform output -raw providers_secret_name)" \
     --secret-string file://providers.json   # {"ANTHROPIC_API_KEY": "...", "OPENAI_API_KEY": ""}
   ```

   Live calls also need `enable_live_providers = true` (standard tier only) and a team with
   `allow_live: true`. Every team keeps its daily spend cap.

## Continuous deployment

`.github/workflows/deploy.yml` is manual (`workflow_dispatch`) and runs in the GitHub
environment **production**, so you can require a reviewer. It:

1. refuses to deploy a commit whose CI `gate` job did not pass,
2. assumes the deploy role through GitHub OIDC (no stored AWS keys),
3. builds the image, tags it with the commit SHA (ECR tags are immutable) and pushes it,
4. registers a new task definition revision and waits for the ECS service to be stable,
5. smoke-tests `/readyz`. Failed tasks are rolled back by the ECS deployment circuit breaker.

Set these **environment variables** on `production`: `AWS_REGION`, `AWS_DEPLOY_ROLE_ARN`,
`ECR_REPOSITORY_URL`, `ECS_CLUSTER`, `ECS_SERVICE`, `ECS_TASK_FAMILY`, `GATEWAY_URL`. They are
identifiers, not secrets.

## Live evals

`.github/workflows/evals-live.yml` is manual. It runs one eval against a real provider
through an in-process gateway, and needs the `ANTHROPIC_API_KEY` secret in the `live-evals`
environment plus a typed confirmation phrase. The limit defaults to 20 examples and is capped
at 200. Results are uploaded as a workflow artifact; nothing is committed automatically.

## Teardown

```bash
make destroy
```

`scripts/destroy.py` asks you to type the tier name, then runs `terraform destroy` in that
folder. Standard has deletion protection: set `deletion_protection = false` in
`standard/main.tf`, apply, then destroy. Destroy the bootstrap stack last, and only if you
no longer need the state bucket.
