variable "region" {
  description = "AWS region for every stack."
  type        = string
  default     = "ca-central-1"
}

variable "name" {
  description = "Name prefix for resources."
  type        = string
  default     = "llm-gateway"
}

variable "github_repository" {
  description = "GitHub repository allowed to deploy, as owner/name."
  type        = string
  default     = "Harsh98245/LLM-GATEWAY"
}

variable "create_github_oidc_provider" {
  description = "Set false if the account already has the GitHub OIDC provider."
  type        = bool
  default     = true
}

variable "monthly_budget_usd" {
  description = "Monthly cost budget; alerts at 50% actual and 100% forecast."
  type        = number
  default     = 50
}

variable "budget_email" {
  description = "E-mail for budget alerts. Empty disables the budget. Pass it on the command line or in a gitignored tfvars file."
  type        = string
  default     = ""
}

variable "allow_destroy_with_images" {
  description = "Let terraform destroy delete the ECR repository even if it holds images."
  type        = bool
  default     = true
}
