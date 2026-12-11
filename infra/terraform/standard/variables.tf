variable "region" {
  description = "AWS region."
  type        = string
  default     = "ca-central-1"
}

variable "environment" {
  description = "Environment name."
  type        = string
  default     = "standard"
}

variable "image_repository" {
  description = "ECR repository URL from the bootstrap output."
  type        = string
}

variable "image_tag" {
  description = "Image tag to start with (push one before the first apply)."
  type        = string
  default     = "latest"
}

variable "certificate_arn" {
  description = "Optional ACM certificate ARN for HTTPS."
  type        = string
  default     = ""
}

variable "allowed_ingress_cidrs" {
  description = "Who may reach the load balancer. Narrow this to your own IP for a private demo."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "alarm_email" {
  description = "E-mail for alarms (optional)."
  type        = string
  default     = ""
}

variable "enable_live_providers" {
  description = "Allow real model providers. Costs money; team spend caps still apply."
  type        = bool
  default     = false
}
