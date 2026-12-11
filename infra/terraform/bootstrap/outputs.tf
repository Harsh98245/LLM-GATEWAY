output "state_bucket" {
  description = "Put this in lean/backend.hcl and standard/backend.hcl."
  value       = aws_s3_bucket.state.bucket
}

output "ecr_repository_url" {
  description = "Image repository; the lean and standard stacks take it as image_repository."
  value       = aws_ecr_repository.gateway.repository_url
}

output "deploy_role_arn" {
  description = "Set as the AWS_DEPLOY_ROLE_ARN variable of the GitHub 'production' environment."
  value       = aws_iam_role.deploy.arn
}
