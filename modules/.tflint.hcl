# Lint rules for every approved module. Run from a module directory:
#   tflint --init --config ../.tflint.hcl && tflint --config ../.tflint.hcl

config {
  call_module_type = "none"
}

plugin "terraform" {
  enabled = true
  preset  = "all"
}

plugin "aws" {
  enabled = true
  version = "0.47.0"
  source  = "github.com/terraform-linters/tflint-ruleset-aws"
}
