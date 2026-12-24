module "openai" {
  source              = "./modules/openai"
  resource_group_name = "rg"

  deployment = {
    "gpt-35-turbo" = {
      name          = "gpt-35-turbo"
      model_format  = "OpenAI"
      model_name    = "gpt-35-turbo"
      model_version = "0301"
      scale_type    = "Standard"
    }
  }
}
