variable "name" {
  description = "Prefix for every resource name."
  type        = string
  default     = "work-orders"
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "app_host" {
  description = "Host name for the screens and API, e.g. workorders.example.com."
  type        = string
}

variable "auth_host" {
  description = "Host name for Keycloak sign-in, e.g. auth.example.com."
  type        = string
}

variable "certificate_arn" {
  description = "ACM certificate in this region covering app_host and auth_host."
  type        = string
}

variable "admin_cidrs" {
  description = "Networks allowed to open the Keycloak admin console, e.g. your office IP as x.x.x.x/32. At most 4."
  type        = list(string)
  default     = []
  validation {
    condition     = length(var.admin_cidrs) <= 4
    error_message = "At most 4 admin networks: one rule slot is kept for the NAT gateway."
  }
}

variable "mail_from" {
  description = "Sender address for notification emails; must be a verified Postmark sender."
  type        = string
  default     = ""
}

variable "postmark_server_token" {
  description = "Postmark server token. Leave empty to keep emails in each tenant's outbox."
  type        = string
  default     = ""
  sensitive   = true
}

variable "image_tag" {
  type    = string
  default = "pilot"
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.small"
}

variable "spec_paths" {
  description = "The deployment's templates: comma-separated paths of template.yaml files inside the image. The kernel's own image has none; build one on top that copies them in."
  type        = string
  default     = ""
}
