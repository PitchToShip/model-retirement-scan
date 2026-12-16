variable "model_version" {
  type    = string
  default = "2024-05-13"
}

variable "deployments" {
  type = map(object({ model_name = string }))
  default = {
    chat = { model_name = "gpt-4o", model_version = "2024-08-06", sku = "GlobalStandard" }
  }
}
